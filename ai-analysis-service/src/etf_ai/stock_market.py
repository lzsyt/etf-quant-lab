"""五股及同市场价格指数研究。日线仅使用腾讯未复权收盘，日期按各交易所当地时钟解释。"""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from typing import NamedTuple
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import httpx

from etf_ai.stock_io import read_with_deadline


class Instrument(NamedTuple):
    name: str
    key: str
    market: str
    benchmark: str | None = None


INSTRUMENTS = {
    "00700.HK": Instrument("腾讯控股", "hk00700", "HK", "HSI"),
    "600741.SH": Instrument("华域汽车", "sh600741", "SH", "000300.SH"),
    "ADBE": Instrument("Adobe", "usADBE.OQ", "US", "SPX"),
    "600036.SH": Instrument("招商银行", "sh600036", "SH", "000300.SH"),
    "00941.HK": Instrument("中国移动", "hk00941", "HK", "HSI"),
    "HSI": Instrument("恒生指数", "hkHSI", "HK"),
    "000300.SH": Instrument("沪深300", "sh000300", "SH"),
    "SPX": Instrument("标普500", "us.INX", "US"),
}
_ENDPOINT = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
_SOURCE_TIMEOUT = 8.0
_ZONE = {"HK": "Asia/Hong_Kong", "SH": "Asia/Shanghai", "US": "America/New_York"}
_CURRENCY = {"HK": "HKD", "SH": "CNY", "US": "USD"}
_CALENDAR = {
    "SH": "https://www.sse.com.cn/disclosure/dealinstruc/closed/c/c_20251222_10802510.shtml",
    "HK": "https://www.hkex.com.hk/-/media/HKEX-Market/Services/Circulars-and-Notices/Participant-and-Members-Circulars/SEHK/2025/ce_SEHK_CT_075_2025.pdf",
    "US": "https://www.nasdaq.com/holiday-trading-hours",
}
# 交易所公布的2026年工作日休市与半日市。未登记年度不能凭推算认定休市，只认证由实际收盘佐证的最晚工作日。
_HOLIDAYS = {
    "SH": {
        "01-01",
        "01-02",
        "02-16",
        "02-17",
        "02-18",
        "02-19",
        "02-20",
        "02-23",
        "04-06",
        "05-01",
        "05-04",
        "05-05",
        "06-19",
        "09-25",
        "10-01",
        "10-02",
        "10-05",
        "10-06",
        "10-07",
    },
    "HK": {
        "01-01",
        "02-17",
        "02-18",
        "02-19",
        "04-03",
        "04-06",
        "04-07",
        "05-01",
        "05-25",
        "06-19",
        "07-01",
        "10-01",
        "10-19",
        "12-25",
    },
    "US": {
        "01-01",
        "01-19",
        "02-16",
        "04-03",
        "05-25",
        "06-19",
        "07-03",
        "09-07",
        "11-26",
        "12-25",
    },
}
_HALF_DAYS = {"HK": {"02-16", "12-24", "12-31"}, "US": {"11-27", "12-24"}}


def _closing_time(market, day):
    """港股收市竞价最迟16:10、半日12:10结束；美股日界与夏令时由交易所时区处理。"""
    early = day.year == 2026 and day.strftime("%m-%d") in _HALF_DAYS.get(market, ())
    if market == "HK":
        return time(12 if early else 16, 10)
    if market == "US":
        return time(13 if early else 16)
    return time(15)


def _trading_day(market, day):
    """确认周末及已核对的当前年度休市，其他年份的交易日不能据此认证新鲜度。"""
    return day.weekday() < 5 and (
        day.year != 2026 or day.strftime("%m-%d") not in _HOLIDAYS[market]
    )


def _expected_close(market, local):
    """只认已经结束的完整场次，盘中逐秒变动的当天日K不作收盘。"""
    day = local.date()
    if local.time() < _closing_time(market, day):
        day -= timedelta(days=1)
    while not _trading_day(market, day):
        day -= timedelta(days=1)
    return day


def _source_time(text):
    """腾讯沪市使用紧凑时间，港美股使用交易所本地斜线或连字符格式。"""
    if not isinstance(text, str):
        raise TypeError("行情时间格式有误")
    if len(text) == 14 and text.isdigit():
        return datetime.strptime(text, "%Y%m%d%H%M%S")
    return datetime.fromisoformat(text.replace("/", "-"))


