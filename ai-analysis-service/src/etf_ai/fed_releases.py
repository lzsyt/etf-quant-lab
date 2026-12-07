"""从美联储官方订阅读取 FOMC 利率决议和纪要，只保留原文中的政策利率段落。"""

import re
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

import httpx
from bs4 import BeautifulSoup
from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException

from etf_ai.news import make_item, safe_url
from etf_ai.sources import (
    MAX_ARTICLES,
    NEWS_LOOKBACK,
    USER_AGENT,
    SourceError,
    _error_code,
    _record_latest,
    _request,
    _respect_crawl_delay,
)

HOST = "www.federalreserve.gov"
RELEASE_PATH = r"/newsevents/pressreleases/monetary\d{8}[a-z]\.htm"
MINUTES_PATH = r"/monetarypolicy/fomcminutes\d{8}\.htm"


def _official_page(client, url, path_rule, robots, deadline):
    """只读取允许的同站正文路径，详情和纪要均遵守同一抓取规则与时间上限。"""
    address = urlsplit(safe_url(url))
    if (
        address.hostname != HOST
        or not re.fullmatch(path_rule, address.path)
        or address.query
        or address.fragment
    ):
        raise SourceError("SOURCE_HOST_NOT_APPROVED")
    if robots is not None and not robots.can_fetch(USER_AGENT, url):
        raise SourceError("ROBOTS_DISALLOWED")
    _respect_crawl_delay(robots, deadline)
    response = _request(client, url, deadline)
    response.raise_for_status()
    return BeautifulSoup(response.content, "html.parser")


def _policy_notice(client, source, row, published, fetched, robots, deadline):
    """用公告页核对 RSS 的日期和标题；会议纪要取实际讨论原文，避免把发布日历当成利率决定。"""
    title = row.findtext("title").strip()
    release_url = (row.findtext("link") or "").strip()
    minutes = title.startswith("Minutes")
    page = _official_page(client, release_url, RELEASE_PATH, robots, deadline)
    heading = page.select_one("#article .heading .title")
    date = page.select_one("#article .article__time")
    day = published.astimezone(ZoneInfo("America/New_York"))
    if heading is None or date is None or heading.get_text(" ", strip=True) != title:
        raise SourceError("STRUCTURE_CHANGED")
    if date.get_text(" ", strip=True) != f"{day:%B} {day.day}, {day.year}":
        raise SourceError("PUBLICATION_DATE_CONFLICT")
    content_url = release_url
    if minutes:
        link = next(
            (
                a
                for a in page.select("#article a[href]")
                if a.get_text(strip=True) == "HTML"
                and re.fullmatch(MINUTES_PATH, urlsplit(a["href"]).path)
            ),
            None,
        )
        if link is None:
            raise SourceError("STRUCTURE_CHANGED")
        content_url = urljoin(release_url, link["href"])
        page = _official_page(client, content_url, MINUTES_PATH, robots, deadline)
    # 两类来源都要有实际讨论目标利率的原句；只宣布开会、公布附件或转载不会形成市场证据。
    body = (
        page.select_one("#article")
        if minutes
        else page.select_one("#article > .col-sm-8:not(.heading)")
    )
    if body is None:
        raise SourceError("STRUCTURE_CHANGED")
    if body.find(
        string=re.compile(
            r"©|\bcopyright\b|all rights reserved|used (?:by|with) permission", re.I
        )
    ):
        raise SourceError("THIRD_PARTY_RIGHTS_UNVERIFIED")
    paragraphs = [" ".join(p.stripped_strings) for p in body.select("p")]
    passages = [
        p for p in paragraphs if "target range for the federal funds rate" in p.lower()
    ]
    if not passages:
        raise SourceError("NO_POLICY_RATE_PASSAGE")
    # 优先选取描述正式决定的整段，保留讨论分歧和原文出处，不生成市场方向。
    passages.sort(
        key=lambda p: (
            not bool(re.search(r"committee (?:decided|agreed)|members agreed", p, re.I))
        )
    )
    excerpt = " ".join(passages[:2])[:1600]
    return make_item(
        title,
        passages[0][:500],
        content_url,
        source["source"],
        published,
        fetched,
        metadata={
            "content": excerpt,
            "content_type": "EXCERPT",
            "content_truncated": True,
            "publication_precision": "SOURCE_TIMESTAMP",
            "publication_time_basis": "OFFICIAL_RSS_PUBDATE_AND_RELEASE_DATE",
            "release_url": release_url,
            "attribution": "Board of Governors of the Federal Reserve System",
            "policy_url": source["policy_url"],
        },
    )


def collect_fomc(client, source, fetched, deadline, audit, robots):
    """先用官方发布时间筛选最近24小时，再读取新闻正文；逐条保留失效和主题排除原因。"""
    _respect_crawl_delay(robots, deadline)
    response = _request(client, source["url"], deadline)
    response.raise_for_status()
    try:
        feed = ElementTree.fromstring(response.content)
    except (ElementTree.ParseError, DefusedXmlException) as error:
        raise SourceError("STRUCTURE_CHANGED") from error
    items = []
    rows = feed.findall("./channel/item")
    if feed.tag != "rss" or not rows:
        raise SourceError("STRUCTURE_CHANGED")
    audit["candidate_count"] = len(rows)
    attempts = 0
    for row in rows:
        try:
            try:
                published = parsedate_to_datetime(row.findtext("pubDate") or "")
            except (ValueError, TypeError, OverflowError) as error:
                raise SourceError("UNVERIFIED_PUBLICATION_TIME") from error
            if published.tzinfo is None:
                raise SourceError("UNVERIFIED_PUBLICATION_TIME")
            if published > fetched:
                raise SourceError("NOT_YET_AVAILABLE")
            _record_latest(audit, published)
            if published < fetched - NEWS_LOOKBACK:
                raise SourceError("STALE_NEWS")
            title = (row.findtext("title") or "").strip()
            if (
                title != "Federal Reserve issues FOMC statement"
                and not title.startswith(
                    "Minutes of the Federal Open Market Committee,"
                )
            ):
                raise SourceError("OUTSIDE_SOURCE_SCOPE")
            if attempts >= MAX_ARTICLES:
                raise SourceError("SOURCE_ITEM_LIMIT")
            attempts += 1
            items.append(
                _policy_notice(
                    client, source, row, published, fetched, robots, deadline
                )
            )
        except (httpx.HTTPError, ValueError) as error:
            reason = _error_code(error)
            audit["excluded"].append(
                {"source_url": row.findtext("link"), "reason": reason}
            )
            if reason in ("HTTP_403", "HTTP_429", "SOURCE_DEADLINE_EXCEEDED"):
                break
    return items
