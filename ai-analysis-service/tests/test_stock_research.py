"""从五股研究图的业务入口发起原始问题，行情和公告均使用离线、带来源的样例。"""

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from etf_ai import stock_research as research
from pydantic import ValidationError

WEEKLY = "招商银行最近一周相对大盘表现怎样，有哪些公告值得看？"
WATCHLIST = "五只股票里，谁最接近我的观察价？"
MOMENT = datetime(2026, 11, 29, 1, tzinfo=UTC)
# 使用虚构的报价与观察价，分别验证各上市地的币种及距离排序。
EXAMPLE_PRICES = {
    "00700.HK": ("HKD", "98", "100"),
    "600741.SH": ("CNY", "18", "20"),
    "ADBE": ("USD", "189", "180"),
    "600036.SH": ("CNY", "45", "50"),
    "00941.HK": ("HKD", "55", "60"),
}
INDEX = {"CNY": "沪深300", "USD": "标普500", "HKD": "恒生指数"}
FILING = {
    "date": "2026-11-24",
    "title": "董事会决议公告",
    "url": "https://example.com/filing.pdf",
    "page": 1,
    "highlight": "审议通过关于现金分红的议案",
}


@pytest.fixture
def feeds(monkeypatch):
    """锁定沪港与纽约并非同一天的时刻，分别记录批量行情、单股行情及公告的调用。"""

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return MOMENT.astimezone(tz)

    markets = {}
    for symbol, (currency, _, _) in EXAMPLE_PRICES.items():
        markets[symbol] = {
            "stock": {
                "currency": currency,
                "latest_close": "100",
                "freshness": "CURRENT",
                "close_date": "2026-11-27",
                "expected_close_date": "2026-11-27",
                "source_url": f"https://example.com/history/{symbol}",
            },
            "benchmark": {
                "name": INDEX[currency],
                "source_url": f"https://example.com/index/{currency}",
            },
            "relative_5d": {
                "status": "OK",
                "start_date": "2026-11-20",
                "end_date": "2026-11-27",
                "stock_return": -0.0125,
                "benchmark_return": 0.01,
                "excess_return": -0.0225,
            },
        }
    notices = {
        "source": "官方披露测试源",
        "source_url": "https://example.com/filings",
        "status": "OK",
        "items": [],
    }
    calls = {"bulk": [], "single": [], "notices": []}

    def bulk(symbols, *, as_of, include_benchmarks):
        calls["bulk"].append((list(symbols), as_of, include_benchmarks))
        return {s: markets[s] for s in symbols if s in markets}

    def single(symbol, *, as_of):
        calls["single"].append((symbol, as_of))
        return markets.get(symbol, {})

    def disclosure(symbol, start, end):
        calls["notices"].append((symbol, start, end))
        return notices

    monkeypatch.setattr(research, "datetime", FixedClock)
    monkeypatch.setattr(research, "read_stock_market", single)
    monkeypatch.setattr(research, "read_stock_markets", bulk)
    monkeypatch.setattr(research, "get_notices", disclosure)
    return markets, notices, calls


def ask(question, **kwargs):
    """保留输入验证和 LangGraph 路由，取数函数由夹具替换。"""
    return research.ask_stock_research(
        research.StockQuestion(question=question, **kwargs)
    )


def test_original_weekly_question_routes_and_quotes_filing_body(feeds):
    _, notices, calls = feeds
    notices["items"] = [
        {
            "date": "2026-11-27",
            "title": "例行文件",
            "url": "https://example.com/routine.pdf",
        },
        FILING,
    ]
    result = ask(WEEKLY)
    row = result["evidence"]["rows"][0]
    assert result["status"] == "OK" and result["context"] == {"symbol": "600036.SH"}
    assert (
        result["evidence"]["type"] == "weekly"
        and result["evidence"]["as_of"] == "2026-11-29"
    )
    assert (row["week_return"], row["benchmark_return"], row["excess_pp"]) == (
        -1.25,
        1.0,
        -2.25,
    )
    assert "沪深300" in result["answer"] and "跑输 2.25 个百分点" in result["answer"]
    assert FILING["highlight"] in result["answer"] and "第 1 页" in result["answer"]
    assert result["evidence"]["notices"]["items"][0] == FILING
    assert row["source_url"] != row["benchmark_url"] != notices["source_url"]
    assert calls == {
        "bulk": [],
        "single": [("600036.SH", MOMENT)],
        "notices": [("600036.SH", date(2026, 11, 23), date(2026, 11, 29))],
    }


