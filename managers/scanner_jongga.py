"""자동매매 스캐너 — 종가배팅 세션 스캔·시가 물타기·피그 레그."""
import logging
from typing import Dict, List, Optional, Tuple
from api.kiwoom_api import KiwoomAPI
from core.config import Config
from core.models import AutoTradeSettings, Position, PositionBuyFill, SellOrder, get_db
from managers.signal_manager import SignalType, signal_manager
from utils.auto_trade_engine import evaluate_gate_pack
from utils.auto_trade_activity_log import log_activity
from utils.datetime_kst import kst_day_start_utc_naive, utc_now_naive
from managers.scanner_helpers import AUTO_TRADE_CONDITION_ID

logger = logging.getLogger(__name__)


class JonggaScanMixin:
    """종가배팅 전용 스캔 (AutoTradeScanner 믹스인)."""

    async def _record_jongga_auto_miss(
        self,
        st: Dict,
        *,
        reason: str,
        code: str = "",
        name: str = "",
        auto: Optional[Dict] = None,
        save_jongga_state=None,
    ) -> None:
        """pick_end 이후 1차 자동매수 미실행 — 체결 로그(FAILED) + 활동 로그에 사유 1회 기록."""
        if st.get("auto_miss_logged") or st.get("auto_fired") or st.get("picked_code"):
            return
        reason = (reason or "사유 미기록").strip()[:255] or "사유 미기록"
        auto = auto or {}
        code = KiwoomAPI.normalize_stock_code(
            code or auto.get("stock_code") or st.get("auto_pick_code") or ""
        ) or "JONGGA"
        name = (
            name
            or auto.get("stock_name")
            or (None if code == "JONGGA" else code)
            or "종가배팅"
        )
        st["auto_miss_logged"] = True
        st["auto_miss_reason"] = reason
        st["last_auto_skip_reason"] = reason
        st["status"] = "auto_miss"
        if code and code != "JONGGA":
            st["auto_pick_code"] = code
        if save_jongga_state:
            save_jongga_state(st)

        prefix = f"종가배팅 자동매수 미실행: {name}({code}) · {reason}"
        logger.warning(f"📈 [AUTO_SCANNER] {prefix}")
        log_activity("BUY", prefix, "warn", stock_code=code, strategy="jongga")

        meta = {
            "source": "jongga",
            "strategy": "jongga",
            "gate_pack": "jongga_closing",
            "jongga_mode": "auto_miss",
            "theme": auto.get("theme"),
            "pullback_pct": auto.get("pullback_pct"),
            "score": auto.get("score"),
            "entry_leg": 1,
            "jongga_entry_leg": 1,
            "order_ready": False,
        }
        try:
            ok, detail = await signal_manager.record_failed_signal(
                condition_id=AUTO_TRADE_CONDITION_ID,
                stock_code=code,
                stock_name=name,
                signal_type=SignalType.STRATEGY,
                failure_reason=f"종가배팅 자동매수 미실행: {reason}",
                additional_data=meta,
            )
            if not ok:
                logger.info(
                    f"📈 [AUTO_SCANNER] 종가배팅 실패 이력 DB 스킵 ({detail})"
                )
        except Exception as e:
            logger.warning(f"📈 [AUTO_SCANNER] 종가배팅 실패 이력 저장 오류: {e}")

        try:
            from notifications.trade_alert import (
                is_buy_slot_capacity_reason,
                notify_buy_slot_blocked_async,
            )
            if is_buy_slot_capacity_reason(reason):
                await notify_buy_slot_blocked_async(
                    stock_name=name,
                    stock_code=code,
                    reason=reason,
                    strategy="jongga",
                )
        except Exception as e:
            logger.warning(f"📈 [AUTO_SCANNER] 종가배팅 슬롯 알림 오류: {e}")

    async def _select_jongga_candidate_with_balance_guard(
        self,
        state: Dict,
    ) -> Tuple[Optional[Dict], Optional[str]]:
        """후보 순서대로 실제 잔고를 확인하고, 유령 포지션은 정리한다."""
        candidates = list(state.get("candidates") or [])
        if not candidates:
            return None, "자동매수 후보 없음"
        account_number = (
            Config.KIWOOM_MOCK_ACCOUNT_NUMBER
            if Config.KIWOOM_USE_MOCK_ACCOUNT
            else Config.KIWOOM_ACCOUNT_NUMBER
        )
        balance = await self.kiwoom_api.get_account_balance(account_number)
        if not balance or balance.get("_error"):
            return None, "종가배팅 매수 보류: 계좌 보유종목 확인 실패"
        holdings = balance.get("stk_acnt_evlt_prst")
        if not isinstance(holdings, list):
            return None, "종가배팅 매수 보류: 계좌 보유종목 확인 실패"
        qty_by_code = {}
        for holding in holdings:
            code = KiwoomAPI.normalize_stock_code(holding.get("stk_cd", ""))
            try:
                qty = int(str(holding.get("qty") or 0).replace(",", ""))
            except (TypeError, ValueError):
                qty = 0
            if code:
                qty_by_code[code] = qty

        blocked = []
        for candidate in candidates:
            code = KiwoomAPI.normalize_stock_code(candidate.get("stock_code", ""))
            if not code:
                continue
            actual_qty = qty_by_code.get(code, 0)
            for db in get_db():
                rows = db.query(Position).filter(
                    Position.stock_code == code,
                    Position.status == "HOLDING",
                ).all()
                if actual_qty <= 0:
                    for position in rows:
                        pending = db.query(SellOrder).filter(
                            SellOrder.position_id == position.id,
                            SellOrder.status.in_(("PENDING", "ORDERED")),
                        ).first()
                        if pending:
                            blocked.append(
                                f"{candidate.get('stock_name') or code}: 기존 매도 주문 진행 중"
                            )
                            break
                        position.status = "MANUAL_SELL"
                        position.sell_time = utc_now_naive()
                    else:
                        if rows:
                            db.commit()
                            log_activity(
                                "SELL",
                                f"종가배팅 유령 포지션 정리 후 매수 허용: {candidate.get('stock_name') or code}({code})",
                                "warn",
                                stock_code=code,
                                strategy="jongga",
                            )
                        return candidate, None
                else:
                    details = ", ".join(
                        f"{p.strategy_key or 'legacy'} #{p.id} {int(p.buy_quantity or 0)}주"
                        for p in rows
                    ) or "DB 포지션 없음"
                    reason = f"기존 실제 잔고 {actual_qty}주 존재 ({details})"
                    blocked.append(f"{candidate.get('stock_name') or code}: {reason}")
                    try:
                        from notifications.trade_alert import notify_buy_slot_blocked_async
                        await notify_buy_slot_blocked_async(
                            stock_name=candidate.get("stock_name") or code,
                            stock_code=code,
                            reason=f"종가배팅 매수 차단: {reason}",
                            strategy="jongga",
                        )
                    except Exception as e:
                        logger.warning(f"📈 [AUTO_SCANNER] 종가배팅 잔고 차단 알림 실패: {e}")
                break

        return None, "종가배팅 후보 잔고 충돌: " + "; ".join(blocked[:3])

    async def _scan_jongga_session(self, settings: AutoTradeSettings) -> int:
        """종가배팅: 14:30 후보 구축 → 미선택 시 pick_end 이후 자동매수 1건."""
        if not getattr(settings, "use_jongga", False):
            return 0

        from utils.auto_trade_engine import (
            allows_strategy_new_buy,
            is_strategy_slot_available,
            _count_strategy_slots,
            effective_jongga_max_slots,
        )
        from utils.jongga_engine import (
            GATE_PACK,
            STRATEGY_KEY,
            build_session_payload_async,
            ensure_leg_state,
            mark_leg,
            past_pick_end,
            pig_split_enabled,
            save_jongga_state,
            today_state_or_empty,
        )
        from utils.theme_map_store import get_latest_map_by_codes

        # 선택 창 전이라도 상태 갱신은 스킵; 자동매수는 pick_end 이후 grace 포함
        allowed, allow_reason = allows_strategy_new_buy(settings, STRATEGY_KEY)
        in_window = allowed
        after_pick = past_pick_end(settings)
        if not in_window and not after_pick:
            return 0

        st = today_state_or_empty()
        # 이미 1차 신호/선택 완료·미실행 기록 완료면 세션(1차)은 스킵 — 2·3차는 _scan_jongga_pig_legs
        if st.get("picked_code") or st.get("auto_fired") or st.get("auto_miss_logged") or st.get("status") in (
            "picked", "auto", "done", "leg1", "leg2", "leg3", "leg3_skip", "auto_miss",
        ):
            return 0

        # 후보가 없거나 오래된 경우 재구축 (슬롯 포화여도 후보·알림은 유지)
        need_build = not (st.get("candidates") or [])
        if need_build or st.get("status") in ("idle", None):
            try:
                limit = max(1, int(getattr(settings, "jongga_rank_limit", None) or 50))
            except (TypeError, ValueError):
                limit = 50
            res = await self.kiwoom_api.get_volume_rank(
                market="000",
                sort_tp="3",
                limit=limit,
                screener_filters=True,
            )
            if not res.get("success"):
                err = res.get("error") or "거래대금순 조회 실패"
                logger.warning(f"📈 [AUTO_SCANNER] 종가배팅 거래대금순 실패: {err}")
                if after_pick:
                    st["last_auto_skip_reason"] = f"거래대금순 실패: {err}"
                    if not allowed:
                        await self._record_jongga_auto_miss(
                            st,
                            reason=st["last_auto_skip_reason"],
                            save_jongga_state=save_jongga_state,
                        )
                return 0
            items = (res.get("items") or [])[:limit]
            codes = [
                KiwoomAPI.normalize_stock_code(it.get("stock_code", ""))
                for it in items
                if it.get("stock_code")
            ]
            theme_map: Dict = {}
            for db in get_db():
                theme_map = get_latest_map_by_codes(codes, session=db) or {}
                break

            # ka10030에 고가 없음 → 최강테마 후보만 일봉으로 눌림 산출
            payload = await build_session_payload_async(
                self.kiwoom_api,
                items=items,
                theme_map=theme_map,
                w_pullback=float(getattr(settings, "jongga_w_pullback", 1.0) or 1.0),
                w_amount=float(getattr(settings, "jongga_w_amount", 1.0) or 1.0),
                w_change=float(getattr(settings, "jongga_w_change", 1.0) or 1.0),
            )
            # 재구축 시에도 당일 스킵 사유 보존
            for k in ("last_auto_skip_reason", "telegram_notified", "telegram_notified_ok"):
                if st.get(k) is not None and k not in payload:
                    payload[k] = st.get(k)
            save_jongga_state(payload)
            st = payload
            theme = st.get("strongest_theme") or "?"
            n = len(st.get("candidates") or [])
            msg = f"종가배팅 후보 {n}개 · 최강테마 {theme}"
            logger.info(f"📈 [AUTO_SCANNER] {msg}")
            log_activity("SCANNER", msg, "info")
            self._log_strategy_candidates("종가배팅", st.get("candidates") or [])
            if not st.get("telegram_notified"):
                try:
                    from notifications.jongga_candidates_notify import (
                        notify_jongga_candidates_async,
                    )
                    ok = await notify_jongga_candidates_async(st)
                    st["telegram_notified"] = True
                    st["telegram_notified_ok"] = bool(ok)
                    save_jongga_state(st)
                    if ok:
                        log_activity("SCANNER", "종가배팅 후보 텔레그램 전송", "info")
                except Exception as e:
                    logger.warning(f"📈 [AUTO_SCANNER] 종가배팅 텔레그램 실패: {e}")
                    st["telegram_notified"] = True  # 스팸 방지 — 같은 세션 재시도 안 함
                    save_jongga_state(st)

        # 사용자 선택 대기 — pick_end 이전이면 신호 생성 안 함
        if not after_pick:
            return 0

        auto, balance_reason = await self._select_jongga_candidate_with_balance_guard(st)
        code = ""
        name = ""
        if auto:
            code = KiwoomAPI.normalize_stock_code(auto.get("stock_code", ""))
            name = auto.get("stock_name") or code

        # 매수 창 종료(grace 포함) — 마지막 스킵 사유로 미실행 확정
        if not allowed:
            reason = (
                st.get("last_auto_skip_reason")
                or allow_reason
                or "종가배팅 매수 시간 종료"
            )
            await self._record_jongga_auto_miss(
                st,
                reason=reason,
                code=code,
                name=name,
                auto=auto,
                save_jongga_state=save_jongga_state,
            )
            return 0

        slot_ok = True
        used = lim = 0
        for db in get_db():
            slot_ok = is_strategy_slot_available(
                settings, db, STRATEGY_KEY, for_new_signal=True
            )
            if not slot_ok:
                used = _count_strategy_slots(db, STRATEGY_KEY)
                lim = effective_jongga_max_slots(settings)
            break
        if not slot_ok:
            reason = f"종가배팅 슬롯 포화 ({used}/{lim})"
            await self._record_jongga_auto_miss(
                st,
                reason=reason,
                code=code,
                name=name,
                auto=auto,
                save_jongga_state=save_jongga_state,
            )
            return 0

        if not auto or not code:
            await self._record_jongga_auto_miss(
                st,
                reason=balance_reason or "자동매수 후보 없음",
                save_jongga_state=save_jongga_state,
            )
            return 0

        if await self._has_open_interest(code):
            await self._record_jongga_auto_miss(
                st,
                reason="이미 보유/매수대기",
                code=code,
                name=name,
                auto=auto,
                save_jongga_state=save_jongga_state,
            )
            return 0

        try:
            price = int(auto.get("current_price") or 0)
        except (TypeError, ValueError):
            price = 0
        if price <= 0:
            price = await self.kiwoom_api.get_current_price(code, allow_off_hours=True) or 0
        if not price:
            st["last_auto_skip_reason"] = "현재가 없음"
            save_jongga_state(st)
            self._log_scan_skip(name, code, "시세", "현재가 없음", strategy=STRATEGY_KEY)
            return 0

        cand_codes = [
            KiwoomAPI.normalize_stock_code(c.get("stock_code", ""))
            for c in (st.get("candidates") or [])
        ]
        gate_ctx = {
            "jongga_candidate_codes": cand_codes,
            "theme": auto.get("theme"),
            "pullback_pct": auto.get("pullback_pct"),
            "score": auto.get("score"),
            "entry_leg": 1,
        }
        gate_ok, gate_reason = await evaluate_gate_pack(
            self.kiwoom_api,
            settings,
            GATE_PACK,
            code,
            int(price),
            change_rate=auto.get("change_rate"),
            ctx=gate_ctx,
            skip_time_check=True,
        )
        if not gate_ok:
            st["last_auto_skip_reason"] = f"게이트: {gate_reason}"
            save_jongga_state(st)
            self._log_scan_skip(name, code, "게이트", gate_reason, strategy=STRATEGY_KEY)
            return 0

        split_on = pig_split_enabled(settings)
        ok, msg = await signal_manager.create_signal_detail(
            condition_id=AUTO_TRADE_CONDITION_ID,
            stock_code=code,
            stock_name=name,
            signal_type=SignalType.STRATEGY,
            additional_data={
                "current_price": int(price),
                "change_rate": auto.get("change_rate"),
                "source": STRATEGY_KEY,
                "strategy": STRATEGY_KEY,
                "gate_pack": GATE_PACK,
                "theme": auto.get("theme"),
                "pullback_pct": auto.get("pullback_pct"),
                "trade_amount": auto.get("trade_amount"),
                "score": auto.get("score"),
                "jongga_mode": "auto",
                "entry_leg": 1,
                "jongga_entry_leg": 1,
                "jongga_pig_split": split_on,
                "order_ready": True,
            },
        )
        if ok:
            st["auto_fired"] = True
            st["picked_code"] = code
            st["status"] = "leg1" if split_on else "auto"
            st.pop("last_auto_skip_reason", None)
            ensure_leg_state(st)
            mark_leg(st, 1, done=True, reason="auto_signal")
            save_jongga_state(st)
            info = (
                f"종가배팅 자동매수 신호(1차): {name}({code}) "
                f"테마={auto.get('theme')} 스코어={auto.get('score')}"
                + (" · 돼지물량분할" if split_on else "")
            )
            logger.info(f"📈 [AUTO_SCANNER] {info}")
            log_activity("SCANNER", info, "info", stock_code=code)
            return 1

        # 이미 대기/체결 등 확정 사유는 미실행으로 남기고, 그 외는 재시도
        definitive = any(
            k in (msg or "")
            for k in ("이미 ", "중복 신호", "DB 저장 실패")
        )
        st["last_auto_skip_reason"] = f"신호 생성 실패: {msg}"
        save_jongga_state(st)
        logger.warning(f"📈 [AUTO_SCANNER] 종가배팅 신호 실패: {msg}")
        if definitive:
            await self._record_jongga_auto_miss(
                st,
                reason=st["last_auto_skip_reason"],
                code=code,
                name=name,
                auto=auto,
                save_jongga_state=save_jongga_state,
            )
        return 0

    async def _scan_jongga_open_avg_down(self, settings: AutoTradeSettings) -> int:
        """전일 종가배팅 · 2차 미실행: 시초 갭(−avg_down%) 또는 손절 직전 2차 물타기."""
        if not getattr(settings, "use_jongga", False):
            return 0
        from utils.jongga_engine import (
            DEFAULT_AVG_DOWN_PCT,
            DEFAULT_STOP_LOSS_PCT,
            GATE_PACK,
            STRATEGY_KEY,
            in_open_avg_down_window,
            is_jongga_leg2_fill_note,
            is_jongga_open_avg_down_day,
            jongga_pct_stop_price,
            leg2_done_in_state,
            mark_open_avg_down,
            open_avg_down_done_in_state,
            open_avg_down_price_ok,
            pig_split_enabled,
            prev_session_state,
        )

        if not pig_split_enabled(settings):
            return 0

        prev = prev_session_state()
        if open_avg_down_done_in_state(prev):
            return 0

        in_open = in_open_avg_down_window()
        drop_pct = getattr(settings, "jongga_avg_down_pct", None)
        if drop_pct is None:
            drop_pct = DEFAULT_AVG_DOWN_PCT

        positions: List[Position] = []
        fills_by_pos: Dict[int, List[PositionBuyFill]] = {}
        for db in get_db():
            positions = (
                db.query(Position)
                .filter(
                    Position.status == "HOLDING",
                    Position.strategy_key == STRATEGY_KEY,
                )
                .all()
            )
            if positions:
                ids = [p.id for p in positions]
                fill_rows = (
                    db.query(PositionBuyFill)
                    .filter(PositionBuyFill.position_id.in_(ids))
                    .all()
                )
                for row in fill_rows:
                    fills_by_pos.setdefault(int(row.position_id), []).append(row)
            break

        created = 0
        for pos in positions:
            if not is_jongga_open_avg_down_day(getattr(pos, "buy_time", None)):
                continue
            code = KiwoomAPI.normalize_stock_code(pos.stock_code or "")
            if not code:
                continue
            if any(
                is_jongga_leg2_fill_note(getattr(f, "note", None))
                for f in fills_by_pos.get(int(pos.id), [])
            ):
                continue
            picked = KiwoomAPI.normalize_stock_code(prev.get("picked_code") or "")
            if picked and picked == code and leg2_done_in_state(prev):
                continue
            if await self._has_pending_signal_only(code):
                continue
            if await self._in_cooldown(code, min(60, int(settings.reorder_cooldown_sec or 300))):
                continue

            price = await self.kiwoom_api.get_current_price(code, allow_off_hours=True) or 0
            if not price:
                continue
            buy_px = int(getattr(pos, "buy_price", None) or 0)
            stored_stop = int(getattr(pos, "stop_loss_price", None) or 0)
            sl_pct = getattr(settings, "jongga_stop_loss_pct", None)
            if sl_pct is None:
                sl_pct = DEFAULT_STOP_LOSS_PCT
            calc_stop = jongga_pct_stop_price(buy_px, sl_pct) or 0
            stop_px = stored_stop if stored_stop > 0 else calc_stop
            ok_px, detail = open_avg_down_price_ok(
                buy_px,
                float(price),
                stop_px,
                drop_pct,
                in_open_window=in_open,
            )
            if not ok_px:
                continue

            name = pos.stock_name or code
            ok, msg = await signal_manager.create_signal_detail(
                condition_id=AUTO_TRADE_CONDITION_ID,
                stock_code=code,
                stock_name=name,
                signal_type=SignalType.STRATEGY,
                additional_data={
                    "current_price": int(price),
                    "source": "jongga_open_avg_down",
                    "strategy": STRATEGY_KEY,
                    "gate_pack": GATE_PACK,
                    "is_add_buy": True,
                    "entry_leg": 2,
                    "jongga_entry_leg": 2,
                    "jongga_pig_split": True,
                    "avg_down": True,
                    "open_avg_down": True,
                    "avg_down_pct": float(drop_pct),
                    "avg_down_buy_price": buy_px,
                    "avg_down_detail": detail,
                    "order_ready": True,
                },
            )
            if ok:
                if prev:
                    mark_open_avg_down(prev, done=True, reason=detail)
                label = "시초 물타기" if in_open else "손절 전 물타기"
                info = f"종가배팅 {label}(2차) 신호: {name}({code}) · {detail}"
                logger.info(f"📈 [AUTO_SCANNER] {info}")
                log_activity("SCANNER", info, "info", stock_code=code)
                created += 1
            else:
                logger.warning(f"📈 [AUTO_SCANNER] 종가배팅 손절 전 물타기 실패: {msg}")
        return created

    async def _scan_jongga_pig_legs(self, settings: AutoTradeSettings) -> int:
        """종가배팅 분할 2차(물타기)·3차(동시호가 호가벽) 추가매수."""
        if not getattr(settings, "use_jongga", False):
            return 0
        from utils.jongga_engine import (
            DEFAULT_AVG_DOWN_PCT,
            DEFAULT_LEG2_START,
            DEFAULT_LEG3_END,
            DEFAULT_LEG3_START,
            DEFAULT_PIG_LEVELS,
            DEFAULT_PIG_RATIO,
            GATE_PACK,
            STRATEGY_KEY,
            avg_down_ok,
            ensure_leg_state,
            in_hm_window,
            mark_leg,
            past_hm,
            pig_orderbook_verdict,
            pig_split_enabled,
            today_state_or_empty,
        )

        if not pig_split_enabled(settings):
            return 0

        st = today_state_or_empty()
        code = KiwoomAPI.normalize_stock_code(st.get("picked_code") or "")
        if not code:
            return 0
        ensure_leg_state(st)
        legs = st["legs"]

        # 1차 체결(HOLDING) 대기
        pos = None
        for db in get_db():
            pos = (
                db.query(Position)
                .filter(
                    Position.stock_code == code,
                    Position.status == "HOLDING",
                    Position.strategy_key == STRATEGY_KEY,
                    Position.buy_time >= kst_day_start_utc_naive(),
                )
                .first()
            )
            break
        if not pos:
            return 0

        name = pos.stock_name or code
        if await self._has_pending_signal_only(code):
            return 0
        if await self._in_cooldown(code, min(60, int(settings.reorder_cooldown_sec or 300))):
            return 0

        created = 0
        leg2_start = getattr(settings, "jongga_leg2_start_time", None) or DEFAULT_LEG2_START
        leg3_start = getattr(settings, "jongga_leg3_start_time", None) or DEFAULT_LEG3_START
        leg3_end = getattr(settings, "jongga_leg3_end_time", None) or DEFAULT_LEG3_END

        # ----- 2차 -----
        if not legs["2"].get("done") and not legs["2"].get("skipped"):
            if past_hm(leg2_start, DEFAULT_LEG2_START):
                # 3차 창에 들어가면 2차 조건 미충족 시 스킵 처리
                force_skip = past_hm(leg3_start, DEFAULT_LEG3_START)
                price = await self.kiwoom_api.get_current_price(
                    code, allow_off_hours=True,
                ) or 0
                if not price:
                    if force_skip:
                        mark_leg(st, 2, skipped=True, reason="현재가 없음")
                    return created

                ok2 = True
                reasons: List[str] = []

                # 물타기: 평단 대비 −N% (기본 2%)
                buy_px = int(getattr(pos, "buy_price", None) or 0)
                drop_pct = getattr(settings, "jongga_avg_down_pct", None)
                if drop_pct is None:
                    drop_pct = DEFAULT_AVG_DOWN_PCT
                avg_ok, avg_msg = avg_down_ok(buy_px, float(price), drop_pct)
                reasons.append(avg_msg)
                if not avg_ok:
                    ok2 = False

                if ok2:
                    ok, msg = await signal_manager.create_signal_detail(
                        condition_id=AUTO_TRADE_CONDITION_ID,
                        stock_code=code,
                        stock_name=name,
                        signal_type=SignalType.STRATEGY,
                        additional_data={
                            "current_price": int(price),
                            "source": "jongga_leg2",
                            "strategy": STRATEGY_KEY,
                            "gate_pack": GATE_PACK,
                            "is_add_buy": True,
                            "entry_leg": 2,
                            "jongga_entry_leg": 2,
                            "jongga_pig_split": True,
                            "avg_down": True,
                            "avg_down_pct": float(drop_pct),
                            "avg_down_buy_price": buy_px,
                            "avg_down_detail": avg_msg,
                            "order_ready": True,
                        },
                    )
                    if ok:
                        mark_leg(st, 2, done=True, reason="; ".join(reasons))
                        st["status"] = "leg2"
                        from utils.jongga_engine import save_jongga_state
                        save_jongga_state(st)
                        info = f"종가배팅 2차 신호: {name}({code}) · {'; '.join(reasons)}"
                        logger.info(f"📈 [AUTO_SCANNER] {info}")
                        log_activity("SCANNER", info, "info", stock_code=code)
                        created += 1
                        return created
                    logger.warning(f"📈 [AUTO_SCANNER] 종가배팅 2차 신호 실패: {msg}")
                elif force_skip:
                    reason = "; ".join(reasons) or "2차 조건 미충족"
                    mark_leg(st, 2, skipped=True, reason=reason)
                    skip_msg = f"종가배팅 2차 스킵: {name}({code}) · {reason}"
                    log_activity("SCANNER", skip_msg, "warn", stock_code=code)
                    # 1차 FILLED와 동일 종목이라 FAILED 행을 못 남김 → BUY 활동로그로 이력 보존
                    log_activity("BUY", skip_msg, "warn", stock_code=code, strategy="jongga")
                else:
                    logger.debug(
                        f"📈 [AUTO_SCANNER] 종가배팅 2차 대기 {name}: {'; '.join(reasons)}"
                    )
            return created

        # ----- 3차 (동시호가 돼지) -----
        if legs["3"].get("done") or legs["3"].get("skipped"):
            return created
        if not (legs["2"].get("done") or legs["2"].get("skipped")):
            return created

        in_auction = in_hm_window(
            leg3_start,
            leg3_end,
            default_start=DEFAULT_LEG3_START,
            default_end=DEFAULT_LEG3_END,
        )
        past_auction = past_hm(leg3_end, DEFAULT_LEG3_END)
        if not in_auction and not past_auction:
            return created
        if past_auction and not in_auction:
            mark_leg(st, 3, skipped=True, reason="동시호가 창 종료")
            st["status"] = "leg3_skip"
            from utils.jongga_engine import save_jongga_state
            save_jongga_state(st)
            skip_msg = f"종가배팅 3차 스킵: {name}({code}) · 동시호가 창 종료"
            log_activity("SCANNER", skip_msg, "warn", stock_code=code)
            log_activity("BUY", skip_msg, "warn", stock_code=code, strategy="jongga")
            return created

        price = await self.kiwoom_api.get_current_price(code, allow_off_hours=True) or 0
        if not price:
            return created

        try:
            snap = await self.kiwoom_api.get_stock_snapshot(code)
            snap_data = snap.get("snapshot") or {}
            if snap.get("success") and snap_data.get("orderbook_live"):
                orderbook = snap_data.get("orderbook") or []
            else:
                orderbook = []
                warn = (snap_data.get("warnings") or []) if snap.get("success") else [snap.get("error")]
                logger.warning(
                    f"📈 [AUTO_SCANNER] 종가배팅 3차 호가 비어있음 {code}: {warn}"
                )
        except Exception as e:
            logger.warning(f"📈 [AUTO_SCANNER] 종가배팅 3차 호가 실패 {code}: {e}")
            orderbook = []

        try:
            min_ratio = float(getattr(settings, "jongga_pig_bid_ask_ratio", None) or DEFAULT_PIG_RATIO)
        except (TypeError, ValueError):
            min_ratio = DEFAULT_PIG_RATIO
        try:
            levels = int(getattr(settings, "jongga_pig_levels", None) or DEFAULT_PIG_LEVELS)
        except (TypeError, ValueError):
            levels = DEFAULT_PIG_LEVELS

        verdict, detail = pig_orderbook_verdict(
            orderbook, levels=levels, min_ratio=min_ratio
        )
        ratio_s = detail.get("ratio")
        ratio_txt = f"{ratio_s:.2f}" if isinstance(ratio_s, (int, float)) else str(ratio_s)
        detail_msg = (
            f"bid={detail.get('bid_qty')} ask={detail.get('ask_qty')} ratio={ratio_txt}"
        )

        if verdict == "buy":
            ok, msg = await signal_manager.create_signal_detail(
                condition_id=AUTO_TRADE_CONDITION_ID,
                stock_code=code,
                stock_name=name,
                signal_type=SignalType.STRATEGY,
                additional_data={
                    "current_price": int(price),
                    "source": "jongga_leg3",
                    "strategy": STRATEGY_KEY,
                    "gate_pack": GATE_PACK,
                    "is_add_buy": True,
                    "entry_leg": 3,
                    "jongga_entry_leg": 3,
                    "jongga_pig_split": True,
                    "pig_verdict": verdict,
                    "pig_detail": detail,
                    "order_ready": True,
                },
            )
            if ok:
                mark_leg(st, 3, done=True, reason=f"돼지매수 {detail_msg}")
                st["status"] = "leg3"
                from utils.jongga_engine import save_jongga_state
                save_jongga_state(st)
                info = f"종가배팅 3차(돼지) 신호: {name}({code}) · {detail_msg}"
                logger.info(f"📈 [AUTO_SCANNER] {info}")
                log_activity("SCANNER", info, "info", stock_code=code)
                created += 1
            else:
                logger.warning(f"📈 [AUTO_SCANNER] 종가배팅 3차 신호 실패: {msg}")
        elif verdict == "sell":
            mark_leg(st, 3, skipped=True, reason=f"매도벽 {detail_msg}")
            st["status"] = "leg3_skip"
            from utils.jongga_engine import save_jongga_state
            save_jongga_state(st)
            skip_msg = f"종가배팅 3차 스킵(매도벽): {name}({code}) · {detail_msg}"
            log_activity("SCANNER", skip_msg, "warn", stock_code=code)
            log_activity("BUY", skip_msg, "warn", stock_code=code, strategy="jongga")
        else:
            logger.debug(
                f"📈 [AUTO_SCANNER] 종가배팅 3차 중립 대기 {name}: {detail_msg}"
            )
        return created
