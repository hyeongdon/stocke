import logging
import asyncio
import time
from fastapi import APIRouter, HTTPException
from core.models import AccountBalanceSnapshot, Position, get_auto_trade_settings_row, get_db
from core.app_context import config, kiwoom_api

logger = logging.getLogger(__name__)
router = APIRouter()


def _balance_int(v) -> int:
    from api.kiwoom_api import _parse_kiwoom_int
    return _parse_kiwoom_int(v)


def _active_holdings(holdings) -> list:
    """수량>0인 보유 종목만."""
    out = []
    for h in holdings or []:
        if not isinstance(h, dict):
            continue
        qty = _balance_int(h.get("qty") or h.get("rmnd_qty"))
        if qty > 0:
            out.append(h)
    return out


def resolve_balance_stock_eval(stock_eval_api: int, holdings) -> tuple:
    """주식 평가합 — 보유 종목 합산 우선. 보유 0이면 API tot_est_amt 무시.

    Returns: (stock_eval, stock_eval_sum, holding_count, stale_api_stock_eval)
    """
    active = _active_holdings(holdings)
    stock_eval_sum = sum(_balance_int(h.get("evlt_amt")) for h in active)
    count = len(active)
    if count == 0:
        stale = stock_eval_api if stock_eval_api > 0 else 0
        return 0, 0, 0, stale
    if stock_eval_sum > 0:
        return stock_eval_sum, stock_eval_sum, count, 0
    if stock_eval_api > 0:
        return stock_eval_api, stock_eval_sum, count, 0
    return 0, stock_eval_sum, count, 0


def enrich_balance_cash_reserve(balance_data: dict) -> dict:
    """계좌 잔고 응답에 현금 보유·매수 가능·자금 내역 분해 필드를 추가."""
    from utils.auto_trade_engine import compute_investable_cash, cash_reserve_pct

    entr = _balance_int(balance_data.get("entr"))
    d2 = _balance_int(balance_data.get("d2_entra"))
    stock_eval_api = _balance_int(balance_data.get("tot_est_amt"))
    aset_evlt = _balance_int(balance_data.get("aset_evlt_amt"))
    total_asset = _balance_int(balance_data.get("prsm_dpst_aset_amt"))
    if total_asset <= 0:
        total_asset = aset_evlt

    holdings = balance_data.get("stk_acnt_evlt_prst") or []
    stock_eval, stock_eval_sum, holding_count, stale_api_stock = resolve_balance_stock_eval(
        stock_eval_api, holdings,
    )

    settings = None
    cash_snapshot = None
    holding_invested = 0  # HOLDING 포지션 투자금 합산 (entr T+2 지연 보정용)
    for db in get_db():
        settings = get_auto_trade_settings_row(db)
        snap = (
            db.query(AccountBalanceSnapshot)
            .order_by(AccountBalanceSnapshot.as_of_date.desc())
            .first()
        )
        if snap:
            cash_snapshot = {
                "date": snap.as_of_date.isoformat(),
                "deposit_d0": int(snap.deposit_d0 or 0),
                "deposit_d2": int(snap.deposit_d2 or 0),
                "settlement_gap": int(snap.settlement_gap or 0),
                "synced_at": snap.synced_at.isoformat() if snap.synced_at else None,
            }
        # 키움 entr(주문가능금액)은 당일 체결을 T+2 기준으로 지연 반영하므로
        # 현재 HOLDING 중인 포지션의 실제 투자금을 차감하여 investable_cash를 보정한다
        holding_rows = db.query(Position.actual_buy_amount).filter(
            Position.status == "HOLDING"
        ).all()
        holding_invested = sum(r[0] or 0 for r in holding_rows)
        break
    # entr에서 이미 투자된 금액을 차감한 실질 주문가능금액
    entr_adjusted = max(0, entr - holding_invested)
    if holding_invested > 0:
        logger.info(
            f"💰 [BALANCE] entr 보정: {entr:,}원 - HOLDING투자금 {holding_invested:,}원"
            f" = 실질가용 {entr_adjusted:,}원"
        )
    pct = cash_reserve_pct(settings) if settings else 10.0
    investable_raw, reserve = compute_investable_cash(entr_adjusted, settings)
    investable = investable_raw
    d2_cap_applied = False
    if d2 <= 0:
        investable = 0
    elif investable_raw > d2:
        investable = d2
        d2_cap_applied = True

    # T+2 정산 지연 보정: entr에 당일 매수대금이 미반영된 경우 이중 계산 방지.
    # holding_invested만큼 차감된 entr_adjusted를 사용하면
    # computed_total ≈ prsm_dpst_aset_amt (total_asset) 에 수렴한다.
    computed_total = entr_adjusted + stock_eval
    total_gap = total_asset - computed_total if total_asset > 0 else 0
    if holding_count == 0:
        effective_total = entr
        total_stale = total_asset > entr + 1
    else:
        effective_total = total_asset if total_asset > 0 else computed_total
        total_stale = total_asset > 0 and abs(total_gap) > 1

    balance_data["cash_reserve_pct"] = pct
    balance_data["cash_reserve"] = reserve
    balance_data["investable_cash"] = investable
    balance_data["balance_breakdown"] = {
        "deposit": entr,
        "deposit_adjusted": entr_adjusted,
        "holding_invested": holding_invested,
        "d2_deposit": d2,
        "stock_eval_api": stock_eval_api,
        "stock_eval_holdings_sum": stock_eval_sum,
        "stock_eval": stock_eval,
        "stale_api_stock_eval": stale_api_stock,
        "holding_count": holding_count,
        "deposit_asset_eval": aset_evlt,
        "total_asset": total_asset,
        "effective_total_asset": effective_total,
        "total_asset_stale": total_stale,
        "cash_reserve_pct": pct,
        "cash_reserve": reserve,
        "investable_cash": investable,
        "investable_before_d2_cap": investable_raw,
        "d2_cap_applied": d2_cap_applied,
        "computed_deposit_plus_stock": computed_total,
        "total_asset_gap": total_gap,
        "db_cash_snapshot": cash_snapshot,
    }
    return balance_data