def test_watchlist_requires_manual_prices_and_ranks_in_listing_currency(feeds):
    """空输入直接提示填写，完整输入逐只按虚构报价与对应币种核算。"""
    markets, _, calls = feeds
    no_input = ask(WATCHLIST)
    assert no_input["status"] == "LIMITED" and "请先填写" in no_input["answer"]
    assert no_input["evidence"]["rows"] == [] and not any(calls.values())
    manual = {}
    for symbol, (_, watch, close) in EXAMPLE_PRICES.items():
        markets[symbol]["stock"]["latest_close"] = close
        manual[symbol] = watch
    result = ask(WATCHLIST, watch_prices=manual)
    assert result["status"] == "OK" and result["evidence"]["type"] == "watchlist"
    assert calls == {
        "bulk": [(list(EXAMPLE_PRICES), MOMENT, False)],
        "single": [],
        "notices": [],
    }
    rows = result["evidence"]["rows"]
    assert len(rows) == len(EXAMPLE_PRICES) and rows[0]["symbol"] == "00700.HK"
    for row in rows:
        currency, watch, close = EXAMPLE_PRICES[row["symbol"]]
        expected = (Decimal(close) - Decimal(watch)) / Decimal(close) * 100
        assert row["distance_pct"] == pytest.approx(float(expected))
        assert row["currency"] == currency and row["watch_price"] == watch
        assert row["watch_source"] == "本次输入"


def test_override_and_ties_use_absolute_unrounded_distance_and_keep_direction(feeds):
    overrides = {
        "00700.HK": "98",
        "ADBE": "102",
        "600036.SH": "90",
        "600741.SH": "60",
        "00941.HK": "120",
    }
    rows = ask(WATCHLIST, watch_prices=overrides)
    leaders = [r for r in rows["evidence"]["rows"] if r["rank"] == 1]
    assert {r["symbol"] for r in leaders} == {"00700.HK", "ADBE"}
    assert {r["distance_pct"] for r in leaders} == {-2.0, 2.0}
    assert rows["evidence"]["rows"][2]["rank"] == 3
    assert all(r["watch_source"] == "本次输入" for r in rows["evidence"]["rows"])
    assert "需上涨 2.00%" in rows["answer"] and "还需下跌 2.00%" in rows["answer"]
    overrides["ADBE"] = "100"
    hit = ask(WATCHLIST, watch_prices=overrides)
    assert (
        hit["evidence"]["rows"][0]["symbol"] == "ADBE" and "已到观察价" in hit["answer"]
    )


def test_partial_and_absent_prices_never_win_and_no_watch_override_is_shared(feeds):
    markets, _, _ = feeds
    markets["00700.HK"]["stock"].update(latest_close="101", freshness="STALE")
    markets["ADBE"]["stock"].update(latest_close="105", freshness="UNVERIFIED")
    markets["600036.SH"]["stock"].update(currency="HKD")
    markets.pop("00941.HK")
    result = ask(WATCHLIST, watch_prices={"600741.SH": "100.01"})
    rows = result["evidence"]["rows"]
    assert result["status"] == "LIMITED" and "1/5" in result["answer"]
    assert rows[0]["symbol"] == "600741.SH" and rows[0]["rank"] == 1
    assert all(r["rank"] is None for r in rows[1:])
    assert {r["symbol"]: r["quote_status"] for r in rows[1:]} == {
        "00700.HK": "STALE",
        "ADBE": "UNCONFIRMED",
        "600036.SH": "UNAVAILABLE",
        "00941.HK": "UNAVAILABLE",
    }
    again = ask(WATCHLIST)
    assert "请先填写" in again["answer"] and again["evidence"]["rows"] == []
    assert all(r["watch_price"] is None and r["watch_source"] is None for r in rows[1:])
    assert all(r["distance_pct"] is None for r in rows[1:])
    markets.clear()
    none = ask(WATCHLIST, watch_prices={"600741.SH": "100.01"})
    assert none["status"] == "LIMITED" and "无法判断" in none["answer"]
    assert all(
        r["rank"] is None and r["last_price"] is None for r in none["evidence"]["rows"]
    )


def test_old_price_and_missing_benchmark_do_not_replace_current_period(feeds):
    markets, _, _ = feeds
    market = markets["600036.SH"]
    market["stock"]["freshness"] = "STALE"
    market["relative_5d"]["status"] = "LIMITED"
    old = ask(WEEKLY)
    assert old["status"] == "LIMITED" and "历史区间" in old["answer"]
    assert "最近五个交易日" not in old["answer"]
    market["relative_5d"] = None
    missing = ask(WEEKLY)
    assert "无法判断是否跑赢" in missing["answer"] and "跑输" not in missing["answer"]


