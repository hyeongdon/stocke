from fastapi import APIRouter, HTTPException
from typing import Any, Dict, List, Optional
from pydantic import BaseModel
from managers.rsi_ladder_scheduler import rsi_ladder_scheduler
from utils.auto_trade_activity_log import log_activity

router = APIRouter()


class LadderPlanRequest(BaseModel):
    code: str
    name: Optional[str] = ""
    budget: int
    memo: Optional[str] = ""
    buy_now: bool = False
    profile: Dict[str, Any] = {}


class LadderUpdateRequest(BaseModel):
    budget: Optional[int] = None
    memo: Optional[str] = None
    name: Optional[str] = None
    profile: Optional[Dict[str, Any]] = None


class LadderToggleRequest(BaseModel):
    enabled: bool


class LadderSellRequest(BaseModel):
    mode: str = "half"


class LadderDecideRequest(BaseModel):
    action: str


class LadderSellLadderRequest(BaseModel):
    enabled: bool = True
    arm_pct: float = 0
    stop_loss_price: int = 0
    levels: List[Dict[str, Any]] = []


def _ladder_call(fn, *args, **kwargs):
    from managers.rsi_ladder_scheduler import LadderError

    try:
        return fn(*args, **kwargs)
    except LadderError as e:
        raise HTTPException(status_code=400, detail=str(e))


async def _ladder_acall(coro):
    from managers.rsi_ladder_scheduler import LadderError

    try:
        return await coro
    except LadderError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/api/ladder/state")
async def ladder_state(force: bool = False, plan_id: Optional[str] = None):
    """매수사다리 전체 상태 (계획 + 지표 스냅샷 + 이벤트)."""
    from utils.rsi_ladder import get_ladder_store

    if get_ladder_store().verify_disk_state():
        raise HTTPException(
            status_code=409,
            detail="매수사다리 상태 파일이 실행 중 변경되어 안전을 위해 화면·자동 감시를 중지했습니다. 감사 로그를 확인하세요.",
        )
    holdings = rsi_ladder_scheduler.reconcile()
    return await rsi_ladder_scheduler.state(force=force, plan_id=plan_id, holdings=holdings)


@router.post("/api/ladder/enabled")
async def ladder_toggle(req: LadderToggleRequest):
    on = rsi_ladder_scheduler.set_enabled(req.enabled)
    log_activity("SYSTEM", f"매수사다리 자동 감시 {'ON' if on else 'OFF'}", "info")
    return {"enabled": on}


@router.get("/api/ladder/preview")
async def ladder_preview_api(price: int, budget: int, step_pct: float = 5.0, max_steps: int = 10,
                             alloc_mode: str = "equal", alloc_ratio: float = 1.2,
                             first_boost: bool = False, first_boost_pct: float = 20.0):
    from utils.rsi_ladder import ladder_preview

    if price <= 0 or budget <= 0:
        raise HTTPException(status_code=400, detail="가격·예산을 입력하세요")
    mode = alloc_mode if alloc_mode in ("equal", "grow", "shrink") else "equal"
    return {"rows": ladder_preview(
        price, budget, step_pct, max(1, min(20, max_steps)), mode, alloc_ratio,
        first_boost, first_boost_pct,
    )}


@router.get("/api/ladder/quote/{code}")
async def ladder_quote(code: str):
    """새 계획 입력용 — 종목명·현재가·진입 조건 미리보기."""
    from utils.rwm_bowl import normalize_code

    c = normalize_code(code)
    if not c:
        raise HTTPException(status_code=400, detail="종목코드 형식 오류 (6자리)")
    name = await rsi_ladder_scheduler.resolve_name(c)
    probe = {"id": "_probe", "code": c, "status": "RSI_WAIT", "profile": {}}
    market = await rsi_ladder_scheduler._market_view(probe)
    return {"code": c, "name": name, "price": market.get("price"), "entry": market.get("entry"),
            "error": market.get("error")}


_stock_dir_cache: Dict[str, Any] = {"date": None, "rows": []}


def _stock_directory() -> List[Dict[str, Any]]:
    """최신 기본적분석 스냅샷 기준 전 종목 (코드·이름·시장·시총), 일자별 캐시."""
    from sqlalchemy import func
    from core.models import FundamentalSnapshot, get_db

    for db in get_db():
        latest = db.query(func.max(FundamentalSnapshot.as_of_date)).scalar()
        if latest is None:
            return []
        if _stock_dir_cache["date"] == latest:
            return _stock_dir_cache["rows"]
        rows = (
            db.query(FundamentalSnapshot.stock_code, FundamentalSnapshot.stock_name,
                     FundamentalSnapshot.market, FundamentalSnapshot.market_cap)
            .filter(FundamentalSnapshot.as_of_date == latest)
            .all()
        )
        out = [
            {"code": str(r[0]).strip(), "name": str(r[1] or "").strip(), "market": r[2] or "",
             "market_cap": r[3] or 0.0, "_key": str(r[1] or "").replace(" ", "").lower()}
            for r in rows if r[0]
        ]
        out.sort(key=lambda x: -x["market_cap"])
        _stock_dir_cache.update(date=latest, rows=out)
        return out
    return []


