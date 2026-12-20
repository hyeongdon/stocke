from fastapi import APIRouter, Depends, HTTPException, Request
from typing import Any, Dict, Tuple
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit
from core.models import RecentPage, get_db
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from pydantic import BaseModel, Field
from utils.web_auth import session_username

router = APIRouter()


class RecentPageVisitRequest(BaseModel):
    url: str = Field(min_length=1, max_length=2048)
    title: str = Field(min_length=1, max_length=160)


def _analysis_username(request: Request) -> str:
    return (session_username(request.session) or "default")[:120]


def _recent_page_parts(value: str) -> Tuple[str, str]:
    try:
        parsed = urlsplit(value)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="페이지 주소가 올바르지 않습니다") from exc
    if (
        parsed.scheme
        or parsed.netloc
        or not parsed.path.startswith("/")
        or parsed.path.startswith("//")
        or parsed.fragment
        or any(ord(char) < 32 for char in value)
    ):
        raise HTTPException(status_code=400, detail="페이지 주소가 올바르지 않습니다")

    params = parse_qs(parsed.query, keep_blank_values=True)
    if (
        parsed.path in {"/", "/dashboard", "/static/dashboard.html"}
        and not (
            parsed.path in {"/dashboard", "/static/dashboard.html"}
            and bool(params.get("tab"))
        )
    ) or parsed.path in {
        "/static/login.html",
        "/static/sample-classic.html",
        "/static/sample-hts.html",
    } or params.get("embed", [None])[0] == "1":
        raise HTTPException(status_code=400, detail="기록할 수 없는 페이지입니다")

    page_key = parsed.path
    if parsed.path in {"/analysis", "/static/analysis.html"}:
        view = params.get("view", [None])[0]
        if view:
            page_key = f"{page_key}?view={view}"
    elif parsed.path in {"/dashboard", "/static/dashboard.html"}:
        selected = [
            f"{key}={params[key][0]}"
            for key in ("tab", "sub", "cand")
            if params.get(key)
        ]
        if selected:
            page_key = f"{page_key}?{'&'.join(selected)}"

    return f"{parsed.path}{'?' + parsed.query if parsed.query else ''}", page_key


def _recent_page_payload(row: RecentPage) -> Dict[str, Any]:
    return {
        "url": row.url,
        "title": row.title,
        "visitCount": row.visit_count,
        "visitedAt": int(row.visited_at.replace(tzinfo=timezone.utc).timestamp() * 1000),
    }


@router.get("/api/recent-pages")
def get_recent_pages(request: Request, db: Session = Depends(get_db)):
    rows = (
        db.query(RecentPage)
        .filter(RecentPage.username == _analysis_username(request))
        .order_by(RecentPage.visit_count.desc(), RecentPage.visited_at.desc())
        .limit(30)
        .all()
    )
    return {"pages": [_recent_page_payload(row) for row in rows]}


@router.post("/api/recent-pages")
def record_recent_page(
    body: RecentPageVisitRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    url, page_key = _recent_page_parts(body.url)
    username = _analysis_username(request)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    filters = (RecentPage.username == username, RecentPage.page_key == page_key)
    values = {
        RecentPage.url: url,
        RecentPage.title: body.title.strip() or url,
        RecentPage.visited_at: now,
    }
    update_values = dict(values)
    update_values[RecentPage.visit_count] = RecentPage.visit_count + 1

    updated = db.query(RecentPage).filter(*filters).update(
        update_values,
        synchronize_session=False,
    )
    if updated:
        db.commit()
    else:
        db.add(
            RecentPage(
                username=username,
                page_key=page_key,
                url=url,
                title=body.title.strip() or url,
                visit_count=1,
                visited_at=now,
            )
        )
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            updated = db.query(RecentPage).filter(*filters).update(
                update_values,
                synchronize_session=False,
            )
            if not updated:
                raise HTTPException(status_code=500, detail="페이지 방문 기록을 저장하지 못했습니다")
            db.commit()

    rows = (
        db.query(RecentPage)
        .filter(RecentPage.username == username)
        .order_by(RecentPage.visited_at.desc(), RecentPage.id.desc())
        .all()
    )
    if len(rows) > 30:
        db.query(RecentPage).filter(
            RecentPage.username == username,
            RecentPage.id.in_([row.id for row in rows[30:]]),
        ).delete(synchronize_session=False)
        db.commit()

    row = db.query(RecentPage).filter(*filters).one()
    return _recent_page_payload(row)
