"""웹 UI 세션 인증 — 환경변수 자격증명 + PBKDF2 해시 검증."""
from __future__ import annotations

import hashlib
import hmac
import logging
import time
from datetime import datetime, timezone
from typing import Optional

from itsdangerous import BadSignature, URLSafeTimedSerializer

from core.config import Config

logger = logging.getLogger(__name__)

SESSION_USER_KEY = "auth_user"
SESSION_AT_KEY = "auth_at"
TRUSTED_DEVICE_COOKIE = "stocke_trusted_device"
TRUSTED_DEVICE_MAX_AGE_SECONDS = 365 * 24 * 60 * 60

_PBKDF2_ITERATIONS = 120_000
_PBKDF2_DKLEN = 32


def _password_salt() -> bytes:
    """세션 시크릿 기반 고정 솔트 (평문 비번을 메모리 비교하지 않기 위함)."""
    material = f"stocke-web-auth|{Config.AUTH_SESSION_SECRET}".encode("utf-8")
    return hashlib.sha256(material).digest()


def hash_password(password: str) -> bytes:
    return hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        _password_salt(),
        _PBKDF2_ITERATIONS,
        dklen=_PBKDF2_DKLEN,
    )


_EXPECTED_PASSWORD_HASH: Optional[bytes] = None


def _expected_password_hash() -> bytes:
    global _EXPECTED_PASSWORD_HASH
    if _EXPECTED_PASSWORD_HASH is None:
        _EXPECTED_PASSWORD_HASH = hash_password(Config.AUTH_PASSWORD)
    return _EXPECTED_PASSWORD_HASH


def verify_credentials(username: str, password: str) -> bool:
    if not username or not password:
        return False
    user_ok = hmac.compare_digest(
        username.strip().encode("utf-8"),
        Config.AUTH_USERNAME.encode("utf-8"),
    )
    pass_ok = hmac.compare_digest(hash_password(password), _expected_password_hash())
    return user_ok and pass_ok


def session_max_age_seconds() -> int:
    return max(1, int(Config.AUTH_SESSION_HOURS)) * 3600


def mark_session_login(session: dict, username: str) -> None:
    session.clear()
    session[SESSION_USER_KEY] = username.strip()
    session[SESSION_AT_KEY] = datetime.now(timezone.utc).isoformat()


def clear_session(session: dict) -> None:
    session.clear()


def create_trusted_device_token(username: str) -> str:
    serializer = URLSafeTimedSerializer(
        Config.AUTH_SESSION_SECRET,
        salt="stocke-trusted-device",
    )
    return serializer.dumps({"username": username.strip(), "purpose": "trusted-device"})


def trusted_device_username(token: Optional[str]) -> Optional[str]:
    if not token:
        return None
    serializer = URLSafeTimedSerializer(
        Config.AUTH_SESSION_SECRET,
        salt="stocke-trusted-device",
    )
    try:
        payload = serializer.loads(token, max_age=TRUSTED_DEVICE_MAX_AGE_SECONDS)
    except BadSignature:
        return None
    if not isinstance(payload, dict):
        return None
    username = payload.get("username")
    if (
        payload.get("purpose") != "trusted-device"
        or username != Config.AUTH_USERNAME
    ):
        return None
    return str(username)


def session_username(session: dict) -> Optional[str]:
    if not Config.AUTH_ENABLED:
        return "auth-disabled"
    user = session.get(SESSION_USER_KEY)
    at_raw = session.get(SESSION_AT_KEY)
    if not user or not at_raw:
        return None
    try:
        at = datetime.fromisoformat(str(at_raw))
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - at).total_seconds()
        if age > session_max_age_seconds():
            return None
    except Exception:
        return None
    return str(user)


def is_public_path(path: str) -> bool:
    """인증 없이 접근 가능한 경로."""
    if path in {
        "/",
        "/login",
        "/auth/login",
        "/auth/logout",
        "/health",
        "/favicon.ico",
        "/static/favicon.svg",
        "/static/login.html",
        "/static/go_chart.html",
        "/static/manifest.json",
        "/go/chart",
        "/docs",
        "/openapi.json",
        "/redoc",
        "/api/realtime-candles/stats",   # 실시간 구독 현황 (모니터링용)
        "/api/widget-summary",            # Bearer 위젯 전용 토큰으로 자체 인증
    }:
        return True
    # 홈 화면 앱 아이콘 — iOS가 쿠키 없이 가져간다
    if path.startswith("/static/icons/"):
        return True
    # 실시간 봉 조회/구독 API — 배치·모니터링 스크립트에서 인증 없이 접근
    if path.startswith("/api/realtime-candles/"):
        return True
    return False


_LOGIN_MAX_FAILURES = 5
_LOGIN_WINDOW_SEC = 15 * 60
_login_failures: dict[str, list[float]] = {}


def _recent_failures(client_ip: str, now: float) -> list[float]:
    attempts = [t for t in _login_failures.get(client_ip, []) if now - t < _LOGIN_WINDOW_SEC]
    if attempts:
        _login_failures[client_ip] = attempts
    else:
        _login_failures.pop(client_ip, None)
    return attempts


def login_locked_seconds(client_ip: str) -> int:
    """연속 실패로 잠긴 경우 남은 초, 아니면 0."""
    now = time.time()
    attempts = _recent_failures(client_ip, now)
    if len(attempts) < _LOGIN_MAX_FAILURES:
        return 0
    return max(1, int(_LOGIN_WINDOW_SEC - (now - attempts[0])))


def record_login_failure(client_ip: str) -> None:
    now = time.time()
    attempts = _recent_failures(client_ip, now)
    attempts.append(now)
    _login_failures[client_ip] = attempts
    logger.warning("🔒 [AUTH] 로그인 실패 ip=%s (%d/%d)", client_ip, len(attempts), _LOGIN_MAX_FAILURES)


def clear_login_failures(client_ip: str) -> None:
    _login_failures.pop(client_ip, None)
