"""黄金研究问答：先确定问题口径，再读取冻结事实，最后才按需调用解释模型。"""

import re
from datetime import date, datetime
from typing import Annotated, Literal, TypedDict
from uuid import UUID
from zoneinfo import ZoneInfo

from langgraph.graph import END, START, StateGraph
from langsmith import tracing_context
from pydantic import BaseModel, Field, FiniteFloat, model_validator

from etf_ai.gold_research_codex import GoldResearchUnavailable, explain_gold

Algorithm = Literal["LIGHTGBM", "XGBOOST"]
Scope = Literal["gold63", "other_period", "other_asset"]
Intent = Literal["forecast", "accuracy", "compare", "value", "explain"]
Ratio = Annotated[FiniteFloat, Field(ge=0, le=1)]
Count = Annotated[int, Field(ge=0)]
Version = Annotated[str, Field(pattern=r"^[A-Za-z0-9_./:+-]{1,160}$")]
ALGORITHMS = ("LIGHTGBM", "XGBOOST")


class RecordRef(BaseModel):
    source: Literal["gold", "unified"]
    id: UUID


class Context(BaseModel):
    asset: Literal["Au99.99"] | None = None
    horizon: Literal[63] | None = None
    scope: Scope = "gold63"
    model: Algorithm | None = None
    intent: Intent = "forecast"
    records: dict[Algorithm, RecordRef] = Field(default_factory=dict)


class Prediction(RecordRef):
    model_version: Version
    target_version: Version
    anchor_date: date
    target_date: date | None = None
    data_cutoff: datetime
    generated_at: datetime
    point_return: FiniteFloat | None = None
    probability_up: Ratio | None = None
    interval_lower: FiniteFloat | None = None
    interval_upper: FiniteFloat | None = None
    reference_price: FiniteFloat | None = None
    point_price: FiniteFloat | None = None


class Evaluation(BaseModel):
    evaluated_samples: Count
    direction_accuracy: Ratio | None = None
    point_samples: Count = 0
    probability_samples: Count = 0
    probability_direction_accuracy: Ratio | None = None
    brier: Ratio | None = None
    interval_samples: Count = 0
    interval_coverage: Ratio | None = None


class ModelEvidence(BaseModel):
    model: Algorithm
    prediction: Prediction | None = None
    evaluation: Evaluation | None = None


class Evidence(BaseModel):
    asset: Literal["Au99.99"]
    target: Literal["GOLD_BENCHMARK_RETURN"]
    mode: Literal["REAL"]
    horizon: Literal[63]
    as_of: date = Field(
        default_factory=lambda: datetime.now(ZoneInfo("Asia/Shanghai")).date()
    )
    models: list[ModelEvidence] = Field(max_length=2)

    @model_validator(mode="after")
    def distinct_algorithms(self):
        """同一快照必须按照算法分别列示，禁止重复计票。"""
        if len({row.model for row in self.models}) != len(self.models):
            raise ValueError("黄金研究证据包含重复算法")
        return self


class GoldResearchRequest(BaseModel):
    question: str = Field(min_length=1, max_length=1000, pattern=r"\S")
    context: Context | None = None
    evidence: Evidence


class State(TypedDict, total=False):
    request: GoldResearchRequest
    context: Context
    intent: Intent
    evidence: Evidence
    answer: str
    status: str
    use_codex: bool
    wants_forecast: bool
    recognized: bool


def _scope(raw_question, previous):
    """显式期限和标的优先，简短追问沿用上轮；超出范围的对象不自动换算为63日。"""
    # 保留 ticker 的原始大小写。交易所代码、美元符号或显式点名的股票优先于继承的黄金上下文。
    question = re.sub(r"\s+", "", raw_question.lower())
    tokens = re.findall(
        r"(?<![A-Za-z])[A-Z]{1,5}(?:[.-][A-Z]{1,2})?(?![A-Za-z])", raw_question
    )
    stock_code = re.search(
        r"(?<!\d)(?:[036689]\d{5}|0\d{4})(?!\d)(?!元|克)|\$[a-z]{1,5}|(?:ticker|代码|美股|港股|a股)[a-z]",
        question,
    )
    named_gold = re.search(r"黄金|金价|au99\.?99|上金所", question)
    named_other = re.search(
        r"etf|股票|基金|白银|比特币|原油|美股|沪深|腾讯|招行|招商银行|华域汽车|中国移动|adobe|茅台|伦敦金|国际金|xau|期货|饰品|金饰|金条",
        question,
    )
    if stock_code or any(
        t not in {"AU", "SGE", "CNY", "AI", "ML", "BRIER"} for t in tokens
    ):
        return "other_asset"
    if named_other or (previous == "other_asset" and not named_gold):
        return "other_asset"
    periods = re.findall(
        r"(\d+|[一二三四五六七八九十百两半]+)个?(交易日|工作日|自然日|日|天|周|星期|礼拜|月|年|季度)",
        question,
    )
    if any(n not in {"63", "六十三"} or unit != "交易日" for n, unit in periods):
        return "other_period"
    if re.search(
        r"两周|短线|明天|明日|后天|本周|下周|这周|下月|半年|今晚|盘中|实时", question
    ):
        return "other_period"
    if periods or named_gold and previous == "other_asset":
        return "gold63"
    return previous


