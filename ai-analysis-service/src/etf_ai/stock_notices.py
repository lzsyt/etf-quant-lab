"""五个指定上市主体的公开披露，只保留发布日期、标题与可核查的原件链接。"""

import io
import json
import re
from datetime import date, datetime
from html import unescape
from urllib.parse import urlencode, urljoin, urlsplit
from zoneinfo import ZoneInfo

import httpx
from pypdf import PdfReader

from etf_ai.stock_io import read_with_deadline

SHANGHAI = ZoneInfo("Asia/Shanghai")
NEW_YORK = ZoneInfo("America/New_York")
CNINFO = "https://www.cninfo.com.cn"
HKEX = "https://www1.hkexnews.hk"
SEC_DATA = "https://data.sec.gov/submissions/CIK0000796343.json"
SEC_PAGE = "https://www.sec.gov/edgar/browse/?CIK=796343&owner=exclude"
CN_STOCKS = {"600036.SH": "gssh0600036", "600741.SH": "gssh0600741"}
HK_STOCKS = {"00700.HK": "7609", "00941.HK": "2247"}
AGENT = "ETF Quant Lab Research (public issuer disclosures; etf-quant-lab)"
LIST_SECONDS = 8.0
PDF_SECONDS = 3.0


def _title(raw):
    """公告标题可能含高亮标签和换行，统一为可直接展示的文本。"""
    if not isinstance(raw, str):
        raise TypeError("公告标题缺失")
    text = re.sub(r"<br\s*/?>", " ", raw, flags=re.IGNORECASE)
    title = " ".join(unescape(re.sub(r"<[^>]+>", "", text)).split())
    if not title:
        raise ValueError("公告标题为空")
    return title


def _item(day, title, domain, path, prefix):
    """文档链接只允许发行披露站点自己的 HTTPS 文件路径。"""
    if not isinstance(path, str) or not path:
        raise ValueError("公告原件链接缺失")
    url = urljoin(domain + "/", path)
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.netloc != urlsplit(domain).netloc
        or not parsed.path.startswith(prefix)
    ):
        raise ValueError("公告原件链接与来源不一致")
    return {"date": day.isoformat(), "title": _title(title), "url": url}


def _cninfo(client, symbol, start, end, source_url):
    """巨潮的A股页按证券和机构双重限定；逐页核对总数，避免将缺页识别为零公告。"""
    code = symbol.split(".")[0]
    received, items = 0, []
    for page in range(1, 11):
        response = client.post(
            CNINFO + "/new/hisAnnouncement/query",
            headers={"Referer": source_url},
            data={
                "stock": f"{code},{CN_STOCKS[symbol]}",
                "column": "sse",
                "pageNum": str(page),
                "pageSize": "30",
                "tabName": "fulltext",
                "seDate": f"{start}~{end}",
            },
        )
        payload = response.raise_for_status().json()
        total = int(payload["totalAnnouncement"])
        rows = payload["announcements"]
        if rows is None and total == 0:
            rows = []
        if not isinstance(rows, list) or total < 0:
            raise ValueError("巨潮返回无效公告列表")
        for entry in rows:
            if entry["secCode"] != code or entry["orgId"] != CN_STOCKS[symbol]:
                raise ValueError("巨潮公告的发行主体不匹配")
            day = datetime.fromtimestamp(
                entry["announcementTime"] / 1000, SHANGHAI
            ).date()
            if not start <= day <= end:
                raise ValueError("巨潮返回窗口之外的公告")
            items.append(
                _item(
                    day,
                    entry["announcementTitle"],
                    "https://static.cninfo.com.cn",
                    entry["adjunctUrl"],
                    "/finalpage/",
                )
            )
        received += len(rows)
        if received == total and not payload.get("hasMore"):
            return items
        if not rows or received >= total or not payload.get("hasMore"):
            raise ValueError("巨潮公告总数与实际返回不一致")
    raise ValueError("巨潮公告分页超出本次查询范围")


