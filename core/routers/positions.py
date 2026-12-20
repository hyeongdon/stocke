import logging
import asyncio
from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from typing import Any, Dict, List, Optional
from datetime import datetime
from core.models import AccountBalanceSnapshot, Position, get_auto_trade_settings_row, get_db
from sqlalchemy.orm import Session
from managers.buy_order_executor import buy_order_executor
from managers.stop_loss_manager import NO_STOP_STRATEGIES, stop_loss_manager
from utils.datetime_kst import kst_today, utc_naive_to_api_iso
from utils.theme_map_store import get_latest_map_by_codes as get_theme_map_by_codes
from core.app_context import kiwoom_api
from core.routers.account import _balance_int, get_account_balance

logger = logging.getLogger(__name__)
router = APIRouter()


@router.post("/positions/update-prices")
async def update_positions_prices():
    """키움 잔고 기준 포지션 동기화 (체결 확인 + 현재가·평가손익)."""
    try:
        logger.info("📊 [API] Position 동기화 요청")
        await stop_loss_manager.sync_holdings_from_api()
        return {"message": "포지션 동기화가 완료되었습니다."}
    except Exception as e:
        logger.error(f"Position 현재가 업데이트 오류: {e}")
        raise HTTPException(status_code=500, detail="Position 현재가 업데이트 중 오류가 발생했습니다.")

@router.post("/positions/sync-actual-buy-amount")
async def sync_actual_buy_amount():
    """키움 kt00004 잔고 → 포지션 매입금액·평가손익 동기화."""
    try:
        await stop_loss_manager.sync_holdings_from_api()
        for db in get_db():
            session: Session = db
            from core.models import Position
            updated = session.query(Position).filter(
                Position.status == "HOLDING",
                Position.actual_buy_amount.isnot(None),
            ).count()
            break
        return {
            "message": f"포지션 API 동기화 완료: {updated}개",
            "updated_count": updated,
            "success": True,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"포지션 API 동기화 오류: {e}")
        raise HTTPException(status_code=500, detail=f"포지션 동기화 중 오류: {str(e)}")

