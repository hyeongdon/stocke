import logging
import re
from fastapi import APIRouter, Depends, HTTPException, Request
from typing import Any, Dict, Optional
from core.models import AnalysisFavorite, AnalysisFavoriteFolder, AnalysisMemo, Position, get_db
from sqlalchemy.orm import Session
from pydantic import BaseModel, Field
from api.kiwoom_api import KiwoomAPI
from core.config import get_account_mode
from core.app_context import config, kiwoom_api
from core.routers.account import _active_holdings
from core.routers.recent_pages import _analysis_username

logger = logging.getLogger(__name__)
router = APIRouter()


class AnalysisFavoriteRequest(BaseModel):
    stock_name: str = Field(default="", max_length=100)
    folder_id: Optional[int] = None


class AnalysisFavoriteFolderRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    sort_order: Optional[int] = None


class AnalysisFavoriteFolderPatchRequest(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=80)
    sort_order: Optional[int] = None


class AnalysisFavoriteMoveRequest(BaseModel):
    folder_id: Optional[int] = None
    stock_name: Optional[str] = Field(default=None, max_length=100)


class AnalysisMemoRequest(BaseModel):
    content: str = Field(min_length=1, max_length=5000)


def _analysis_stock_code(stock_code: str) -> str:
    code = stock_code.strip().upper()
    if code.startswith("A"):
        code = code[1:]
    if not re.fullmatch(r"\d{6}", code):
        raise HTTPException(status_code=400, detail="종목코드 형식이 올바르지 않습니다")
    return code


def _analysis_folder_for_user(db: Session, username: str, folder_id: Optional[int]) -> Optional[AnalysisFavoriteFolder]:
    if folder_id is None:
        return None
    folder = db.query(AnalysisFavoriteFolder).filter(
        AnalysisFavoriteFolder.id == folder_id,
        AnalysisFavoriteFolder.username == username,
    ).one_or_none()
    if folder is None:
        raise HTTPException(status_code=404, detail="폴더를 찾을 수 없습니다")
    return folder


def _analysis_folder_payload(row: AnalysisFavoriteFolder) -> Dict[str, Any]:
    return {
        "id": row.id,
        "name": row.name,
        "sort_order": int(row.sort_order or 0),
    }


HOLDINGS_FAVORITE_FOLDER_NAME = "보유종목"
_LEGACY_HOLDINGS_FAVORITE_FOLDER_NAMES = ("보유",)


def _favorite_stock_code(raw: Any) -> Optional[str]:
    code = KiwoomAPI.normalize_stock_code(str(raw or "").strip())
    if not re.fullmatch(r"\d{6}", code or ""):
        return None
    return code


def collect_holding_favorite_items_from_positions(db: Session) -> Dict[str, str]:
    """현재 계좌 모드의 HOLDING 포지션 → {code: name}."""
    mode = get_account_mode()
    rows = (
        db.query(Position)
        .filter(Position.status == "HOLDING", Position.account_mode == mode)
        .all()
    )
    out: Dict[str, str] = {}
    for pos in rows:
        if int(pos.buy_quantity or 0) <= 0:
            continue
        code = _favorite_stock_code(pos.stock_code)
        if not code:
            continue
        out[code] = (pos.stock_name or "").strip()
    return out


def collect_holding_favorite_items_from_balance(balance_data: Optional[Dict[str, Any]]) -> Dict[str, str]:
    """키움 잔고 보유목록 → {code: name}."""
    out: Dict[str, str] = {}
    for h in _active_holdings((balance_data or {}).get("stk_acnt_evlt_prst") or []):
        if not isinstance(h, dict):
            continue
        code = _favorite_stock_code(h.get("stk_cd") or h.get("code"))
        if not code:
            continue
        out[code] = str(h.get("stk_nm") or h.get("stock_name") or "").strip()
    return out


def ensure_holdings_favorite_folder(db: Session, username: str) -> AnalysisFavoriteFolder:
    """기본 '보유종목' 폴더 보장. 예전 '보유' 폴더가 있으면 이름을 승계."""
    folder = (
        db.query(AnalysisFavoriteFolder)
        .filter(
            AnalysisFavoriteFolder.username == username,
            AnalysisFavoriteFolder.name == HOLDINGS_FAVORITE_FOLDER_NAME,
        )
        .one_or_none()
    )
    if folder is None:
        for legacy_name in _LEGACY_HOLDINGS_FAVORITE_FOLDER_NAMES:
            legacy = (
                db.query(AnalysisFavoriteFolder)
                .filter(
                    AnalysisFavoriteFolder.username == username,
                    AnalysisFavoriteFolder.name == legacy_name,
                )
                .one_or_none()
            )
            if legacy is not None:
                legacy.name = HOLDINGS_FAVORITE_FOLDER_NAME
                folder = legacy
                break
    if folder is None:
        folder = AnalysisFavoriteFolder(
            username=username,
            name=HOLDINGS_FAVORITE_FOLDER_NAME,
            sort_order=0,
        )
        db.add(folder)
        db.flush()
        # 기본 폴더를 맨 앞에 두기 위해 기존 폴더 sort_order를 한 칸씩 민다
        others = (
            db.query(AnalysisFavoriteFolder)
            .filter(
                AnalysisFavoriteFolder.username == username,
                AnalysisFavoriteFolder.id != folder.id,
            )
            .all()
        )
        for other in others:
            other.sort_order = int(other.sort_order or 0) + 1
    return folder


