"""장중 엔진 루프 하트비트 (스캐너·매수 실행기·손절 모니터).

각 루프가 사이클마다 `beat()`를 호출하면 워치독·`/ops/health`가
"루프가 실제로 돌고 있는지"를 메모리 값만으로 판정한다.
"""
from __future__ import annotations

from datetime import datetime
from typing import Dict, Optional

from utils.datetime_kst import now_kst

SCANNER = "scanner"
BUY_EXECUTOR = "buy_executor"
STOP_LOSS = "stop_loss"

COMPONENTS = (SCANNER, BUY_EXECUTOR, STOP_LOSS)

_beats: Dict[str, Dict] = {}


def beat(component: str, mode: Optional[str] = None) -> None:
    prev = _beats.get(component) or {}
    _beats[component] = {
        "at": now_kst(),
        "mode": mode if mode is not None else prev.get("mode"),
    }


def last_beat_at(component: str) -> Optional[datetime]:
    row = _beats.get(component)
    return row["at"] if row else None


def last_mode(component: str) -> Optional[str]:
    row = _beats.get(component)
    return row.get("mode") if row else None


def reset(component: Optional[str] = None) -> None:
    """테스트용."""
    if component is None:
        _beats.clear()
    else:
        _beats.pop(component, None)


def classify_engine(
    *,
    session_active: bool,
    loop_alive: bool,
    last_cycle_at: Optional[datetime],
    expected_interval_sec: float,
    stale_factor: float,
    grace_sec: float,
    now: Optional[datetime] = None,
) -> Dict:
    """엔진 상태 4단 판정.

    - stopped: 세션 밖·자동매매 OFF 등 의도된 정지
    - failed : 세션 중인데 루프가 죽었거나 stale 임계 초과
    - lagging: stale 임계의 75% 초과 (곧 stale)
    - ok     : 정상
    """
    now = now or now_kst()
    expected = max(1.0, float(expected_interval_sec or 0))
    threshold = expected * float(stale_factor) + float(grace_sec)
    age = (now - last_cycle_at).total_seconds() if last_cycle_at else None

    if not session_active:
        state, stale, dead = "stopped", False, False
    elif not loop_alive:
        state, stale, dead = "failed", False, True
    elif age is None or age > threshold:
        state, stale, dead = "failed", True, False
    elif age > threshold * 0.75:
        state, stale, dead = "lagging", False, False
    else:
        state, stale, dead = "ok", False, False

    return {
        "state": state,
        "session_active": bool(session_active),
        "loop_alive": bool(loop_alive),
        "stale": stale,
        "dead": dead,
        "last_cycle_at": last_cycle_at.isoformat(timespec="seconds") if last_cycle_at else None,
        "age_sec": round(age, 1) if age is not None else None,
        "expected_interval_sec": round(expected, 1),
        "stale_threshold_sec": round(threshold, 1),
    }
