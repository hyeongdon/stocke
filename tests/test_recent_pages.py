import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from starlette.requests import Request

import core.main as main
from core.models import RecentPage


@pytest.fixture
def recent_page_db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    RecentPage.__table__.create(bind=engine)
    session = sessionmaker(bind=engine)()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _request(username):
    return Request({
        "type": "http",
        "method": "GET",
        "path": "/api/recent-pages",
        "headers": [],
        "session": {"username": username},
    })


def test_recent_pages_are_counted_and_scoped_by_username(recent_page_db, monkeypatch):
    monkeypatch.setattr(main, "session_username", lambda session: session["username"])
    db = recent_page_db
    first_url = "/static/dashboard.html?tab=trading&sub=ladder"
    reordered_url = "/static/dashboard.html?sub=ladder&tab=trading"

    main.record_recent_page(
        main.RecentPageVisitRequest(url=first_url, title="매수사다리"),
        _request("alice"),
        db,
    )
    main.record_recent_page(
        main.RecentPageVisitRequest(url=reordered_url, title="매수 사다리"),
        _request("alice"),
        db,
    )

    alice_pages = main.get_recent_pages(_request("alice"), db)["pages"]
    bob_pages = main.get_recent_pages(_request("bob"), db)["pages"]

    assert len(alice_pages) == 1
    assert alice_pages[0]["visitCount"] == 2
    assert alice_pages[0]["title"] == "매수 사다리"
    assert bob_pages == []


def test_recent_pages_reject_external_urls(recent_page_db):
    with pytest.raises(main.HTTPException) as exc_info:
        main.record_recent_page(
            main.RecentPageVisitRequest(url="https://example.com/", title="외부"),
            _request("alice"),
            recent_page_db,
        )

    assert exc_info.value.status_code == 400