def identify(state):
    """识别资产、期限、模型和任务；切换模型不会丢失同一次读取的两个记录引用。"""
    request = state["request"]
    previous = request.context or Context()
    question = re.sub(r"\s+", "", request.question.lower())
    scope = _scope(request.question, previous.scope)
    mentioned = [m for m in ALGORITHMS if m.lower() in question]
    if (
        re.search(r"哪个|哪个更|两种|两者|两个模型|都看|比较|对比|分别", question)
        or len(mentioned) == 2
    ):
        model = None
    else:
        model = mentioned[0] if mentioned else previous.model
    wants_forecast = bool(
        re.search(
            r"走势|趋势|看涨|看跌|涨跌|会涨|会跌|怎么看|怎么走|如何走|走向|涨势|看法|预测|会如何|判断",
            question,
        )
    )
    recognized = True
    if re.search(
        r"准不准|准吗|准确|命中|表现如何|可靠|可信|靠谱吗|靠不靠谱|历史表现|验证|准么|靠谱么|表现怎么样|胜率|样本|哪个更准|谁更准|准不准确|覆盖率|误差",
        question,
    ):
        intent = "accuracy"
    elif re.search(r"对比|比较|差异|区别|分歧|两者|一致", question):
        intent = "compare"
    elif wants_forecast and not re.search(r"多少|几成|数值|哪天|日期", question):
        intent = "forecast"
    elif re.search(
        r"多少|数值|几成|概率|区间|哪天|日期|报价|价格|点位|截止|目标日", question
    ):
        intent = "value"
    elif re.search(r"为什么|为啥|原因|解释|什么意思|依据|怎么理解", question):
        intent = "explain"
    elif (
        mentioned
        or request.context
        and re.search(r"它|这个|继续|那|呢|再说说|换成|换回", question)
    ):
        intent = previous.intent
    else:
        intent = "forecast"
        recognized = bool(
            re.search(r"黄金|金价|au99|上金所", question)
            and re.search(r"分析|研究|63|六十三", question)
        )
    # 泛问或离题请求不能自动绑定黄金预测；日内黄金研究页面仍接受省略资产的专业追问。
    named = re.search(
        r"黄金|金价|au99|上金所|63|六十三|模型|lightgbm|xgboost", question
    )
    if (
        not named
        and not request.context
        and not re.fullmatch(r"(准不准|准吗|上涨概率是多少|未来走势)[？?]?", question)
    ):
        recognized = False
    context = Context(
        asset=None if scope == "other_asset" else "Au99.99",
        horizon=63 if scope == "gold63" else None,
        model=model,
        scope=scope,
        intent=intent,
    )
    return {
        "context": context,
        "intent": intent,
        "wants_forecast": wants_forecast,
        "recognized": recognized,
    }


def _prediction_facts(prediction, as_of):
    """按原始证据格式化，不用点预测推算上涨概率或把价格区间读成收益区间。"""
    p = prediction
    facts = [f"参考日 {p.anchor_date}，目标日 {p.target_date or '未确认'}"]
    if p.point_return is not None:
        facts.append(f"预测收益 {p.point_return:+.2%}")
    if p.probability_up is not None:
        facts.append(f"上涨概率 {p.probability_up:.1%}")
    if p.interval_lower is not None and p.interval_upper is not None:
        facts.append(f"价格区间 {p.interval_lower:.2f} 至 {p.interval_upper:.2f} 元/克")
    if p.reference_price is not None:
        facts.append(f"参考价 {p.reference_price:.2f} 元/克")
    if p.point_price is not None:
        facts.append(f"预测价格 {p.point_price:.2f} 元/克")
    if p.target_date and p.target_date <= as_of:
        facts.append("目标日期已到，当前展示历史冻结预测")
    return "，".join(facts) + "。"


def _evaluation_facts(evaluation):
    """历史命中率按当前预测版本和各指标分母展示，零样本保持未知。"""
    if evaluation is None:
        return "当前版本未查到匹配的已到期评价，准确性暂无可核实的统计。"
    if not evaluation.evaluated_samples:
        return "当前版本可匹配的已到期评价样本为 0，尚不能判断准确性。"
    e = evaluation
    facts = [f"已到期评价 {e.evaluated_samples} 笔"]
    if e.direction_accuracy is not None:
        basis = "点预测" if e.point_samples else "概率"
        n = e.point_samples or e.probability_samples
        if n:
            facts.append(f"{basis}方向命中率 {e.direction_accuracy:.1%}（{n} 笔）")
    if e.probability_samples and e.brier is not None:
        facts.append(
            f"上涨概率的 Brier 误差 {e.brier:.3f}（{e.probability_samples} 笔，越低越好）"
        )
    if e.interval_samples and e.interval_coverage is not None:
        facts.append(f"区间覆盖率 {e.interval_coverage:.1%}（{e.interval_samples} 笔）")
    return "，".join(facts) + "。"


