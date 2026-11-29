"""用已公布的场外基金净值及冻结预测回答研究问题。"""

from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal, TypedDict
from uuid import UUID

from langgraph.graph import END, START, StateGraph
from langsmith import tracing_context
from pydantic import BaseModel, Field, model_validator

Asset = Literal["460300", "007169", "008701"]
Horizon = Literal[5, 20, 60]
NAMES = {
    "460300": "华泰柏瑞沪深300ETF联接A",
    "007169": "易方达中债1–3年国开行债券指数A",
    "008701": "华夏黄金ETF联接A",
}
MODELS = {"FUND_LIGHTGBM": "LightGBM", "FUND_XGBOOST": "XGBoost"}


class NavRow(BaseModel):
    asset: Asset
    nav_date: date | None = None
    unit_nav: Annotated[Decimal, Field(gt=0)] | None = None
    nav_status: str
    source_url: str | None = None


class ForecastRecord(BaseModel):
    asset: Asset
    source: Literal["fund", "unified"]
    id: UUID
    scheme: Literal["FUND_LIGHTGBM", "FUND_XGBOOST"]
    model_version: str | None = None
    generated_at: datetime | None = None
    anchor_date: date | None = None
    point_return: Decimal | None = None
    probability_up: Annotated[Decimal, Field(ge=0, le=1)] | None = None
    actual_return: Decimal | None = None
    actual_target_date: date | None = None
    evaluation_eligible: bool = False
    evaluation_reason: str | None = None
    evaluation_status: str | None = None


class Evidence(BaseModel):
    rows: list[NavRow] = Field(default_factory=list, max_length=3)
    records: list[ForecastRecord] = Field(default_factory=list, max_length=2)


class FundResearchRequest(BaseModel):
    kind: Literal["nav", "forecast", "review"]
    assets: list[Asset] = Field(min_length=1, max_length=3)
    horizon: Horizon = 20
    evidence: Evidence

    @model_validator(mode="after")
    def check_scope(self):
        """防止将另一只基金的净值或模型记录当成当前提问的证据。"""
        assets = set(self.assets)
        rows, records = self.evidence.rows, self.evidence.records
        if len(assets) != len(self.assets):
            raise ValueError("基金代码重复")
        if self.kind != "nav" and len(assets) != 1:
            raise ValueError("模型预测按单只基金查询")
        if any(item.asset not in assets for item in [*rows, *records]):
            raise ValueError("基金证据与请求的代码不一致")
        if len({r.asset for r in rows}) != len(rows):
            raise ValueError("同一基金只能提供一个最新净值")
        if len({r.scheme for r in records}) != len(records):
            raise ValueError("同一算法只能提供一个冻结记录")
        return self


class State(TypedDict, total=False):
    request: FundResearchRequest
    result: dict


def _nav(state):
    """保留公布净值的所属日期；超时、旧数据与尚未取得的净值分别标出。"""
    request = state["request"]
    rows = {r.asset: r for r in request.evidence.rows}
    lines = ["系统最新记录的公布单位净值如下。"]
    result_rows = []
    limited = False
    for asset in request.assets:
        row = rows.get(asset, NavRow(asset=asset, nav_status="MISSING"))
        name = NAMES[asset]
        result_rows.append({**row.model_dump(mode="json"), "name": name})
        if row.unit_nav is None or row.nav_date is None or row.nav_status == "MISSING":
            lines.append(f"{name}（{asset}）尚无可核对的公布净值。")
            limited = True
            continue
        line = f"{name}（{asset}），{row.nav_date} 为 {row.unit_nav:f} 元/份。"
        if row.nav_status != "VALID":
            limited = True
            line += {
                "STALE": "这条记录已过期。",
                "ERROR": "最近一次采集失败，以上为已保存的历史记录。",
            }.get(row.nav_status, "当前数据状态尚待核实。")
        lines.append(line)
    return {
        "result": {
            "status": "LIMITED" if limited else "OK",
            "answer": "\n".join(lines),
            "context": {"asset": request.assets[0]} if len(request.assets) == 1 else {},
            "evidence": {"kind": "nav", "rows": result_rows},
        }
    }


def _forecast(state):
    """对每个原记录分别检查模型输出和可计入评价的实际终点，供连续追问。"""
    request = state["request"]
    asset, horizon = request.assets[0], request.horizon
    records = request.evidence.records
    review = request.kind == "review"
    lines = [f"{NAMES[asset]}（{asset}），预测期限为 {horizon} 个有效净值观察。"]
    context = {"asset": asset, "horizon": horizon, "refs": []}
    result_records = []
    limited = False
    for record in records:
        row = record.model_dump(mode="json")
        context["refs"].append({"source": row["source"], "id": row["id"]})
        model = MODELS[record.scheme]
        anchor = record.anchor_date or "日期待核实"
        value = record.probability_up if horizon == 5 else record.point_return
        if value is None:
            line = f"{model}（起点 {anchor}）缺少该期限的预测数值。"
            limited = True
        elif horizon == 5:
            line = f"{model}（起点 {anchor}）预测净值上涨概率为 {value:.2%}。"
        else:
            line = f"{model}（起点 {anchor}）预测净值收益为 {value:+.2%}。"
        actual = record.actual_return
        verified = (
            record.evaluation_eligible
            and actual is not None
            and record.actual_target_date is not None
        )
        # 某些旧记录保留估算目标日或不适合评分的结果，二者均不能显示为已验证的到期表现。
        if not verified:
            row.update(
                actual_return=None, actual_target_date=None, evaluation_eligible=False
            )
        if review:
            if verified:
                line += f"原记录核实的到期日为 {record.actual_target_date}，实际净值收益 {actual:+.2%}。"
                if horizon != 5 and value is not None:
                    difference = (actual - value) * 100
                    if difference == 0:
                        line += "实际收益与该次预测一致。"
                    else:
                        side = "高" if difference > 0 else "低"
                        line += (
                            f"实际收益比该次预测{side} {abs(difference):.2f} 个百分点。"
                        )
            elif record.evaluation_status == "WAITING_MATURITY" and actual is None:
                limited = True
                line += "原记录正在等待到期评价。"
            else:
                limited = True
                line += "原记录尚无可核实的到期收益。"
        lines.append(line)
        result_records.append({**row, "horizon": horizon})

    missing = [
        label
        for scheme, label in MODELS.items()
        if not any(r.scheme == scheme for r in records)
    ]
    if missing:
        limited = True
        lines.append(f"{'、'.join(missing)} 未取得本次查询匹配的冻结预测。")
    return {
        "result": {
            "status": "LIMITED" if limited else "OK",
            "answer": "\n".join(lines),
            "context": context,
            "evidence": {"kind": request.kind, "records": result_records},
        }
    }


# 从内部可信请求选择净值或预测节点。两条分支都只使用 Java 已读取的证据。
_graph = StateGraph(State)
_graph.add_node("nav", _nav)
_graph.add_node("prediction", _forecast)
_graph.add_conditional_edges(
    START, lambda state: "nav" if state["request"].kind == "nav" else "prediction"
)
_graph.add_edge("nav", END)
_graph.add_edge("prediction", END)
fund_graph = _graph.compile()


def ask_fund_research(request: FundResearchRequest):
    """在本地生成可追溯的基金研究答复，关闭 LangSmith 外部追踪。"""
    with tracing_context(enabled=False):
        return fund_graph.invoke({"request": request})["result"]
