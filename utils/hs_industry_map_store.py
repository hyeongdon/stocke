"""HS 코드 ↔ 네이버 업종 수동 매핑 저장·조회 (지표 탭 입력 화면).

- HS 코드당 대표 업종 1개 + 비고. 업종 없이 비고만 남기는 것도 허용한다.
- 업종 목록은 data/naver_industry_groups.json (네이버 모바일 업종 API 스냅샷).
- 조회 대상 HS 목록·수출액은 trade_industry_monthly(grain=hs|hs6|hs10)에서 가져온다.
"""
from __future__ import annotations

import json
import logging
import os
import re
from typing import Any, Dict, Iterable, List, Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from core.models import HsIndustryMap, TradeIndustryMonthly
from utils.datetime_kst import utc_now_naive
from utils.trade_industry_store import load_baskets_config, load_hs_names

logger = logging.getLogger(__name__)

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INDUSTRY_PATH = os.path.join(PROJECT_ROOT, "data", "naver_industry_groups.json")

# 화면 grain → HS 자릿수
GRAIN_DIGITS = {"hs": 4, "hs6": 6, "hs10": 10}
NOTE_MAX_LEN = 200


def load_industries(path: Optional[str] = None) -> List[Dict[str, Any]]:
    """네이버 업종 목록 [{code, name, count}] (코드 오름차순)."""
    p = path or INDUSTRY_PATH
    if not os.path.exists(p):
        logger.warning("네이버 업종 목록 파일 없음: %s", p)
        return []
    with open(p, encoding="utf-8") as f:
        raw = json.load(f)
    out = [
        {"code": str(g["no"]), "name": str(g["name"]), "count": g.get("totalCount")}
        for g in raw
        if g.get("no") is not None and g.get("name")
    ]
    out.sort(key=lambda g: int(g["code"]) if g["code"].isdigit() else 10**9)
    return out


def ensure_table(session: Session) -> None:
    """서버 재시작 없이도 동작하도록 테이블을 보장한다."""
    HsIndustryMap.__table__.create(bind=session.get_bind(), checkfirst=True)


def normalize_hs_code(value: Any) -> str:
    code = re.sub(r"[.\-\s]", "", str(value or ""))
    if not code.isdigit() or len(code) not in (4, 6, 10):
        raise ValueError("HS 코드는 숫자 4/6/10자리여야 합니다.")
    return code


def _industry_lookup(industries: Optional[List[Dict[str, Any]]]) -> Dict[str, Dict[str, Any]]:
    items = industries if industries is not None else load_industries()
    return {str(g["code"]): g for g in items}


def _clean_industry_code(value: Any, lookup: Dict[str, Dict[str, Any]]) -> Optional[str]:
    code = str(value or "").strip()
    if not code:
        return None
    if code not in lookup:
        raise ValueError(f"알 수 없는 업종코드: {code}")
    return code


def _clean_note(value: Any) -> Optional[str]:
    note = str(value or "").strip()
    if not note:
        return None
    if len(note) > NOTE_MAX_LEN:
        raise ValueError(f"비고는 {NOTE_MAX_LEN}자 이하여야 합니다.")
    return note


def _shift_yyyymm(yyyymm: str, months: int) -> str:
    y, m = int(yyyymm[:4]), int(yyyymm[4:6]) + months
    while m <= 0:
        m += 12
        y -= 1
    while m > 12:
        m -= 12
        y += 1
    return f"{y:04d}{m:02d}"


def _as_dict(meta: Any) -> Dict[str, Any]:
    if isinstance(meta, dict):
        return meta
    if isinstance(meta, str) and meta:
        try:
            parsed = json.loads(meta)
            return parsed if isinstance(parsed, dict) else {}
        except ValueError:
            return {}
    return {}


def _hs4_reference() -> Dict[str, List[str]]:
    """HS4 → 기존 바스켓(태그 / MTI) 참고 문구."""
    ref: Dict[str, List[str]] = {}
    try:
        cfg = load_baskets_config()
    except Exception as e:  # 설정 파일이 없어도 입력 화면은 동작해야 한다
        logger.warning("바스켓 설정 읽기 실패: %s", e)
        return ref
    for b in cfg.get("baskets") or []:
        label = f"{b.get('tag', '')} / {b.get('mti_code', '')} {b.get('mti_name', '')}".strip()
        for hs in b.get("hs_codes") or []:
            ref.setdefault(str(hs).strip()[:4], []).append(label)
    return ref


def _item_dict(
    code: str,
    *,
    name: str,
    latest_exp: float,
    t12_exp: float,
    ref: List[str],
    row: Optional[HsIndustryMap],
) -> Dict[str, Any]:
    return {
        "hs_code": code,
        "hs4": code[:4],
        "hs6": code[:6] if len(code) >= 6 else None,
        "name": name,
        "latest_exp_usd": latest_exp,
        "t12_exp_usd": t12_exp,
        "ref": " | ".join(ref),
        "industry_code": row.industry_code if row else None,
        "industry_name": row.industry_name if row else None,
        "note": row.note if row else None,
    }


