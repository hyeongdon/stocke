import unittest

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.models import TradeRepresentativeStock
from utils import trade_representative_stock_store as store


class TradeRepresentativeStockStoreTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://", future=True)
        TradeRepresentativeStock.__table__.create(bind=self.engine)
        self.session = sessionmaker(bind=self.engine, future=True)()
        self.addCleanup(self.engine.dispose)
        self.addCleanup(self.session.close)

    def test_save_get_update_and_delete_mapping(self):
        self.assertIsNone(store.get_mapping(self.session, "mti", "1001"))

        saved = store.save_mapping(self.session, "mti", "1001", "A005930", "삼성전자")
        self.assertEqual(saved, {
            "grain": "mti",
            "grain_key": "1001",
            "stock_code": "005930",
            "stock_name": "삼성전자",
        })
        self.assertEqual(store.get_mapping(self.session, "mti", "1001"), saved)

        updated = store.save_mapping(self.session, "mti", "1001", "000660", "SK하이닉스")
        self.assertEqual(updated["stock_code"], "000660")
        self.assertEqual(self.session.query(TradeRepresentativeStock).count(), 1)

        self.assertTrue(store.delete_mapping(self.session, "mti", "1001"))
        self.assertIsNone(store.get_mapping(self.session, "mti", "1001"))
        self.assertFalse(store.delete_mapping(self.session, "mti", "1001"))

    def test_rejects_invalid_mapping_values(self):
        invalid_values = (
            ("unknown", "key", "005930", "삼성전자"),
            ("mti", "", "005930", "삼성전자"),
            ("mti", "key", "5930", "삼성전자"),
            ("mti", "key", "005930", ""),
        )
        for grain, key, code, name in invalid_values:
            with self.subTest(grain=grain, key=key, code=code):
                with self.assertRaises(ValueError):
                    store.save_mapping(self.session, grain, key, code, name)
