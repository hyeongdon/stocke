"""Ops 이상 알림 디스패처 — 지속시간 유예·쿨다운·복구 알림.

체결 알림(trade_alert)과 구분되도록 `🛠 Stocke · Ops` 머리말을 쓴다.
상태는 `logs/_ops_alert_state.json`에 남겨 서버 재시작 직후 같은 경보를 다시 보내지 않는다.
"""
from __future__ import annotations

import json
import logging
import os
import time
from collections import deque
from typing import Any, Callable, Deque, Dict, List, Optional

from utils.datetime_kst import kst_now_iso, kst_today

logger = logging.getLogger(__name__)

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_FILE = os.path.join(PROJECT_ROOT, "logs", "_ops_alert_state.json")

NOTIFICATION_KEY = "ops.alert"

LEVEL_LABEL = {"critical": "장애", "warn": "경고", "info": "알림", "recovered": "복구"}
LEVEL_ICON = {"critical": "🚨", "warn": "⚠️", "info": "ℹ️", "recovered": "✅"}

# 하루 단위 key(ops.daily_halt.YYYY-MM-DD)는 복구 알림 없이 당일 쿨다운만 유지
_DAILY_KEY_PREFIX = "ops.daily_halt."

SendFn = Callable[[str, str, str], None]  # (level, key, message)


def format_alert_text(level: str, message: str) -> str:
    icon = LEVEL_ICON.get(level, "🛠")
    label = LEVEL_LABEL.get(level, level)
    return f"🛠 Stocke · Ops {icon} {label}\n{message}\n{kst_now_iso()}"


class OpsAlertDispatcher:
    def __init__(self, state_file: Optional[str] = STATE_FILE, history_size: int = 30):
        self.state_file = state_file
        self._state: Dict[str, Dict[str, Any]] = {}
        self.recent: Deque[Dict[str, Any]] = deque(maxlen=history_size)
        self._load()

    def _load(self) -> None:
        if not self.state_file or not os.path.isfile(self.state_file):
            return
        try:
            with open(self.state_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            self._state = dict(data.get("state") or {})
            for row in data.get("recent") or []:
                self.recent.append(row)
        except Exception as e:
            logger.debug("Ops 알림 상태 로드 실패: %s", e)

    def _save(self) -> None:
        if not self.state_file:
            return
        try:
            os.makedirs(os.path.dirname(self.state_file), exist_ok=True)
            tmp = self.state_file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(
                    {"state": self._state, "recent": list(self.recent)},
                    f,
                    ensure_ascii=False,
                )
            os.replace(tmp, self.state_file)
        except Exception as e:
            logger.debug("Ops 알림 상태 저장 실패: %s", e)

    def active_state(self) -> Dict[str, Dict[str, Any]]:
        return {k: dict(v) for k, v in self._state.items()}

    def process(
        self,
        issues: List[Dict[str, Any]],
        send: SendFn,
        *,
        now: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        """이번 평가의 이슈 목록을 반영하고, 보낼 알림을 send로 전달한다."""
        now = time.time() if now is None else float(now)
        sent: List[Dict[str, Any]] = []
        active_keys = set()

        for it in issues:
            key = it["key"]
            active_keys.add(key)
            st = self._state.get(key)
            if st is None:
                st = {"first_seen": now, "last_sent": None, "alerted": False}
                self._state[key] = st
            st["level"] = it["level"]
            st["message"] = it["message"]
            if not it.get("notify", True):
                continue
            if now - float(st["first_seen"]) < float(it.get("grace_sec") or 0):
                continue
            last = st.get("last_sent")
            if last is not None and now - float(last) < float(it.get("cooldown_sec") or 0):
                continue
            if self._emit(send, it["level"], key, it["message"]):
                st["last_sent"] = now
                st["alerted"] = True
                sent.append({"key": key, "level": it["level"], "message": it["message"]})

        today_prefix = f"{_DAILY_KEY_PREFIX}{kst_today().isoformat()}"
        for key in list(self._state.keys()):
            if key in active_keys:
                continue
            st = self._state[key]
            if key.startswith(_DAILY_KEY_PREFIX):
                if not key.startswith(today_prefix):
                    del self._state[key]
                continue
            if st.get("alerted") and st.get("level") in ("critical", "warn"):
                msg = f"해소됨 — {st.get('message') or key}"
                if self._emit(send, "recovered", key, msg):
                    sent.append({"key": key, "level": "recovered", "message": msg})
            del self._state[key]

        self._save()
        return sent

    def _emit(self, send: SendFn, level: str, key: str, message: str) -> bool:
        try:
            send(level, key, message)
        except Exception as e:
            logger.warning("Ops 알림 전송 실패 (%s): %s", key, e)
            return False
        self.recent.appendleft({
            "ts": kst_now_iso(),
            "key": key,
            "level": level,
            "message": message,
        })
        return True


def deliver_alert(level: str, key: str, message: str) -> None:
    """텔레그램 + 트레이 실제 전송 (블로킹 — 워치독은 to_thread로 호출)."""
    from core.config import Config

    text = format_alert_text(level, message)
    if Config.OPS_ALERT_TELEGRAM:
        from notifications.telegram_notifier import TelegramNotifier

        notifier = TelegramNotifier()
        if notifier.is_configured():
            notifier.send_message(text, notification_key=NOTIFICATION_KEY)
    if Config.OPS_ALERT_TRAY:
        from utils.tray_notify import enqueue_tray_notify

        kind = {"critical": "error", "warn": "warning"}.get(level, "info")
        enqueue_tray_notify(
            title=f"Stocke · Ops · {LEVEL_LABEL.get(level, level)}",
            body=message,
            kind=kind,
        )
    logger.warning("🛠 [OPS] %s · %s · %s", level, key, message)


ops_alert_dispatcher = OpsAlertDispatcher()
