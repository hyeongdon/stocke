"""펀더멘털 배치 기준일 테스트."""
from __future__ import annotations

import importlib.util
import os
import sys
import unittest
from datetime import date
from unittest import mock

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODULE_PATH = os.path.join(PROJECT_ROOT, "scripts", "fundamental_mart_batch.py")
SPEC = importlib.util.spec_from_file_location("fundamental_mart_batch_under_test", MODULE_PATH)
fundamental_mart_batch = importlib.util.module_from_spec(SPEC)
with mock.patch.object(sys, "platform", "linux"):
    SPEC.loader.exec_module(fundamental_mart_batch)


class FundamentalBatchDateTests(unittest.TestCase):
    def test_default_as_of_uses_last_settled_trading_day(self):
        settled = date(2026, 12, 4)
        with mock.patch.object(
            fundamental_mart_batch, "daily_bar_settled_date", return_value=settled
        ):
            self.assertEqual(fundamental_mart_batch.resolve_as_of_date(None), settled)

    def test_explicit_as_of_overrides_settled_trading_day(self):
        with mock.patch.object(
            fundamental_mart_batch, "daily_bar_settled_date"
        ) as settled_date:
            self.assertEqual(
                fundamental_mart_batch.resolve_as_of_date("2026-12-03"),
                date(2026, 12, 3),
            )
        settled_date.assert_not_called()

    def test_missing_settled_trading_day_is_an_error(self):
        with mock.patch.object(
            fundamental_mart_batch, "daily_bar_settled_date", return_value=None
        ):
            with self.assertRaises(RuntimeError):
                fundamental_mart_batch.resolve_as_of_date(None)


if __name__ == "__main__":
    unittest.main()