def _read_source(url):
    """由后台读取线程独占并关闭客户端；DNS 阻塞超时后不会使用主请求已释放的资源。"""
    with httpx.Client(
        timeout=httpx.Timeout(7.0), headers={"User-Agent": "ETF-Quant-Lab/1.0"}
    ) as client:
        response = client.get(url)
        response.raise_for_status()
        return response.json()


def _history(symbol, as_of):
    """核实接口返回的实际交易代码、原始日线与收盘状态，保留可复核的请求链接。"""
    instrument = INSTRUMENTS[symbol]
    market, key = instrument.market, instrument.key
    local = as_of.astimezone(ZoneInfo(_ZONE[market]))
    expected = _expected_close(market, local)
    begin, end = local.date() - timedelta(days=65), local.date()
    url = _ENDPOINT + "?" + urlencode({"param": f"{key},day,{begin},{end},65,"})
    known_calendar = local.year == 2026 and expected.year == 2026
    quote = {
        "symbol": symbol,
        "name": instrument.name,
        "market": market,
        "currency": _CURRENCY[market],
        "unit": _CURRENCY[market] if instrument.benchmark else "指数点",
        "timezone": _ZONE[market],
        "source": "腾讯证券未复权日线",
        "source_url": url,
        "calendar_url": _CALENDAR[market] if known_calendar else None,
        "status": "UNAVAILABLE",
        "freshness": "UNAVAILABLE",
        "latest_close": None,
        "close_date": None,
        "expected_close_date": expected.isoformat() if known_calendar else None,
        "reason": "当前未取得可核实的已收盘日线。",
    }
    try:
        payload = read_with_deadline(
            lambda: _read_source(url), timeout=_SOURCE_TIMEOUT, fallback=None
        )
        if payload is None:
            quote["reason"] = "未能在行情读取时限内取得有效日线。"
            return quote, {}
        if payload["code"] != 0:
            return quote, {}
        series = payload["data"][key]
        identity = series["qt"][key]
        if identity[2] != key[2:]:
            return quote, {}
        quoted_at = _source_time(identity[30])
        quoted_price = Decimal(identity[3])
        bars = {}
        for item in series["day"]:
            day = date.fromisoformat(item[0])
            if day < begin or day > expected or not _trading_day(market, day):
                continue
            price = Decimal(str(item[2]))
            if not price.is_finite() or price <= 0:
                continue
            if instrument.benchmark:
                volume = Decimal(str(item[5]))
                if not volume.is_finite() or volume <= 0:
                    continue
            # 历史日的下一场报价可证明该日已完结。行情仍停在当天时，必须能印证最后一笔与日收盘。
            if quoted_at.date() < day:
                continue
            if quoted_at.date() == day:
                close_time = _closing_time(market, day)
                # 港股竞价在截止前最后两分钟随机收市，当前时钟已过最迟收市才会纳入该日期。
                earliest = datetime.combine(day, close_time) - timedelta(
                    minutes=2 if market == "HK" else 0
                )
                if (
                    quoted_at < earliest
                    or quoted_at > local.replace(tzinfo=None)
                    or quoted_price != price
                ):
                    continue
            if day in bars and bars[day] != price:
                return quote, {}
            bars[day] = price
    except (
        httpx.HTTPError,
        InvalidOperation,
        ValueError,
        KeyError,
        IndexError,
        TypeError,
    ):
        return quote, {}
    if not bars:
        return quote, {}
    latest = max(bars)
    # 未登记年度：若已实证收盘的日期恰好落在最后可能收盘的工作日，
    # 中间不存在另一个可交易日。工作日开市至常规收盘期间不能排除特别半日市。
    outside_session = (
        local.weekday() >= 5
        or local.time() < time(9, 30)
        or local.time() >= _closing_time(market, local.date())
    )
    if latest == expected and (known_calendar or outside_session):
        quote["expected_close_date"] = expected.isoformat()
        freshness = "CURRENT"
        reason = (
            "已核对至该市场最近一个已结束的交易日。"
            if known_calendar
            else "已核对常规收盘记录与当地工作日时钟，中间没有其他可能收盘的交易日。"
        )
    elif not known_calendar:
        freshness, reason = (
            "UNVERIFIED",
            "缺少该年度经核实的交易日历，只展示注明日期的历史收盘。",
        )
    else:
        freshness, reason = "STALE", "最近应有的收盘记录尚未核实，当前仅展示此前收盘。"
    quote.update(
        status="OK" if freshness == "CURRENT" else "LIMITED",
        freshness=freshness,
        latest_close=str(bars[latest]),
        close_date=latest.isoformat(),
        reason=reason,
    )
    return quote, bars


