import unittest
from unittest import mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.models import HsIndustryMap, TradeIndustryMonthly
from utils import hs_industry_map_store as store

INDUSTRIES = [
    {"code": "278", "name": "반도체와반도체장비", "count": 175},
    {"code": "270", "name": "자동차부품", "count": 152},
]


class HsIndustryMapStoreTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://", future=True)
        TradeIndustryMonthly.__table__.create(bind=self.engine)
        HsIndustryMap.__table__.create(bind=self.engine)
        self.session = sessionmaker(bind=self.engine, future=True)()
        self.addCleanup(self.session.close)

        names = mock.patch.object(store, "load_hs_names", return_value={"9999990001": "테스트 품목 A"})
        refs = mock.patch.object(store, "_hs4_reference", return_value={"9999": ["테스트 / 0001 기준"]})
        names.start()
        refs.start()
        self.addCleanup(names.stop)
        self.addCleanup(refs.stop)

        self._seed_trade()

    def _add_trade(self, code, period, exp, meta=None, grain="hs10"):
        self.session.add(
            TradeIndustryMonthly(
                period_yyyymm=period,
                grain=grain,
                grain_key=code,
                exp_usd=exp,
                imp_usd=0.0,
                source="test",
                meta_json=meta,
            )
        )

    def _seed_trade(self):
        # A: 12개월 창 밖(202312) 1000 + 창 안 12개월 × 10 → t12=120, latest=10
        self._add_trade("9999990001", "202312", 1000.0)
        for m in range(1, 13):
            self._add_trade("9999990001", f"2024{m:02d}", 10.0)
        # B: 최신월만 500, 품명은 meta.hs_name 사용
        self._add_trade("9999990002", "202412", 500.0, meta={"hs_name": "메타 품명 B"})
        self.session.commit()

    def test_list_entries_orders_by_t12_and_windows_12_months(self):
        res = store.list_entries(self.session, "hs10", industries=INDUSTRIES)
        self.assertEqual(res["latest_period"], "202412")
        self.assertEqual(res["window_from"], "202401")
        self.assertEqual([it["hs_code"] for it in res["items"]], ["9999990002", "9999990001"])
        a = res["items"][1]
        self.assertEqual(a["t12_exp_usd"], 120.0)
        self.assertEqual(a["latest_exp_usd"], 10.0)
        self.assertEqual(a["name"], "테스트 품목 A")
        self.assertEqual(a["hs6"], "999999")
        self.assertEqual(a["ref"], "테스트 / 0001 기준")
        self.assertEqual(res["items"][0]["name"], "메타 품명 B")
        self.assertEqual(res["stats"]["total"], 2)
        self.assertEqual(res["stats"]["mapped"], 0)

    def test_list_entries_empty_grain(self):
        res = store.list_entries(self.session, "hs6", industries=INDUSTRIES)
        self.assertIsNone(res["latest_period"])
        self.assertEqual(res["items"], [])

    def test_list_entries_rejects_bad_grain(self):
        with self.assertRaises(ValueError):
            store.list_entries(self.session, "mti")

    def test_upsert_and_stats(self):
        out = store.upsert_entry(self.session, "9999990002", "278", " 메모 ", industries=INDUSTRIES)
        self.assertEqual(out["industry_name"], "반도체와반도체장비")
        self.assertEqual(out["note"], "메모")
        self.assertFalse(out["deleted"])

        res = store.list_entries(self.session, "hs10", industries=INDUSTRIES)
        b = res["items"][0]
        self.assertEqual(b["industry_code"], "278")
        self.assertEqual(b["note"], "메모")
        self.assertEqual(res["stats"]["mapped"], 1)
        # 500 / (500 + 120)
        self.assertEqual(res["stats"]["mapped_exp_share"], 80.6)

        # 같은 코드 재저장은 갱신(행 1개 유지)
        store.upsert_entry(self.session, "9999990002", "270", None, industries=INDUSTRIES)
        self.assertEqual(self.session.query(HsIndustryMap).count(), 1)
        row = self.session.query(HsIndustryMap).one()
        self.assertEqual((row.industry_code, row.note), ("270", None))

    def test_note_only_entry_is_kept_but_not_counted_as_mapped(self):
        store.upsert_entry(self.session, "9999990001", None, "분류 애매", industries=INDUSTRIES)
        res = store.list_entries(self.session, "hs10", industries=INDUSTRIES)
        self.assertEqual(res["stats"]["mapped"], 0)
        self.assertEqual(res["stats"]["noted"], 1)

    def test_empty_industry_and_note_deletes_row(self):
        store.upsert_entry(self.session, "9999990001", "278", "x", industries=INDUSTRIES)
        out = store.upsert_entry(self.session, "9999990001", "", "  ", industries=INDUSTRIES)
        self.assertTrue(out["deleted"])
        self.assertEqual(self.session.query(HsIndustryMap).count(), 0)
        # 없는 코드 삭제 요청도 오류 없이 deleted=False
        again = store.upsert_entry(self.session, "9999990001", None, None, industries=INDUSTRIES)
        self.assertFalse(again["deleted"])

    def test_validation_errors(self):
        with self.assertRaises(ValueError):
            store.upsert_entry(self.session, "12345", "278", industries=INDUSTRIES)  # 5자리
        with self.assertRaises(ValueError):
            store.upsert_entry(self.session, "99999900ab", "278", industries=INDUSTRIES)
        with self.assertRaises(ValueError):
            store.upsert_entry(self.session, "9999990001", "999", industries=INDUSTRIES)  # 없는 업종
        with self.assertRaises(ValueError):
            store.upsert_entry(self.session, "9999990001", "278", "가" * 201, industries=INDUSTRIES)
        self.assertEqual(self.session.query(HsIndustryMap).count(), 0)

    def test_hs_code_is_normalized(self):
        out = store.upsert_entry(self.session, "9999.99.0001", "278", industries=INDUSTRIES)
        self.assertEqual(out["hs_code"], "9999990001")

    def test_bulk_skips_existing_unless_overwrite(self):
        store.upsert_entry(self.session, "9999990001", "270", "기존 메모", industries=INDUSTRIES)

        res = store.bulk_set_industry(
            self.session, ["9999990001", "9999990002"], "278", industries=INDUSTRIES
        )
        self.assertEqual(res["applied"], ["9999990002"])
        self.assertEqual(res["skipped"], ["9999990001"])

        res2 = store.bulk_set_industry(
            self.session, ["9999990001", "9999990002"], "278", overwrite=True, industries=INDUSTRIES
        )
        self.assertEqual(sorted(res2["applied"]), ["9999990001", "9999990002"])
        row = self.session.query(HsIndustryMap).filter_by(hs_code="9999990001").one()
        self.assertEqual(row.industry_code, "278")
        self.assertEqual(row.note, "기존 메모")  # 일괄 적용은 비고를 유지

    def test_bulk_requires_industry_and_codes(self):
        with self.assertRaises(ValueError):
            store.bulk_set_industry(self.session, ["9999990001"], "", industries=INDUSTRIES)
        with self.assertRaises(ValueError):
            store.bulk_set_industry(self.session, [], "278", industries=INDUSTRIES)


class IndustryListFileTests(unittest.TestCase):
    def test_bundled_industry_file_loads(self):
        items = store.load_industries()
        self.assertEqual(len(items), 79)
        by_code = {g["code"]: g["name"] for g in items}
        self.assertEqual(by_code["278"], "반도체와반도체장비")
        self.assertEqual(len(by_code), len(items))  # 코드 중복 없음


if __name__ == "__main__":
    unittest.main()
