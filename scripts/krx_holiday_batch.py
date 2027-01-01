"""
매년 1월 1일 — 해당 연도 KRX 평일 휴장일을 DB에 넣는다.

이미 있는 날짜는 그대로 둔다. 임시공휴일·선거일은 계산하지 않는다.

사용:
  python scripts/krx_holiday_batch.py
  python scripts/krx_holiday_batch.py --year 2028
  python scripts/krx_holiday_batch.py --dry-run
"""
from __future__ import annotations

import argparse
import io
import logging
import os
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from utils.ensure_project_venv import ensure_project_venv  # noqa: E402

ensure_project_venv()

if sys.platform == "win32":
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

from utils.datetime_kst import kst_today  # noqa: E402
from utils.krx_holiday_calendar import krx_weekday_holidays  # noqa: E402
from utils.krx_holiday_store import sync_year_holidays  # noqa: E402

LOG_DIR = os.path.join(PROJECT_ROOT, "logs")
LOG_FILE = os.path.join(LOG_DIR, "krx_holiday_batch.log")


def setup_logging() -> None:
    os.makedirs(LOG_DIR, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[
            logging.FileHandler(LOG_FILE, encoding="utf-8"),
            logging.StreamHandler(sys.stdout),
        ],
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="해당 연도 KRX 평일 휴장일 저장")
    parser.add_argument("--year", type=int, default=None, help="대상 연도 (기본: KST 올해)")
    parser.add_argument("--dry-run", action="store_true", help="저장 없이 목록만 출력")
    return parser.parse_args()


def main() -> int:
    setup_logging()
    log = logging.getLogger(__name__)
    args = parse_args()
    year = int(args.year or kst_today().year)
    rows = krx_weekday_holidays(year)
    for day, name in rows:
        log.info("%s %s", day.isoformat(), name)
    if args.dry_run:
        log.info("dry-run — %s년 %s일, 저장하지 않음", year, len(rows))
        return 0
    added = sync_year_holidays(year)
    log.info("%s년 휴장일 추가 %s일 (이미 있는 날은 유지, 계산 %s일)", year, added, len(rows))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
