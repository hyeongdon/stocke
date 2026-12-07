"""
조건식 실시간 편입 알림 (CNSRREQ search_type=1).

정시 폴링만 쓰면 돌파 직후 조건식에서 빠지면 놓칩니다.
WebSocket 실시간 편입(REAL) 시점에 텔레그램을 보내고,
구독 직후 초기 스냅샷에 이미 들어 있는 종목도 프로세스당 1회 알립니다.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Dict, List, Optional, Tuple

from core.config import Config
from notifications.condition_alert import filter_conditions
from notifications.telegram_notifier import TelegramNotifier
from utils.datetime_kst import now_kst
from utils.public_urls import analysis_chart_reply_markup, analysis_chart_url

logger = logging.getLogger(__name__)

# 키움 REAL values.843 — 삽입(편입) / 삭제(이탈)
_INSERT_MARKERS = frozenset({"I", "i", "1", "+", "편입", "삽입"})
_DELETE_MARKERS = frozenset({"D", "d", "0", "-", "이탈", "삭제"})

# 알림 카테고리 설정 변경 확인 주기 / 무응답 시 재연결 기준
_NAMES_CHECK_SEC = 60.0
_IDLE_TIMEOUT_SEC = 120.0


def _dedup_sec() -> float:
    try:
        return max(30.0, float(getattr(Config, "TELEGRAM_CONDITION_REALTIME_DEDUP_SEC", 300) or 300))
    except (TypeError, ValueError):
        return 300.0


def _is_insert_event(values: Dict[str, Any]) -> bool:
    raw = values.get("843")
    if raw is None:
        raw = values.get("삽입삭제구분")
    mark = str(raw or "").strip()
    if mark in _INSERT_MARKERS:
        return True
    if mark in _DELETE_MARKERS:
        return False
    # 신호종류만 오는 환경 — 841에 편입 문구가 있으면 편입으로 간주
    kind = str(values.get("841") or "").strip()
    if "편입" in kind or "삽입" in kind:
        return True
    if "이탈" in kind or "삭제" in kind:
        return False
    # 구분값 없으면 편입으로 보수적 처리하지 않음(오탐 방지)
    return False


def _stock_code_from_values(values: Dict[str, Any], item: Dict[str, Any]) -> str:
    code = (
        values.get("9001")
        or values.get("jmcode")
        or item.get("item")
        or item.get("name")
        or ""
    )
    return str(code).replace("A", "").strip()


def _parse_real_items(msg: Dict[str, Any]) -> List[Tuple[str, Dict[str, Any], bool]]:
    """REAL 메시지 → [(stock_code, values, is_insert), ...]."""
    out: List[Tuple[str, Dict[str, Any], bool]] = []
    data = msg.get("data")
    if not isinstance(data, list):
        # 단일 flat REAL
        if msg.get("trnm") == "REAL" and isinstance(msg.get("values"), dict):
            data = [msg]
        else:
            return out
    for item in data:
        if not isinstance(item, dict):
            continue
        values = item.get("values") if isinstance(item.get("values"), dict) else item
        if not isinstance(values, dict):
            continue
        code = _stock_code_from_values(values, item)
        if not code:
            continue
        out.append((code, values, _is_insert_event(values)))
    return out


def build_entry_message(
    condition_name: str,
    stock_code: str,
    *,
    stock_name: str = "",
    values: Optional[Dict[str, Any]] = None,
) -> str:
    values = values or {}
    name = stock_name or str(values.get("302") or "").strip() or stock_code
    ts = now_kst().strftime("%Y-%m-%d %H:%M:%S")
    lines = [
        "🔔 조건식 편입",
        f"조건: {condition_name}",
        f"종목: {name}({stock_code})",
        f"시각: {ts}",
    ]
    chart = analysis_chart_url(stock_code)
    if chart:
        lines.append(f"차트: {chart}")
    return "\n".join(lines)


class ConditionRealtimeAlerter:
    """조건식 실시간 편입 → 텔레그램."""

    def __init__(
        self,
        api,
        notifier: Optional[TelegramNotifier] = None,
        names: Optional[List[str]] = None,
    ):
        self.api = api
        self.notifier = notifier or TelegramNotifier()
        self.names = names if names is not None else list(Config.TELEGRAM_ALERT_CONDITION_NAMES or [])
        self._ws = None
        self._seq_to_name: Dict[str, str] = {}
        self._code_names: Dict[str, str] = {}
        self._recent: Dict[Tuple[str, str], float] = {}
        # 초기 스냅샷 종목 — 재구독마다 다시 오지 않도록 프로세스 생애 1회
        self._snapshot_alerted: set[Tuple[str, str]] = set()
        self._stop = False

    def stop(self) -> None:
        self._stop = True

    def _market_block(self) -> Optional[str]:
        if not Config.TELEGRAM_ALERT_MARKET_HOURS_ONLY:
            return None
        from utils.market_hours import telegram_market_alert_block_reason
        return telegram_market_alert_block_reason()

    def _should_send(self, cond_key: str, code: str) -> bool:
        key = (cond_key, code)
        now = time.monotonic()
        last = self._recent.get(key, 0.0)
        if now - last < _dedup_sec():
            return False
        self._recent[key] = now
        # 오래된 키 정리
        if len(self._recent) > 500:
            cutoff = now - _dedup_sec()
            self._recent = {k: t for k, t in self._recent.items() if t >= cutoff}
        return True

    def _is_ma1592_condition(self, condition_name: str) -> bool:
        """텔레그램/설정에 잡힌 MA1592 조건식인지 (1592매매·레거시 1590매매)."""
        name = str(condition_name or "")
        if "1592" in name or "1590" in name:
            return True
        from utils.condition_code_sets import ALL_SETS
        # 분석 필터용 조건식(2060돌파임박 등)은 알림만 받고 MA1592 장부에는 넣지 않음
        if any(n == name for cs in ALL_SETS for n in cs.names):
            return False
        for kw in (self.names or []):
            if kw and kw in name:
                return True
        return False

    async def _ma1592_universe_on_insert(
        self, condition_name: str, code: str, values: Optional[Dict[str, Any]],
    ) -> None:
        if not self._is_ma1592_condition(condition_name):
            return
        try:
            from core.models import get_auto_trade_settings_row, get_db
            from utils.ma1592 import params_from_settings, upsert_from_condition_async

            settings = None
            for db in get_db():
                settings = get_auto_trade_settings_row(db)
                break
            p = params_from_settings(settings)

            sname = str((values or {}).get("302") or self._code_names.get(code) or "")
            try:
                price = int((values or {}).get("10") or 0)
            except (TypeError, ValueError):
                price = 0
            ttl = float(getattr(Config, "MA1592_CHART_CACHE_TTL", 60) or 60)
            ok, reason, _ = await upsert_from_condition_async(
                self.api,
                code,
                sname,
                price=price,
                source="condition_realtime",
                condition_label=condition_name,
                params=p,
                cache_ttl_sec=ttl,
            )
            if ok:
                logger.info(f"MA1592 유니버스 편입: {condition_name} {sname or code}({code})")
            else:
                logger.info(f"MA1592 유니버스 편입 거부: {code} ({reason})")
        except Exception as e:
            logger.debug(f"MA1592 유니버스 편입 오류: {e}")

    def _ma1592_universe_on_exit(self, condition_name: str, code: str) -> bool:
        """Deprecated: 조건식 이탈로 장부를 빼지 않음."""
        return False

    async def _resolve_stock_name(
        self,
        stock_code: str,
        values: Optional[Dict[str, Any]] = None,
    ) -> str:
        """REAL에 종목명이 없을 때 ka10001에서 종목명을 보강."""

        values = values or {}
        name = (
            self._code_names.get(stock_code, "")
            or str(values.get("302") or "").strip()
        )
        if name == stock_code:
            name = ""
        if name:
            return name

        try:
            code = self.api.normalize_stock_code(stock_code)
            resp = await self.api._request_stockinfo_tr("ka10001", {"stk_cd": code})
            if not resp.get("success"):
                logger.info(
                    f"종목명 보강 실패({stock_code}): "
                    f"{resp.get('error') or resp.get('return_msg') or 'unknown'}"
                )
                return name
            raw = resp.get("data") if isinstance(resp.get("data"), dict) else {}
            sn = str(
                raw.get("stk_nm")
                or raw.get("stock_name")
                or raw.get("302")
                or ""
            ).strip()
            if sn:
                name = sn
                self._code_names[stock_code] = sn
                self._code_names[code] = sn
            else:
                logger.info(f"종목명 보강 응답에 이름 없음({stock_code}): keys={list(raw.keys())[:12]}")
        except Exception as e:
            logger.warning(f"종목명 보강 예외({stock_code}): {e}")
        return name

    async def _notify_entry(
        self,
        condition_name: str,
        stock_code: str,
        values: Optional[Dict[str, Any]] = None,
    ) -> None:
        block = self._market_block()
        if block:
            logger.info(f"실시간 편입 알림 스킵({stock_code}): {block}")
            return
        if not self._should_send(condition_name, stock_code):
            logger.debug(f"실시간 편입 중복 스킵: {condition_name} {stock_code}")
            self._snapshot_alerted.add((condition_name, stock_code))
            return
        # 재구독 스냅샷이 같은 종목을 다시 알리지 않도록 표시
        self._snapshot_alerted.add((condition_name, stock_code))
        name = await self._resolve_stock_name(stock_code, values)
        msg = build_entry_message(
            condition_name, stock_code, stock_name=name, values=values,
        )
        markup = analysis_chart_reply_markup(stock_code)
        ok = self.notifier.send_message(
            msg,
            reply_markup=markup,
            notification_key="condition.realtime",
        )
        logger.info(
            f"실시간 편입 알림 {'성공' if ok else '실패'}: {condition_name} {name or stock_code}({stock_code})"
        )

    async def _subscribe(self, conditions: List[Dict]) -> None:
        assert self._ws is not None
        for cond in conditions:
            seq = str(cond.get("condition_id") or cond.get("api_id") or "").strip()
            name = str(cond.get("condition_name") or "").strip() or seq
            if not seq:
                continue
            self._seq_to_name[seq] = name
            param = {
                "trnm": "CNSRREQ",
                "seq": seq,
                "search_type": "1",
                "stex_tp": "K",
            }
            await self._ws.send(json.dumps(param))
            logger.info(f"실시간 조건검색 등록: [{seq}] {name}")
            await asyncio.sleep(0.3)

    async def _ingest_snapshot_stocks(self, seq: str, data: Any) -> None:
        """초기 CNSRREQ 스냅샷 — 종목명 캐시 + 아직 알리지 않은 편입 종목 1회 알림."""
        if not isinstance(data, list):
            return
        name = self._seq_to_name.get(str(seq), seq)
        pending: List[Tuple[str, Dict[str, Any]]] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            code = str(item.get("9001") or item.get("jmcode") or "").replace("A", "").strip()
            if not code:
                continue
            sname = str(item.get("302") or "").strip()
            if sname:
                self._code_names[code] = sname
            key = (name, code)
            if key in self._snapshot_alerted:
                continue
            values: Dict[str, Any] = {}
            if sname:
                values["302"] = sname
            price = item.get("10")
            if price is not None:
                values["10"] = price
            pending.append((code, values))

        logger.info(
            f"초기 스냅샷 [{seq}] {name}: {len(data)}종 "
            f"(신규 스냅샷 알림 대상 {len(pending)}종)"
        )
        for code, values in pending:
            block = self._market_block()
            if block:
                # 장외면 표시만 보류 — 다음 장중 재구독 때 다시 시도
                logger.info(f"스냅샷 편입 알림 보류({code}): {block}")
                continue
            await self._notify_entry(name, code, values or None)
            self._snapshot_alerted.add((name, code))

    async def _handle_message(self, raw: str) -> None:
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            return
        trnm = msg.get("trnm")
        if trnm == "PING":
            await self._ws.send(raw if isinstance(raw, str) else json.dumps(msg))
            return
        if trnm in ("LOGIN", "SYSTEM", "CNSRLST"):
            return
        if trnm == "CNSRREQ":
            seq = str(msg.get("seq") or "")
            if msg.get("return_code") not in (0, None):
                logger.warning(f"실시간 조건검색 등록 실패 seq={seq}: {msg}")
                return
            await self._ingest_snapshot_stocks(seq, msg.get("data"))
            return
        if trnm == "REAL":
            # 어떤 조건식인지 — seq가 있으면 사용, 없으면 단일 구독 가정
            seq = str(msg.get("seq") or "")
            cond_name = self._seq_to_name.get(seq) if seq else None
            if not cond_name and len(self._seq_to_name) == 1:
                cond_name = next(iter(self._seq_to_name.values()))
            if not cond_name:
                # 전체 등록명 중 첫 값 폴백보다는 로그
                cond_name = "조건식"
            for code, values, is_insert in _parse_real_items(msg):
                sname = str(values.get("302") or "").strip()
                if sname:
                    self._code_names[code] = sname
                if is_insert:
                    await self._notify_entry(cond_name, code, values)
                    await self._ma1592_universe_on_insert(cond_name, code, values)
                else:
                    # 돌파형 조건은 편입 직후 이탈이 흔함 → MA1592 장부는 유지
                    # (장부 제거는 주기 정리·L3에서 EMA15≤EMA90 추세 전환 시)
                    logger.debug(f"조건식 이탈(장부 유지): {cond_name} {code}")
            return
        logger.debug(f"실시간 조건식 기타 메시지: {trnm}")

    async def run_forever(self) -> None:
        if not self.notifier.is_configured():
            raise RuntimeError("텔레그램 미설정 (TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID)")
        # 이미 발급된 토큰이 있으면 재발급하지 않음 (au10001 분당 한도 회피)
        if not self.api.token_manager.get_valid_token():
            if not self.api.authenticate():
                raise RuntimeError("키움 API 인증 실패")

        backoff = 5.0
        while not self._stop:
            try:
                await self._run_session()
                backoff = 5.0
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.exception(f"실시간 조건식 세션 오류: {e}")
            if self._stop:
                break
            logger.info(f"실시간 조건식 재연결 대기 {backoff:.0f}s...")
            await asyncio.sleep(backoff)
            backoff = min(backoff * 1.5, 60.0)
            if not self.api.token_manager.get_valid_token():
                try:
                    self.api.authenticate()
                except Exception:
                    logger.exception("재연결 전 토큰 재발급 실패")

    async def _list_conditions_on_ws(self) -> List[Dict]:
        """이미 열린 조건식 WS에서 CNSRLST 재조회."""
        assert self._ws is not None
        await self._ws.send(json.dumps({
            "trnm": "CNSRLST",
            "token": self.api.token_manager.get_valid_token(),
        }))
        for _ in range(10):
            raw = await asyncio.wait_for(self._ws.recv(), timeout=12.0)
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            trnm = msg.get("trnm")
            if trnm == "PING":
                await self._ws.send(raw)
                continue
            if trnm in ("SYSTEM", "LOGIN"):
                continue
            if trnm == "CNSRLST":
                if msg.get("return_code") not in (0, None):
                    raise RuntimeError(f"CNSRLST 실패: {msg}")
                rows = msg.get("data") or []
                out: List[Dict] = []
                for item in rows:
                    if isinstance(item, (list, tuple)) and len(item) >= 2:
                        out.append({
                            "condition_id": str(item[0]),
                            "api_id": str(item[0]),
                            "condition_name": str(item[1]),
                        })
                    elif isinstance(item, dict):
                        seq = str(item.get("seq") or item.get("condition_id") or "")
                        name = str(item.get("name") or item.get("condition_name") or "")
                        if seq:
                            out.append({
                                "condition_id": seq,
                                "api_id": seq,
                                "condition_name": name,
                            })
                return out
        raise TimeoutError("CNSRLST 미수신")

    def _subscription_names(self) -> List[str]:
        """.env 조건식 + 알림 카테고리에서 '실시간(신규 편입)'으로 설정한 조건식."""
        if not self.names:
            return []
        try:
            from utils.condition_alert_scheduler import realtime_condition_names
            extra = realtime_condition_names()
        except Exception as e:
            logger.warning(f"실시간 알림 설정 조회 실패 — .env 조건식만 사용: {e}")
            extra = []
        return list(dict.fromkeys([*self.names, *extra]))

    async def _run_session(self) -> None:
        # 스냅샷 세션과 동일하게 메인 WS와 충돌 방지
        main_state = await self.api._suspend_main_websocket()
        try:
            self._ws = await self.api._open_condition_websocket()
            conditions = await self._list_conditions_on_ws()
            names = self._subscription_names()
            conditions = filter_conditions(conditions, names or None)
            if not conditions:
                raise RuntimeError(
                    f"대상 조건식 없음 (필터={names or '전체'})"
                )
            await self._subscribe(conditions)
            logger.info(
                f"실시간 편입 알림 대기 중 — {len(conditions)}개 조건식 "
                f"{[c.get('condition_name') for c in conditions]}"
            )
            last_msg_at = last_check_at = time.monotonic()
            while not self._stop and self._ws:
                try:
                    raw = await asyncio.wait_for(self._ws.recv(), timeout=_NAMES_CHECK_SEC)
                    last_msg_at = time.monotonic()
                    await self._handle_message(raw)
                except asyncio.TimeoutError:
                    if time.monotonic() - last_msg_at >= _IDLE_TIMEOUT_SEC:
                        raise
                if time.monotonic() - last_check_at >= _NAMES_CHECK_SEC:
                    last_check_at = time.monotonic()
                    new_names = self._subscription_names()
                    if new_names != names:
                        logger.info(f"알림 대상 조건식 변경 {names} → {new_names} — 재등록")
                        return
        finally:
            if self._ws:
                try:
                    await self._ws.close()
                except Exception:
                    pass
                self._ws = None
            await self.api._resume_main_websocket(main_state)


class MainSocketConditionAlerter(ConditionRealtimeAlerter):
    """서버 메인 WS에 CNSRREQ를 등록 — 별도 WS를 열면 키움이 메인 연결을 끊으므로."""

    _CHECK_SEC = 15.0

    def __init__(self, api, notifier: Optional[TelegramNotifier] = None):
        super().__init__(api, notifier=notifier, names=[])
        self._registered_ws = None
        self._registered_names: List[str] = []
        self._cnsrlst: Optional[asyncio.Future] = None

    def _subscription_names(self) -> List[str]:
        from utils.condition_alert_scheduler import realtime_condition_names
        return realtime_condition_names()

    async def _on_main_message(self, data: Dict[str, Any]) -> None:
        trnm = data.get("trnm")
        if trnm == "CNSRLST":
            if self._cnsrlst and not self._cnsrlst.done():
                self._cnsrlst.set_result(data)
            return
        if trnm == "REAL":
            items = data.get("data")
            if not isinstance(items, list):
                return
            for item in items:
                if not isinstance(item, dict) or item.get("type") == "0D":
                    continue
                seq = str(item.get("seq") or item.get("name") or "").strip()
                if seq not in self._seq_to_name:
                    continue
                await self._handle_message(json.dumps({"trnm": "REAL", "seq": seq, "data": [item]}))
            return
        await self._handle_message(json.dumps(data))

    async def _register(self, names: List[str]) -> None:
        ws = self.api.websocket
        self._ws = ws
        self._seq_to_name.clear()
        self._cnsrlst = asyncio.get_running_loop().create_future()
        await ws.send(json.dumps({
            "trnm": "CNSRLST",
            "token": self.api.token_manager.get_valid_token(),
        }))
        msg = await asyncio.wait_for(self._cnsrlst, timeout=12.0)
        if msg.get("return_code") not in (0, None):
            raise RuntimeError(f"CNSRLST 실패: {msg}")
        conditions = []
        for item in msg.get("data") or []:
            if isinstance(item, (list, tuple)) and len(item) >= 2:
                conditions.append({"condition_id": str(item[0]), "condition_name": str(item[1])})
        conditions = filter_conditions(conditions, names)
        if not conditions:
            logger.warning(f"실시간 편입 알림: 키움에 대상 조건식 없음 {names}")
        await self._subscribe(conditions)
        self._registered_ws = ws
        self._registered_names = names
        logger.info(
            f"실시간 편입 알림 대기 중(메인 WS) — {[c['condition_name'] for c in conditions]}"
        )

    async def run_forever(self) -> None:
        self.api.register_condition_message_listener(self._on_main_message)
        try:
            while not self._stop:
                try:
                    names = self._subscription_names()
                    ws = self.api.websocket
                    connected = ws is not None and self.api.running
                    if not names:
                        self._registered_names = []
                    elif connected and (
                        ws is not self._registered_ws or names != self._registered_names
                    ):
                        await self._register(names)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.warning(f"실시간 편입 알림 등록 실패 — 재시도 예정: {e}")
                    self._registered_ws = None
                await asyncio.sleep(self._CHECK_SEC)
        finally:
            self.api.unregister_condition_message_listener(self._on_main_message)


async def run_realtime_condition_alerts(
    api,
    notifier: Optional[TelegramNotifier] = None,
    names: Optional[List[str]] = None,
) -> None:
    alerter = ConditionRealtimeAlerter(api, notifier=notifier, names=names)
    await alerter.run_forever()
