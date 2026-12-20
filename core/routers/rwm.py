import logging
from fastapi import APIRouter, HTTPException
from typing import Any, Dict, List
from datetime import datetime
from core.models import Position, get_auto_trade_settings_row, get_db
from pydantic import BaseModel
from api.kiwoom_api import KiwoomAPI
from core.config import get_account_mode
from utils.auto_trade_activity_log import log_activity

logger = logging.getLogger(__name__)
router = APIRouter()


class RwmManualRequest(BaseModel):
    action: str  # add | remove
    code: str


def _rwm_holdings_payload() -> List[Dict[str, Any]]:
    from utils.position_peak_since_buy import buy_time_utc_naive_to_kst
    from utils.rwm_bowl import REASON_KO, get_state_store

    store = get_state_store()
    out: List[Dict[str, Any]] = []
    mode = get_account_mode()
    for db in get_db():
        rows = (
            db.query(Position)
            .filter(Position.status == "HOLDING", Position.strategy_key == "rwm_bowl")
            .all()
        )
        for pos in rows:
            if getattr(pos, "account_mode", None) not in (None, mode):
                continue
            bt = buy_time_utc_naive_to_kst(pos.buy_time)
            pending = store.pending_exit(int(pos.id)) or {}
            hmode = (store.data.get("hold_mode") or {}).get(str(pos.id)) or {}
            out.append({
                "position_id": pos.id,
                "stock_code": pos.stock_code,
                "stock_name": pos.stock_name,
                "buy_price": pos.buy_price,
                "buy_quantity": pos.buy_quantity,
                "buy_date": bt.date().isoformat() if bt else None,
                "current_price": pos.current_price,
                "profit_loss_rate": pos.current_profit_loss_rate,
                "hard_price": pos.stop_loss_price,
                "pending_exit": pending.get("reason"),
                "pending_exit_ko": REASON_KO.get(pending.get("reason") or "", ""),
                "pending_exec_from": pending.get("exec_from"),
                "pending_intraday": bool(pending.get("intraday")),
                "surge_date": hmode.get("surge_date"),
                "exit_ma_n": hmode.get("exit_ma_n"),
                "exit_ma": hmode.get("exit_ma"),
            })
        break
    return out


def _rwm_today_preview(store) -> Dict[str, Any]:
    """오늘 장중 신호 예상 (날짜 지난 결과는 숨김)."""
    from utils.datetime_kst import now_kst

    pv = store.data.get("preview") or {}
    if pv.get("date") != now_kst().date().isoformat():
        return {}
    return {k: pv.get(k) for k in ("date", "slot", "at", "rows")}