# 계좌 잔고 단기 캐시 (대시보드 자동갱신·API 제한 완화)
_balance_cache: dict = {"at": 0.0, "data": None}
BALANCE_CACHE_SEC = 60
BALANCE_STALE_MAX_SEC = 300


def _is_usable_balance_cache(data: dict | None) -> bool:
    return bool(data and data.get("_api_connected"))


def _return_stale_balance(cached: dict, reason: str = "") -> dict:
    stale = dict(cached)
    stale["_cached"] = True
    stale["_stale"] = True
    if reason:
        stale["_refresh_note"] = reason
    logger.debug(f"🌐 [API] 계좌 조회 — 캐시 데이터 사용 ({reason})")
    return enrich_balance_cash_reserve(stale)


def _empty_balance_error(account_number: str, account_type: str, err: str = "") -> dict:
    return {
        "acnt_nm": "",
        "brch_nm": "",
        "acnt_no": account_number,
        "acnt_type": account_type,
        "entr": "0",
        "d2_entra": "0",
        "tot_est_amt": "0",
        "aset_evlt_amt": "0",
        "tot_pur_amt": "0",
        "prsm_dpst_aset_amt": "0",
        "tot_grnt_sella": "0",
        "tdy_lspft_amt": "0",
        "invt_bsamt": "0",
        "lspft_amt": "0",
        "tdy_lspft": "0",
        "lspft2": "0",
        "lspft": "0",
        "tdy_lspft_rt": "0.00",
        "lspft_ratio": "0.00",
        "lspft_rt": "0.00",
        "_data_source": "API_ERROR",
        "_api_connected": False,
        "_token_valid": False,
        "_account_type": account_type,
        "_error_detail": err,
    }

