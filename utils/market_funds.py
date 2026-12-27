"""금융투자협회 FreeSIS 증시자금(투자자예탁금·신용융자) 조회. 단위: 백만원, 전 영업일 기준."""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from typing import Any, Callable, Dict, List, Optional

import requests

from utils.datetime_kst import kst_now_iso, kst_today

logger = logging.getLogger(__name__)

KOFIA_URL = "https://freesis.kofia.or.kr/meta/getMetaDataList.do"
KOFIA_LANDING = (
    "https://freesis.kofia.or.kr/stat/FreeSIS.do"
    "?parentDivId=MSIS10000000000000&serviceId=STATSCU0100000060"
)
KOFIA_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Content-Type": "application/json; charset=UTF-8",
    "Origin": "https://freesis.kofia.or.kr",
    "Referer": "https://freesis.kofia.or.kr/stat/FreeSIS.do",
    "X-Requested-With": "XMLHttpRequest",
}
OBJ_DEPOSIT = "STATSCU0100000060BO"  # 증시자금추이
OBJ_CREDIT = "STATSCU0100000070BO"  # 신용공여 잔고 추이
HISTORY_DAYS = 30 * 365
SNAPSHOT_TTL_SEC = 3 * 3600
ERROR_RETRY_SEC = 600
KOFIA_TIMEOUT_SEC = 30
KOFIA_ATTEMPTS = 3

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SNAPSHOT_PATH = os.path.join(_PROJECT_ROOT, "logs", "_market_funds_snapshot.json")

_LOCK = threading.Lock()
_COOKIE_LOCK = threading.Lock()
_COOKIES: Optional[requests.cookies.RequestsCookieJar] = None


def _to_num(v: object) -> Optional[float]:
    if v is None or v == "":
        return None
    try:
        return float(str(v).replace(",", ""))
    except ValueError:
        return None


def _ymd(s: object) -> Optional[str]:
    t = str(s or "").strip()
    if len(t) != 8 or not t.isdigit():
        return None
    return f"{t[:4]}-{t[4:6]}-{t[6:]}"


def _reset_kofia_cookies() -> None:
    global _COOKIES
    with _COOKIE_LOCK:
        _COOKIES = None


def _kofia_cookies() -> requests.cookies.RequestsCookieJar:
    """FreeSIS 화면을 먼저 열어 세션 쿠키를 받는다. 실패해도 이후 POST는 시도한다."""
    global _COOKIES
    with _COOKIE_LOCK:
        if _COOKIES is not None:
            return _COOKIES
        session = requests.Session()
        session.headers.update(KOFIA_HEADERS)
        try:
            session.get(KOFIA_LANDING, timeout=KOFIA_TIMEOUT_SEC)
        except requests.RequestException as exc:
            logger.warning("KOFIA landing 실패: %s", exc)
        _COOKIES = session.cookies
        return _COOKIES


def _snippet(text: str, limit: int = 80) -> str:
    return " ".join(str(text or "").split())[:limit]


def parse_kofia_response(obj_nm: str, resp: requests.Response) -> List[Dict[str, Any]]:
    text = resp.text or ""
    if not text.strip():
        raise RuntimeError(f"{obj_nm} 빈 응답 (HTTP {resp.status_code})")
    try:
        payload = resp.json()
    except ValueError as exc:
        raise RuntimeError(
            f"{obj_nm} JSON 아님 (HTTP {resp.status_code}, {_snippet(text)})"
        ) from exc
    rows = (payload or {}).get("ds1")
    if not isinstance(rows, list):
        raise RuntimeError(f"{obj_nm} 응답 형식 오류")
    return rows


def _fetch_kofia_once(obj_nm: str, start: str, end: str) -> List[Dict[str, Any]]:
    body = {
        "dmSearch": {
            "tmpV40": "1000000",
            "tmpV41": "1",
            "tmpV1": "D",
            "tmpV45": start,
            "tmpV46": end,
            "OBJ_NM": obj_nm,
        }
    }
    session = requests.Session()
    session.headers.update(KOFIA_HEADERS)
    session.cookies.update(_kofia_cookies())
    resp = session.post(KOFIA_URL, json=body, timeout=KOFIA_TIMEOUT_SEC)
    resp.raise_for_status()
    return parse_kofia_response(obj_nm, resp)


def _fetch_kofia(obj_nm: str, start: str, end: str) -> List[Dict[str, Any]]:
    last_exc: Optional[Exception] = None
    for attempt in range(KOFIA_ATTEMPTS):
        try:
            return _fetch_kofia_once(obj_nm, start, end)
        except Exception as exc:
            last_exc = exc
            _reset_kofia_cookies()
            if attempt + 1 < KOFIA_ATTEMPTS:
                time.sleep(0.4 * (attempt + 1))
    raise last_exc or RuntimeError(f"{obj_nm} 조회 실패")


