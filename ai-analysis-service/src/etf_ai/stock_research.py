"""五股观察清单：按市场取证，在各自币种内计算距离与相对表现。"""

import re
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Literal, TypedDict
from zoneinfo import ZoneInfo

from langgraph.graph import END, START, StateGraph
from langsmith import tracing_context
from pydantic import BaseModel, Field

from etf_ai.stock_market import read_stock_market, read_stock_markets
from etf_ai.stock_notices import get_notices

Symbol = Literal["00700.HK", "600741.SH", "ADBE", "600036.SH", "00941.HK"]
WatchPrice = Annotated[Decimal, Field(gt=0, max_digits=16, decimal_places=6)]
WATCH = {
    "00700.HK": (
        "腾讯控股",
        "HKD",
        ("腾讯", "騰訊", "tencent", "00700", "0700.hk"),
    ),
    "600741.SH": (
        "华域汽车",
        "CNY",
        ("华域", "華域", "600741", "huayu"),
    ),
    "ADBE": ("Adobe", "USD", ("adobe", "adbe", "奥多比")),
    "600036.SH": (
        "招商银行",
        "CNY",
        ("招商银行", "招商銀行", "招行", "600036"),
    ),
    "00941.HK": (
        "中国移动",
        "HKD",
        ("中国移动", "中國移動", "中移动", "00941", "0941.hk", "china mobile"),
    ),
}


class StockContext(BaseModel):
    symbol: Symbol | None = None


class StockQuestion(BaseModel):
    question: str = Field(min_length=1, max_length=1000, pattern=r"\S")
    context: StockContext | None = None
    watch_prices: dict[Symbol, WatchPrice] = Field(default_factory=dict, max_length=5)


class State(TypedDict, total=False):
    request: StockQuestion
    now: datetime
    kind: str
    symbols: list[str]
    answer: str
    result: dict


def identify(state):
    """只在明确的观察清单或可辨认的追问里取数，避免把不同上市地误当同一标的。"""
    request = state["request"]
    q = request.question.strip().lower()
    named = [
        s for s, (_, _, names) in WATCH.items() if any(name in q for name in names)
    ]
    # 同一公司可在不同市场挂牌；用户点名其他上市地或代码时，不沿用上一轮股票。
    market_groups = (
        (r"港股|香港股|h股", {"00700.HK", "00941.HK"}),
        (r"a股|沪股|沪市|上海股", {"600741.SH", "600036.SH"}),
        (r"美股|纳斯达克|美國股|美国股", {"ADBE"}),
    )
    listing = re.sub(r"[\s（()）·.-]+", "", q)
    wrong_market = any(
        re.search(pattern, listing) and any(s not in symbols for s in named)
        for pattern, symbols in market_groups
    )
    if wrong_market or re.search(r"600941|03968|3968hk|adr|存托凭证|存託憑證", listing):
        return {
            "kind": "clarify",
            "answer": "请核对上市地。当前清单跟踪港股腾讯和中国移动、沪市华域汽车和招商银行，以及美股 Adobe。",
        }
    unidentified = q
    for symbol in named:
        for alias in sorted((*WATCH[symbol][2], symbol.lower()), key=len, reverse=True):
            unidentified = unidentified.replace(alias, "")
    codes = re.findall(
        r"(?<![a-z0-9])(?:[a-z]{1,6}|[0-9]{4,6})(?![a-z0-9])", unidentified
    )
    if any(
        code not in {"us", "hk", "sh", "a", "h", "hkd", "cny", "usd", "etf"}
        for code in codes
    ):
        return {
            "kind": "clarify",
            "answer": "请使用观察清单内的股票名称或代码，再选择近一周表现、公司公告或观察价距离。",
        }
    collective = bool(
        re.search(r"五[只家个支股]|这几[只家]|哪[一只家个]|谁|清单|自选|各股", q)
    )
    watch = bool(re.search(r"观察[价线]|离.*[价线]|触及|跌破|接近|观察位", q))
    past_week = bool(
        re.search(
            r"(?:近|上|过[去]|最[近]|本|这)[一1]?周|一周|5\s*个?交易日|五个?交易日", q
        )
    )
    unsupported = bool(
        re.search(
            r"未来|接下[来來]|今后|明[后後]天|[后後]天|预测|胜率|目标价|明天|下周|实时|盘中|上周|上月|本月|年初|过去一年|最近一月|近一月|两周|[26]0个?交易日|[0-9一二三四五六七八九十]+个?月",
            q,
        )
    )
    if unsupported:
        return {
            "kind": "clarify",
            "answer": "五股研究目前提供近五个交易日相对大盘的表现、近七天公司公告和观察价距离。对应期限的个股预测成绩尚未接入。",
        }
    if (
        not named
        and request.context
        and request.context.symbol
        and not collective
        and re.match(
            r"^(?:它|这[只家支]|该[股公]|还有|有哪|最近|相对|公告|股价|观察价|离观察价|距离|表现|一周|近[一周]|价格|是否|和大盘|大盘)",
            re.sub(r"^(?:那(?:么)?|请(?:帮我)?(?:查查|看看|分析)?)[，,\s]*", "", q),
        )
    ):
        named = [request.context.symbol]
    if watch and (named or collective):
        return {
            "kind": "watchlist",
            "symbols": named or list(WATCH),
        }
    if len(named) == 1 and (
        past_week
        or re.search(
            r"公告|披露|大盘|跑[赢输]|涨跌|表现|走势|股价|行情|收盘|怎么样|研究|分析", q
        )
        or q.strip("？?。 ") in WATCH[named[0]][2]
    ):
        return {"kind": "weekly", "symbols": named}
    return {
        "kind": "clarify",
        "answer": "可问某一只股票近一周相对大盘的表现和公司公告，或比较五只股票与观察价的距离。支持腾讯、华域汽车、Adobe、招商银行和中国移动。",
    }