@router.get("/api/ladder/search")
async def ladder_search(q: str = "", limit: int = 15):
    """새 계획 입력용 — 종목명/코드 검색 (정확 > 앞부분 > 포함, 같은 순위는 시총순)."""
    key = (q or "").replace(" ", "").lower()
    if not key:
        return {"items": []}
    limit = max(1, min(int(limit or 15), 50))
    ranked = []
    for r in _stock_directory():
        if r["code"].startswith(key):
            rank = 0 if r["code"] == key else 1
        elif key in r["_key"]:
            rank = 0 if r["_key"] == key else (1 if r["_key"].startswith(key) else 2)
        else:
            continue
        ranked.append((rank, r))
    ranked.sort(key=lambda t: t[0])
    return {"items": [{k: v for k, v in r.items() if k != "_key"} for _, r in ranked[:limit]]}


@router.post("/api/ladder/plans")
async def ladder_create(req: LadderPlanRequest):
    res = await _ladder_acall(rsi_ladder_scheduler.create_plan(
        code=req.code, name=(req.name or "").strip(), budget=req.budget, profile=req.profile,
        memo=req.memo or "", buy_now=req.buy_now,
    ))
    log_activity("SYSTEM", f"매수사다리 계획 생성 {res['plan']['name']}({res['plan']['code']})", "info",
                 stock_code=res["plan"]["code"])
    return res


@router.patch("/api/ladder/plans/{plan_id}")
async def ladder_update(plan_id: str, req: LadderUpdateRequest):
    plan = _ladder_call(rsi_ladder_scheduler.update_plan, plan_id,
                        budget=req.budget, memo=req.memo, profile=req.profile, name=req.name)
    log_activity("SYSTEM", f"매수사다리 설정 변경 {plan['name']}({plan['code']})", "info",
                 stock_code=plan["code"])
    return plan


@router.delete("/api/ladder/plans/{plan_id}")
async def ladder_delete(plan_id: str):
    _ladder_call(rsi_ladder_scheduler.delete, plan_id)
    return {"ok": True}


@router.post("/api/ladder/plans/{plan_id}/sell-decide")
async def ladder_sell_decide(plan_id: str, req: LadderDecideRequest):
    """익절 유예 중 바로 익절(go) 또는 이번 익절 취소(cancel)."""
    return _ladder_call(rsi_ladder_scheduler.decide_sell, plan_id, req.action)


@router.put("/api/ladder/plans/{plan_id}/sell-ladder")
async def ladder_set_sell_ladder(plan_id: str, req: LadderSellLadderRequest):
    """매도사다리(가격 도달 / 이평선 이탈) 등록·해제."""
    plan = _ladder_call(rsi_ladder_scheduler.set_sell_ladder, plan_id, req.model_dump())
    log_activity("SYSTEM", f"매도사다리 {'등록' if plan['sell_ladder']['enabled'] else '해제'} "
                 f"{plan.get('name')}({plan['code']})", "info", stock_code=plan["code"])
    return {"plan_id": plan_id, "sell_ladder": plan["sell_ladder"]}


@router.post("/api/ladder/plans/{plan_id}/{action}")
async def ladder_action(plan_id: str, action: str, req: Optional[LadderSellRequest] = None):
    if action == "pause":
        return _ladder_call(rsi_ladder_scheduler.pause, plan_id)
    if action == "resume":
        return _ladder_call(rsi_ladder_scheduler.resume, plan_id)
    if action in ("clear-buy-block", "clear_buy_block"):
        return _ladder_call(rsi_ladder_scheduler.clear_buy_block, plan_id)
    if action == "finish":
        return _ladder_call(rsi_ladder_scheduler.finish, plan_id)
    if action == "buy":
        return await _ladder_acall(rsi_ladder_scheduler.manual_buy(plan_id))
    if action == "sell":
        return await _ladder_acall(rsi_ladder_scheduler.manual_sell(plan_id, (req.mode if req else "half")))
    raise HTTPException(status_code=404, detail="알 수 없는 동작")


@router.post("/api/ladder/judge")
async def ladder_judge(dry_run: bool = True):
    """15:05 판정 수동 실행. dry_run=true(기본)는 결과만 보고 주문·기록 없음."""
    from utils.market_hours import is_krx_session

    if not dry_run and not is_krx_session():
        raise HTTPException(status_code=400, detail="실제 판정은 정규장에만 실행할 수 있습니다 (미리보기는 가능)")
    return await rsi_ladder_scheduler.run_judge(trigger="manual", dry_run=dry_run)
