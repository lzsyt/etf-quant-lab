"""使用办公电脑上已登录的 Codex 订阅解读冻结证据。"""

import json
import os
import re
import shutil
import signal
import stat
import subprocess
import tempfile
from pathlib import Path
from threading import BoundedSemaphore

_REASONS = {
    "DISABLED": "本机订阅解读未启用",
    "NO_CLI": "未找到本机 Codex 客户端",
    "NO_LOGIN": "本机尚未登录 ChatGPT 或登录已失效",
    "WRONG_LOGIN": "本机 Codex 未使用 ChatGPT 订阅登录",
    "BUSY": "本机订阅正在处理其他研究问题",
    "TIMEOUT": "订阅客户端响应超时",
    "QUOTA": "ChatGPT 订阅的可用额度已耗尽",
    "RATE_LIMIT": "订阅请求受到临时限流，请稍后重试",
    "MODEL": "当前订阅无法使用指定模型",
    "INVALID_ANSWER": "订阅返回的解读未通过校验",
    "CLIENT": "订阅客户端调用失败，未能确认具体原因",
}


class GoldResearchUnavailable(RuntimeError):
    """只向调用者公开预定义的中文原因，未知错误不透出原文。"""

    def __init__(self, reason="CLIENT"):
        """丢弃未知原因、CLI 输出以及原始异常，避免错误页回显环境信息。"""
        super().__init__(_REASONS.get(reason, _REASONS["CLIENT"]))


# 本地订阅每次只处理一项研究请求，同时到达的请求仍可查看 Java 返回的冻结证据。
_SLOT = BoundedSemaphore(1)
_INFERENCE_TIMEOUT = 115
_RUNTIME_BASE = Path("/run/user")
_ENV = (
    "HOME",
    "USER",
    "LOGNAME",
    "PATH",
    "LANG",
    "XDG_RUNTIME_DIR",
    "DBUS_SESSION_BUS_ADDRESS",
)
_PREDICTION = (
    "anchor_date",
    "target_date",
    "generated_at",
    "data_cutoff",
    "reference_price",
    "point_price",
    "point_return",
    "probability_up",
    "interval_lower",
    "interval_upper",
)
_EVALUATION = (
    "evaluated_samples",
    "point_samples",
    "direction_accuracy",
    "probability_samples",
    "probability_direction_accuracy",
    "brier",
    "interval_samples",
    "interval_coverage",
)
_SCHEMA = {
    "type": "object",
    "properties": {"interpretation": {"type": "string"}},
    "required": ["interpretation"],
    "additionalProperties": False,
}
_INSTRUCTIONS = (
    "你是上金所黄金研究员。只根据这份经过程序核对的结构化摘要，"
    "按 intent 解读投资者提出的走势、历史准确性或模型差异问题。"
    "原始数字和日期已经显示在网页上。解读段只写定性说明，不写数值、日期、百分比或价格。用一至三句简体中文解释这些证据能支持什么、"
    "哪些仍然未知。无需复述数字。区分点预测、上涨概率和历史命中率；"
    "两套模型各有到期样本，不能仅凭各自的成绩给模型排名。比较预测前须核对日期和目标。不得臆造外部因素或给出买卖建议。"
    "直接输出所需 JSON，不使用工具。"
)


def _summary(evidence):
    """只发送研究所需的市场数据和成绩，记录主键、内部版本与网页输入留在服务内。"""
    rows = []
    for row in evidence["models"]:
        item = {"model": row["model"]}
        for key, fields in (("prediction", _PREDICTION), ("evaluation", _EVALUATION)):
            value = row.get(key)
            item[key] = (
                None
                if value is None
                else {k: value[k] for k in fields if value.get(k) is not None}
            )
        rows.append(item)
    return {
        **{k: evidence[k] for k in ("asset", "horizon", "as_of", "intent")},
        "models": rows,
    }