def read_evidence(state):
    """使用 Java 在同一快照读取的可信数据；没有对应记录或同期限证据时明确缩小结论。"""
    request = state["request"]
    context = state["context"]
    evidence = request.evidence
    if context.scope != "gold63":
        subject = "这个标的" if context.scope == "other_asset" else "这个期限"
        return {
            "evidence": evidence.model_copy(update={"models": []}),
            "status": "LIMITED",
            "answer": f"目前只有上金所 Au99.99 的 63 个交易日研究证据，无法据此判断{subject}。",
            "use_codex": False,
        }
    if not state["recognized"]:
        return {
            "evidence": evidence.model_copy(update={"models": []}),
            "status": "LIMITED",
            "answer": "这里可以查询上金所黄金的 63 个交易日走势、冻结预测值，以及两个模型的历史准确性。请说明你要看的问题。",
            "use_codex": False,
        }
    available = {row.model: row for row in evidence.models}
    # 记录两种算法的身份，后续切换算法仍然引用同一轮冻结记录。
    context = context.model_copy(
        update={
            "records": {
                row.model: RecordRef(id=row.prediction.id, source=row.prediction.source)
                for row in available.values()
                if row.prediction
            }
        }
    )
    selected = (context.model,) if context.model else ALGORITHMS
    rows = [available.get(m, ModelEvidence(model=m)) for m in selected]
    lines = [f"上金所 Au99.99，63 个交易日。证据查询日 {evidence.as_of}。"]
    limited = False
    useful = False
    for row in rows:
        if not row.prediction:
            lines.append(f"{row.model}：未找到匹配的冻结预测。")
            limited = True
            continue
        if context.intent == "accuracy":
            parts = []
            if state["wants_forecast"]:
                parts.append(_prediction_facts(row.prediction, evidence.as_of))
            parts.append(_evaluation_facts(row.evaluation))
            lines.append(f"{row.model}：" + "".join(parts))
            has_sample = bool(row.evaluation and row.evaluation.evaluated_samples)
            limited |= not has_sample
            useful |= has_sample
        else:
            lines.append(
                f"{row.model}：{_prediction_facts(row.prediction, evidence.as_of)}"
            )
            has_output = any(
                x is not None
                for x in (
                    row.prediction.point_return,
                    row.prediction.probability_up,
                    row.prediction.point_price,
                    row.prediction.interval_lower,
                    row.prediction.reference_price,
                )
            )
            limited |= (
                not has_output
                or not row.prediction.target_date
                or row.prediction.target_date <= evidence.as_of
            )
            useful |= has_output
    if context.intent == "accuracy":
        lines.append(
            "准确性按各模型已到期的记录评价。若要比较谁更准，还要核对是否为同一组预测机会。"
        )
    if len(rows) == 2 and all(r.prediction for r in rows):
        a, b = (r.prediction for r in rows)
        if (a.anchor_date, a.target_date, a.target_version) != (
            b.anchor_date,
            b.target_date,
            b.target_version,
        ):
            lines.append("两条记录的日期或目标口径不同，只能分别查看。")
            limited = True
            useful = False
    return {
        "context": context,
        "evidence": evidence.model_copy(update={"models": rows}),
        "status": "LIMITED" if limited else "OK",
        "answer": "\n".join(lines),
        "use_codex": context.intent != "value" and useful,
    }


def explain(state):
    """订阅模型只接收定型后的意图和证据，冻结结果始终由上述程序展示。"""
    payload = state["evidence"].model_dump(mode="json")
    payload["intent"] = state["intent"]
    try:
        explanation = explain_gold(payload)
    except GoldResearchUnavailable as error:
        return {
            "status": "UNAVAILABLE",
            "answer": state["answer"]
            + f"\n本机 Codex 解读暂不可用。{error}。以上为已核对的冻结证据。",
        }
    return {"answer": state["answer"] + "\n研究解读：" + explanation}


# 图内状态仅存活于本次请求，多轮只通过已校验的上下文和服务器重新读取的冻结记录衔接。
graph = StateGraph(State)
graph.add_node("identify", identify)
graph.add_node("read_evidence", read_evidence)
graph.add_node("explain", explain)
graph.add_edge(START, "identify")
graph.add_edge("identify", "read_evidence")
graph.add_conditional_edges(
    "read_evidence", lambda state: "explain" if state["use_codex"] else END
)
graph.add_edge("explain", END)
research_graph = graph.compile()


def ask_gold_research(request: GoldResearchRequest):
    """运行黄金研究工作流；避免图运行被外部遥测服务记录问题或业务数据。"""
    with tracing_context(enabled=False):
        state = research_graph.invoke({"request": request})
    return {
        "status": state["status"],
        "answer": state["answer"],
        "context": state["context"].model_dump(mode="json", exclude_none=True),
        "evidence": state["evidence"].model_dump(mode="json"),
    }