def test_successful_zero_results_and_unavailable_disclosure_are_distinct(feeds):
    _, notices, _ = feeds
    empty = ask(WEEKLY)
    assert (
        empty["status"] == "OK" and "所查官方来源未披露新的公司公告" in empty["answer"]
    )
    notices["status"] = "UNAVAILABLE"
    failed = ask(WEEKLY)
    assert failed["status"] == "LIMITED" and "不能据此判断" in failed["answer"]
    assert "未披露新的公司公告" not in failed["answer"] and "跑输" in failed["answer"]


def test_weekly_and_watch_followups_reuse_symbol_but_explicit_query_can_switch(feeds):
    _, _, calls = feeds
    first = ask(WEEKLY)
    follow = ask(
        "它离观察价还有多远？",
        context=first["context"],
        watch_prices={"600036.SH": "80"},
    )
    assert [r["symbol"] for r in follow["evidence"]["rows"]] == ["600036.SH"]
    switched = ask("Adobe最近一周相对大盘表现怎样？", context=follow["context"])
    after = ask("最近有哪些公告？", context=switched["context"])
    assert switched["context"] == after["context"] == {"symbol": "ADBE"}
    assert calls["notices"][-1] == ("ADBE", date(2026, 11, 22), date(2026, 11, 28))
    collective = ask(WATCHLIST, context=after["context"], watch_prices={"ADBE": "125"})
    assert len(collective["evidence"]["rows"]) == 5 and collective["context"] == {}


@pytest.mark.parametrize(
    "question",
    [
        "中国移动A股最近一周相对大盘表现怎样？",
        "600941.SH 有哪些公告？",
        "03968.HK 离观察价多远？",
        "港股招商银行最近一周的表现？",
        "招商银行港股最近一周表现如何？",
        "招商银行 H 股最近一周表现如何？",
        "Adobe未来五个交易日涨跌预测？",
        "它下周会涨吗？",
    ],
)
def test_different_listing_or_future_never_inherits_supported_ticker(question, feeds):
    _, _, calls = feeds
    result = ask(question, context={"symbol": "600036.SH"})
    assert result["status"] == "LIMITED" and result["evidence"]["type"] == "clarify"
    assert result["evidence"]["rows"] == [] and all(
        not entries for entries in calls.values()
    )


def test_invalid_watch_prices_rejected_before_query(feeds):
    for data in [{"ADBE": 0}, {"ADBE": -2}, {"600941.SH": 99}]:
        with pytest.raises(ValidationError):
            ask(WATCHLIST, watch_prices=data)
    assert not any(feeds[-1].values())


@pytest.mark.parametrize(
    ("previous", "question", "symbol"),
    [
        ("600036.SH", "那 AAPL 最近一周相对大盘如何？", None),
        ("00700.HK", "腾讯美股ADR近一周表现？", None),
        ("ADBE", "那最近一周呢？", "ADBE"),
        ("ADBE", "那腾讯最近一周相对大盘表现怎样？", "00700.HK"),
        ("00700.HK", "那招商银行最近一周相对大盘表现怎样？", "600036.SH"),
        ("600036.SH", "那 Adobe 最近一周相对大盘表现怎样？", "ADBE"),
    ],
)
def test_explicit_market_switch_and_plain_followup(previous, question, symbol, feeds):
    """记住上一市场与识别新标的是独立动作，无法识别的新股票不能继承旧股票。"""
    _, _, calls = feeds
    result = ask(question, context={"symbol": previous})
    if symbol is None:
        assert result["status"] == "LIMITED" and result["evidence"]["rows"] == []
        assert not any(calls.values())
    else:
        assert result["context"] == {"symbol": symbol}
        assert calls["single"] == [(symbol, MOMENT)]


def test_only_equal_unrounded_percentages_share_a_rank(feeds):
    """界面显示相同两位小数的距离，原始十进制值不相等时仍应分别排名。"""
    result = ask(WATCHLIST, watch_prices={"00700.HK": "99.998999", "ADBE": "99.998998"})
    first, second, *_ = result["evidence"]["rows"]
    assert f"{first['distance_pct']:.2f}" == f"{second['distance_pct']:.2f}"
    assert (first["symbol"], first["rank"], second["symbol"], second["rank"]) == (
        "00700.HK",
        1,
        "ADBE",
        2,
    )
