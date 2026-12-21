"""자동매매 스캐너 — 스캔 대상 수집(관심종목·스크리너·MA1592·프랙탈)과 이격도 관측 로그."""
import asyncio
import logging
from typing import Dict, List, Optional
from sqlalchemy.orm import Session
from api.kiwoom_api import KiwoomAPI
from core.config import Config
from core.models import AutoTradeSettings, PendingBuySignal, get_db
from utils.auto_trade_engine import allows_strategy_new_buy
from utils.auto_trade_activity_log import log_activity
from managers.scanner_helpers import _DISPARITY_LOG_CONCURRENCY, effective_legacy_scan_limit

logger = logging.getLogger(__name__)


class ScanTargetsMixin:
    """스캔 대상 수집 (AutoTradeScanner 믹스인)."""

    async def _log_disparity_observations(self, targets: List[Dict]) -> None:
        """관찰용: 후보별 이격도(5/20) 계산 후 로그만 남긴다. 게이트·신호에는 미반영."""
        sem = asyncio.Semaphore(_DISPARITY_LOG_CONCURRENCY)
        stats = {"ok5": 0, "ok20": 0, "missing_price": 0, "missing_bars": 0}

        async def _worker(item: Dict) -> None:
            code = KiwoomAPI.normalize_stock_code(item.get("stock_code", ""))
            name = item.get("stock_name") or code
            src = item.get("source", "scanner")
            if not code:
                return

            # 관찰 단계에서는 추가 API 호출을 늘리지 않기 위해 현재가가 없으면 건너뛴다.
            try:
                price = int(item.get("current_price") or 0)
            except (TypeError, ValueError):
                price = 0
            if price <= 0:
                stats["missing_price"] += 1
                logger.info(f"📈 [AUTO_SCANNER][DISP] {name}({code}) src={src} disp5=N/A disp20=N/A reason=no_price")
                return

            async with sem:
                bars = await self.kiwoom_api.get_stock_chart_data(code, "1D")
            if not bars:
                stats["missing_bars"] += 1
                logger.info(f"📈 [AUTO_SCANNER][DISP] {name}({code}) src={src} disp5=N/A disp20=N/A reason=no_bars")
                return

            disp5 = self._calc_disparity(price, bars, 5)
            disp20 = self._calc_disparity(price, bars, 20)
            if disp5 is not None:
                stats["ok5"] += 1
            if disp20 is not None:
                stats["ok20"] += 1
            d5 = f"{disp5:.2f}" if disp5 is not None else "N/A"
            d20 = f"{disp20:.2f}" if disp20 is not None else "N/A"
            logger.info(f"📈 [AUTO_SCANNER][DISP] {name}({code}) src={src} disp5={d5} disp20={d20}")

        await asyncio.gather(*(_worker(item) for item in targets))
        log_activity(
            "SCANNER",
            (
                f"이격도 관찰 — 대상 {len(targets)} · "
                f"5일계산 {stats['ok5']} · 20일계산 {stats['ok20']} · "
                f"가격없음 {stats['missing_price']} · 차트없음 {stats['missing_bars']}"
            ),
            "info",
            disparity_stats=dict(stats),
        )

    @staticmethod
    def _calc_disparity(current_price: int, bars: List[Dict], period: int) -> Optional[float]:
        closes: List[int] = []
        for bar in bars:
            v = bar.get("close")
            try:
                c = int(v or 0)
            except (TypeError, ValueError):
                c = 0
            if c > 0:
                closes.append(c)
        if len(closes) < period:
            return None
        ma = sum(closes[-period:]) / period
        if ma <= 0:
            return None
        return float(current_price) / ma * 100.0

    async def _collect_targets(self, settings: AutoTradeSettings) -> List[Dict]:
        """관심·상따·돌파·프랙탈을 먼저 모은 뒤, 잔여 자리를 레거시(거래대금 상위)로 채운다.

        총 스캔 대상은 SCAN_TARGET_TOTAL_LIMIT(기본 60)을 넘지 않도록
        레거시 상위 N을 동적으로 축소한다.
        """
        by_code: Dict[str, Dict] = {}
        total_limit = max(1, int(getattr(Config, "SCAN_TARGET_TOTAL_LIMIT", None) or 60))
        screener_cap = max(0, int(Config.SCREENER_CANDIDATE_LIMIT or 20))

        # 1) 관심종목 (설정 textarea)
        for code in self._parse_watchlist(settings.watchlist_codes):
            by_code.setdefault(code, {"stock_code": code, "stock_name": code, "source": "watchlist"})

        # 2) 상따 유니버스 — ka10027 등락률상위 풀 → 거래대금순 상위 N
        sangtta_time_ok, sangtta_time_reason = allows_strategy_new_buy(settings, "sangtta")
        if getattr(settings, "use_sangtta", True) and not sangtta_time_ok:
            logger.debug(f"📈 [AUTO_SCANNER] 상따 후보 수집 스킵 ({sangtta_time_reason})")
        elif getattr(settings, "use_sangtta", True):
            try:
                sang_limit = max(1, int(Config.SANGTTA_CANDIDATE_LIMIT or 20))
                sang_pool = max(sang_limit * 5, 100)
                sang_res = await self.kiwoom_api.get_change_rate_rank(
                    limit=sang_pool, sangtta_filters=True,
                )
                if not sang_res.get("success"):
                    logger.warning(
                        f"📈 [AUTO_SCANNER] 상따 등락률상위 조회 실패: {sang_res.get('error')}"
                    )
                sang_raw = sang_res.get("items") or []
                sang_items = KiwoomAPI.cap_by_trade_amount(sang_raw, sang_limit)
                for it in sang_items:
                    code = it.get("stock_code")
                    if not code:
                        continue
                    by_code[code] = {**it, "source": "sangtta"}
                n = len(sang_items)
                min_chg = sang_res.get("min_change_rate")
                logger.info(
                    f"📈 [AUTO_SCANNER] 상따 후보 수집 — {n}개 "
                    f"(ka10027 등락≥{min_chg}% · 거래대금순 상위 {sang_limit} "
                    f"· 풀 {len(sang_raw)} · 관리제외·천원↑·대금10억↑·ETF제외)"
                )
                self._log_strategy_candidates("상따", sang_items)
            except Exception as e:
                logger.debug(f"📈 [AUTO_SCANNER] 상따 후보 수집 중 오류: {e}")
        else:
            logger.info("📈 [AUTO_SCANNER] 상따 스캔 스킵 (전략 OFF)")

        # 3) 과매도 돌파 전용 조건식 — 다른 유니버스와 합치지 않고 source로 전략을 고정
        from utils.screener_targets import fetch_condition_target_items, parse_condition_names

        try:
            breakout_names = parse_condition_names(
                getattr(settings, "breakout_condition_names", None)
            )
            breakout_time_ok, breakout_time_reason = allows_strategy_new_buy(settings, "breakout")
            if getattr(settings, "use_breakout", False) and breakout_names and not breakout_time_ok:
                logger.debug(f"📈 [AUTO_SCANNER] 돌파 후보 수집 스킵 ({breakout_time_reason})")
            elif getattr(settings, "use_breakout", False) and breakout_names:
                breakout_items, breakout_errs = await fetch_condition_target_items(
                    self.kiwoom_api, breakout_names,
                )
                if breakout_errs:
                    logger.warning(
                        f"📈 [AUTO_SCANNER] 돌파 조건식 조회 실패: {', '.join(breakout_errs)}"
                    )
                for it in breakout_items or []:
                    code = it.get("stock_code")
                    if code and by_code.get(code, {}).get("source") != "sangtta":
                        by_code[code] = {**it, "source": "breakout"}
                n = len(breakout_items or [])
                logger.info(
                    f"📈 [AUTO_SCANNER] 돌파 후보 수집 — {n}개 "
                    f"(설정: {', '.join(breakout_names)})"
                )
                self._log_strategy_candidates("돌파", breakout_items or [])
        except Exception as e:
            logger.debug(f"📈 [AUTO_SCANNER] 돌파 후보 수집 중 오류: {e}")

        # 4) 프랙탈 스캘핑 — HTS 조건식 + WATCHING 스티키 (동시 5)
        try:
            fractal_names = parse_condition_names(
                getattr(settings, "fractal_condition_names", None)
            )
            fractal_time_ok, fractal_time_reason = allows_strategy_new_buy(settings, "fractal")
            if getattr(settings, "use_fractal", False) and fractal_names and not fractal_time_ok:
                # 이미 WATCHING 중인 스티키 종목은 시간 외에도 유지·재평가한다
                logger.debug(f"📈 [AUTO_SCANNER] 프랙탈 신규 후보 수집 스킵 ({fractal_time_reason})")
                sticky = self._fractal_sticky_watching()
                for code, meta in sticky:
                    src = by_code.get(code, {}).get("source")
                    if src in ("sangtta", "breakout"):
                        continue
                    by_code[code] = {
                        "stock_code": code,
                        "stock_name": meta.get("stock_name") or code,
                        "current_price": meta.get("current_price"),
                        "change_rate": meta.get("change_rate"),
                        "source": "fractal",
                        "fractal_sticky": True,
                    }
            elif getattr(settings, "use_fractal", False) and fractal_names:
                from utils.auto_trade_engine import effective_fractal_watch_slots

                watch_limit = effective_fractal_watch_slots(settings)
                fractal_items, fractal_errs = await fetch_condition_target_items(
                    self.kiwoom_api, fractal_names,
                )
                if fractal_errs:
                    logger.warning(
                        f"📈 [AUTO_SCANNER] 프랙탈 조건식 조회 실패: {', '.join(fractal_errs)}"
                    )
                sticky = self._fractal_sticky_watching()
                sticky_codes = {c for c, _ in sticky}
                for code, meta in sticky:
                    src = by_code.get(code, {}).get("source")
                    if src in ("sangtta", "breakout"):
                        continue
                    by_code[code] = {
                        "stock_code": code,
                        "stock_name": meta.get("stock_name") or code,
                        "current_price": meta.get("current_price"),
                        "change_rate": meta.get("change_rate"),
                        "source": "fractal",
                        "fractal_sticky": True,
                    }
                hts_new = []
                for it in fractal_items or []:
                    code = it.get("stock_code")
                    if not code or code in sticky_codes:
                        continue
                    src = by_code.get(code, {}).get("source")
                    if src in ("sangtta", "breakout"):
                        continue
                    hts_new.append(it)
                remaining = max(0, watch_limit - len(sticky_codes))
                capped_new = KiwoomAPI.cap_by_trade_amount(hts_new, remaining) if remaining else []
                for it in capped_new:
                    code = it.get("stock_code")
                    if code:
                        by_code[code] = {**it, "source": "fractal"}
                logger.info(
                    f"📈 [AUTO_SCANNER] 프랙탈 후보 — HTS {len(fractal_items or [])} "
                    f"스티키 {len(sticky_codes)} 신규 {len(capped_new)} "
                    f"(WATCHING≤{watch_limit} · {', '.join(fractal_names)})"
                )
                self._log_strategy_candidates(
                    "프랙탈",
                    [by_code[c] for c in list(by_code) if by_code[c].get("source") == "fractal"],
                )
        except Exception as e:
            logger.debug(f"📈 [AUTO_SCANNER] 프랙탈 후보 수집 중 오류: {e}")

        # 4b) MA1592 — L1 대금상위 → L2 GC 장부 → L3는 장부만 스캔
        # 장부편입(sync_universe_from_condition)은 시간창과 무관하게 항상 실행해
        # 스티키 유니버스를 축적한다. 실제 매수 후보(by_code)에 추가하는 것만
        # 매수 시간창 내에서만 허용한다.
        try:
            ma1592_time_ok, ma1592_time_reason = allows_strategy_new_buy(settings, "ma1592")
            if getattr(settings, "use_ma1592", False):
                # 시간창 내: 장부편입 + L3 스캔 결과 → by_code
                # 시간창 외: 장부편입만 실행 (빈 dict 전달 → by_code 미반영)
                scan_target = by_code if ma1592_time_ok else {}
                if not ma1592_time_ok:
                    logger.debug(
                        f"📈 [AUTO_SCANNER] MA1592 L3 스캔 스킵 ({ma1592_time_reason})"
                        f" — 장부편입은 계속 실행"
                    )
                await self._collect_ma1592_targets(settings, scan_target)
        except Exception as e:
            logger.debug(f"📈 [AUTO_SCANNER] MA1592 후보 수집 중 오류: {e}")

        # 5) 레거시 — 잔여 자리만큼 거래대금 상위 (총한도 초과 시 여기서 축소)
        reserved = len(by_code)
        legacy_limit = effective_legacy_scan_limit(total_limit, screener_cap, reserved)
        capped_legacy: Dict[str, Dict] = {}
        volume_items: List[Dict] = []

        legacy_time_ok, legacy_time_reason = allows_strategy_new_buy(settings, "legacy")
        if not getattr(settings, "use_legacy", True):
            logger.info("📈 [AUTO_SCANNER] 레거시 스캔 스킵 (전략 OFF)")
        elif not legacy_time_ok:
            logger.info(f"📈 [AUTO_SCANNER] 레거시 스캔 스킵 ({legacy_time_reason})")
        elif legacy_limit <= 0:
            logger.info(
                f"📈 [AUTO_SCANNER] 레거시 스캔 0 "
                f"(총한도 {total_limit} · 비레거시 {reserved} · 잔여 없음)"
            )
        else:
            # 중복(상따 등과 겹침) 대비로 잔여+편입 수만큼 조회 후 신규만 채움
            fetch_limit = min(150, max(legacy_limit + reserved, screener_cap, legacy_limit))
            min_chg = float(getattr(Config, "SCREENER_MIN_CHANGE_RATE", 0) or 0)
            max_chg = float(getattr(Config, "SCREENER_MAX_CHANGE_RATE", 0) or 0)
            min_amt = float(getattr(Config, "SCREENER_MIN_TRADE_AMOUNT_EOK", 0) or 0)
            res = await self.kiwoom_api.get_volume_rank(
                market="000",
                sort_tp="3",
                limit=fetch_limit,
                min_change_rate=min_chg or None,
                max_change_rate=max_chg or None,
                min_trade_amount_eok=min_amt or None,
            )
            if res.get("success"):
                volume_items = (res.get("items") or [])[:fetch_limit]
                excl_neg = int(res.get("excluded_negative_count") or 0)
                excl_oh = int(res.get("excluded_overheat_count") or 0)
                excl_amt = int(res.get("excluded_low_amount_count") or 0)
                floor = res.get("min_change_rate")
                ceil = res.get("max_change_rate")
                amt_floor = res.get("min_trade_amount_eok")
                band_s = (
                    f"등락{float(floor):g}~<{float(ceil):g}%"
                    if floor is not None and ceil is not None
                    else (f"등락≥{float(floor):g}%" if floor is not None else "등락률+")
                )
                if amt_floor is not None:
                    band_s = f"{band_s}·대금≥{float(amt_floor):g}억"
                if excl_neg or excl_oh or excl_amt:
                    parts = []
                    if excl_neg:
                        parts.append(f"미달 {excl_neg}")
                    if excl_oh:
                        parts.append(f"과열 {excl_oh}")
                    if excl_amt:
                        parts.append(f"대금 {excl_amt}")
                    logger.info(f"📈 [AUTO_SCANNER] 거래대금순 {band_s} 제외 {', '.join(parts)}건")
                if len(volume_items) < legacy_limit:
                    logger.warning(
                        f"📈 [AUTO_SCANNER] 스크리너 후보 {len(volume_items)}/{legacy_limit}개만 조회됨 "
                        f"(API 제한·페이징·{band_s} 필터)"
                    )
            else:
                err = res.get("error") or "조회 실패"
                logger.warning(f"📈 [AUTO_SCANNER] 거래대금 상위 조회 실패: {err}")
                log_activity("SCANNER", f"스크리너 조회 실패: {err}", "warn")

            def _trade_amt(row: Dict) -> float:
                for key in ("trade_amount", "trading_value", "trde_prica"):
                    try:
                        v = row.get(key)
                        if v is not None and str(v).strip() != "":
                            return float(v)
                    except (TypeError, ValueError):
                        continue
                return 0.0

            pool = []
            for it in volume_items:
                code = it.get("stock_code")
                if not code or code in by_code:
                    continue
                name = it.get("stock_name", "")
                if not KiwoomAPI._is_screener_stock(name, it.get("product_type")):
                    continue
                pool.append((code, {**it, "source": "screener"}))
            pool.sort(key=lambda pair: _trade_amt(pair[1]), reverse=True)
            capped_legacy = dict(pool[:legacy_limit])
            by_code.update(capped_legacy)

            # 📡 레거시 후보 → 실시간 현재가 구독 (3분봉 집계용)
            try:
                from managers.realtime_candle_manager import realtime_candle_manager  # noqa: PLC0415
                new_legacy_codes = [
                    c for c in capped_legacy
                    if not realtime_candle_manager.is_subscribed(c)
                ]
                if new_legacy_codes:
                    asyncio.create_task(
                        realtime_candle_manager.subscribe_batch(new_legacy_codes)
                    )
                    logger.info(
                        f"📡 [REALTIME_CANDLE] 레거시 후보 {len(new_legacy_codes)}종목 실시간 구독: "
                        f"{new_legacy_codes}"
                    )
            except Exception as _re:
                logger.warning(f"📡 [REALTIME_CANDLE] 레거시 후보 구독 실패: {_re}")

            logger.info(
                f"📈 [AUTO_SCANNER] 후보 수집 — 총한도 {total_limit} · 비레거시 {reserved} "
                f"· 레거시 상위 {legacy_limit}/{screener_cap} "
                f"({len(volume_items)}조회 → 스캔 {len(capped_legacy)})"
            )

        if len(by_code) > total_limit:
            logger.warning(
                f"📈 [AUTO_SCANNER] 스캔 대상 {len(by_code)} > 총한도 {total_limit} "
                f"(비레거시만으로 초과 — 레거시로 더 줄일 수 없음)"
            )

        return list(by_code.values())

    @staticmethod
    def _format_candidate_brief(item: Dict) -> str:
        code = item.get("stock_code") or "?"
        name = (item.get("stock_name") or "").strip() or code
        try:
            price = int(item.get("current_price") or 0)
        except (TypeError, ValueError):
            price = 0
        chg = item.get("change_rate")
        try:
            chg_s = f"{float(chg):+.2f}%" if chg is not None else "?"
        except (TypeError, ValueError):
            chg_s = "?"
        price_s = f"{price:,}" if price else "?"
        return f"{name}({code}) {price_s} {chg_s}"

    @classmethod
    def _log_strategy_candidates(cls, label: str, items: List[Dict]) -> None:
        """상따/돌파 편입 종목을 파일 로그에 남긴다."""
        if not items:
            logger.info(f"📈 [AUTO_SCANNER] [{label}] 편입 종목 없음")
            return
        briefs = [cls._format_candidate_brief(it) for it in items]
        # 한 줄에 过多하지 않게 상위 20개 + 나머지는 개수만
        shown = briefs[:20]
        extra = len(briefs) - len(shown)
        detail = ", ".join(shown)
        if extra > 0:
            detail = f"{detail} …외 {extra}개"
        logger.info(f"📈 [AUTO_SCANNER] [{label}] 편입 {len(briefs)}종목: {detail}")
        log_activity("SCANNER", f"[{label}] 편입 {len(briefs)}종목: {detail}", "info")

    async def _collect_ma1592_targets(
        self, settings: AutoTradeSettings, by_code: Dict[str, Dict],
    ) -> None:
        """L1 = HTS 조건식(기본 1592매매) 편입 → 장부 스티키.

        편입 → 장부(GC_WATCH). 조건식 이탈로는 빼지 않음.
        EMA15≤EMA92(추세 전환) 시 L3에서 장부 제거.
        """
        from utils.ma1592 import effective_l1_limit, get_universe_store, maintain_ma1592_universe, params_from_settings, select_l3_codes_for_scan, sync_universe_from_condition_async
        from utils.screener_targets import fetch_condition_target_items, parse_condition_names

        names = parse_condition_names(getattr(settings, "ma1592_condition_names", None))
        if not names:
            # 텔레그램 조건알림과 동일 기본값
            try:
                names = list(getattr(Config, "TELEGRAM_ALERT_CONDITION_NAMES", None) or [])
            except Exception:
                names = []
        if not names:
            names = [Config.MA1592_DEFAULT_CONDITION_NAME]

        store = get_universe_store()
        p = params_from_settings(settings)
        store.expire_stale(params=p)

        items, errs = await fetch_condition_target_items(self.kiwoom_api, names)
        if errs:
            logger.warning(f"📈 [AUTO_SCANNER] MA1592 조건식 조회 실패: {', '.join(errs)}")

        present: Dict[str, Dict] = {}
        for it in items or []:
            code = KiwoomAPI.normalize_stock_code(it.get("stock_code") or "")
            if not code:
                continue
            present[code] = {
                "stock_name": it.get("stock_name") or code,
                "current_price": it.get("current_price"),
            }

        stats = await sync_universe_from_condition_async(
            self.kiwoom_api,
            present,
            source="condition",
            params=p,
            store=store,
            cache_ttl_sec=float(getattr(Config, "MA1592_CHART_CACHE_TTL", 60) or 60),
        )

        # 📡 MA1592 장부 편입 종목 → 실시간 3분봉 자동 구독
        try:
            from managers.realtime_candle_manager import realtime_candle_manager  # noqa: PLC0415
            for _row in store.all_rows():
                _code = str(_row.stock_code or "").strip().lstrip("A")
                if _code and not realtime_candle_manager.is_subscribed(_code):
                    asyncio.create_task(realtime_candle_manager.subscribe(_code))
                    logger.info(f"📡 [REALTIME_CANDLE] MA1592 장부편입 실시간 구독: {_code} ({_row.stock_name})")
        except Exception as _ce:
            logger.warning(f"📡 [REALTIME_CANDLE] MA1592 장부편입 구독 실패: {_ce}")

        maint = await maintain_ma1592_universe(
            self.kiwoom_api, params=p, store=store,
            cache_ttl_sec=float(getattr(Config, "MA1592_CHART_CACHE_TTL", 60) or 60),
        )
        purged = maint.get("purged") or []
        trimmed = maint.get("trimmed") or []
        if purged:
            logger.info(
                f"📈 [AUTO_SCANNER] MA1592 추세전환 장부 정리: {', '.join(purged)}"
            )
        if trimmed:
            logger.info(
                f"📈 [AUTO_SCANNER] MA1592 관찰 상한 초과 정리: {', '.join(trimmed)}"
            )
        # 📡 장부에서 제거된 종목 → HOLDING 아니면 구독 해제
        _removed_codes = [c for c in (purged + trimmed) if c]
        if _removed_codes:
            try:
                from core.models import Position, get_db  # noqa: PLC0415
                from managers.realtime_candle_manager import realtime_candle_manager  # noqa: PLC0415
                holding_codes: set = set()
                for _db in get_db():
                    rows = _db.query(Position).filter(Position.status == "HOLDING").all()
                    holding_codes = {str(r.stock_code or "").strip().lstrip("A") for r in rows if r.stock_code}
                    break
                for _code in _removed_codes:
                    _c = str(_code).strip().lstrip("A")
                    if _c and _c not in holding_codes and realtime_candle_manager.is_subscribed(_c):
                        asyncio.create_task(realtime_candle_manager.unsubscribe(_c))
                        logger.info(f"📡 [REALTIME_CANDLE] MA1592 장부 제거 → 구독 해제: {_c}")
            except Exception as _ue:
                logger.warning(f"📡 [REALTIME_CANDLE] MA1592 장부 제거 구독 해제 실패: {_ue}")

        l3 = select_l3_codes_for_scan(store, params=p)
        l3_total = len(store.l3_codes())
        for code in l3:
            row = store.get(code)
            meta = present.get(code) or {}
            name = (row.stock_name if row else None) or meta.get("stock_name") or code
            by_code[code] = {
                "stock_code": code,
                "stock_name": name,
                "source": "ma1592",
                "current_price": meta.get("current_price"),
            }
        logger.info(
            f"📈 [AUTO_SCANNER] MA1592 — 조건 {', '.join(names)} · "
            f"편입스냅샷 {stats.get('present', 0)} · "
            f"+{stats.get('added', 0)}(스티키) · "
            f"거부 {stats.get('rejected', 0)} · "
            f"상한스킵 {stats.get('limit_skipped', 0)} · "
            f"L3관찰 {len(l3)}/{l3_total} (한도 {stats.get('l1_limit', effective_l1_limit(p))})"
        )
        self._log_strategy_candidates(
            "MA1592",
            [by_code[c] for c in l3 if c in by_code],
        )

    def _fractal_sticky_watching(self) -> List[tuple]:
        """프랙탈 WATCHING 종목 — HTS 이탈해도 관찰 유지."""
        from utils.auto_trade_engine import parse_signal_meta

        out = []
        for db in get_db():
            session: Session = db
            rows = (
                session.query(PendingBuySignal)
                .filter(PendingBuySignal.status == "WATCHING")
                .all()
            )
            for sig in rows:
                meta = parse_signal_meta(sig)
                if str(meta.get("strategy") or "") != "fractal":
                    continue
                code = KiwoomAPI.normalize_stock_code(sig.stock_code or "")
                if not code:
                    continue
                merged = dict(meta)
                merged["stock_name"] = sig.stock_name
                merged["detected_at"] = sig.detected_at
                out.append((code, merged))
            break
        return out

    def _fractal_sticky_meta(self, stock_code: str) -> Optional[Dict]:
        code = KiwoomAPI.normalize_stock_code(stock_code or "")
        for c, meta in self._fractal_sticky_watching():
            if c == code:
                return meta
        return None

    @staticmethod
    def _parse_watchlist(raw: Optional[str]) -> List[str]:
        if not raw:
            return []
        codes = []
        for part in raw.replace("\n", ",").split(","):
            c = part.strip().replace("A", "")
            if c.isdigit() and len(c) == 6:
                codes.append(c)
        return codes
