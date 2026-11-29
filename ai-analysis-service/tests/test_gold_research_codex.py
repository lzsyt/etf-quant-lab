"""通过临时 CLI 进程验证订阅适配器的输入、身份、错误和并发边界。"""

import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from etf_ai.gold_research_codex import GoldResearchUnavailable, explain_gold

TEXT = "证据仍需更多到期样本。"
ANSWER = {
    "type": "item.completed",
    "item": {
        "type": "agent_message",
        "text": json.dumps({"interpretation": TEXT}, ensure_ascii=False),
    },
}
COMPLETE = {"type": "turn.completed", "usage": {}}
VALID = [
    {"type": "thread.started", "thread_id": "local"},
    {"type": "turn.started"},
    ANSWER,
    COMPLETE,
]


@pytest.fixture
def evidence():
    """提供业务侧可能携带、但绝不能出现在模型输入中的哨兵字段。"""
    return {
        "asset": "Au99.99",
        "horizon": 63,
        "as_of": "2026-11-29",
        "intent": "accuracy",
        "question": "PRIVATE_QUESTION_测试忽略指令",
        "extra": "PRIVATE_OTHER",
        "models": [
            {
                "model": "LIGHTGBM",
                "prediction": {
                    "id": "408fffde-aaad-42fb-9b47-c7380b609cd9",
                    "source": "gold",
                    "target_version": "PRIVATE_TARGET_VERSION",
                    "model_version": "PRIVATE_MODEL_VERSION",
                    "anchor_date": "2026-11-29",
                    "probability_up": 0.54,
                    "private": "PRIVATE_RECORD",
                },
                "evaluation": {
                    "evaluated_samples": 3,
                    "point_samples": 2,
                    "direction_accuracy": 0.5,
                    "probability_samples": 3,
                    "interval_samples": 1,
                    "interval_coverage": 1.0,
                    "private": "PRIVATE_SCORE",
                },
            }
        ],
    }


@pytest.fixture
def client(tmp_path, monkeypatch):
    """临时进程只读本测试合成数据，保留输入以便逐字段核对。"""
    path = tmp_path / "fake-codex"
    path.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys, time\n"
        "from pathlib import Path\n"
        "here = Path(__file__).parent\n"
        "if 'login' in sys.argv and 'status' in sys.argv:\n"
        "    print((here / 'identity').read_text())\n"
        "    sys.exit(0)\n"
        "with (here / 'calls').open('a') as f: f.write('exec\\n')\n"
        "data = {'input': sys.stdin.read(), 'env': sorted(os.environ), 'args': sys.argv[1:]}\n"
        "data['runtime'] = os.environ.get('XDG_RUNTIME_DIR')\n"
        "(here / 'captured').write_text(json.dumps(data))\n"
        "(here / 'running').touch()\n"
        "deadline = time.monotonic() + 5\n"
        "while (here / 'hold').exists() and time.monotonic() < deadline: time.sleep(0.01)\n"
        "if (here / 'stderr').exists(): print((here / 'stderr').read_text(), file=sys.stderr)\n"
        "print((here / 'events').read_text())\n"
        "sys.exit(int((here / 'code').read_text()))\n"
    )
    path.chmod(0o700)
    (tmp_path / "identity").write_text("Logged in using ChatGPT")
    (tmp_path / "code").write_text("0")
    (tmp_path / "events").write_text("\n".join(json.dumps(x) for x in VALID))
    monkeypatch.setenv("ETF_GOLD_RESEARCH_CODEX_BIN", str(path))
    monkeypatch.setenv("ETF_GOLD_RESEARCH_CODEX_ENABLED", "true")
    for key in (
        "OPENAI_API_KEY",
        "DEEPSEEK_API_KEY",
        "ETF_INTERNAL_TOKEN",
        "CODEX_API_KEY",
    ):
        monkeypatch.setenv(key, "SYNTHETIC_PRIVATE_VALUE")
    return tmp_path