@router.get("/positions/")
async def get_positions(status: str = "HOLDING", limit: int = 50, with_levels: bool = False, live: bool = False):
    """포지션 목록 조회. with_levels=true 시 청산 레벨 포함(live=false면 DB만, 빠름)."""
    try:
        from utils.api_traffic_guard import should_defer_dashboard_live
        if live and should_defer_dashboard_live():
            live = False
        # live=false(DB 폴링)는 동기화 생략 — NXT 구간 종목당 sleep으로 목록이 타임아웃되던 문제 방지.
        # 잔고·현재가 동기화는 손절 모니터 루프와 live=true 갱신에서만 수행.
        if live:
            await stop_loss_manager.sync_holdings_from_api(force=True)

        positions = []
        global_settings = None
        for db in get_db():
            session: Session = db
            from core.models import AutoTradeSettings, Position
            global_settings = get_auto_trade_settings_row(session)
            query = session.query(Position)
            if status != "ALL":
                query = query.filter(Position.status == status)
            positions = query.order_by(Position.buy_time.desc()).limit(min(limit, 100)).all()
            break

        items = []
        pending_sell_ids: set = set()
        manual_avg_down_by_pos: Dict[int, Dict[str, Any]] = {}
        if positions:
            pos_ids = [p.id for p in positions]
            for db in get_db():
                session: Session = db
                from core.models import SellOrder
                rows = session.query(SellOrder.position_id).filter(
                    SellOrder.position_id.in_(pos_ids),
                    SellOrder.status.in_(("PENDING", "ORDERED")),
                ).distinct().all()
                pending_sell_ids = {r[0] for r in rows}
                break
            for db in get_db():
                session: Session = db
                from utils.position_buy_fills import manual_avg_down_state
                for pos in positions:
                    fallback = int(pos.actual_buy_amount or pos.buy_amount or 0)
                    manual_avg_down_by_pos[pos.id] = manual_avg_down_state(
                        session, pos.id, fallback,
                    )
                break

        # live + with_levels: 잔고 API 1회만 조회 후 종목별 재사용 (N+1 방지)
        shared_holdings = None
        if live and with_levels and positions:
            try:
                shared_holdings, _ = await stop_loss_manager._fetch_balance_holdings()
            except Exception as e:
                logger.warning(f"포지션 목록용 잔고 캐시 조회 실패: {e}")

        for pos in positions:
            buy_amt = pos.actual_buy_amount or pos.buy_amount
            avg_price = pos.buy_price
            if (not avg_price or avg_price <= 0) and buy_amt and pos.buy_quantity:
                avg_price = int(round(buy_amt / pos.buy_quantity))
            avg_down_state = manual_avg_down_by_pos.get(
                pos.id, {"baseline_amount": int(buy_amt or 0), "done": False},
            )
            avg_down_pct = float(
                getattr(global_settings, "manual_avg_down_pct", 50.0) or 50.0
            )
            avg_down_amount = int(avg_down_state["baseline_amount"] * avg_down_pct / 100.0)
            strategy_key = getattr(pos, "strategy_key", None)
            strategy_stop_loss_rate = stop_loss_manager.strategy_stop_loss_rate(
                global_settings, strategy_key,
            )
            stop_policy = NO_STOP_STRATEGIES.get(str(strategy_key or "").strip().lower())
            row = {
                "id": pos.id,
                "stock_code": pos.stock_code,
                "stock_name": pos.stock_name,
                "buy_price": avg_price,
                "avg_buy_price": avg_price,
                "buy_quantity": pos.buy_quantity,
                "buy_amount": buy_amt,
                "current_price": pos.current_price,
                "current_profit_loss": pos.current_profit_loss,
                "current_profit_loss_rate": pos.current_profit_loss_rate,
                "stop_loss_rate": (
                    strategy_stop_loss_rate
                    if strategy_stop_loss_rate is not None and pos.status == "HOLDING"
                    else pos.stop_loss_rate
                ),
                "take_profit_rate": (
                    global_settings.take_profit_rate
                    if global_settings and pos.status == "HOLDING"
                    else pos.take_profit_rate
                ),
                "applied_stop_loss_rate": (
                    strategy_stop_loss_rate
                    if strategy_stop_loss_rate is not None
                    else pos.stop_loss_rate
                ),
                "applied_take_profit_rate": (
                    global_settings.take_profit_rate if global_settings else pos.take_profit_rate
                ),
                "stop_loss_price": pos.stop_loss_price,
                "peak_price": pos.peak_price,
                "status": pos.status,
                "signal_id": pos.signal_id,
                "condition_id": pos.condition_id,
                "strategy_key": strategy_key,
                "actual_buy_amount": pos.actual_buy_amount,
                "amount_source": "kiwoom_api" if pos.actual_buy_amount else "db",
                "buy_time": utc_naive_to_api_iso(pos.buy_time),
                "sell_time": utc_naive_to_api_iso(pos.sell_time),
                "last_monitored": utc_naive_to_api_iso(pos.last_monitored),
                "pending_sell": pos.id in pending_sell_ids,
                "manual_avg_down_done": bool(avg_down_state["done"]),
                "manual_avg_down_pct": avg_down_pct,
                "manual_avg_down_amount": avg_down_amount,
            }
            if stop_policy:
                row.update(stop_policy=stop_policy, stop_loss_rate=None, applied_stop_loss_rate=None,
                           take_profit_rate=None, applied_take_profit_rate=None, stop_loss_price=None)
            if with_levels and pos.status == "HOLDING":
                try:
                    ex = await stop_loss_manager.compute_exit_levels(
                        pos, live=live, holdings_map=shared_holdings,
                    )
                    row["exit_levels"] = stop_loss_manager.overlay_global_exit_settings(
                        ex, avg_price, global_settings, strategy_key,
                    )
                    ex = row["exit_levels"]
                    if ex.get("current_price"):
                        row["current_price"] = ex["current_price"]
                    if ex.get("peak_price"):
                        row["peak_price"] = ex["peak_price"]
                    # live=false일 때 exit_levels가 잘못된 재계산값으로 DB PnL을 덮어쓰지 않음
                    if live:
                        if ex.get("profit_loss") is not None:
                            row["current_profit_loss"] = ex["profit_loss"]
                        if ex.get("profit_loss_rate") is not None:
                            row["current_profit_loss_rate"] = ex["profit_loss_rate"]
                except Exception as e:
                    logger.warning(f"청산 레벨 계산 실패 {pos.stock_name}: {e}")
                    row["exit_levels"] = {}
            items.append(row)

        # 보유 종목명 옆 테마 칩용 — 중요 태그 top 3
        if items:
            try:
                codes = [str(it.get("stock_code") or "") for it in items]
                theme_map = get_theme_map_by_codes(codes, theme_limit=3, keyword_limit=0)
                for it in items:
                    code = str(it.get("stock_code") or "").replace("A", "").strip().zfill(6)
                    tags = theme_map.get(code) or {}
                    it["themes"] = tags.get("themes") or []
                    it["theme_items"] = tags.get("theme_items") or []
                    it["theme_text"] = tags.get("theme_text") or ""
            except Exception as theme_err:
                logger.warning(f"포지션 테마 enrichment 스킵: {theme_err}")

        # 하위 호환: 기존 클라이언트가 positions 키를 기대하는 경우를 위해 동일 데이터 제공
        return JSONResponse(
            content={
                "items": items,
                "positions": items,
                "total": len(items),
                "status": status,
            },
            headers={"Cache-Control": "no-store"},
        )
    except Exception as e:
        logger.error(f"포지션 목록 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="포지션 목록 조회 중 오류가 발생했습니다.")


@router.get("/positions/intraday-sparklines")
async def get_position_intraday_sparklines(codes: str = ""):
    """보유 종목 당일 분봉 스파크라인 (15분봉 종가, 서버·키움 캐시 활용)."""
    from utils.intraday_sparkline import bars_to_sparkline, today_kst_date
    from utils.api_traffic_guard import APIPriority

    raw = [c.strip().replace("A", "") for c in (codes or "").split(",") if c.strip()]
    seen: set = set()
    code_list: List[str] = []
    for c in raw:
        if len(c) == 6 and c.isalnum() and c not in seen:
            seen.add(c)
            code_list.append(c)
        if len(code_list) >= 10:
            break

    trade_date = today_kst_date()
    sparklines: Dict[str, Any] = {}
    errors: Dict[str, str] = {}

    for code in code_list:
        try:
            result = await kiwoom_api.get_intraday_chart_for_date(
                code, trade_date, tic_scope="15", max_pages=1,
                # 보유카드 차트는 사용자 체감 UI — 스캔 버스트에 LOW로 즉시 거절되지 않게
                priority=APIPriority.NORMAL,
            )
            sp = bars_to_sparkline(result.get("bars") or [])
            if sp:
                sparklines[code] = sp
            elif result.get("error"):
                errors[code] = str(result["error"])
        except Exception as e:
            errors[code] = str(e)
        if len(code_list) > 1:
            await asyncio.sleep(0.05)

    return {
        "success": bool(sparklines),
        "date": trade_date,
        "interval": "15M",
        "sparklines": sparklines,
        "errors": errors,
    }


@router.get("/sell-orders/")
async def get_sell_orders(status: str = "ALL", limit: int = 50):
    """매도 주문 목록 조회"""
    try:
        orders = []
        for db in get_db():
            session: Session = db
            from core.models import SellOrder
            from utils.stock_exit_replay import STRATEGY_LABELS, _normalize_strategy

            query = session.query(SellOrder)
            if status != "ALL":
                query = query.filter(SellOrder.status == status)
            rows = query.order_by(SellOrder.created_at.desc()).limit(limit).all()
            pos_ids = [o.position_id for o in rows if o.position_id]
            strategy_by_pos: Dict[int, Optional[str]] = {}
            buy_price_by_pos: Dict[int, Optional[int]] = {}
            buy_time_by_pos: Dict[int, Optional[datetime]] = {}
            current_price_by_pos: Dict[int, Optional[int]] = {}
            if pos_ids:
                for pid, sk, bp, bt, cp in (
                    session.query(
                        Position.id,
                        Position.strategy_key,
                        Position.buy_price,
                        Position.buy_time,
                        Position.current_price,
                    )
                    .filter(Position.id.in_(pos_ids))
                    .all()
                ):
                    strategy_by_pos[int(pid)] = sk
                    buy_price_by_pos[int(pid)] = int(bp) if bp else None
                    buy_time_by_pos[int(pid)] = bt
                    current_price_by_pos[int(pid)] = int(cp) if cp else None
            from utils.position_sell_backfill import effective_sell_price
            from utils.sell_reason_labels import sell_reason_ko
            for order in rows:
                raw_sk = strategy_by_pos.get(int(order.position_id)) if order.position_id else None
                strategy_key = _normalize_strategy(raw_sk) if raw_sk else None
                buy_price = buy_price_by_pos.get(int(order.position_id)) if order.position_id else None
                buy_time = buy_time_by_pos.get(int(order.position_id)) if order.position_id else None
                fallback_px = current_price_by_pos.get(int(order.position_id)) if order.position_id else None
                qty = int(order.sell_quantity or 0)
                sell_px = effective_sell_price(
                    order, buy_price=buy_price, fallback_price=fallback_px,
                )
                sell_px_int = int(sell_px) if sell_px else 0
                gross = (
                    (sell_px_int - int(buy_price)) * qty
                    if buy_price and sell_px_int and qty > 0
                    else None
                )
                fee = getattr(order, "trading_commission", None)
                tax = getattr(order, "transaction_tax", None)
                orders.append(
                    {
                        "id": order.id,
                        "position_id": order.position_id,
                        "stock_code": order.stock_code,
                        "stock_name": order.stock_name,
                        "buy_price": buy_price,
                        "buy_time": utc_naive_to_api_iso(buy_time) if buy_time else None,
                        "sell_price": sell_px_int or order.sell_price,
                        "sell_quantity": order.sell_quantity,
                        "sell_amount": order.sell_amount,
                        "sell_reason": order.sell_reason,
                        "sell_reason_detail": order.sell_reason_detail,
                        "sell_reason_label": sell_reason_ko(
                            order.sell_reason,
                            profit_loss=order.profit_loss,
                            profit_loss_rate=order.profit_loss_rate,
                            detail=order.sell_reason_detail,
                        ),
                        "gross_profit_loss": gross,
                        "trading_commission": int(fee) if fee is not None else None,
                        "transaction_tax": int(tax) if tax is not None else None,
                        "profit_loss": order.profit_loss,
                        "profit_loss_rate": order.profit_loss_rate,
                        "status": order.status,
                        "created_at": utc_naive_to_api_iso(order.created_at),
                        "ordered_at": utc_naive_to_api_iso(order.ordered_at),
                        "completed_at": utc_naive_to_api_iso(order.completed_at),
                        "strategy_key": strategy_key,
                        "strategy_label": (
                            STRATEGY_LABELS.get(strategy_key) if strategy_key else None
                        ),
                    }
                )
            break
        
        return {
            "items": orders,
            "total": len(orders),
            "status": status
        }
    except Exception as e:
        logger.error(f"매도 주문 목록 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="매도 주문 목록 조회 중 오류가 발생했습니다.")

@router.get("/performance/stats")
async def get_performance_stats(
    seed: int = 10000000,
    source: str = "db",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
):
    """매도 청산 기준 실현손익 성과 통계.

    source=db:   앱 DB 포지션 청산 (1포지션 완전 청산 = 1건, 검증 페이지와 동일 기준)
    source=auto: DB 우선 → ka10073(종목별) → ka10074(일별)
    """
    try:
        from datetime import timedelta

        from utils.performance_stats import (
            compute_performance,
            period_from_trades,
            trades_from_daily_realized_pnl,
            trades_from_db_closures,
            trades_from_realized_pnl,
        )
        from api.kiwoom_api import _parse_kiwoom_int

        source = (source or "db").lower()
        if source not in ("auto", "db"):
            raise HTTPException(status_code=400, detail="source는 auto 또는 db 여야 합니다.")

        KIWOOM_PNL_MAX_DAYS = 90
        end_dt = (end_date or kst_today().strftime("%Y%m%d")).replace("-", "")
        end_base = datetime.strptime(end_dt, "%Y%m%d")
        strt_dt = (start_date.replace("-", "") if start_date
                   else (end_base - timedelta(days=KIWOOM_PNL_MAX_DAYS)).strftime("%Y%m%d"))
        min_strt = (end_base - timedelta(days=KIWOOM_PNL_MAX_DAYS)).strftime("%Y%m%d")
        if strt_dt < min_strt:
            strt_dt = min_strt

        kiwoom_period = {"start": strt_dt, "end": end_dt}

        performance_base_asset = 0
        performance_base_source = None

        def _respond(trades, pipeline, data_source, account_total=None, note=None, period=None):
            base_asset = performance_base_asset or seed
            out = compute_performance(trades, base_asset, pipeline, data_source)
            out["base_asset"] = base_asset
            out["base_asset_source"] = performance_base_source or "query_fallback"
            out["period"] = period or kiwoom_period
            if account_total is not None:
                out["account_realized_net"] = account_total
            if note:
                out["note"] = note
            return out

        from core.models import Position, SellOrder

        sell_rows, pos_rows = [], []
        latest_balance_snapshot = None
        for db in get_db():
            session: Session = db
            sell_rows = session.query(SellOrder).order_by(SellOrder.completed_at.asc()).all()
            pos_rows = session.query(Position).order_by(Position.sell_time.asc()).all()
            latest_balance_snapshot = (
                session.query(AccountBalanceSnapshot)
                .order_by(AccountBalanceSnapshot.as_of_date.desc())
                .first()
            )
            break

        db_trades = trades_from_db_closures(sell_rows, pos_rows)
        db_period = period_from_trades(db_trades)

        # 성과율의 분모는 고정 시드가 아니라 현재 키움 계좌평가자산을 사용한다.
        # 실시간 조회가 불가능하면 가장 최근 장마감 스냅샷, 마지막으로 쿼리 seed를 쓴다.
        try:
            balance = await get_account_balance()
            breakdown = (balance or {}).get("balance_breakdown") or {}
            performance_base_asset = _balance_int(
                breakdown.get("total_asset")
                or (balance or {}).get("prsm_dpst_aset_amt")
                or breakdown.get("deposit_asset_eval")
                or (balance or {}).get("aset_evlt_amt")
            )
            if performance_base_asset > 0:
                performance_base_source = "kiwoom_account_evaluation"
        except Exception as balance_error:
            logger.warning(f"성과 통계 계좌평가자산 조회 실패: {balance_error}")

        if performance_base_asset <= 0 and latest_balance_snapshot:
            performance_base_asset = int(
                latest_balance_snapshot.estimated_deposit_asset
                or latest_balance_snapshot.asset_evaluation
                or 0
            )
            if performance_base_asset > 0:
                performance_base_source = "latest_account_snapshot"

        if source == "db":
            return _respond(
                db_trades, "db", "app",
                note="포지션 청산 완료 기준 · 검증 페이지와 동일",
                period=db_period or kiwoom_period,
            )

        account_total = None
        res74 = {"success": False, "items": []}

        if db_trades:
            res74 = await kiwoom_api.get_daily_realized_pnl(strt_dt, end_dt)
            if res74.get("success"):
                account_total = _parse_kiwoom_int(res74.get("rlzt_pl"))
            return _respond(
                db_trades, "db", "app",
                account_total,
                note="앱 청산 기록 (포지션 1건 = 청산 1건)",
                period=db_period or kiwoom_period,
            )

        res74 = await kiwoom_api.get_daily_realized_pnl(strt_dt, end_dt)
        if res74.get("success"):
            account_total = _parse_kiwoom_int(res74.get("rlzt_pl"))

        res73 = await kiwoom_api.get_daily_stock_realized_pnl(strt_dt, end_dt, stk_cd="")
        if res73.get("success"):
            trades = trades_from_realized_pnl(res73.get("items") or [])
            if trades:
                return _respond(
                    trades, "api_stock", "kiwoom", account_total,
                    note="키움 체결 단위(분할매도 시 건수 증가)",
                )

        if res74.get("success"):
            trades = trades_from_daily_realized_pnl(res74.get("items") or [])
            if trades:
                return _respond(
                    trades, "api_daily", "kiwoom", account_total,
                    "종목별 내역 없음 — 일별 실현손익 사용 (승률은 일 단위)",
                )

        return _respond([], "empty", "none", account_total, period=kiwoom_period)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"성과 통계 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="성과 통계 조회 중 오류가 발생했습니다.")

@router.post("/positions/{position_id}/manual-sell")
async def manual_sell_position(position_id: int, sell_price: int = 0):
    """수동 강제 청산 (전량 시장가). sell_price는 호환용이며 실제로는 시장가 주문."""
    try:
        result = await stop_loss_manager.execute_manual_liquidation(position_id)
        if not result.get("success"):
            raise HTTPException(status_code=400, detail=result.get("error") or "매도 주문 실패")
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"수동 매도 주문 오류: {e}")
        raise HTTPException(status_code=500, detail="수동 매도 주문 중 오류가 발생했습니다.")


@router.post("/positions/{position_id}/manual-avg-down")
async def manual_avg_down_position(position_id: int):
    """보유 포지션 수동 물타기 (포지션당 1회)."""
    try:
        result = await buy_order_executor.execute_manual_avg_down(position_id)
        if not result.get("success"):
            raise HTTPException(status_code=400, detail=result.get("error") or "물타기 주문 실패")
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"수동 물타기 주문 오류: {e}")
        raise HTTPException(status_code=500, detail="수동 물타기 주문 중 오류가 발생했습니다.")