def _board_highlight(url, transport):
    """单独读取决议首页；后台只返回原文，迟到的结果无法修改已交付的公告。"""
    # 列表阶段已核验来源，再限定巨潮正式PDF路径；不跟随重定向到其他域。
    if not re.fullmatch(
        r"https://static\.cninfo\.com\.cn/finalpage/[0-9-]+/\d+\.pdf",
        url,
        re.IGNORECASE,
    ):
        return
    try:
        limit = 512 * 1024
        with (
            httpx.Client(
                timeout=PDF_SECONDS, headers={"User-Agent": AGENT}, transport=transport
            ) as client,
            client.stream("GET", url, follow_redirects=False) as response,
        ):
            response.raise_for_status()
            if int(response.headers.get("Content-Length", 0)) > limit:
                return
            data = bytearray()
            for chunk in response.iter_bytes(chunk_size=16384):
                if len(data) + len(chunk) > limit:
                    return
                data.extend(chunk)
        if not data.startswith(b"%PDF-"):
            return
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted or not 1 <= len(reader.pages) <= 20:
            return
        first = reader.pages[0]
        stream = first.get_contents()
        if stream is not None and len(stream.get_data()) > 1_000_000:
            return
        text = re.sub(r"\s+", "", first.extract_text() or "")
        if "招商银行股份有限公司" not in text or "600036" not in text:
            return
        motion = re.search(r"一、审议通过(?:了)?(《[^《》]{2,110}》)", text)
        if motion:
            return motion[1]
    except Exception:  # noqa: BLE001 -- 第三方PDF解析失败时仍须返回已验证的公告列表。
        # 原件损坏、限流或PDF解析器异常只影响附加摘录，已经核对的列表与链接仍有效。
        return


def _hkex(client, symbol, start, end, source_url):
    """港交所披露易用正式证券编号识别公司，双柜台记录另核验港币柜台代码。"""
    params = {
        "market": "SEHK",
        "lang": "ZH",
        "category": "0",
        "stockId": HK_STOCKS[symbol],
        "sortDir": "0",
        "sortByOptions": "DateTime",
        "t1Code": "-2",
        "t2Gcode": "-2",
        "t2code": "-2",
        "searchType": "0",
        "documentType": "-1",
        "fromDate": start.strftime("%Y%m%d"),
        "toDate": end.strftime("%Y%m%d"),
        "rowRange": 100,
    }
    response = client.get(
        HKEX + "/search/titleSearchServlet.do",
        params=params,
        headers={"Referer": source_url},
    )
    payload = response.raise_for_status().json()
    rows = json.loads(payload["result"])
    if (
        not isinstance(rows, list)
        or len(rows) != int(payload["recordCnt"])
        or payload["hasNextRow"]
    ):
        raise ValueError("港交所公告列表不完整")
    code = symbol.split(".")[0]
    items = []
    for entry in rows:
        if code not in re.findall(r"\b\d{5}\b", entry["STOCK_CODE"]):
            raise ValueError("港交所公告的证券代码不匹配")
        day = datetime.strptime(entry["DATE_TIME"], "%d/%m/%Y %H:%M").date()
        if not start <= day <= end:
            raise ValueError("港交所返回窗口之外的公告")
        items.append(_item(day, entry["TITLE"], HKEX, entry["FILE_LINK"], "/listedco/"))
    return items


def _adobe(client, start, end):
    """SEC 发行人近期列表按申报日查询，并按受理时刻截断；个人和其他股东申报不计入公司公告。"""
    payload = client.get(SEC_DATA).raise_for_status().json()
    if int(payload["cik"]) != 796343 or "ADBE" not in payload["tickers"]:
        raise ValueError("SEC 发行主体不匹配")
    recent = payload["filings"]["recent"]
    issued = recent["filingDate"]
    if not issued or date.fromisoformat(min(issued)) > start:
        raise ValueError("SEC 近期申报列表未覆盖完整查询窗口")
    fields = (
        "filingDate",
        "acceptanceDateTime",
        "form",
        "accessionNumber",
        "primaryDocDescription",
    )
    if not all(
        isinstance(recent[k], list) and len(recent[k]) == len(issued) for k in fields
    ):
        raise ValueError("SEC 近期申报字段不完整")
    items = []
    for filed, accepted, form, accession, description in zip(
        *(recent[k] for k in fields), strict=True
    ):
        day = date.fromisoformat(filed)
        if not start <= day <= end:
            continue
        available = datetime.fromisoformat(accepted)
        if available.tzinfo is None:
            raise ValueError("SEC 受理时间缺少时区")
        # 起止日期按美股市场日传入；同时保留正式申报日期门槛，次日才披露的文件不能提前计入。
        if available.astimezone(NEW_YORK).date() > end:
            continue
        # 所有权变更及股东权益申报可能出现在发行人页，不能当作 Adobe 自身发布的经营材料。
        if not isinstance(form, str) or not isinstance(description, str):
            raise TypeError("SEC 申报类别和标题必须为文本")
        if form.removesuffix("/A") in {"3", "4", "5", "144"} or form.startswith(
            ("SC 13", "SCHEDULE 13")
        ):
            continue
        if not re.fullmatch(r"\d{10}-\d{2}-\d{6}", accession):
            raise ValueError("SEC 申报编号无效")
        title = (
            form
            if not description or description.strip().upper() == form
            else f"{form} · {description}"
        )
        path = f"/Archives/edgar/data/796343/{accession.replace('-', '')}/{accession}-index.htm"
        items.append(
            _item(
                day, title, "https://www.sec.gov", path, "/Archives/edgar/data/796343/"
            )
        )
    return items