def list_entries(
    session: Session,
    grain: str = "hs10",
    *,
    industries: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """입력 화면용 목록 — 최근 12개월 수출액 큰 순."""
    grain = (grain or "hs10").strip().lower()
    if grain not in GRAIN_DIGITS:
        raise ValueError("grain must be hs|hs6|hs10")
    ensure_table(session)
    industry_list = industries if industries is not None else load_industries()

    latest = (
        session.query(func.max(TradeIndustryMonthly.period_yyyymm))
        .filter(TradeIndustryMonthly.grain == grain)
        .scalar()
    )
    result: Dict[str, Any] = {
        "grain": grain,
        "latest_period": latest,
        "window_from": None,
        "items": [],
        "industries": industry_list,
        "stats": {"total": 0, "mapped": 0, "noted": 0, "mapped_exp_share": 0.0},
    }
    if not latest:
        return result

    start = _shift_yyyymm(latest, -11)
    result["window_from"] = start

    agg: Dict[str, Dict[str, Any]] = {}
    rows = (
        session.query(
            TradeIndustryMonthly.grain_key,
            TradeIndustryMonthly.period_yyyymm,
            TradeIndustryMonthly.exp_usd,
            TradeIndustryMonthly.meta_json,
        )
        .filter(TradeIndustryMonthly.grain == grain, TradeIndustryMonthly.period_yyyymm >= start)
        .all()
    )
    for key, period, exp, meta in rows:
        d = agg.setdefault(key, {"latest": 0.0, "t12": 0.0, "meta": None})
        d["t12"] += float(exp or 0)
        if period == latest:
            d["latest"] = float(exp or 0)
            d["meta"] = meta
        elif d["meta"] is None:
            d["meta"] = meta

    mapped_rows = {r.hs_code: r for r in session.query(HsIndustryMap).all()}
    names = load_hs_names()
    ref_by_hs4 = _hs4_reference()

    items: List[Dict[str, Any]] = []
    for key, d in agg.items():
        meta = _as_dict(d["meta"])
        name = names.get(key) or str(meta.get("hs_name") or "")
        if not name and grain == "hs":
            mti_names = meta.get("mti_names") or []
            name = str(mti_names[0]) if mti_names else ""
        items.append(
            _item_dict(
                key,
                name=name,
                latest_exp=d["latest"],
                t12_exp=d["t12"],
                ref=ref_by_hs4.get(key[:4], []),
                row=mapped_rows.get(key),
            )
        )
    items.sort(key=lambda it: (-it["t12_exp_usd"], it["hs_code"]))

    total_exp = sum(it["t12_exp_usd"] for it in items)
    mapped_exp = sum(it["t12_exp_usd"] for it in items if it["industry_code"])
    result["items"] = items
    result["stats"] = {
        "total": len(items),
        "mapped": sum(1 for it in items if it["industry_code"]),
        "noted": sum(1 for it in items if it["note"]),
        "mapped_exp_share": round(mapped_exp / total_exp * 100.0, 1) if total_exp > 0 else 0.0,
    }
    return result


def upsert_entry(
    session: Session,
    hs_code: Any,
    industry_code: Any = None,
    note: Any = None,
    *,
    industries: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """HS 코드 1건 저장. 업종·비고가 모두 비면 삭제한다."""
    code = normalize_hs_code(hs_code)
    lookup = _industry_lookup(industries)
    ind = _clean_industry_code(industry_code, lookup)
    note_clean = _clean_note(note)
    ensure_table(session)

    row = session.query(HsIndustryMap).filter(HsIndustryMap.hs_code == code).one_or_none()
    if ind is None and note_clean is None:
        deleted = row is not None
        if row is not None:
            session.delete(row)
            session.commit()
        return {
            "hs_code": code,
            "industry_code": None,
            "industry_name": None,
            "note": None,
            "deleted": deleted,
        }

    name = lookup[ind]["name"] if ind else None
    if row is None:
        row = HsIndustryMap(hs_code=code)
        session.add(row)
    row.industry_code = ind
    row.industry_name = name
    row.note = note_clean
    row.updated_at = utc_now_naive()
    session.commit()
    return {
        "hs_code": code,
        "industry_code": ind,
        "industry_name": name,
        "note": note_clean,
        "deleted": False,
    }


def bulk_set_industry(
    session: Session,
    hs_codes: Iterable[Any],
    industry_code: Any,
    *,
    overwrite: bool = False,
    industries: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """여러 HS 코드에 같은 업종을 일괄 적용 (비고는 유지). overwrite=False면 이미 입력된 코드는 건너뛴다."""
    lookup = _industry_lookup(industries)
    ind = _clean_industry_code(industry_code, lookup)
    if ind is None:
        raise ValueError("일괄 적용할 업종코드가 필요합니다.")
    codes = list(dict.fromkeys(normalize_hs_code(c) for c in hs_codes))
    if not codes:
        raise ValueError("적용할 HS 코드가 없습니다.")
    ensure_table(session)

    existing = {
        r.hs_code: r
        for r in session.query(HsIndustryMap).filter(HsIndustryMap.hs_code.in_(codes)).all()
    }
    now = utc_now_naive()
    applied: List[str] = []
    skipped: List[str] = []
    for code in codes:
        row = existing.get(code)
        if row is not None and row.industry_code and not overwrite:
            skipped.append(code)
            continue
        if row is None:
            row = HsIndustryMap(hs_code=code)
            session.add(row)
        row.industry_code = ind
        row.industry_name = lookup[ind]["name"]
        row.updated_at = now
        applied.append(code)
    session.commit()
    return {
        "industry_code": ind,
        "industry_name": lookup[ind]["name"],
        "applied": applied,
        "skipped": skipped,
    }
