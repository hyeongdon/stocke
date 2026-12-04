"""네이버 증권 종목 리서치 보고서 (최근 1년, 온디맨드)."""
from __future__ import annotations

import math
import time
from datetime import date, timedelta
from typing import Any, Dict, List

import requests

from utils.datetime_kst import kst_today

_API_URL = "https://stock.naver.com/api/stockSecurity/researches/v2/company"
_REPORT_URL = "https://stock.naver.com/research/company/{nid}"
_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
_PAGE_SIZE = 50
_CACHE_TTL_SEC = 3600
_CACHE: Dict[str, tuple[float, Dict[str, Any]]] = {}


class NaverResearchError(RuntimeError):
    """네이버 리서치 API 응답 오류."""


def fetch_research_reports(stock_code: str) -> Dict[str, Any]:
    """종목의 네이버 리서치 보고서 링크를 최근 365일 범위로 반환한다."""
    code = str(stock_code or "").strip().upper()
    if code.startswith("A"):
        code = code[1:]
    if not code.isdigit() or len(code) > 6:
        raise ValueError("종목코드는 숫자 1~6자리여야 합니다.")
    code = code.zfill(6)

    now = time.monotonic()
    cached = _CACHE.get(code)
    if cached and now - cached[0] < _CACHE_TTL_SEC:
        return dict(cached[1])

    today = kst_today()
    cutoff = today - timedelta(days=365)
    headers = {
        "User-Agent": _USER_AGENT,
        "Referer": f"https://stock.naver.com/domestic/stock/{code}/research",
        "Accept": "application/json",
    }
    reports: List[Dict[str, str]] = []
    index = 0

    while True:
        try:
            response = requests.get(
                _API_URL,
                params={"index": index, "size": _PAGE_SIZE, "itemCodes": code},
                headers=headers,
                timeout=12,
            )
            response.raise_for_status()
            payload = response.json()
        except (requests.RequestException, ValueError) as exc:
            raise NaverResearchError("네이버 리서치 자료를 가져오지 못했습니다.") from exc

        if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
            raise NaverResearchError("네이버 리서치 응답 형식이 올바르지 않습니다.")

        items = payload["items"]
        page_dates: List[date] = []
        for item in items:
            if not isinstance(item, dict) or str(item.get("itemCode") or "") != code:
                continue
            try:
                report_date = date.fromisoformat(str(item.get("writeDate") or ""))
            except ValueError:
                continue

            page_dates.append(report_date)
            nid = str(item.get("nid") or "")
            if report_date < cutoff or report_date > today or not nid.isdigit():
                continue
            reports.append({
                "title": str(item.get("title") or "").strip(),
                "date": report_date.isoformat(),
                "broker": str(item.get("brokerName") or "").strip(),
                "url": _REPORT_URL.format(nid=nid),
            })

        has_next = payload.get("hasNext") is True
        if not has_next:
            break
        if not items:
            raise NaverResearchError("네이버 리서치 응답이 비어 있습니다.")
        if page_dates and min(page_dates) < cutoff:
            break

        try:
            total_count = int(payload.get("totalCount") or 0)
        except (TypeError, ValueError):
            total_count = 0
        if total_count and index + 1 >= math.ceil(total_count / _PAGE_SIZE):
            break
        index += 1

    reports.sort(key=lambda report: report["date"], reverse=True)
    result = {
        "stock_code": code,
        "from_date": cutoff.isoformat(),
        "to_date": today.isoformat(),
        "reports": reports,
    }
    _CACHE[code] = (now, result)
    return dict(result)