def _number(value):
    """保留十进制精度用于排序；缺失或非有限值不参与研究计算。"""
    if value is None:
        return None
    number = Decimal(str(value))
    return number if number.is_finite() else None


def _row(symbol, market, prices):
    """观察价距离和相对收益按各自币种计算，转换为界面约定的百分数。"""
    name, currency, _ = WATCH[symbol]
    quote = market.get("stock") or {}
    bench = market.get("benchmark") or {}
    rel = market.get("relative_5d") or {}
    price = _number(quote.get("latest_close"))
    watch = prices.get(symbol)
    freshness = {
        "CURRENT": "CURRENT",
        "STALE": "STALE",
        "UNVERIFIED": "UNCONFIRMED",
    }.get(quote.get("freshness"), "UNAVAILABLE")
    if quote.get("currency") != currency or price is None or price <= 0:
        price, freshness = None, "UNAVAILABLE"
    distance = (
        (price - watch) * 100 / price
        if price is not None and watch is not None
        else None
    )

    def percent(key):
        value = _number(rel.get(key))
        return float(value * 100) if value is not None else None

    return {
        "symbol": symbol,
        "name": name,
        "currency": currency,
        "last_price": float(price) if price is not None else None,
        "quote_date": quote.get("close_date"),
        "quote_status": freshness,
        "source_url": quote.get("source_url"),
        "watch_price": format(watch, "f") if watch is not None else None,
        "watch_source": "本次输入" if watch is not None else None,
        "distance_pct": float(distance) if distance is not None else None,
        "rank": None,
        "week_return": percent("stock_return"),
        "benchmark_name": bench.get("name"),
        "benchmark_return": percent("benchmark_return"),
        "excess_pp": percent("excess_return"),
        "start_date": rel.get("start_date"),
        "end_date": rel.get("end_date"),
        "benchmark_url": bench.get("source_url"),
        "period_status": rel.get("status"),
        "expected_close_date": quote.get("expected_close_date"),
    }, distance


def _watchlist(state):
    """仅将已确认的最新收盘纳入跨币种排名，已跌破的股票仍按绝对距离比较。"""
    req, symbols = state["request"], state["symbols"]
    if not any(symbol in req.watch_prices for symbol in symbols):
        return [], "请先填写要比较的股票观察价，金额使用该股票的上市币种。", "LIMITED"
    markets = read_stock_markets(symbols, as_of=state["now"], include_benchmarks=False)
    entries = [
        _row(symbol, markets.get(symbol, {}), req.watch_prices) for symbol in symbols
    ]
    current = sorted(
        (
            (r, d)
            for r, d in entries
            if r["quote_status"] == "CURRENT" and d is not None
        ),
        key=lambda t: abs(t[1]),
    )
    previous = None
    for i, (row, d) in enumerate(current, 1):
        if previous is None or abs(d) != previous:
            rank = i
        row["rank"], previous = rank, abs(d)
    rows = [r for r, _ in current] + [r for r, _ in entries if r["rank"] is None]
    n = len(current)
    if n:
        winners = [r for r, _ in current if r["rank"] == 1]
        positions = []
        for r in winners:
            gap = r["distance_pct"]
            direction = (
                f"还需下跌 {gap:.2f}%"
                if gap > 0
                else f"已低于观察价，回到观察价需上涨 {abs(gap):.2f}%"
                if gap < 0
                else "已到观察价"
            )
            positions.append(
                f"{r['name']}（{r['quote_date']} 收 {r['last_price']:g} {r['currency']}，观察价 {r['watch_price']}，{direction}）"
            )
        prefix = (
            "距离最近的是"
            if n == len(symbols)
            else f"{n}/{len(symbols)} 只股票同时具备本次观察价和可确认的最新收盘，其中最近的是"
        )
        answer = prefix + "、".join(positions) + "。"
    else:
        answer = "当前没有可确认的最新收盘，暂时无法判断谁最接近观察价。"
    if any(symbol not in req.watch_prices for symbol in symbols):
        answer += " 请填写其余股票的观察价，以便一并比较。"
    answer += " 距离按各自收盘价计算，按绝对百分比从小到大排序。"
    return rows, answer, ("OK" if n == len(symbols) else "LIMITED")


