"""네이버 테마 크롤러.

본경로: m.stock.naver.com JSON.
예비: finance.naver.com HTML.
운영 저장에는 데모 fallback을 쓰지 않는다.
"""
from __future__ import annotations

import logging
import re
import time
from typing import Dict, List, Optional
from urllib.parse import parse_qs, urlparse

import requests
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

LIST_URL = "https://finance.naver.com/sise/theme.naver"
DETAIL_URL = (
    "https://finance.naver.com/sise/sise_group_detail.naver?type=theme&no={theme_no}"
)
_LEGACY_DETAIL_URL = "https://finance.naver.com/sise/theme_detail.naver?no={theme_no}"

MOBILE_LIST_URL = "https://m.stock.naver.com/api/stocks/theme"
MOBILE_DETAIL_URL = "https://m.stock.naver.com/api/stocks/theme/{theme_no}"

MIN_FULL_THEME_COUNT = 200
_PAGE_SIZE = 100
_DETAIL_SLEEP_SEC = 0.12

_HDRS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Referer": "https://m.stock.naver.com/",
    "Accept": "application/json, text/html;q=0.9,*/*;q=0.8",
}


def _theme_no_from_href(href: str) -> str:
    if not href:
        return ""
    parsed = urlparse(href)
    q = parse_qs(parsed.query)
    no = (q.get("no") or [""])[0]
    return no.strip()


def _decode_naver_html(resp) -> BeautifulSoup:
    if resp.encoding:
        resp.encoding = resp.encoding.upper().replace("-", "")
    if not resp.encoding or "KR" in (resp.encoding or "").upper():
        resp.encoding = "euc-kr"
    return BeautifulSoup(resp.text, "html.parser")


def _parse_theme_links_from_soup(soup: BeautifulSoup) -> List[Dict]:
    themes: List[Dict] = []
    seen: set[str] = set()
    selectors = (
        "a[href*='sise_group_detail.naver'][href*='type=theme']",
        "a[href*='theme_detail.naver']",
    )
    for sel in selectors:
        for a in soup.select(sel):
            name = a.get_text(strip=True)
            href = a.get("href", "")
            no = _theme_no_from_href(href)
            if not name or not no or no in seen:
                continue
            seen.add(no)
            themes.append({"theme_no": no, "theme_name": name})
    return themes


def _max_theme_list_page(soup: BeautifulSoup) -> int:
    max_page = 1
    for a in soup.select("table.Nnavi a, .Nnavi a"):
        href = a.get("href", "")
        m = re.search(r"page=(\d+)", href)
        if m:
            max_page = max(max_page, int(m.group(1)))
    return max_page


def _limit_themes(themes: List[Dict], limit: int) -> List[Dict]:
    max_count = None if int(limit or 0) <= 0 else max(1, int(limit))
    if max_count is None:
        return themes
    return themes[:max_count]


def _parse_mobile_theme_groups(payload: dict) -> List[Dict]:
    themes: List[Dict] = []
    seen: set[str] = set()
    for item in payload.get("groups") or []:
        if not isinstance(item, dict):
            continue
        no = str(item.get("no") or "").strip()
        name = str(item.get("name") or "").strip()
        if not no or not name or no in seen:
            continue
        seen.add(no)
        row = {"theme_no": no, "theme_name": name}
        if item.get("changeRate") is not None:
            row["change_rate"] = item.get("changeRate")
        if item.get("riseCount") is not None:
            row["rise_count"] = item.get("riseCount")
        if item.get("totalCount") is not None:
            row["stock_count"] = item.get("totalCount")
        themes.append(row)
    return themes


def _crawl_theme_list_mobile(limit: int = 0) -> List[Dict]:
    themes: List[Dict] = []
    seen: set[str] = set()
    page = 1
    total = None
    while page <= 20:
        resp = requests.get(
            MOBILE_LIST_URL,
            params={"page": page, "pageSize": _PAGE_SIZE},
            headers=_HDRS,
            timeout=15,
        )
        resp.raise_for_status()
        payload = resp.json()
        if not isinstance(payload, dict):
            break
        if total is None:
            try:
                total = int(payload.get("totalCount") or 0)
            except (TypeError, ValueError):
                total = 0
        added = 0
        for item in _parse_mobile_theme_groups(payload):
            no = item["theme_no"]
            if no in seen:
                continue
            seen.add(no)
            themes.append(item)
            added += 1
        if added == 0:
            break
        if total and len(themes) >= total:
            break
        page += 1
    return _limit_themes(themes, limit)