def sync_holdings_into_favorites(
    db: Session,
    username: str,
    holding_items: Dict[str, str],
) -> int:
    """보유 종목을 '보유종목' 폴더 즐겨찾기에 반영. 추가·이동 건수 반환.

    - 없으면 추가
    - 이미 즐겨찾기에 있으면(다른 폴더 포함) 보유종목 폴더로 이동
    - 보유가 없어도 '보유종목' 기본 폴더는 항상 만든다
    """
    folder = ensure_holdings_favorite_folder(db, username)
    existing = {
        row.stock_code: row
        for row in db.query(AnalysisFavorite).filter(AnalysisFavorite.username == username).all()
    }
    touched = 0
    for code, name in holding_items.items():
        row = existing.get(code)
        if row is not None:
            changed_row = False
            if name and not (row.stock_name or "").strip():
                row.stock_name = name
                changed_row = True
            if row.folder_id != folder.id:
                row.folder_id = folder.id
                changed_row = True
            if changed_row:
                touched += 1
            continue
        row = AnalysisFavorite(
            username=username,
            stock_code=code,
            stock_name=name or "",
            folder_id=folder.id,
        )
        db.add(row)
        existing[code] = row
        touched += 1
    db.commit()
    return touched


async def sync_account_holdings_into_favorites(db: Session, username: str) -> int:
    """포지션 + 키움 잔고 보유를 즐겨찾기(보유종목 폴더)에 반영."""
    items = collect_holding_favorite_items_from_positions(db)
    try:
        token_valid = bool(kiwoom_api.token_manager.get_valid_token())
        if token_valid:
            account_number = (
                config.KIWOOM_MOCK_ACCOUNT_NUMBER
                if config.KIWOOM_USE_MOCK_ACCOUNT
                else config.KIWOOM_ACCOUNT_NUMBER
            )
            balance = await kiwoom_api.get_account_balance(account_number)
            items.update(collect_holding_favorite_items_from_balance(balance))
    except Exception as e:
        logger.warning(f"즐겨찾기 보유종목 동기화 — 잔고 조회 생략: {e}")
    added = sync_holdings_into_favorites(db, username, items)
    if added:
        logger.info(f"즐겨찾기 보유종목 동기화 — {username}: +{added}건")
    return added


@router.get("/api/analysis/preferences")
async def get_analysis_preferences(request: Request, db: Session = Depends(get_db)):
    username = _analysis_username(request)
    try:
        await sync_account_holdings_into_favorites(db, username)
    except Exception as e:
        logger.warning(f"즐겨찾기 보유종목 자동 반영 실패: {e}")
    folders = (
        db.query(AnalysisFavoriteFolder)
        .filter(AnalysisFavoriteFolder.username == username)
        .order_by(AnalysisFavoriteFolder.sort_order.asc(), AnalysisFavoriteFolder.id.asc())
        .all()
    )
    folder_ids = {f.id for f in folders}
    favorites = db.query(AnalysisFavorite).filter(
        AnalysisFavorite.username == username
    ).all()
    memos = db.query(AnalysisMemo).filter(AnalysisMemo.username == username).all()
    return {
        "folders": [_analysis_folder_payload(row) for row in folders],
        "favorites": [
            {
                "code": row.stock_code,
                "name": row.stock_name,
                "folder_id": row.folder_id if row.folder_id in folder_ids else None,
            }
            for row in favorites
        ],
        "memos": {row.stock_code: row.content for row in memos},
    }