def _notice_priority(item):
    """按标题先列财报、业绩及重要经营事项；相同类型保持最新披露在前。"""
    material = re.search(
        r"业绩|業績|季[度报報]|中期報告|年度[报報]|分红|股息|董事[会會]|收[购購]|回[购購]|重大|盈利|earnings|10-[qk]|8-k",
        item["title"],
        re.IGNORECASE,
    )
    return (bool(material), str(item["date"]))


def _weekly(state):
    """行情使用共同收盘窗口，公告使用截至研究日的七个自然日，分别显示缺数与空结果。"""
    req, now, symbol = state["request"], state["now"], state["symbols"][0]
    zone = "America/New_York" if symbol == "ADBE" else "Asia/Shanghai"
    end = now.astimezone(ZoneInfo(zone)).date()
    start = end - timedelta(days=6)
    with ThreadPoolExecutor(max_workers=2) as pool:
        market_job = pool.submit(read_stock_market, symbol, as_of=now)
        notice_job = pool.submit(get_notices, symbol, start, end)
        market, notices = market_job.result(), notice_job.result()
    row, _ = _row(symbol, market, req.watch_prices)
    name = row["name"]
    valid = all(
        row[k] is not None
        for k in (
            "week_return",
            "benchmark_return",
            "excess_pp",
            "start_date",
            "end_date",
        )
    )
    current = (
        valid and row["quote_status"] == "CURRENT" and row["period_status"] == "OK"
    )
    if valid:
        diff = row["excess_pp"]
        difference = (
            f"{'跑赢' if diff > 0 else '跑输'} {abs(diff):.2f} 个百分点"
            if diff
            else "与基准持平"
        )
        tag = "最近五个交易日" if current else "最近可核实的历史区间"
        movement = f"{tag}（{row['start_date']} 至 {row['end_date']}），{name}涨跌 {row['week_return']:+.2f}%，{row['benchmark_name']}涨跌 {row['benchmark_return']:+.2f}%，{difference}。"
    else:
        movement = f"{name}暂缺可按相同起止日比较的股票或指数收盘价，本次无法判断是否跑赢大盘。"
    items = sorted(notices.get("items", []), key=_notice_priority, reverse=True)
    notices = {
        **notices,
        "items": items,
        "start_date": str(start),
        "end_date": str(end),
    }
    if items:
        top = "；".join(f"{item['date']}《{item['title']}》" for item in items[:3])
        notice_text = f"近七天可先看 {top}。"
        highlighted = next((item for item in items[:3] if item.get("highlight")), None)
        if highlighted:
            notice_text += f"《{highlighted['title']}》第 {highlighted['page']} 页列有“{highlighted['highlight']}”。"
        if notices["status"] != "OK":
            notice_text += " 公告来源覆盖不完整。"
    elif notices["status"] == "OK":
        notice_text = f"{start} 至 {end}，所查官方来源未披露新的公司公告。"
    else:
        notice_text = "本次未取得完整公告清单，不能据此判断近期是否有公告。"
    return (
        row,
        movement + "\n" + notice_text,
        notices,
        ("OK" if current and notices["status"] == "OK" else "LIMITED"),
    )


def answer(state):
    """汇总本次有出处的事实；用户观察价仅在本地比较，不进入行情和公告请求。"""
    kind = state["kind"]
    evidence = {
        "type": kind,
        "as_of": str(state["now"].astimezone(ZoneInfo("Asia/Shanghai")).date()),
        "rows": [],
    }
    context = {}
    if kind == "watchlist":
        evidence["rows"], message, status = _watchlist(state)
        if len(state["symbols"]) == 1:
            context = {"symbol": state["symbols"][0]}
    elif kind == "weekly":
        row, message, evidence["notices"], status = _weekly(state)
        evidence["rows"] = [row]
        context = {"symbol": row["symbol"]}
    else:
        message, status = state["answer"], "LIMITED"
    return {
        "result": {
            "status": status,
            "answer": message,
            "context": context,
            "evidence": evidence,
        }
    }


_builder = StateGraph(State)
_builder.add_node("identify", identify)
_builder.add_node("answer", answer)
_builder.add_edge(START, "identify")
_builder.add_edge("identify", "answer")
_builder.add_edge("answer", END)
_stock_graph = _builder.compile()


def ask_stock_research(request: StockQuestion):
    """通过同一研究图处理首问与追问，各市场均以同一请求时间截断。"""
    with tracing_context(enabled=False):
        return _stock_graph.invoke({"request": request, "now": datetime.now(UTC)})[
            "result"
        ]
