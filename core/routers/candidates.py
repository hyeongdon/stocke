import logging
import asyncio
from fastapi import APIRouter, HTTPException
from typing import Any, Dict, Optional
from datetime import datetime
from core.models import get_auto_trade_settings_row, get_db
from pydantic import BaseModel
from api.kiwoom_api import KiwoomAPI
from core.config import Config
from utils.auto_trade_activity_log import log_activity
from utils.datetime_kst import utc_naive_to_api_iso
from utils.theme_map_store import get_latest_map_by_codes as get_theme_map_by_codes
from core.app_context import kiwoom_api

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/screener/candidates")
async def get_screener_candidates(
    market: str = "000",
    limit: int = Config.SCREENER_CANDIDATE_LIMIT,
    exclude_etf: bool = True,
):
    """스크리너 후보 종목 조회.
    당일거래대금순(ka10030, sort_tp=3) 상위만 반환한다. (레거시 — 조건식 미사용)
    ETF/ETN/레버리지/인버스/곱버스·등락 밴드 밖(기본 3.3%≤등락<12%)·거래대금 미달
    (기본 20억 미만)은 API·후처리 단계에서 제외된다.
    """
    try:
        res = await kiwoom_api.get_volume_rank(market=market, sort_tp="3", limit=limit, screener_filters=True)
        if not res.get("success"):
            return {
                "success": False,
                "error": res.get("error", "조회 실패"),
                "items": [],
                "selected": [],
                "total": 0,
                "selected_count": 0,
                "raw_count": 0,
                "excluded_etf_count": 0,
                "excluded_negative_count": 0,
                "excluded_overheat_count": 0,
                "excluded_low_amount_count": 0,
            }

        raw_items = (res.get("items") or [])[: max(1, int(limit or 50))]
        filtered, extra_excluded = KiwoomAPI._post_filter_screener_items(raw_items)
        raw_count = int(res.get("raw_count") or 0)
        excluded_etf_count = int(res.get("excluded_etf_count") or 0) + extra_excluded
        excluded_negative_count = int(res.get("excluded_negative_count") or 0)
        excluded_overheat_count = int(res.get("excluded_overheat_count") or 0)
        excluded_low_amount_count = int(res.get("excluded_low_amount_count") or 0)

        from utils.fundamental_mart_store import get_latest_map_by_codes as get_fundamental_map

        codes = []
        for it in filtered:
            code = str(it.get("stock_code") or "").replace("A", "").zfill(6)
            if code and code != "000000":
                codes.append(code)
                it["source"] = it.get("source") or "screener"
        fundamental_map = get_fundamental_map(codes)
        try:
            theme_map = get_theme_map_by_codes(codes)
        except Exception as theme_err:
            logger.warning(f"스크리너 테마 enrichment 스킵: {theme_err}")
            theme_map = {}

        candidates = []
        for it in sorted(filtered, key=lambda row: -(row.get("trade_amount") or 0)):
            code = str(it.get("stock_code") or "").replace("A", "").zfill(6)
            row = dict(it)
            fundamental = fundamental_map.get(code) or {}
            row["included"] = True
            row["market_cap"] = fundamental.get("market_cap")
            row["per"] = fundamental.get("per")
            row["pbr"] = fundamental.get("pbr")
            row["roe"] = fundamental.get("roe")
            tags = theme_map.get(code) or {}
            row["themes"] = tags.get("themes") or []
            row["theme_items"] = tags.get("theme_items") or []
            row["keywords"] = tags.get("keywords") or []
            row["theme_text"] = tags.get("theme_text") or ""
            row["keyword_text"] = tags.get("keyword_text") or ""
            row["tag_freshness"] = tags.get("tag_freshness")
            candidates.append(row)

        return {
            "success": True,
            "items": candidates,
            "selected": candidates,
            "total": len(candidates),
            "selected_count": len(candidates),
            "raw_count": raw_count,
            "excluded_etf_count": excluded_etf_count,
            "excluded_negative_count": excluded_negative_count,
            "excluded_overheat_count": excluded_overheat_count,
            "excluded_low_amount_count": excluded_low_amount_count,
            "excluded_per_count": 0,
            "condition_names": [],
            "condition_count": 0,
            "condition_in_top_count": 0,
            "condition_errors": [],
            "filter": {
                "stocks_only": True,
                "exclude_etf_family": True,
                "positive_change_only": True,
                "min_change_rate": res.get("min_change_rate"),
                "max_change_rate": res.get("max_change_rate"),
                "min_trade_amount_eok": res.get("min_trade_amount_eok"),
                "candidate_limit": limit,
                "api": res.get("api_filters"),
            },
            "candidate_limit": limit,
            "min_change_rate": res.get("min_change_rate"),
            "max_change_rate": res.get("max_change_rate"),
            "min_trade_amount_eok": res.get("min_trade_amount_eok"),
        }
    except Exception as e:
        logger.error(f"스크리너 후보 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="스크리너 후보 조회 중 오류가 발생했습니다.")


@router.get("/sangtta/candidates")
async def get_sangtta_candidates(limit: Optional[int] = None):
    """상따 전용 후보 조회 — ka10027 등락률상위 풀에서 거래대금순 상위 N."""
    try:
        sang_limit = max(1, int(limit or Config.SANGTTA_CANDIDATE_LIMIT or 20))
        sang_limit = min(sang_limit, 100)
        sang_pool = max(sang_limit * 5, 100)
        res = await kiwoom_api.get_change_rate_rank(
            limit=sang_pool,
            sangtta_filters=True,
        )
        if not res.get("success"):
            return {
                "success": False,
                "error": res.get("error") or "등락률상위 조회 실패",
                "items": [],
                "total": 0,
            }

        raw_items = res.get("items") or []
        items = KiwoomAPI.cap_by_trade_amount(raw_items, sang_limit)
        codes = [it.get("stock_code") for it in items if it.get("stock_code")]
        from utils.fundamental_mart_store import get_latest_map_by_codes as get_fundamental_map
        fundamental_map = get_fundamental_map(codes) if codes else {}
        try:
            theme_map = get_theme_map_by_codes(codes)
        except Exception:
            theme_map = {}

        out = []
        for it in items:
            code = it.get("stock_code")
            fm = (fundamental_map.get(code) or {})
            tags = theme_map.get(code) or {}
            row = {
                "stock_code": code,
                "stock_name": it.get("stock_name"),
                "current_price": it.get("current_price"),
                "change_rate": it.get("change_rate"),
                "volume": it.get("volume"),
                "trade_amount": it.get("trade_amount"),
                "market_cap": fm.get("market_cap"),
                "per": fm.get("per"),
                "pbr": fm.get("pbr"),
                "themes": tags.get("themes") or [],
                "theme_items": tags.get("theme_items") or [],
                "source": "sangtta",
                "universe": "ka10027",
            }
            out.append(row)

        min_chg = res.get("min_change_rate")
        excl_etf = int(res.get("excluded_etf_count") or 0)
        log_activity(
            "SCANNER",
            f"상따 후보 조회 — {len(out)}개 (등락≥{min_chg}% · 거래대금순 상위 {sang_limit} · 풀 {len(raw_items)} · ETF제외 {excl_etf})",
            "info",
        )
        return {
            "success": True,
            "items": out,
            "total": len(out),
            "pool_count": len(raw_items),
            "candidate_limit": sang_limit,
            "min_change_rate": min_chg,
            "excluded_etf_count": excl_etf,
            "excluded_low_chg_count": res.get("excluded_low_chg_count"),
            "api_filters": res.get("api_filters"),
        }
    except Exception as e:
        logger.error(f"상따 후보 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="상따 후보 조회 중 오류가 발생했습니다.")

@router.get("/breakout/candidates")
async def get_breakout_candidates(limit: int = 30):
    """과매도 돌파 조건식 후보와 현재 돌파 게이트 상태를 관측합니다."""
    try:
        from utils.auto_trade_engine import evaluate_gate_pack
        from utils.screener_targets import fetch_condition_target_items, parse_condition_names

        settings = None
        for db in get_db():
            settings = get_auto_trade_settings_row(db)
            break
        names = parse_condition_names(getattr(settings, "breakout_condition_names", None))
        if not names:
            return {"success": True, "items": [], "total": 0, "message": "돌파 조건식 미설정"}

        rows, errors = await fetch_condition_target_items(kiwoom_api, names, pause_sec=0.3)
        out = []
        for item in rows[:min(max(limit, 1), 50)]:
            code = item.get("stock_code")
            try:
                price = int(item.get("current_price") or 0)
            except (TypeError, ValueError):
                price = 0
            try:
                change_rate = float(item.get("change_rate")) if item.get("change_rate") is not None else None
            except (TypeError, ValueError):
                change_rate = None
            ctx = {}
            gate_ok, gate_reason = await evaluate_gate_pack(
                kiwoom_api,
                settings,
                "oversold_breakout",
                code,
                price,
                change_rate=change_rate,
                ctx=ctx,
                skip_time_check=True,
                update_soft_streak=False,
            )
            level = int(ctx.get("level_price") or 0)
            proximity = ((price / level - 1) * 100) if price and level else None
            out.append({
                **item,
                "source": "breakout",
                "gate_ok": gate_ok,
                "gate_reason": gate_reason,
                "gate_checks": ctx.get("gate_checks") or [],
                "level_kind": ctx.get("level_kind"),
                "level_price": level or None,
                "confirm_close": ctx.get("confirm_close"),
                "entry_confirm_mode": ctx.get("entry_confirm_mode"),
                "entry_hard_ok": ctx.get("entry_hard_ok"),
                "entry_soft_ok": ctx.get("entry_soft_ok"),
                "entry_soft_streak": ctx.get("entry_soft_streak"),
                "entry_soft_polls": ctx.get("entry_soft_polls"),
                "entry_hold_ok": ctx.get("entry_hold_ok"),
                "entry_hard_enabled": ctx.get("entry_hard_enabled"),
                "entry_soft_enabled": ctx.get("entry_soft_enabled"),
                "entry_hold_enabled": ctx.get("entry_hold_enabled"),
                "hold_structure_ok": ctx.get("hold_structure_ok"),
                "hold_rsi_ok": ctx.get("hold_rsi_ok"),
                "hold_bullish_ok": ctx.get("hold_bullish_ok"),
                "hold_rsi": ctx.get("hold_rsi"),
                "hold_rsi_prev": ctx.get("hold_rsi_prev"),
                "hold_rsi_before_prev": ctx.get("hold_rsi_before_prev"),
                "hold_rsi_cross": ctx.get("hold_rsi_cross"),
                "hold_armed": ctx.get("hold_armed"),
                "hold_breakout_low": ctx.get("hold_breakout_low"),
                "hold_wait_reason": ctx.get("hold_wait_reason"),
                "price_ok": ctx.get("price_ok"),
                "price_floor": ctx.get("price_floor"),
                "volume_ok": ctx.get("volume_ok"),
                "overheat_ok": ctx.get("overheat_ok"),
                "proximity_pct": round(proximity, 2) if proximity is not None else None,
                "volume_ratio": (
                    round(float(ctx["volume_ratio"]), 2)
                    if ctx.get("volume_ratio") is not None else None
                ),
            })
        log_activity(
            "SCANNER",
            f"돌파 후보 관측 — {len(out)}개 (조건식: {', '.join(names)})",
            "info",
        )
        return {
            "success": True,
            "items": out,
            "total": len(out),
            "condition_names": names,
            "errors": errors,
        }
    except Exception as e:
        logger.error(f"돌파 후보 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="돌파 후보 조회 중 오류가 발생했습니다.")


@router.get("/fractal/candidates")
async def get_fractal_candidates(limit: int = 20):
    """프랙탈 스캘핑 조건식 후보의 1분 게이트(정배열·눌림·프랙탈·재돌파)를 관측합니다."""
    try:
        from utils.ema_fractal import drop_forming_minute_bar, evaluate_fractal_setup
        from utils.screener_targets import fetch_condition_target_items, parse_condition_names

        settings = None
        for db in get_db():
            settings = get_auto_trade_settings_row(db)
            break
        names = parse_condition_names(getattr(settings, "fractal_condition_names", None))
        if not names:
            return {"success": True, "items": [], "total": 0, "message": "프랙탈 조건식 미설정"}

        rows, errors = await fetch_condition_target_items(kiwoom_api, names, pause_sec=0.3)
        out = []
        for item in rows[: min(max(int(limit or 20), 1), 30)]:
            code = item.get("stock_code")
            raw = await kiwoom_api.get_stock_chart_data(
                getattr(kiwoom_api, "normalize_stock_code", lambda c: c)(code),
                "1M",
                max_bars=130,
                allow_off_hours=True,
            )
            bars = drop_forming_minute_bar(raw or [])
            setup = evaluate_fractal_setup(
                bars,
                lookback=20,
                stop_ema_period=int(getattr(settings, "fractal_stop_ema", None) or 50),
                stop_ticks=int(getattr(settings, "fractal_stop_tick_buffer", None) or 1),
                rr=float(getattr(settings, "fractal_rr", None) or 1.5),
            )
            status = setup.get("status") or "wait"
            gate_ok = status == "pass"
            gate_reason = setup.get("reason") or ""
            checks = setup.get("checks") or {}
            out.append({
                **item,
                "source": "fractal",
                "gate_ok": gate_ok,
                "gate_reason": gate_reason,
                "fractal_status": status,
                "fractal_checks": checks,
                "stop_price": setup.get("stop_price"),
                "take_profit_price": setup.get("take_profit_price"),
                "ema20": checks.get("ema20"),
                "ema50": checks.get("ema50"),
                "ema100": checks.get("ema100"),
            })
            await asyncio.sleep(0.12)

        log_activity(
            "SCANNER",
            f"프랙탈 후보 관측 — {len(out)}개 (조건식: {', '.join(names)})",
            "info",
        )
        return {
            "success": True,
            "items": out,
            "total": len(out),
            "condition_names": names,
            "errors": errors,
        }
    except Exception as e:
        logger.error(f"프랙탈 후보 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="프랙탈 후보 조회 중 오류가 발생했습니다.")


@router.get("/ma1590/candidates", include_in_schema=False)
async def get_ma1590_candidates_alias():
    """Deprecated alias — use /ma1592/candidates."""
    return await get_ma1592_candidates()


@router.get("/ma1592/candidates")
async def get_ma1592_candidates():
    """15/92(1592매매) 장부 후보 + 조건식 편입(미장부) 관측.

    장부 종목에는 편입 시점 EMA15/92 스냅샷과 현재 게이트 상태를 함께 반환한다.
    """
    try:
        from utils.ma1592 import (
            enrich_ma1592_display_row,
            fetch_live_universe_metrics,
            get_universe_store,
            maintain_ma1592_universe,
            params_from_settings,
            preview_entry_gate_status,
            preview_price_lead_status,
            sync_universe_from_condition_async,
        )
        from utils.screener_targets import fetch_condition_target_items, parse_condition_names

        settings = None
        for db in get_db():
            settings = get_auto_trade_settings_row(db)
            break

        names = parse_condition_names(
            getattr(settings, "ma1592_condition_names", None) if settings else None
        )
        if not names:
            try:
                names = list(getattr(Config, "TELEGRAM_ALERT_CONDITION_NAMES", None) or [])
            except Exception:
                names = []
        if not names:
            names = [Config.MA1592_DEFAULT_CONDITION_NAME]

        store = get_universe_store()
        store.load()
        ma_params = params_from_settings(settings)
        store.expire_stale(params=ma_params)
        chart_ttl = float(getattr(Config, "MA1592_CHART_CACHE_TTL", 60) or 60)

        condition_rows, cond_errors = await fetch_condition_target_items(
            kiwoom_api, names, pause_sec=0.2,
        )
        present: Dict[str, Dict[str, Any]] = {}
        for it in condition_rows or []:
            code = str(it.get("stock_code") or "").replace("A", "").zfill(6)
            if not code or code == "000000":
                continue
            present[code] = {
                "stock_name": it.get("stock_name") or code,
                "current_price": it.get("current_price"),
            }
        if present:
            await sync_universe_from_condition_async(
                kiwoom_api,
                present,
                source="condition",
                params=ma_params,
                store=store,
                cache_ttl_sec=chart_ttl,
            )

        maint = await maintain_ma1592_universe(
            kiwoom_api, params=ma_params, store=store, cache_ttl_sec=chart_ttl,
        )
        purged = maint.get("purged") or []
        if purged:
            logger.info(f"MA1592 추세전환 장부 정리: {', '.join(purged)}")

        state_label = {
            "GC_WATCH": "조건관찰",
            "WAIT_HOLD": "15선대기",
            "MANAGE_FULL": "전량보유",
            "MANAGE_HALF": "반익절",
        }

        def _ledger_entry_ts(value: Optional[str]) -> float:
            if not value:
                return 0.0
            try:
                s = str(value).strip().replace("Z", "+00:00")
                return datetime.fromisoformat(s).timestamp()
            except Exception:
                return 0.0

        def _ledger_at_api(value: Optional[str]) -> Optional[str]:
            """장부 편입 ISO(naive UTC) → API ISO(Z). 프론트는 KST로 표시."""
            if not value:
                return None
            s = str(value).strip()
            try:
                dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            except Exception:
                return s
            return utc_naive_to_api_iso(dt)

        ledger_codes = {str(r.stock_code or "").replace("A", "").zfill(6) for r in store.all_rows()}

        def _gate_fields(close_px, ma15_val, ma92_val):
            if close_px and ma15_val and ma92_val:
                gate = preview_entry_gate_status(
                    float(close_px), float(ma15_val), float(ma92_val), params=ma_params,
                )
                return {
                    "gate_ok": gate.get("gate_ok"),
                    "gate_reason": gate.get("gate_reason"),
                    "reason_code": gate.get("reason_code"),
                    "ema_gap_pct": gate.get("ema_gap_pct"),
                    "price_vs_ma15_pct": gate.get("price_vs_ma15_pct"),
                    "price_vs_ma92_pct": gate.get("price_vs_ma92_pct"),
                    "ema15_above_ema92": gate.get("ema15_above_ema92"),
                }
            return {
                "gate_ok": None,
                "gate_reason": None,
                "reason_code": None,
                "ema_gap_pct": None,
                "price_vs_ma15_pct": None,
                "price_vs_ma92_pct": None,
                "ema15_above_ema92": None,
            }

        async def _row_payload(row):
            code = str(row.stock_code or "").replace("A", "").zfill(6)
            if not code or code == "000000":
                return None
            cond_px = None
            try:
                cond_px = int((present.get(code) or {}).get("current_price") or 0) or None
            except (TypeError, ValueError):
                cond_px = None
            try:
                disp = await enrich_ma1592_display_row(
                    kiwoom_api,
                    row,
                    params=ma_params,
                    chart_ttl_sec=chart_ttl,
                    condition_price=cond_px,
                )
                if disp.get("metrics_updated"):
                    store.upsert(row)
            except Exception as e:
                logger.debug(f"MA1592 후보 표시 보강 실패 {code}: {e}")
                disp = {
                    "ma15": float(row.ma15) if row.ma15 else None,
                    "ma92": float(row.ma92) if row.ma92 else None,
                    "prev_high": int(row.prev_high) if row.prev_high else None,
                    "current_price": None,
                }
            ma15 = disp.get("ma15")
            ma92 = disp.get("ma92")
            prev_high = disp.get("prev_high")
            current_price = disp.get("current_price")
            in_ma15 = float(row.in_ma15) if row.in_ma15 else None
            in_ma92 = float(row.in_ma92) if row.in_ma92 else None
            close_for_gate = current_price or disp.get("bar_close")
            ledger_at = _ledger_at_api(row.in_at or row.gc_at or None)
            payload = {
                "stock_code": code,
                "stock_name": row.stock_name or code,
                "source": "ma1592",
                "condition_name": names[0] if names else Config.MA1592_DEFAULT_CONDITION_NAME,
                "state": row.state,
                "state_label": state_label.get(row.state, row.state),
                "ledger_at": ledger_at,
                "in_at": ledger_at,
                "in_price": row.in_price or row.gc_price or None,
                "in_ma15": round(in_ma15, 2) if in_ma15 else None,
                "in_ma92": round(in_ma92, 2) if in_ma92 else None,
                "gc_at": _ledger_at_api(row.gc_at),
                "gc_date": row.gc_date,
                "gc_price": row.gc_price or None,
                "current_price": current_price,
                "ma15": round(ma15, 2) if ma15 else None,
                "ma92": round(ma92, 2) if ma92 else None,
                "prev_high": prev_high or None,
                "hold_ok_bars": int(row.hold_ok_bars or 0),
                "bars_since_gc": int(row.bars_since_gc or 0),
                "expire_date": row.expire_date or None,
                "tp1_filled": bool(row.tp1_filled),
                "entry_price": row.entry_price or None,
                "tp1_price": row.tp1_price or None,
                "universe_source": row.source,
                "condition_present": code in present,
            }
            payload.update(_gate_fields(close_for_gate, ma15, ma92))
            return payload

        async def _watch_payload(code: str, meta: Dict[str, Any]):
            if code in ledger_codes:
                return None
            name = str(meta.get("stock_name") or code)
            try:
                price = int(meta.get("current_price") or 0)
            except (TypeError, ValueError):
                price = 0
            live = await fetch_live_universe_metrics(
                kiwoom_api, code, params=ma_params, cache_ttl_sec=chart_ttl,
            )
            ma15 = live.get("ma15")
            ma92 = live.get("ma92")
            if not price:
                price = int(live.get("bar_close") or 0) or None
            close_for_gate = price or live.get("bar_close")
            payload = {
                "stock_code": code,
                "stock_name": name,
                "source": "ma1592_watch",
                "state": "CONDITION_ONLY",
                "state_label": "조건편입(미장부)",
                "current_price": price or None,
                "ma15": round(ma15, 2) if ma15 else None,
                "ma92": round(ma92, 2) if ma92 else None,
                "in_ma15": None,
                "in_ma92": None,
                "condition_present": True,
            }
            payload.update(_gate_fields(close_for_gate, ma15, ma92))
            return payload

        rows = store.all_rows()
        payloads = await asyncio.gather(*(_row_payload(row) for row in rows))
        out = [p for p in payloads if p]

        watch_codes = [c for c in present.keys() if c not in ledger_codes]
        watch_payloads = await asyncio.gather(
            *(_watch_payload(c, present[c]) for c in watch_codes)
        )
        watch = [p for p in watch_payloads if p]

        # 장부 편입 시각 최신순 (검증·모니터링용)
        out.sort(
            key=lambda r: _ledger_entry_ts(
                r.get("ledger_at") or r.get("in_at") or r.get("gc_at"),
            ),
            reverse=True,
        )
        watch.sort(key=lambda r: (0 if r.get("gate_ok") else 1, r.get("stock_code") or ""))

        l3_count = sum(1 for r in out if r.get("state") in ("GC_WATCH", "WAIT_HOLD"))
        log_activity(
            "SCANNER",
            f"MA1592 장부 후보 — {len(out)}개 (L3 {l3_count} · 조건편입 {len(present)} · 미장부 {len(watch)})",
            "info",
        )
        return {
            "success": True,
            "items": out,
            "watch": watch,
            "total": len(out),
            "watch_count": len(watch),
            "condition_present_count": len(present),
            "l3_count": l3_count,
            "condition_names": names,
            "condition_errors": cond_errors,
            "use_ma1592": bool(getattr(settings, "use_ma1592", False)) if settings else False,
            "message": None if (out or watch) else "장부·조건식에 종목이 없습니다. (1592매매 편입 시 스티키 등록)",
        }
    except Exception as e:
        logger.error(f"MA1592 후보 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="MA1592 후보 조회 중 오류가 발생했습니다.")


class JonggaPickRequest(BaseModel):
    stock_code: str


@router.get("/jongga/candidates")
async def get_jongga_candidates(rebuild: bool = False):
    """종가배팅 당일 후보(최강 테마) 조회. rebuild=1이면 거래대금순·테마 재집계."""
    try:
        from utils.jongga_engine import (
            attach_market_caps,
            build_session_payload_async,
            save_jongga_state,
            today_state_or_empty,
        )
        from utils.theme_map_store import get_latest_map_by_codes

        settings = None
        for db in get_db():
            settings = get_auto_trade_settings_row(db)
            break
        st = today_state_or_empty()
        if rebuild or not (st.get("candidates") or []):
            prev = dict(st)
            try:
                limit = max(1, int(getattr(settings, "jongga_rank_limit", None) or 50))
            except (TypeError, ValueError):
                limit = 50
            res = await kiwoom_api.get_volume_rank(
                market="000", sort_tp="3", limit=limit, screener_filters=True,
            )
            if not res.get("success"):
                return {
                    "success": False,
                    "error": res.get("error") or "거래대금순 조회 실패",
                    "items": [],
                    "state": st,
                }
            items = (res.get("items") or [])[:limit]
            codes = [
                kiwoom_api.normalize_stock_code(it.get("stock_code", ""))
                for it in items if it.get("stock_code")
            ]
            theme_map = {}
            for db in get_db():
                theme_map = get_latest_map_by_codes(codes, session=db) or {}
                break
            # ka10030에 고가 없음 → 최강테마 후보만 일봉으로 눌림 산출
            st = await build_session_payload_async(
                kiwoom_api,
                items=items,
                theme_map=theme_map,
                w_pullback=float(getattr(settings, "jongga_w_pullback", 1.0) or 1.0),
                w_amount=float(getattr(settings, "jongga_w_amount", 1.0) or 1.0),
                w_change=float(getattr(settings, "jongga_w_change", 1.0) or 1.0),
            )
            # 기존 pick 상태 유지
            if prev.get("biz_date") == st.get("biz_date"):
                st["picked_code"] = prev.get("picked_code")
                st["auto_fired"] = prev.get("auto_fired")
                if prev.get("status") in ("picked", "auto", "done"):
                    st["status"] = prev.get("status")
            save_jongga_state(st)

        # 캐시 상태에도 시총 보강 (마트 조회는 가벼움)
        cands = st.get("candidates") or []
        if cands and any(c.get("market_cap") is None for c in cands):
            attach_market_caps(cands)
            auto = st.get("auto_pick")
            if auto:
                for c in cands:
                    if str(c.get("stock_code")) == str(auto.get("stock_code")):
                        if c.get("market_cap") is not None:
                            auto["market_cap"] = c["market_cap"]
                        break

        return {
            "success": True,
            "items": st.get("candidates") or [],
            "total": len(st.get("candidates") or []),
            "strongest_theme": st.get("strongest_theme"),
            "theme_rank": st.get("theme_rank") or [],
            "auto_pick": st.get("auto_pick"),
            "picked_code": st.get("picked_code"),
            "status": st.get("status"),
            "use_jongga": bool(getattr(settings, "use_jongga", False)),
            "score_weights": {
                "pullback": float(getattr(settings, "jongga_w_pullback", 1.0) or 1.0),
                "amount": float(getattr(settings, "jongga_w_amount", 1.0) or 1.0),
                "change": float(getattr(settings, "jongga_w_change", 1.0) or 1.0),
            },
            "score_hint": (
                "눌림 = 당일 15분봉 고가 대비 하락률. "
                "스코어 = min-max(눌림·대금·등락) 가중합."
            ),
            "pick_window": {
                "start": getattr(settings, "jongga_trade_start_time", None) or "14:30",
                "end": getattr(settings, "jongga_pick_end_time", None) or "14:40",
            },
        }
    except Exception as e:
        logger.error(f"종가배팅 후보 조회 오류: {e}")
        raise HTTPException(status_code=500, detail="종가배팅 후보 조회 중 오류가 발생했습니다.")


@router.post("/jongga/pick")
async def pick_jongga_candidate(body: JonggaPickRequest):
    """대시보드에서 종가배팅 후보 1종 선택 → 매수 신호 생성."""
    try:
        from managers.signal_manager import SignalType, signal_manager
        from utils.auto_trade_engine import allows_strategy_new_buy, is_strategy_slot_available
        from utils.jongga_engine import (
            GATE_PACK,
            STRATEGY_KEY,
            find_candidate,
            save_jongga_state,
            today_state_or_empty,
        )

        settings = None
        for db in get_db():
            settings = get_auto_trade_settings_row(db)
            break
        if not settings or not getattr(settings, "use_jongga", False):
            raise HTTPException(status_code=400, detail="종가배팅이 비활성입니다.")

        allowed, reason = allows_strategy_new_buy(settings, STRATEGY_KEY)
        if not allowed:
            raise HTTPException(status_code=400, detail=reason or "종가배팅 시간 외")

        st = today_state_or_empty()
        if st.get("picked_code") or st.get("auto_fired"):
            raise HTTPException(status_code=400, detail="이미 종목이 선택되었거나 자동매수가 진행됐습니다.")

        code = kiwoom_api.normalize_stock_code(body.stock_code or "")
        cand = find_candidate(st, code)
        if not cand:
            raise HTTPException(status_code=404, detail="당일 종가배팅 후보에 없는 종목입니다.")

        for db in get_db():
            if not is_strategy_slot_available(settings, db, STRATEGY_KEY, for_new_signal=True):
                raise HTTPException(status_code=400, detail="종가배팅 슬롯이 없습니다.")
            break

        try:
            price = int(cand.get("current_price") or 0)
        except (TypeError, ValueError):
            price = 0
        if price <= 0:
            price = await kiwoom_api.get_current_price(code) or 0
        if not price:
            raise HTTPException(status_code=400, detail="현재가를 조회할 수 없습니다.")

        name = cand.get("stock_name") or code
        from utils.jongga_engine import ensure_leg_state, mark_leg, pig_split_enabled

        split_on = pig_split_enabled(settings)
        from managers.auto_trade_scanner import AUTO_TRADE_CONDITION_ID
        ok, msg = await signal_manager.create_signal_detail(
            condition_id=AUTO_TRADE_CONDITION_ID,
            stock_code=code,
            stock_name=name,
            signal_type=SignalType.STRATEGY,
            additional_data={
                "current_price": int(price),
                "change_rate": cand.get("change_rate"),
                "source": STRATEGY_KEY,
                "strategy": STRATEGY_KEY,
                "gate_pack": GATE_PACK,
                "theme": cand.get("theme"),
                "pullback_pct": cand.get("pullback_pct"),
                "trade_amount": cand.get("trade_amount"),
                "score": cand.get("score"),
                "jongga_mode": "user_pick",
                "entry_leg": 1,
                "jongga_entry_leg": 1,
                "jongga_pig_split": split_on,
                "order_ready": True,
            },
        )
        if not ok:
            raise HTTPException(status_code=400, detail=msg or "신호 생성 실패")

        st["picked_code"] = code
        st["status"] = "leg1" if split_on else "picked"
        ensure_leg_state(st)
        mark_leg(st, 1, done=True, reason="user_pick")
        save_jongga_state(st)
        log_activity(
            "BUY",
            f"종가배팅 사용자 선택: {name}({code}) 테마={cand.get('theme')}",
            "info",
            stock_code=code,
        )
        return {"success": True, "stock_code": code, "stock_name": name, "message": msg}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"종가배팅 선택 오류: {e}")
        raise HTTPException(status_code=500, detail="종가배팅 선택 중 오류가 발생했습니다.")


# ===== 급등 종목 조회 API =====