@router.get("/rwm/candidates")
async def get_rwm_candidates():
    """RWM 밥그릇 — 감시(눌림 대기)·M 대기·바닥 후보 풀·보유·수동 종목 현황 (장후 배치 결과)."""
    try:
        from utils.rwm_bowl import REASON_KO, get_state_store, params_from_settings, parse_code_list

        settings = None
        for db in get_db():
            settings = get_auto_trade_settings_row(db)
            break
        p = params_from_settings(settings)
        store = get_state_store()
        store.load()
        watch = sorted(
            store.watch_rows().values(),
            key=lambda w: (str(w.get("valid_date") or ""), str(w.get("code") or "")),
            reverse=True,
        )
        watch_out = []
        for w in watch:
            sig = w.get("sig") or {}
            watch_out.append({
                **{k: v for k, v in w.items() if k != "sig"},
                "m_type": sig.get("m_type"),
                "macd_gc_date": sig.get("macd_gc_date"),
                "gap_pct": sig.get("gap_pct"),
                "ma60_slope_pct": sig.get("ma60_slope_pct"),
                "r_week_rsi": sig.get("r_week_rsi"),
                "rsi_d_at_r": sig.get("rsi_d_at_r"),
                "w_date": sig.get("w_date"),
                "w_count": sig.get("w_count"),
                "tv_ratio_5_60": sig.get("tv_ratio_5_60"),
                "reason_ko": REASON_KO.get(str(w.get("reason") or ""), w.get("reason")),
            })
        report = store.data.get("manual_report") or {}
        report_by_code = {r.get("code"): r for r in report.get("rows") or []}
        names = store.data.get("names") or {}
        manual = []
        for code in parse_code_list(getattr(settings, "rwm_manual_codes", None)):
            r = report_by_code.get(code) or {}
            manual.append({
                "code": code,
                "name": r.get("name") or names.get(code) or "",
                "reason": r.get("reason"),
                "reason_ko": r.get("reason_ko"),
                "line": r.get("line"),
                "ok": r.get("ok"),
                "bars": r.get("bars"),
                "checks": r.get("checks") or {},
                "gap_pct": r.get("gap_pct"),
                "rsi_w_min": r.get("rsi_w_min"),
                "judged_date": report.get("date") if r else None,
            })
        pool = sorted(
            (
                {
                    "code": code,
                    **{k: v for k, v in row.items() if k != "checks"},
                    **(row.get("checks") or {}),
                    "reason_ko": REASON_KO.get(str(row.get("reason") or ""), row.get("reason")),
                }
                for code, row in (store.data.get("r_pool") or {}).items()
            ),
            key=lambda r: (str(r.get("first_seen") or ""), r["code"]),
            reverse=True,
        )
        return {
            "enabled": bool(getattr(settings, "use_rwm_bowl", False)) if settings else False,
            "auto_trade_on": bool(getattr(settings, "is_enabled", False)) if settings else False,
            "condition_names": p.get("rwm_condition_names"),
            "pb_window": f"{p['pb_start']}~{p['pb_end']}",
            "max_manual_codes": int(p["max_manual_codes"]),
            "bowl_lookback": int(p["bowl_lookback"]),
            "max_new_per_day": int(p["max_new_per_day"]),
            "rsi_os_weekly": p["rsi_os_weekly"],
            "rsi_os_daily": p["rsi_os_daily"],
            "w_os": p["w_os"],
            "macd_fresh_days": int(p["macd_fresh_days"]),
            "liquidity_days": int(p["liquidity_days"]),
            "min_trading_value": int(p["min_trading_value"]),
            "preview": _rwm_today_preview(store),
            "surge_day_pct": p["surge_day_pct"],
            "surge_exit_hm": p["surge_exit_hm"],
            "reason_labels": REASON_KO,
            "last_batch": store.data.get("last_batch") or {},
            "watch": watch_out,
            "near": store.data.get("near") or [],
            "manual": manual,
            "pool": pool,
            "holdings": _rwm_holdings_payload(),
        }
    except Exception as e:
        logger.error(f"RWM 후보 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="RWM 후보 조회 실패")


@router.post("/rwm/manual")
async def update_rwm_manual(req: RwmManualRequest):
    """RWM 전용 수동 종목 추가/삭제 (rwm_manual_codes). 판정은 다음 장후 배치부터."""
    from managers.rwm_bowl_scheduler import rwm_bowl_scheduler
    from utils.rwm_bowl import DEFAULT_PARAMS as RWM_P, normalize_code, parse_code_list

    action = (req.action or "").strip().lower()
    code = normalize_code(req.code)
    if action not in ("add", "remove"):
        raise HTTPException(status_code=400, detail="action 은 add 또는 remove")
    if not code:
        raise HTTPException(status_code=400, detail="종목코드 형식 오류 (6자리)")
    name = ""
    if action == "add":
        name = await rwm_bowl_scheduler.resolve_name(code)
        if not name:
            raise HTTPException(status_code=400, detail=f"{code}: 종목명 조회 실패 — 코드를 확인하세요")
        if not KiwoomAPI._is_screener_stock(name, KiwoomAPI.classify_product_type(name)):
            raise HTTPException(
                status_code=400,
                detail=f"{name}({code}) 은 제외 종목입니다 (ETF·ETN·스팩·우선주·정리매매 등)",
            )
    for db in get_db():
        settings = get_auto_trade_settings_row(db)
        if not settings:
            raise HTTPException(status_code=400, detail="자동매매 설정 없음")
        codes = parse_code_list(getattr(settings, "rwm_manual_codes", None))
        cap = int(RWM_P.get("max_manual_codes") or 50)
        if action == "add":
            if code in codes:
                return {"codes": codes, "message": f"{name}({code}) 이미 등록됨"}
            if len(codes) >= cap:
                raise HTTPException(status_code=400, detail=f"RWM 수동 종목은 최대 {cap}개입니다")
            codes.append(code)
            msg = f"{name}({code}) 추가 — 다음 장후 배치(15:40)부터 판정"
        else:
            codes = [c for c in codes if c != code]
            msg = f"{code} 삭제"
        settings.rwm_manual_codes = ",".join(codes) or None
        settings.updated_at = datetime.utcnow()
        db.commit()
        log_activity("SYSTEM", f"RWM 수동 종목 {msg}", "info", stock_code=code)
        return {"codes": codes, "message": msg}
    raise HTTPException(status_code=500, detail="DB 없음")


@router.post("/rwm/batch/run")
async def run_rwm_batch():
    """RWM 장후 배치 수동 실행 (확정 일봉 기준 — 장중이면 전 거래일 기준)."""
    from managers.rwm_bowl_scheduler import rwm_bowl_scheduler

    result = await rwm_bowl_scheduler.run_batch(trigger="manual")
    if not result.get("ok"):
        raise HTTPException(status_code=409, detail=result.get("message") or "배치 실패")
    return result


# ───────────────────────── RSI 저점 매수사다리 (-5% 사다리) ─────────────────────────