@router.get("/account/balance")
async def get_account_balance():
    """계좌 잔고 정보 조회 - 키움 API kt00004 스펙 기반"""
    try:
        now = time.monotonic()
        cached = _balance_cache.get("data")
        cache_age = now - _balance_cache.get("at", 0)
        if cached and cache_age < BALANCE_CACHE_SEC:
            return cached

        from utils.api_traffic_guard import should_defer_dashboard_live
        if should_defer_dashboard_live() and cached:
            return cached

        # 모의투자 계좌 사용 여부 확인
        use_mock_account = config.KIWOOM_USE_MOCK_ACCOUNT
        account_number = config.KIWOOM_MOCK_ACCOUNT_NUMBER if use_mock_account else config.KIWOOM_ACCOUNT_NUMBER
        account_type = "모의투자" if use_mock_account else "실계좌"
        
        logger.info(f"🌐 [API] 계좌 설정 - 타입: {account_type}, 번호: {account_number}")
        logger.info(f"🌐 [API] 계좌 정보 조회 - {account_type} 계좌: {account_number}")
        
        token_valid = bool(kiwoom_api.token_manager.get_valid_token())
        logger.info(f"🌐 [API] REST API 토큰 유효성: {token_valid}")
        
        if not token_valid:
            if _is_usable_balance_cache(cached) and cache_age < BALANCE_STALE_MAX_SEC:
                return _return_stale_balance(cached, "토큰 만료")
            logger.info("🌐 [API] 키움 API 토큰이 유효하지 않습니다.")
            balance_data = _empty_balance_error(account_number, account_type, "토큰 없음")
        else:
            logger.info(f"🌐 [API] 키움 REST API에서 {account_type} 계좌 정보 조회 중...")
            try:
                balance_data = await asyncio.wait_for(
                    kiwoom_api.get_account_balance(account_number),
                    timeout=15.0,
                )
            except asyncio.TimeoutError:
                if _is_usable_balance_cache(cached) and cache_age < BALANCE_STALE_MAX_SEC:
                    return _return_stale_balance(cached, "조회 타임아웃")
                logger.warning("🌐 [API] 키움 계좌 조회 타임아웃 (15초)")
                balance_data = _empty_balance_error(account_number, account_type, "타임아웃")
            
            if balance_data and balance_data.get("_cached"):
                balance_data.setdefault("_data_source", "CACHE")
                balance_data["_api_connected"] = True
                balance_data["_token_valid"] = True
                balance_data["_account_type"] = account_type
                balance_data["acnt_no"] = account_number
                logger.debug(f"🌐 [API] {account_type} 계좌 정보 — 캐시 데이터 사용")
            elif not balance_data or balance_data.get("_error"):
                err = (balance_data or {}).get("_error_msg") or (balance_data or {}).get("_error") or "키움 API 응답 없음"
                if _is_usable_balance_cache(cached) and cache_age < BALANCE_STALE_MAX_SEC:
                    return _return_stale_balance(cached, err)
                logger.warning(f"🌐 [API] 계좌 조회 실패 — {err}")
                balance_data = _empty_balance_error(account_number, account_type, err)
            else:
                balance_data["_data_source"] = "REAL_API"
                balance_data["_api_connected"] = True
                balance_data["_token_valid"] = True
                balance_data["_account_type"] = account_type
                balance_data["acnt_no"] = account_number
                logger.info(f"🌐 [API] 키움 REST API {account_type} 계좌 정보 조회 성공")
        
        logger.info(f"{account_type} 계좌 잔고 정보 조회 완료")
        result = enrich_balance_cash_reserve(balance_data)
        if result.get("_api_connected"):
            _balance_cache["at"] = time.monotonic()
            _balance_cache["data"] = result
        return result
        
    except Exception as e:
        logger.error(f"계좌 잔고 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="계좌 잔고 조회 중 오류가 발생했습니다.")

@router.get("/account/overseas")
async def get_account_overseas():
    """해외(미국) 계좌 상세 조회 — ust21070 잔고 + ust21160 예수금. 조회 전용."""
    try:
        use_mock_account = config.KIWOOM_USE_MOCK_ACCOUNT
        account_type = "모의투자" if use_mock_account else "실계좌"
        token_valid = bool(kiwoom_api.token_manager.get_valid_token())
        if not token_valid:
            return {
                "market": "US",
                "market_label": "해외(미국)",
                "holdings": [],
                "deposit": {"usd_deposit": 0.0},
                "summary": {
                    "holding_count": 0,
                    "qty_sum": 0.0,
                    "eval_sum": 0.0,
                    "buy_sum": 0.0,
                    "pl_sum": 0.0,
                    "pl_rate": 0.0,
                    "usd_deposit": 0.0,
                    "currency_hint": "USD",
                },
                "_account_type": account_type,
                "_api_connected": False,
                "_token_valid": False,
                "_data_source": "API_ERROR",
                "_error": "no_token",
                "_error_msg": "토큰 없음",
            }

        result = await asyncio.wait_for(
            kiwoom_api.get_us_account_overview(max_wait=15.0),
            timeout=20.0,
        )
        if not isinstance(result, dict):
            result = {"_error": "bad_response", "_error_msg": "응답 형식 오류"}
        result.setdefault("_account_type", account_type)
        result.setdefault("market", "US")
        result.setdefault("market_label", "해외(미국)")
        return result
    except asyncio.TimeoutError:
        logger.warning("🌐 [API] 해외(미국) 계좌 조회 타임아웃")
        return {
            "market": "US",
            "market_label": "해외(미국)",
            "holdings": [],
            "deposit": {"usd_deposit": 0.0},
            "summary": {
                "holding_count": 0,
                "qty_sum": 0.0,
                "eval_sum": 0.0,
                "buy_sum": 0.0,
                "pl_sum": 0.0,
                "pl_rate": 0.0,
                "usd_deposit": 0.0,
                "currency_hint": "USD",
            },
            "_account_type": "모의투자" if config.KIWOOM_USE_MOCK_ACCOUNT else "실계좌",
            "_api_connected": False,
            "_token_valid": True,
            "_data_source": "API_ERROR",
            "_error": "timeout",
            "_error_msg": "해외 계좌 조회 타임아웃",
        }
    except Exception as e:
        logger.error(f"해외(미국) 계좌 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="해외 계좌 조회 중 오류가 발생했습니다.")


@router.get("/account/holdings")
async def get_account_holdings():
    """보유종목 정보 조회 - 키움 API kt00004 스펙 기반"""
    try:
        # 모의투자 계좌 사용 여부 확인
        use_mock_account = config.KIWOOM_USE_MOCK_ACCOUNT
        account_number = config.KIWOOM_MOCK_ACCOUNT_NUMBER if use_mock_account else config.KIWOOM_ACCOUNT_NUMBER
        account_type = "모의투자" if use_mock_account else "실계좌"
        
        logger.info(f"🌐 [API] 계좌 설정 - 타입: {account_type}, 번호: {account_number}")
        logger.info(f"🌐 [API] 보유종목 조회 - {account_type} 계좌: {account_number}")
        
        # 키움 API 토큰 유효성 확인 (REST API는 WebSocket과 독립적)
        token_valid = bool(kiwoom_api.token_manager.get_valid_token())
        logger.info(f"🌐 [API] REST API 토큰 유효성: {token_valid}")
        
        if not token_valid:
            logger.warning("🌐 [API] 키움 API 토큰이 유효하지 않습니다. 빈 데이터를 반환합니다.")
            # API 연결 실패 시 빈 데이터 반환
            holdings_data = {
                "acnt_no": account_number,
                "acnt_type": account_type,
                "stk_acnt_evlt_prst": [],
                "_data_source": "API_ERROR",
                "_api_connected": False,
                "_token_valid": False,
                "_account_type": account_type
            }
        else:
            # 실제 키움 API에서 보유종목 조회 (모의투자 계좌 사용)
            logger.info(f"🌐 [API] 키움 REST API에서 {account_type} 보유종목 조회 중...")
            balance_data = await kiwoom_api.get_account_balance(account_number)
            
            if balance_data and 'stk_acnt_evlt_prst' in balance_data:
                holdings_data = {
                    "acnt_no": account_number,
                    "acnt_type": account_type,
                    "stk_acnt_evlt_prst": balance_data['stk_acnt_evlt_prst']
                }
                logger.info(f"🌐 [API] 실제 {account_type} 보유종목 {len(holdings_data['stk_acnt_evlt_prst'])}건 조회 성공")
            else:
                logger.warning("🌐 [API] 보유종목 데이터가 없습니다. 빈 목록을 반환합니다.")
                holdings_data = {
                    "acnt_no": account_number,
                    "acnt_type": account_type,
                    "stk_acnt_evlt_prst": []
                }
        
        logger.info(f"{account_type} 보유종목 {len(holdings_data['stk_acnt_evlt_prst'])}건 조회 완료")
        return holdings_data
        
    except Exception as e:
        logger.error(f"보유종목 조회 오류: {e}")
        return {
            "error": str(e),
            "acnt_no": config.KIWOOM_MOCK_ACCOUNT_NUMBER if config.KIWOOM_USE_MOCK_ACCOUNT else config.KIWOOM_ACCOUNT_NUMBER,
            "acnt_type": "모의투자" if config.KIWOOM_USE_MOCK_ACCOUNT else "실계좌",
            "stk_acnt_evlt_prst": []
        }
@router.get("/account/profit")
async def get_account_profit(limit: int = 200, stex_tp: str = "0"):
    """보유종목 수익현황(ka10085)"""
    try:
        token_valid = bool(kiwoom_api.token_manager.get_valid_token())
        logger.info(f"🌐 [API] REST API 토큰 유효성: {token_valid}")

        if not token_valid:
            logger.warning("🌐 [API] 토큰 없음 - 빈 데이터 반환")
            return {
                "positions": [],
                "_data_source": "API_ERROR",
                "_api_connected": False,
                "_token_valid": False
            }

        result = await kiwoom_api.get_account_profit(stex_tp=stex_tp, limit=limit)
        logger.info(f"보유종목 수익현황 {len(result.get('positions', []))}건")
        return result

    except Exception as e:
        logger.error(f"보유종목 수익현황 조회 오류: {e}")
        return {"positions": [], "_data_source": "API_ERROR"}
