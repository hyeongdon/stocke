"""매수사다리 추세 붕괴 판정. 주문·저장은 호출 측에서 처리한다."""
from __future__ import annotations

from statistics import mean

MIN_BARS = 124
MIN_HITS = 2
RISK_LABELS = (
    "60일선 하락 가속",
    "5일 연속 120일선 하회",
    "60일 종가 신저가",
    "거래량 3배·5% 이상 음봉",
    "외국인·기관 3일 연속 순매도",
)


def _day(value):
    return str(value).replace("-", "")[:8]


def flow_window(bars, history):
    """최근 3개 확정 일봉에 맞춘 외국인·기관 순매수."""
    dated = {_day(row["date"]): row for row in history if row.get("date")}
    recent = [dated.get(_day(b["date"]), {}) for b in bars[-3:]]
    foreign = [r.get("foreign_net") for r in recent]
    institution = [r.get("institution_net") for r in recent]
    return foreign, institution


def collapse_risks(bars, history):
    """확정 일봉 기준 추세 붕괴 신호. 자료가 없으면 해당 항목은 None."""
    closes = [b["close"] for b in bars]
    volumes = [b.get("volume") or 0 for b in bars]
    foreign, institution = flow_window(bars, history)
    volume_ok = min(volumes[-21:]) > 0
    last = bars[-1]
    ma60 = [mean(closes[i - 60:i]) for i in range(len(closes) - 10, len(closes) + 1, 5)]
    return {
        "60일선 하락 가속": ma60[2] < ma60[1] and ma60[2] - ma60[1] < ma60[1] - ma60[0],
        "5일 연속 120일선 하회": all(closes[i] < mean(closes[i - 119:i + 1])
                                      for i in range(len(closes) - 5, len(closes))),
        "60일 종가 신저가": closes[-1] < min(closes[-60:-1]),
        "거래량 3배·5% 이상 음봉": (volumes[-1] >= 3 * mean(volumes[-21:-1])
                                 and last["close"] <= last["open"] * .95) if volume_ok else None,
        "외국인·기관 3일 연속 순매도": (max(foreign + institution) < 0
                                   if None not in foreign + institution else None),
    }


def collapse_hits(risks):
    return [name for name, hit in (risks or {}).items() if hit is True]


def collapse_of(plan):
    collapse = plan.get("trend_collapse") if isinstance(plan, dict) else None
    return collapse if isinstance(collapse, dict) else None


def collapse_active(plan) -> bool:
    collapse = collapse_of(plan)
    return bool(collapse and collapse.get("hits"))


def collapse_reason(plan, *, detail: bool = True) -> str:
    hits = (collapse_of(plan) or {}).get("hits") or []
    if detail and hits:
        return "추세 붕괴 · 추가매수 보류 (" + " · ".join(str(x) for x in hits) + ")"
    return "추세 붕괴 · 추가매수 보류"


def collapse_state(bars, history, prev=None, now=None):
    """2개 이상이면 상태 dict, 아니면 None. 일봉이 부족하면 이전 상태를 유지한다."""
    prev = prev if isinstance(prev, dict) else None
    if len(bars) < MIN_BARS:
        return prev
    risks = collapse_risks(bars, history)
    hits = collapse_hits(risks)
    if len(hits) < MIN_HITS:
        return None
    at = (prev or {}).get("at")
    if not at and now is not None:
        at = now.isoformat(timespec="seconds")
    return {"hits": hits, "risks": risks, "at": at}