def parse_deposit_rows(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out = []
    for r in rows:
        d = _ymd(r.get("TMPV1"))
        if not d:
            continue
        out.append(
            {
                "date": d,
                "deposit": _to_num(r.get("TMPV2")),
                "derivative_deposit": _to_num(r.get("TMPV3")),
                "rp_balance": _to_num(r.get("TMPV4")),
                "uncollected": _to_num(r.get("TMPV5")),
                "forced_sale": _to_num(r.get("TMPV6")),
                "forced_sale_pct": _to_num(r.get("TMPV7")),
            }
        )
    out.sort(key=lambda x: x["date"])
    return out


def parse_credit_rows(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out = []
    for r in rows:
        d = _ymd(r.get("TMPV1"))
        if not d:
            continue
        out.append(
            {
                "date": d,
                "credit": _to_num(r.get("TMPV2")),
                "credit_kospi": _to_num(r.get("TMPV3")),
                "credit_kosdaq": _to_num(r.get("TMPV4")),
                "stock_backed_loan": _to_num(r.get("TMPV9")),
            }
        )
    out.sort(key=lambda x: x["date"])
    return out


def merge_series(deposit: List[Dict[str, Any]], credit: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    by_day: Dict[str, Dict[str, Any]] = {}
    for r in deposit:
        by_day.setdefault(r["date"], {"date": r["date"]}).update(r)
    for r in credit:
        by_day.setdefault(r["date"], {"date": r["date"]}).update(r)
    return [by_day[d] for d in sorted(by_day)]


def load_snapshot() -> Optional[Dict[str, Any]]:
    try:
        with open(SNAPSHOT_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _save_snapshot(payload: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(SNAPSHOT_PATH), exist_ok=True)
    tmp = SNAPSHOT_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
    os.replace(tmp, SNAPSHOT_PATH)


def _snapshot_fresh(snap: Optional[Dict[str, Any]]) -> bool:
    if not snap:
        return False
    if snap.get("history_days") != HISTORY_DAYS:
        return False
    return time.time() - float(snap.get("at") or 0) < SNAPSHOT_TTL_SEC


def _response(snap: Dict[str, Any], *, stale: bool, errors: List[str]) -> Dict[str, Any]:
    return {
        "updated_at": snap.get("updated_at"),
        "stale": stale,
        "errors": errors,
        "unit": "백만원",
        "rows": merge_series(snap.get("deposit") or [], snap.get("credit") or []),
    }


def fetch_market_funds(force: bool = False) -> Dict[str, Any]:
    """스냅샷이 TTL 안이면 그대로, 아니면 KOFIA 재조회. 실패한 시리즈는 직전 스냅샷 값을 유지."""
    snap = load_snapshot()
    if not force and _snapshot_fresh(snap):
        return _response(snap, stale=False, errors=[])

    with _LOCK:
        snap = load_snapshot()
        if not force and _snapshot_fresh(snap):
            return _response(snap, stale=False, errors=[])

        end = kst_today()
        start = (end - timedelta(days=HISTORY_DAYS)).strftime("%Y%m%d")
        end_s = end.strftime("%Y%m%d")
        jobs: Dict[str, tuple[str, Callable[[List[Dict[str, Any]]], List[Dict[str, Any]]]]] = {
            "deposit": (OBJ_DEPOSIT, parse_deposit_rows),
            "credit": (OBJ_CREDIT, parse_credit_rows),
        }
        fresh: Dict[str, List[Dict[str, Any]]] = {}
        errors: List[str] = []
        with ThreadPoolExecutor(max_workers=2) as pool:
            futs = {key: pool.submit(_fetch_kofia, obj, start, end_s) for key, (obj, _) in jobs.items()}
            for key, fut in futs.items():
                try:
                    parsed = jobs[key][1](fut.result())
                    if not parsed:
                        raise RuntimeError("빈 응답")
                    fresh[key] = parsed
                except Exception as exc:
                    errors.append(f"{key}: {exc}")

        if errors:
            logger.warning("market funds refresh failed: %s", "; ".join(errors))

        if not fresh:
            if snap:
                return _response(snap, stale=True, errors=errors)
            raise RuntimeError("; ".join(errors) or "증시자금 조회 실패")

        prev = snap or {}
        now = time.time()
        payload = {
            "at": now - SNAPSHOT_TTL_SEC + ERROR_RETRY_SEC if errors else now,
            "updated_at": kst_now_iso(),
            "history_days": HISTORY_DAYS,
            "deposit": fresh.get("deposit", prev.get("deposit") or []),
            "credit": fresh.get("credit", prev.get("credit") or []),
        }
        _save_snapshot(payload)
        return _response(payload, stale=bool(errors), errors=errors)