def get_notices(symbol: str, start: date, end: date, *, transport=None) -> dict:
    """查询指定研究窗口；只有来源身份、日期、项目数均核验成功才返回 OK，已核实零条保留空列表。"""
    if start > end:
        raise ValueError("公告起始日期晚于结束日期")
    if symbol in CN_STOCKS:
        url = (
            CNINFO
            + "/new/disclosure/stock?"
            + urlencode({"stockCode": symbol.split(".")[0], "orgId": CN_STOCKS[symbol]})
        )
        source = "巨潮资讯网 · 沪市发行人公告"
    elif symbol in HK_STOCKS:
        url = (
            HKEX
            + "/search/titlesearch.xhtml?"
            + urlencode(
                {
                    "lang": "ZH",
                    "market": "SEHK",
                    "category": 0,
                    "stockId": HK_STOCKS[symbol],
                    "from": start.strftime("%Y%m%d"),
                    "to": end.strftime("%Y%m%d"),
                }
            )
        )
        source = "港交所披露易 · 中文公告"
    elif symbol == "ADBE":
        url, source = SEC_PAGE, "美国 SEC EDGAR · 发行人申报"
    else:
        raise ValueError("公告仅覆盖已登记的五只股票")
    result = {"source": source, "source_url": url, "status": "UNAVAILABLE", "items": []}

    def fetch_list():
        """每个工作线程持有自己的客户端，调用方返回后仍可正常释放连接。"""
        with httpx.Client(
            timeout=LIST_SECONDS, headers={"User-Agent": AGENT}, transport=transport
        ) as client:
            if symbol in CN_STOCKS:
                return _cninfo(client, symbol, start, end, url)
            if symbol in HK_STOCKS:
                return _hkex(client, symbol, start, end, url)
            return _adobe(client, start, end)

    try:
        # DNS解析可能超出HTTP套接字限时，完整列表和可选原件分别限制总等待时间。
        items = read_with_deadline(fetch_list, timeout=LIST_SECONDS, fallback=None)
        if items is None:
            result["reason"] = "公告列表读取超时或来源繁忙"
            return result
        if len({i["url"] for i in items}) != len(items):
            raise ValueError("公告重复，不能确认查询窗口完整")
        items.sort(key=lambda item: item["date"], reverse=True)
        if symbol == "600036.SH":
            board = next(
                (item for item in items if "董事会决议" in item["title"]), None
            )
            if board:
                board_url = board["url"]
                highlight = read_with_deadline(
                    lambda: _board_highlight(board_url, transport),
                    timeout=PDF_SECONDS,
                    fallback=None,
                )
                if highlight:
                    board.update(highlight=highlight, page=1)
        result.update(status="OK", items=items)
    except httpx.HTTPStatusError as exc:
        result["reason"] = f"公告来源返回 HTTP {exc.response.status_code}"
    except httpx.RequestError:
        result["reason"] = "公告来源网络请求失败"
    except (ValueError, TypeError, KeyError, OverflowError):
        result["reason"] = "公告来源响应未通过发行主体、日期或完整性核验"
    return result