def _crawl_theme_list_html(limit: int = 0) -> List[Dict]:
    max_count = None if int(limit or 0) <= 0 else max(1, int(limit))
    try:
        resp = requests.get(LIST_URL, headers=_HDRS, timeout=15)
        resp.raise_for_status()
        first_soup = _decode_naver_html(resp)
    except Exception:
        return []

    last_page = _max_theme_list_page(first_soup)
    themes: List[Dict] = []
    seen: set[str] = set()

    for page in range(1, max(last_page, 1) + 1):
        if page == 1:
            soup = first_soup
        else:
            try:
                page_resp = requests.get(
                    f"{LIST_URL}?&page={page}",
                    headers=_HDRS,
                    timeout=15,
                )
                page_resp.raise_for_status()
                soup = _decode_naver_html(page_resp)
            except Exception:
                break

        added = 0
        for item in _parse_theme_links_from_soup(soup):
            no = item["theme_no"]
            if no in seen:
                continue
            seen.add(no)
            themes.append(item)
            added += 1
            if max_count is not None and len(themes) >= max_count:
                return themes

        if page > 1 and added == 0:
            break

    return themes


def crawl_theme_list(limit: int = 20) -> List[Dict]:
    """네이버 테마 목록.

    limit<=0 이면 전체 테마 수집.
    limit>0 이면 등장 순서대로 상위 N개만 반환.
    수집 실패 시 빈 목록을 반환한다.
    """
    try:
        themes = _crawl_theme_list_mobile(limit=limit)
        if themes:
            return themes
        logger.warning("네이버 모바일 테마 목록이 비어 HTML 예비 경로를 시도합니다.")
    except Exception as e:
        logger.warning("네이버 모바일 테마 목록 실패 — HTML 예비 경로: %s", e)

    try:
        return _crawl_theme_list_html(limit=limit)
    except Exception as e:
        logger.warning("네이버 HTML 테마 목록 실패: %s", e)
        return []


def _parse_theme_stocks_html(soup: BeautifulSoup) -> List[Dict]:
    stocks: List[Dict] = []
    seen_codes = set()
    for a in soup.select("a[href*='/item/main.naver?code=']"):
        name = a.get_text(strip=True)
        href = a.get("href", "")
        m = re.search(r"code=(\d{6})", href)
        if not m:
            continue
        code = m.group(1)
        if code in seen_codes:
            continue
        seen_codes.add(code)
        stocks.append({"stock_code": code, "stock_name": name})
    return stocks


def _parse_mobile_theme_stocks(payload: dict) -> List[Dict]:
    stocks: List[Dict] = []
    seen_codes = set()
    for item in payload.get("stocks") or []:
        if not isinstance(item, dict):
            continue
        code = str(item.get("itemCode") or item.get("reutersCode") or "").strip()
        name = str(item.get("stockName") or "").strip()
        if not re.fullmatch(r"\d{6}", code) or not name or code in seen_codes:
            continue
        seen_codes.add(code)
        stocks.append({"stock_code": code, "stock_name": name})
    return stocks


def crawl_theme_detail(theme_no: str) -> Dict:
    """테마 편입 종목과 설명. 실패 시 stocks=[]."""
    empty = {"stocks": [], "theme_description": None, "change_rate": None}
    if not theme_no:
        return empty
    if str(theme_no).isdigit():
        try:
            stocks: List[Dict] = []
            seen = set()
            description = None
            change_rate = None
            page = 1
            total = None
            while page <= 20:
                resp = requests.get(
                    MOBILE_DETAIL_URL.format(theme_no=theme_no),
                    params={"page": page, "pageSize": _PAGE_SIZE},
                    headers=_HDRS,
                    timeout=15,
                )
                if resp.status_code != 200:
                    break
                payload = resp.json()
                if not isinstance(payload, dict):
                    break
                if description is None:
                    description = payload.get("themeDescription")
                group = payload.get("groupInfo") if isinstance(payload.get("groupInfo"), dict) else {}
                if change_rate is None:
                    change_rate = group.get("changeRate") or payload.get("changeRate")
                if total is None:
                    try:
                        total = int(payload.get("totalCount") or 0)
                    except (TypeError, ValueError):
                        total = 0
                added = 0
                for stock in _parse_mobile_theme_stocks(payload):
                    if stock["stock_code"] in seen:
                        continue
                    seen.add(stock["stock_code"])
                    stocks.append(stock)
                    added += 1
                if added == 0:
                    break
                if total and len(stocks) >= total:
                    break
                page += 1
            if stocks:
                time.sleep(_DETAIL_SLEEP_SEC)
                return {
                    "stocks": stocks,
                    "theme_description": description,
                    "change_rate": change_rate,
                }
        except Exception as e:
            logger.debug("네이버 모바일 테마 상세 실패 no=%s err=%s", theme_no, e)

    for url in (
        DETAIL_URL.format(theme_no=theme_no),
        _LEGACY_DETAIL_URL.format(theme_no=theme_no),
    ):
        try:
            resp = requests.get(url, headers=_HDRS, timeout=15)
            if resp.status_code != 200:
                continue
            soup = _decode_naver_html(resp)
            stocks = _parse_theme_stocks_html(soup)
            if stocks:
                return {"stocks": stocks, "theme_description": None, "change_rate": None}
        except Exception:
            continue
    return empty


def crawl_theme_stocks(theme_no: str) -> List[Dict]:
    return list(crawl_theme_detail(theme_no).get("stocks") or [])


def is_demo_theme_no(theme_no: Optional[str]) -> bool:
    return str(theme_no or "").startswith("fb_")