def _run_subscription(evidence):
    """在空临时目录运行官方非交互客户端，限制账户类型、工作权限和出站输入。"""
    executable = shutil.which(os.environ.get("ETF_GOLD_RESEARCH_CODEX_BIN", "codex"))
    if not executable:
        raise GoldResearchUnavailable("NO_CLI")
    env = {k: os.environ[k] for k in _ENV if k in os.environ}
    if "XDG_RUNTIME_DIR" not in env:
        # WSL 服务有时缺少 XDG 环境。仅复用当前 UID 自有的标准运行目录供本机订阅隧道使用。
        uid = os.getuid()
        runtime = _RUNTIME_BASE / str(uid)
        try:
            info = runtime.lstat()
        except OSError:
            pass
        else:
            if stat.S_ISDIR(info.st_mode) and info.st_uid == uid:
                env["XDG_RUNTIME_DIR"] = str(runtime)
    with tempfile.TemporaryDirectory(prefix="etf-gold-codex-") as directory:
        schema = Path(directory, "output-schema.json")
        schema.write_text(json.dumps(_SCHEMA), encoding="utf-8")
        # 先核对客户端实际使用的认证方式。服务端既不读取登录文件，也不会切到 API 计费。
        account = subprocess.run(
            [executable, "login", "status"],
            cwd=directory,
            env=env,
            capture_output=True,
            encoding="utf-8",
            timeout=12,
            check=False,
        )
        identity = account.stdout + account.stderr
        if account.returncode or "Logged in using ChatGPT" not in identity:
            if re.search(
                r"logged in using (?:an? |the )?api key", identity, re.IGNORECASE
            ):
                raise GoldResearchUnavailable("WRONG_LOGIN")
            if re.search(
                r"not logged in|not authenticated|please (?:log|sign) in",
                identity,
                re.IGNORECASE,
            ):
                raise GoldResearchUnavailable("NO_LOGIN")
            raise GoldResearchUnavailable()
        command = [
            executable,
            "exec",
            "--ephemeral",
            "--ignore-user-config",
            "--skip-git-repo-check",
            "--sandbox",
            "read-only",
            "--disable",
            "shell_tool",
            "--disable",
            "unified_exec",
            "--disable",
            "plugins",
            "--disable",
            "multi_agent",
            "-c",
            'approval_policy="never"',
            "-c",
            'forced_login_method="chatgpt"',
            "-c",
            'model_provider="openai"',
            "-c",
            'model_reasoning_effort="low"',
            "-c",
            'web_search="disabled"',
            "-c",
            "project_doc_max_bytes=0",
            "-c",
            "skills.include_instructions=false",
            "-c",
            "include_environment_context=false",
            "-c",
            "include_apps_instructions=false",
            "--output-schema",
            str(schema),
            "--json",
            "-",
        ]
        prompt = (
            _INSTRUCTIONS
            + "\n"
            + json.dumps(_summary(evidence), ensure_ascii=False, allow_nan=False)
        )
        # 环境不继承业务密钥和 API 凭据。标准错误可能有账号与调试信息，不写入页面或日志。
        with subprocess.Popen(
            command,
            cwd=directory,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            start_new_session=True,
        ) as process:
            try:
                stdout, stderr = process.communicate(prompt, timeout=_INFERENCE_TIMEOUT)
            except BaseException:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.communicate()
                raise
            # 成功时忽略标准错误中的调试信息；非零退出时只使用失败信号进行分类。
            return _interpretation(stdout, process.returncode, stderr)