@router.post("/api/analysis/favorite-folders")
def create_analysis_favorite_folder(
    body: AnalysisFavoriteFolderRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    username = _analysis_username(request)
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="폴더 이름을 입력하세요")
    exists = db.query(AnalysisFavoriteFolder).filter(
        AnalysisFavoriteFolder.username == username,
        AnalysisFavoriteFolder.name == name,
    ).one_or_none()
    if exists is not None:
        raise HTTPException(status_code=409, detail="같은 이름의 폴더가 있습니다")
    max_order = db.query(AnalysisFavoriteFolder.sort_order).filter(
        AnalysisFavoriteFolder.username == username
    ).order_by(AnalysisFavoriteFolder.sort_order.desc()).first()
    next_order = int((max_order[0] if max_order else -1) or -1) + 1
    row = AnalysisFavoriteFolder(
        username=username,
        name=name,
        sort_order=body.sort_order if body.sort_order is not None else next_order,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return _analysis_folder_payload(row)


@router.patch("/api/analysis/favorite-folders/{folder_id}")
def patch_analysis_favorite_folder(
    folder_id: int,
    body: AnalysisFavoriteFolderPatchRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    username = _analysis_username(request)
    row = _analysis_folder_for_user(db, username, folder_id)
    assert row is not None
    if body.name is not None:
        name = body.name.strip()
        if not name:
            raise HTTPException(status_code=400, detail="폴더 이름을 입력하세요")
        clash = db.query(AnalysisFavoriteFolder).filter(
            AnalysisFavoriteFolder.username == username,
            AnalysisFavoriteFolder.name == name,
            AnalysisFavoriteFolder.id != folder_id,
        ).one_or_none()
        if clash is not None:
            raise HTTPException(status_code=409, detail="같은 이름의 폴더가 있습니다")
        row.name = name
    if body.sort_order is not None:
        row.sort_order = int(body.sort_order)
    db.commit()
    db.refresh(row)
    return _analysis_folder_payload(row)


@router.delete("/api/analysis/favorite-folders/{folder_id}")
def delete_analysis_favorite_folder(
    folder_id: int,
    request: Request,
    db: Session = Depends(get_db),
):
    username = _analysis_username(request)
    row = _analysis_folder_for_user(db, username, folder_id)
    assert row is not None
    if row.name == HOLDINGS_FAVORITE_FOLDER_NAME:
        raise HTTPException(status_code=400, detail="기본 '보유종목' 폴더는 삭제할 수 없습니다")
    db.query(AnalysisFavorite).filter(
        AnalysisFavorite.username == username,
        AnalysisFavorite.folder_id == folder_id,
    ).update({AnalysisFavorite.folder_id: None}, synchronize_session=False)
    db.delete(row)
    db.commit()
    return {"success": True, "id": folder_id}


@router.put("/api/analysis/favorites/{stock_code}")
def save_analysis_favorite(
    stock_code: str,
    body: AnalysisFavoriteRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    code = _analysis_stock_code(stock_code)
    username = _analysis_username(request)
    folder = _analysis_folder_for_user(db, username, body.folder_id)
    row = db.query(AnalysisFavorite).filter(
        AnalysisFavorite.username == username,
        AnalysisFavorite.stock_code == code,
    ).one_or_none()
    if row is None:
        row = AnalysisFavorite(username=username, stock_code=code)
        db.add(row)
    row.stock_name = body.stock_name.strip()
    if "folder_id" in body.model_fields_set:
        row.folder_id = folder.id if folder is not None else None
    db.commit()
    return {"code": code, "name": row.stock_name, "folder_id": row.folder_id}


@router.patch("/api/analysis/favorites/{stock_code}")
def patch_analysis_favorite(
    stock_code: str,
    body: AnalysisFavoriteMoveRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    code = _analysis_stock_code(stock_code)
    username = _analysis_username(request)
    row = db.query(AnalysisFavorite).filter(
        AnalysisFavorite.username == username,
        AnalysisFavorite.stock_code == code,
    ).one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="즐겨찾기에 없는 종목입니다")
    if "folder_id" in body.model_fields_set:
        folder = _analysis_folder_for_user(db, username, body.folder_id)
        row.folder_id = folder.id if folder is not None else None
    if body.stock_name is not None:
        row.stock_name = body.stock_name.strip()
    db.commit()
    return {"code": code, "name": row.stock_name, "folder_id": row.folder_id}


@router.delete("/api/analysis/favorites/{stock_code}")
def delete_analysis_favorite(
    stock_code: str,
    request: Request,
    db: Session = Depends(get_db),
):
    code = _analysis_stock_code(stock_code)
    deleted = db.query(AnalysisFavorite).filter(
        AnalysisFavorite.username == _analysis_username(request),
        AnalysisFavorite.stock_code == code,
    ).delete(synchronize_session=False)
    db.commit()
    return {"success": True, "deleted": deleted > 0}


@router.put("/api/analysis/memos/{stock_code}")
def save_analysis_memo(
    stock_code: str,
    body: AnalysisMemoRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    code = _analysis_stock_code(stock_code)
    username = _analysis_username(request)
    row = db.query(AnalysisMemo).filter(
        AnalysisMemo.username == username,
        AnalysisMemo.stock_code == code,
    ).one_or_none()
    if row is None:
        row = AnalysisMemo(username=username, stock_code=code, content=body.content)
        db.add(row)
    else:
        row.content = body.content
    db.commit()
    return {"code": code, "content": row.content}


@router.delete("/api/analysis/memos/{stock_code}")
def delete_analysis_memo(
    stock_code: str,
    request: Request,
    db: Session = Depends(get_db),
):
    code = _analysis_stock_code(stock_code)
    deleted = db.query(AnalysisMemo).filter(
        AnalysisMemo.username == _analysis_username(request),
        AnalysisMemo.stock_code == code,
    ).delete(synchronize_session=False)
    db.commit()
    return {"success": True, "deleted": deleted > 0}