def _relative(stock, benchmark):
    """以最后六个共同有效收盘为五期；两腿分别首尾相除，差额用百分点表达。"""
    quote, stocks = stock
    index, benchmark_bars = benchmark
    common = sorted(stocks.keys() & benchmark_bars.keys())[-6:]
    result = {
        "status": "UNAVAILABLE",
        "start_date": None,
        "end_date": None,
        "common_sessions": 0,
        "stock_return": None,
        "benchmark_return": None,
        "excess_return": None,
        "reason": "不足六个共同有效收盘，无法计算五个共同交易日的相对表现。",
    }
    if len(common) != 6:
        return result
    start, end = common[0], common[-1]
    stock_return = stocks[end] / stocks[start] - 1
    benchmark_return = benchmark_bars[end] / benchmark_bars[start] - 1
    current = quote["freshness"] == index["freshness"] == "CURRENT"
    reason = "共同区间有截止日期，最新完整性未获确认。"
    if current:
        # 两者末日均为最近收盘仍可能中间停牌或漏报；必须覆盖交易所的六个连续收盘。
        calendar_days = [
            start + timedelta(days=i) for i in range((end - start).days + 1)
        ]
        expected = [d for d in calendar_days if _trading_day(quote["market"], d)]
        # 未登记年度保留全部工作日，只有每个可能交易日均有双方收盘才确认为完整。
        current = common == expected
        reason = (
            "使用未复权收盘计算价格涨跌。"
            if current
            else "区间内有未核实的交易日，只能按列明的起止日比较。"
        )

    result.update(
        status="OK" if current else "LIMITED",
        start_date=start.isoformat(),
        end_date=end.isoformat(),
        common_sessions=5,
        stock_return=float(stock_return),
        benchmark_return=float(benchmark_return),
        excess_return=float(stock_return - benchmark_return),
        reason=reason,
    )
    return result


def read_stock_markets(symbols, *, as_of=None, include_benchmarks=True):
    """批量研究仅限五股，每个股票或市场基准在同一查询时间最多取数一次。"""
    moment = as_of if as_of is not None else datetime.now(UTC)
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError("查询时间必须带时区")
    selected = list(dict.fromkeys(symbols))
    if any(s not in INSTRUMENTS or not INSTRUMENTS[s].benchmark for s in selected):
        raise ValueError("只能查询已登记的五只股票")
    if not selected:
        return {}
    required = list(selected)
    if include_benchmarks:
        required.extend(dict.fromkeys(INSTRUMENTS[s].benchmark for s in selected))
    with ThreadPoolExecutor(max_workers=min(8, len(required))) as pool:
        pairs = list(pool.map(lambda s: _history(s, moment), required))
    fetched = dict(zip(required, pairs, strict=True))
    result = {}
    for symbol in selected:
        stock, _ = fetched[symbol]
        benchmark, relative = None, None
        status = stock["status"]
        if include_benchmarks:
            pair = fetched[INSTRUMENTS[symbol].benchmark]
            benchmark, relative = pair[0], _relative(fetched[symbol], pair)
            if status == "OK" and relative["status"] != "OK":
                status = "LIMITED"
        result[symbol] = {
            "symbol": symbol,
            "as_of": moment.isoformat(),
            "status": status,
            "stock": stock,
            "benchmark": benchmark,
            "relative_5d": relative,
        }
    return result


def read_stock_market(symbol, *, as_of=None, include_benchmarks=True):
    """以相同的数据和日历口径读取一只股票。"""
    return read_stock_markets(
        [symbol], as_of=as_of, include_benchmarks=include_benchmarks
    )[symbol]