def _failure_reason(diagnostic):
    """只检查真正的失败事件或非零退出诊断；规则按明确程度排列，结果固定不含原文。"""
    # SDK 既可能返回 snake_case，也可能返回 camelCase 错误标识。
    value = re.sub(r"(?<=[a-z])(?=[A-Z])", "_", diagnostic).lower()
    if re.search(
        r"usage[_ ]limit[_ ](?:reached|exceeded)|hit (?:your|the) usage limit|insufficient[_ ]quota|quota[_ ](?:exceeded|exhausted)|exceeded your current quota|out of credits",
        value,
    ):
        return "QUOTA"
    if re.search(
        r"model[_ ](?:not[_ ](?:found|supported|available)|unavailable|access[_ ]denied)|model.{0,120}(?:is not supported|is unavailable|does not exist|not available for)",
        value,
    ):
        return "MODEL"
    if re.search(
        r'rate[_ -]?limit|too many requests|(?:http(?:[_ ]status)?|status(?:[_ ]code)?)[\s"_:=-]*429\b',
        value,
    ):
        return "RATE_LIMIT"
    if re.search(
        r"not logged in|token[_ ](?:expired|revoked)|authentication[_ ](?:required|expired)",
        value,
    ):
        return "NO_LOGIN"
    return "CLIENT"


def _interpretation(stdout, returncode=0, stderr=""):
    """仅解析错误事件和退出诊断；已恢复的重连提示不覆盖成功回答。"""
    answer = None
    completed = False
    errors = []
    retries = []
    malformed = False
    for line in stdout.splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except ValueError:
            malformed = True
            continue
        if not isinstance(event, dict):
            malformed = True
            continue
        event_type = event.get("type")
        if event_type in {"error", "turn.failed"}:
            detail = (
                event.get("error") or event.get("message") or event.get("code") or ""
            )
            if (
                event_type == "error"
                and isinstance(detail, str)
                and re.match(
                    r"^reconnecting(?:[. …]+|\s+)\d+\s*/\s*\d+", detail, re.IGNORECASE
                )
            ):
                retries.append(detail)
            else:
                errors.append(json.dumps(event, ensure_ascii=False))
            continue
        if event_type == "turn.completed":
            completed = True
        item = event.get("item", {})
        if item and item.get("type") not in {"agent_message", "reasoning"}:
            raise GoldResearchUnavailable("INVALID_ANSWER")
        if event_type == "item.completed" and item.get("type") == "agent_message":
            answer = item.get("text")
    if returncode or errors or (retries and not completed):
        # 先采用结构化故障；只在未能分类且有非零退出时参考标准错误，成功回复正文始终不参与。
        reason = _failure_reason(" ".join(errors or retries))
        if reason == "CLIENT" and returncode:
            reason = _failure_reason(stderr)
        raise GoldResearchUnavailable(reason)
    if malformed:
        raise GoldResearchUnavailable("INVALID_ANSWER")
    if not completed or not isinstance(answer, str):
        raise GoldResearchUnavailable("INVALID_ANSWER")
    text = json.loads(answer).get("interpretation")
    if not isinstance(text, str) or not 1 <= len(text.strip()) <= 700:
        raise GoldResearchUnavailable("INVALID_ANSWER")
    # 名称与研究期限可以引用，数字预测和概率只在确定性证据段展示。
    qualitative = re.sub(r"au99\.99|63\s*个?交易日", "", text, flags=re.IGNORECASE)
    if re.search(
        r"[0-9０-９%％]|百分之|[零一二三四五六七八九十百千点]+元", qualitative
    ):
        raise GoldResearchUnavailable("INVALID_ANSWER")
    return text.strip()


def explain_gold(evidence: dict) -> str:
    """对外提供订阅解读；未启用或订阅不可用时交由研究流程展示真实证据。"""
    if os.environ.get("ETF_GOLD_RESEARCH_CODEX_ENABLED", "").lower() != "true":
        raise GoldResearchUnavailable("DISABLED")
    if not _SLOT.acquire(blocking=False):
        raise GoldResearchUnavailable("BUSY")
    try:
        return _run_subscription(evidence)
    except subprocess.TimeoutExpired:
        raise GoldResearchUnavailable("TIMEOUT") from None
    except (OSError, ValueError, AttributeError):
        raise GoldResearchUnavailable() from None
    finally:
        _SLOT.release()