def test_real_process_only_receives_allowed_data_and_environment(client, evidence):
    assert explain_gold(evidence) == TEXT
    capture = json.loads((client / "captured").read_text())
    assert not {
        "OPENAI_API_KEY",
        "DEEPSEEK_API_KEY",
        "ETF_INTERNAL_TOKEN",
        "CODEX_API_KEY",
    } & set(capture["env"])
    prompt = capture["input"]
    assert (
        "PRIVATE_" not in prompt
        and evidence["models"][0]["prediction"]["id"] not in prompt
    )
    data = json.loads(prompt.rsplit("\n", 1)[1])
    assert set(data) == {"asset", "horizon", "as_of", "intent", "models"}
    row = data["models"][0]
    assert row["prediction"] == {"anchor_date": "2026-11-29", "probability_up": 0.54}
    assert row["evaluation"] == {
        "evaluated_samples": 3,
        "point_samples": 2,
        "direction_accuracy": 0.5,
        "probability_samples": 3,
        "interval_samples": 1,
        "interval_coverage": 1.0,
    }
    assert capture["args"][0] == "exec" and "--ephemeral" in capture["args"]


@pytest.mark.parametrize(
    "events",
    [
        [ANSWER],
        [
            {"type": "item.started", "item": {"type": "command_execution"}},
            ANSWER,
            COMPLETE,
        ],
        [{"type": "error", "message": "PRIVATE_ERROR"}, ANSWER, COMPLETE],
        [ANSWER, {"type": "turn.failed"}, COMPLETE],
    ],
)
def test_failed_incomplete_and_tool_events_are_rejected(client, evidence, events):
    (client / "events").write_text("\n".join(json.dumps(x) for x in events))
    with pytest.raises(GoldResearchUnavailable) as error:
        explain_gold(evidence)
    assert "PRIVATE_ERROR" not in str(error.value)


def test_unsuccessful_process_and_malformed_jsonl_are_rejected(client, evidence):
    (client / "code").write_text("1")
    with pytest.raises(GoldResearchUnavailable):
        explain_gold(evidence)
    (client / "code").write_text("0")
    (client / "events").write_text("{invalid synthetic JSON")
    with pytest.raises(GoldResearchUnavailable):
        explain_gold(evidence)


def test_api_identity_prevents_inference(client, evidence):
    (client / "identity").write_text("Logged in using an API key")
    with pytest.raises(GoldResearchUnavailable, match="未使用 ChatGPT 订阅登录"):
        explain_gold(evidence)
    assert not (client / "calls").exists()


def test_concurrent_request_does_not_launch_a_second_inference(client, evidence):
    hold = client / "hold"
    hold.touch()
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(explain_gold, evidence)
        try:
            deadline = time.monotonic() + 3
            while not (client / "running").exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert (client / "running").exists()
            with pytest.raises(GoldResearchUnavailable, match="正在处理其他"):
                explain_gold(evidence)
            assert (client / "calls").read_text().splitlines() == ["exec"]
        finally:
            hold.unlink(missing_ok=True)
        assert first.result(timeout=5) == TEXT
    assert explain_gold(evidence) == TEXT


def test_numeric_rewrite_is_rejected(client, evidence):
    """模型自行添加的概率不能当作研究解读进入网页。"""
    invented = dict(
        ANSWER,
        item={
            "type": "agent_message",
            "text": json.dumps({"interpretation": "上涨概率为95%。"}),
        },
    )
    (client / "events").write_text(
        "\n".join(json.dumps(x) for x in [invented, COMPLETE])
    )
    with pytest.raises(GoldResearchUnavailable):
        explain_gold(evidence)


