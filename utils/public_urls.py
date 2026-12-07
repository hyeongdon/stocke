"""텔레그램 등 외부에서 여는 대시보드 공개 URL 헬퍼."""
from __future__ import annotations

from typing import Optional
from urllib.parse import quote, urlparse

from core.config import Config, get_account_mode


def public_site_origin() -> str:
    """현재 계정 모드(모의/실전)에 맞는 사이트 origin."""
    raw = (
        Config.MOCK_SITE_URL
        if get_account_mode() == "mock"
        else Config.REAL_SITE_URL
    )
    parsed = urlparse(str(raw or "").strip())
    if not parsed.scheme or not parsed.netloc:
        return ""
    return f"{parsed.scheme}://{parsed.netloc}"


def normalize_public_stock_code(stock_code: str) -> str:
    """분석 차트에 쓸 수 있는 6자리 숫자 코드만 반환. 아니면 빈 문자열."""
    code = str(stock_code or "").strip().upper()
    if code.startswith("A"):
        code = code[1:]
    if code.isdigit() and 1 <= len(code) <= 6:
        return code.zfill(6)
    return ""


def analysis_chart_path(stock_code: str) -> str:
    code = normalize_public_stock_code(stock_code)
    if not code:
        return "/analysis?view=chart"
    return f"/analysis?view=chart&code={quote(code, safe='')}"


def analysis_chart_url(stock_code: str) -> Optional[str]:
    """분석 > 차트 딥링크. 코드/origin을 못 만들면 None."""
    code = normalize_public_stock_code(stock_code)
    if not code:
        return None
    origin = public_site_origin()
    if not origin:
        return None
    return f"{origin}{analysis_chart_path(code)}"


def analysis_chart_go_path(stock_code: str) -> str:
    """텔레그램용 중간 페이지 — Chrome/외부 브라우저 유도."""
    code = normalize_public_stock_code(stock_code)
    if not code:
        return "/go/chart"
    return f"/go/chart?code={quote(code, safe='')}"


def analysis_chart_go_url(stock_code: str) -> Optional[str]:
    code = normalize_public_stock_code(stock_code)
    if not code:
        return None
    origin = public_site_origin()
    if not origin:
        return None
    return f"{origin}{analysis_chart_go_path(code)}"


def analysis_chart_reply_markup(stock_code: str, *, label: str = "📊 바로가기") -> Optional[dict]:
    """텔레그램 URL 인라인 버튼 (본문에 raw URL 대신 버튼만)."""
    url = analysis_chart_go_url(stock_code)
    if not url:
        return None
    return {"inline_keyboard": [[{"text": label, "url": url}]]}
