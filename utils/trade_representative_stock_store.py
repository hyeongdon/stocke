"""수출입 집계 분류별 대표종목 매핑 저장소."""
from __future__ import annotations

import re
from typing import Any, Dict, Optional

from sqlalchemy.orm import Session

from core.models import TradeRepresentativeStock

VALID_GRAINS = {"mti", "tag", "hs", "hs6", "hs10"}


def _normalize_key(grain: Any, grain_key: Any) -> tuple:
    normalized_grain = str(grain or "").strip().lower()
    key = str(grain_key or "").strip()
    if normalized_grain not in VALID_GRAINS:
        raise ValueError("grain must be mti|tag|hs|hs6|hs10")
    if not key or len(key) > 80:
        raise ValueError("grain_key는 1~80자여야 합니다.")
    return normalized_grain, key


def _mapping_dict(row: TradeRepresentativeStock) -> Dict[str, str]:
    return {
        "grain": row.grain,
        "grain_key": row.grain_key,
        "stock_code": row.stock_code,
        "stock_name": row.stock_name,
    }


def get_mapping(session: Session, grain: Any, grain_key: Any) -> Optional[Dict[str, str]]:
    normalized_grain, key = _normalize_key(grain, grain_key)
    TradeRepresentativeStock.__table__.create(bind=session.get_bind(), checkfirst=True)
    row = (
        session.query(TradeRepresentativeStock)
        .filter(
            TradeRepresentativeStock.grain == normalized_grain,
            TradeRepresentativeStock.grain_key == key,
        )
        .one_or_none()
    )
    return _mapping_dict(row) if row else None


def save_mapping(
    session: Session,
    grain: Any,
    grain_key: Any,
    stock_code: Any,
    stock_name: Any,
) -> Dict[str, str]:
    normalized_grain, key = _normalize_key(grain, grain_key)
    code = str(stock_code or "").strip().upper()
    if code.startswith("A"):
        code = code[1:]
    if not re.fullmatch(r"\d{6}", code):
        raise ValueError("종목코드는 숫자 6자리여야 합니다.")
    name = str(stock_name or "").strip()
    if not name or len(name) > 100:
        raise ValueError("종목명은 1~100자여야 합니다.")

    TradeRepresentativeStock.__table__.create(bind=session.get_bind(), checkfirst=True)
    row = (
        session.query(TradeRepresentativeStock)
        .filter(
            TradeRepresentativeStock.grain == normalized_grain,
            TradeRepresentativeStock.grain_key == key,
        )
        .one_or_none()
    )
    if row is None:
        row = TradeRepresentativeStock(grain=normalized_grain, grain_key=key)
        session.add(row)
    row.stock_code = code
    row.stock_name = name
    session.commit()
    return _mapping_dict(row)


def delete_mapping(session: Session, grain: Any, grain_key: Any) -> bool:
    normalized_grain, key = _normalize_key(grain, grain_key)
    TradeRepresentativeStock.__table__.create(bind=session.get_bind(), checkfirst=True)
    row = (
        session.query(TradeRepresentativeStock)
        .filter(
            TradeRepresentativeStock.grain == normalized_grain,
            TradeRepresentativeStock.grain_key == key,
        )
        .one_or_none()
    )
    if row is None:
        return False
    session.delete(row)
    session.commit()
    return True
