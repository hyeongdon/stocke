import os
from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, RedirectResponse
from core.config import Config
from utils.datetime_kst import kst_now_iso
from utils.web_auth import session_username
from core.app_context import static_dir

router = APIRouter()


@router.get("/favicon.ico", include_in_schema=False)
async def favicon_ico():
    """브라우저 기본 favicon 요청."""
    return RedirectResponse(url="/static/favicon.svg")


@router.get("/health")
async def health_check():
    """서버 생존 확인 — 키움 API 호출 없이 즉시 응답."""
    return {"ok": True, "ts": kst_now_iso()}


@router.get("/go/chart")
async def go_chart_page():
    """텔레그램용 차트 바로가기 — 로그인 없이 Chrome/외부 브라우저 유도."""
    return FileResponse(os.path.join(static_dir, "go_chart.html"))


@router.get("/")
async def root(request: Request):
    """메인 — 미로그인 시 로그인, 로그인 시 자동매매 대시보드."""
    if Config.AUTH_ENABLED and not session_username(request.session):
        return RedirectResponse(url="/login")
    return RedirectResponse(url="/dashboard")

@router.get("/status")
async def status_page():
    """서버 상태 페이지로 리다이렉트"""
    return RedirectResponse(url="/static/server_status.html")

@router.get("/dashboard")
async def dashboard_page():
    """통합 대시보드 페이지로 리다이렉트"""
    return RedirectResponse(url="/static/dashboard.html")

@router.get("/glossary")
async def glossary_page():
    """용어정리 페이지"""
    return RedirectResponse(url="/static/glossary.html")

@router.get("/analysis")
async def analysis_page(request: Request):
    """기본적분석 마트 조회 페이지"""
    qs = request.url.query
    dest = f"/static/analysis.html?{qs}" if qs else "/static/analysis.html"
    return RedirectResponse(url=dest)

@router.get("/theme-map")
async def theme_map_page():
    """분석 페이지의 테마 탭."""
    return RedirectResponse(url="/static/analysis.html?view=theme")

@router.get("/indicators")
async def indicators_page():
    """분석 페이지의 지표 탭."""
    return RedirectResponse(url="/static/analysis.html?view=indicators")

@router.get("/chart-orderbook")
async def chart_orderbook_page(request: Request):
    """분석 페이지의 차트/호가 탭."""
    qs = request.url.query
    base = "/static/analysis.html?view=chart"
    return RedirectResponse(url=f"{base}&{qs}" if qs else base)

@router.get("/verify")
async def verify_page(request: Request):
    """자동매매 검증 페이지"""
    qs = request.url.query
    dest = f"/static/verify.html?{qs}" if qs else "/static/verify.html"
    return RedirectResponse(url=dest)

@router.get("/exit-replay")
async def exit_replay_page():
    """단일 종목 청산 규칙 역사 시뮬레이션 페이지"""
    return RedirectResponse(url="/static/exit_replay.html")

@router.get("/ladder")
async def ladder_page(request: Request):
    """RSI 저점 매수사다리(-5%) 감시 페이지"""
    qs = request.url.query
    return RedirectResponse(url="/static/ladder.html" + (f"?{qs}" if qs else ""))

@router.get("/sell-ladder")
async def sell_ladder_page(request: Request):
    """매도사다리(가격 도달·이평 이탈) 설정 페이지"""
    qs = request.url.query
    return RedirectResponse(url="/static/sell_ladder.html" + (f"?{qs}" if qs else ""))

@router.get("/api-explorer")
async def api_explorer_page():
    """엔드포인트 목록·호출 확인 페이지"""
    return RedirectResponse(url="/static/api_explorer.html")
