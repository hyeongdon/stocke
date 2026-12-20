import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core.routers import analysis
from core.models import AnalysisFavorite, AnalysisFavoriteFolder, Position


@pytest.fixture
def fav_db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    AnalysisFavoriteFolder.__table__.create(bind=engine)
    AnalysisFavorite.__table__.create(bind=engine)
    Position.__table__.create(bind=engine)
    session = sessionmaker(bind=engine)()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def test_sync_holdings_creates_folder_and_favorites(fav_db, monkeypatch):
    monkeypatch.setattr(analysis, "get_account_mode", lambda: "mock")
    db = fav_db
    db.add(
        Position(
            stock_code="005930",
            stock_name="삼성전자",
            buy_price=70000,
            buy_quantity=10,
            buy_amount=700000,
            status="HOLDING",
            account_mode="mock",
        )
    )
    db.add(
        Position(
            stock_code="A000660",
            stock_name="SK하이닉스",
            buy_price=100000,
            buy_quantity=2,
            buy_amount=200000,
            status="HOLDING",
            account_mode="mock",
        )
    )
    db.add(
        Position(
            stock_code="035420",
            stock_name="NAVER",
            buy_price=200000,
            buy_quantity=0,
            buy_amount=0,
            status="HOLDING",
            account_mode="mock",
        )
    )
    db.commit()

    items = analysis.collect_holding_favorite_items_from_positions(db)
    assert items == {"005930": "삼성전자", "000660": "SK하이닉스"}

    added = analysis.sync_holdings_into_favorites(db, "alice", items)
    assert added == 2

    folders = db.query(AnalysisFavoriteFolder).filter_by(username="alice").all()
    assert len(folders) == 1
    assert folders[0].name == "보유종목"
    assert folders[0].sort_order == 0

    favs = {
        row.stock_code: row
        for row in db.query(AnalysisFavorite).filter_by(username="alice").all()
    }
    assert set(favs) == {"005930", "000660"}
    assert favs["005930"].folder_id == folders[0].id
    assert favs["000660"].stock_name == "SK하이닉스"

    # 미분류면 보유종목 폴더로 이동
    favs["005930"].folder_id = None
    db.commit()
    moved = analysis.sync_holdings_into_favorites(db, "alice", items)
    assert moved == 1
    db.refresh(favs["005930"])
    assert favs["005930"].folder_id == folders[0].id

    # 다른 폴더에 있어도 보유 중이면 보유종목으로 모은다
    other = AnalysisFavoriteFolder(username="alice", name="관심", sort_order=1)
    db.add(other)
    db.commit()
    favs["000660"].folder_id = other.id
    db.commit()
    again = analysis.sync_holdings_into_favorites(db, "alice", items)
    assert again == 1
    db.refresh(favs["000660"])
    assert favs["000660"].folder_id == folders[0].id


def test_holdings_folder_exists_by_default_even_without_holdings(fav_db):
    added = analysis.sync_holdings_into_favorites(fav_db, "bob", {})
    assert added == 0
    folders = fav_db.query(AnalysisFavoriteFolder).filter_by(username="bob").all()
    assert len(folders) == 1
    assert folders[0].name == "보유종목"
    assert folders[0].sort_order == 0


def test_legacy_holdings_folder_renamed(fav_db):
    fav_db.add(AnalysisFavoriteFolder(username="carol", name="보유", sort_order=3))
    fav_db.commit()
    folder = analysis.ensure_holdings_favorite_folder(fav_db, "carol")
    fav_db.commit()
    assert folder.name == "보유종목"
    assert fav_db.query(AnalysisFavoriteFolder).filter_by(username="carol").count() == 1


def test_collect_holding_items_from_balance_filters_qty():
    items = analysis.collect_holding_favorite_items_from_balance(
        {
            "stk_acnt_evlt_prst": [
                {"stk_cd": "A005930", "stk_nm": "삼성전자", "rmnd_qty": "5"},
                {"stk_cd": "035720", "stk_nm": "카카오", "qty": "0"},
                {"stk_cd": "bad", "stk_nm": "무시", "qty": "1"},
            ]
        }
    )
    assert items == {"005930": "삼성전자"}