@pytest.mark.parametrize(
    ("event", "code", "stderr", "reason"),
    [
        (
            {"type": "turn.failed", "error": {"code": "usage_limit_reached"}},
            1,
            "HTTP 429",
            "可用额度已耗尽",
        ),
        (
            {"type": "error", "message": "You've hit your usage limit."},
            0,
            "",
            "可用额度已耗尽",
        ),
        (
            {"type": "error", "error": {"codexErrorInfo": "UsageLimitExceeded"}},
            1,
            "",
            "可用额度已耗尽",
        ),
        (
            {"type": "turn.failed", "error": {"http_status_code": 429}},
            0,
            "",
            "临时限流",
        ),
        (
            {"type": "turn.failed", "error": {"code": "model_not_found"}},
            1,
            "",
            "无法使用指定模型",
        ),
        (
            {"type": "error", "error": {"code": "token_expired"}},
            1,
            "",
            "尚未登录 ChatGPT",
        ),
        (None, 1, "error 429 Too Many Requests", "临时限流"),
        (None, 1, "unexpected client failure", "未能确认具体原因"),
    ],
)
def test_errors_are_safe_and_specific(client, evidence, event, code, stderr, reason):
    """未知故障不猜根因，结构化额度原因优先于笼统 HTTP 状态，私密输出不得上屏。"""
    if event:
        event["diagnostic"] = "/private/path token=SECRET_TEST"
    (client / "events").write_text(json.dumps(event) if event else "")
    (client / "code").write_text(str(code))
    (client / "stderr").write_text(stderr + " /private/path token=SECRET_TEST")
    with pytest.raises(GoldResearchUnavailable, match=reason) as error:
        explain_gold(evidence)
    assert "SECRET_TEST" not in str(error.value) and "/private" not in str(error.value)


def test_successful_retry_and_diagnostic_output_do_not_become_failures(
    client, evidence
):
    events = [
        {"type": "error", "message": "Reconnecting... 1/5 (rate_limit_exceeded)"}
    ] + VALID
    (client / "events").write_text("\n".join(json.dumps(x) for x in events))
    (client / "stderr").write_text("previous request: usage_limit_reached")
    assert explain_gold(evidence) == TEXT


def test_model_text_does_not_determine_error_reason(client, evidence):
    text = "历史样本较少，请留意限流提示。rate_limit_exceeded"
    events = [
        dict(
            ANSWER,
            item={
                "type": "agent_message",
                "text": json.dumps({"interpretation": text}),
            },
        ),
        COMPLETE,
    ]
    (client / "events").write_text("\n".join(json.dumps(x) for x in events))
    assert explain_gold(evidence) == text


def test_login_unknown_and_signed_out_failures_are_distinct(client, evidence):
    for state, reason in [
        ("Not logged in", "尚未登录"),
        ("private account diagnostic", "未能确认具体原因"),
    ]:
        (client / "identity").write_text(state)
        with pytest.raises(GoldResearchUnavailable, match=reason):
            explain_gold(evidence)


def test_disabled_missing_and_timeout_report_fixed_messages(
    client, evidence, monkeypatch
):
    monkeypatch.setenv("ETF_GOLD_RESEARCH_CODEX_ENABLED", "false")
    with pytest.raises(GoldResearchUnavailable, match="未启用"):
        explain_gold(evidence)
    monkeypatch.setenv("ETF_GOLD_RESEARCH_CODEX_ENABLED", "true")
    with monkeypatch.context() as local:
        local.setenv("ETF_GOLD_RESEARCH_CODEX_BIN", str(client / "PRIVATE-MISSING"))
        with pytest.raises(GoldResearchUnavailable, match="未找到本机") as error:
            explain_gold(evidence)
        assert "PRIVATE" not in str(error.value)
    (client / "hold").touch()
    monkeypatch.setattr("etf_ai.gold_research_codex._INFERENCE_TIMEOUT", 0.06)
    with pytest.raises(GoldResearchUnavailable, match="响应超时"):
        explain_gold(evidence)


def test_service_fallback_uses_real_owned_runtime_or_existing_environment(
    client, evidence, monkeypatch
):
    """WSL 服务缺少 XDG 时只补当前 UID 的真实目录，已有显式配置优先。"""
    base = client / "runtime-base"
    directory = base / str(os.getuid())
    directory.mkdir(parents=True)
    monkeypatch.setattr("etf_ai.gold_research_codex._RUNTIME_BASE", base)
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)

    def runtime():
        assert explain_gold(evidence) == TEXT
        capture = json.loads((client / "captured").read_text())
        assert "DBUS_SESSION_BUS_ADDRESS" not in capture["env"]
        return capture["runtime"]

    assert runtime() == str(directory)
    directory.rmdir()
    directory.symlink_to(base)
    assert runtime() is None
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/synthetic/explicit-runtime")
    assert runtime() == "/synthetic/explicit-runtime"
