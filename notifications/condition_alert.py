"""
조건식 조회 → 텔레그램 알림 공용 로직

독립 실행 스크립트(scripts/condition_telegram_alert.py)와
웹 대시보드(core/main.py의 /telegram/send-now)에서 동일하게 재사용한다.
"""
import html
import logging
from typing import Dict, List, Optional, Tuple

from core.config import Config
from utils.datetime_kst import now_kst
from utils.public_urls import analysis_chart_go_url

logger = logging.getLogger(__name__)


def _market_hours_gate(skip: bool = False) -> Optional[str]:
    """장외·휴장이면 사유 문자열, 전송 가능이면 None."""
    if skip or not Config.TELEGRAM_ALERT_MARKET_HOURS_ONLY:
        return None
    from utils.market_hours import telegram_market_alert_block_reason
    return telegram_market_alert_block_reason()


def filter_conditions(conditions: List[Dict], names: Optional[List[str]]) -> List[Dict]:
    """조건식 이름 부분일치 필터. names가 비어 있으면 전체 반환."""
    if not names:
        return conditions
    return [
        c for c in conditions
        if any(keyword in c.get("condition_name", "") for keyword in names)
    ]


def build_message(condition_results: List[Tuple[Dict, List[Dict]]], max_stocks: int) -> str:
    """조건식별 종목 결과를 텔레그램 메시지 텍스트로 조립."""
    now = now_kst().strftime("%Y-%m-%d %H:%M:%S")
    blocks = []

    for idx, (cond, stocks) in enumerate(condition_results, 1):
        name = html.escape(str(cond.get("condition_name", "이름없음")))
        cond_id = html.escape(str(cond.get("condition_id", cond.get("api_id", "-"))))

        if not stocks:
            stock_text = "  - (해당 종목 없음)"
        else:
            lines = []
            for s in stocks[:max_stocks]:
                stock_name = html.escape(str(s.get("stock_name", "이름없음")))
                code = html.escape(str(s.get("stock_code", "")))
                chart = analysis_chart_go_url(s.get("stock_code", ""))
                if chart:
                    # HTML 링크로 표시 — raw URL 숨김
                    lines.append(
                        f"  - {stock_name}({code}) "
                        f'<a href="{html.escape(chart, quote=True)}">[바로가기]</a>'
                    )
                else:
                    lines.append(f"  - {stock_name}({code})")
            if len(stocks) > max_stocks:
                lines.append(f"  - ... 외 {len(stocks) - max_stocks}개")
            stock_text = "\n".join(lines)

        blocks.append(f"{idx}. [{cond_id}] {name} ({len(stocks)}종목)\n{stock_text}")

    header = f"📊 조건식 조회 결과 ({len(condition_results)}개 조건식)\n기준시각: {html.escape(now)}"
    body = "\n\n".join(blocks) if blocks else "조건식이 없습니다."
    return f"{header}\n\n{body}"


async def collect_condition_results(
    api, names: Optional[List[str]] = None
) -> List[Tuple[Dict, List[Dict]]]:
    """조건식 목록 조회 후 각 조건식의 편입 종목을 검색해 반환."""
    conditions = await api.get_condition_list_websocket()
    if not conditions:
        return []

    conditions = filter_conditions(conditions, names)

    results: List[Tuple[Dict, List[Dict]]] = []
    for cond in conditions:
        cond_id = cond.get("condition_id", cond.get("api_id"))
        cond_name = cond.get("condition_name", "")
        try:
            stocks = await api.search_condition_stocks(str(cond_id), cond_name)
        except Exception as e:
            logger.error(f"조건식 검색 실패 [{cond_id}] {cond_name}: {e}")
            stocks = []
        results.append((cond, stocks))
    return results


async def send_condition_alert(
    api,
    notifier,
    names: Optional[List[str]] = None,
    max_stocks: Optional[int] = None,
    *,
    skip_market_hours_check: bool = False,
    notification_key: str = "condition.polling",
    alert_name: Optional[str] = None,
) -> Dict:
    """조건식 조회 → 텔레그램 전송. 결과 요약 dict 반환."""
    block = _market_hours_gate(skip_market_hours_check)
    if block:
        logger.info(f"조건식 텔레그램 알림 스킵: {block}")
        return {
            "sent": False,
            "skipped": True,
            "skip_reason": block,
            "condition_count": 0,
            "stock_count": 0,
            "message": block,
        }

    if max_stocks is None:
        max_stocks = Config.TELEGRAM_ALERT_MAX_STOCKS

    results = await collect_condition_results(api, names)
    if not results:
        msg = "조건식 목록이 비어 있습니다 — 알림 미전송"
        logger.info(f"조건식 텔레그램 알림 스킵: {msg}")
        return {
            "sent": False,
            "skipped": True,
            "skip_reason": msg,
            "condition_count": 0,
            "stock_count": 0,
            "message": msg,
        }

    stock_count = sum(len(s) for _, s in results)
    if stock_count <= 0:
        names_txt = ", ".join(
            str(c.get("condition_name") or c.get("condition_id") or "?")
            for c, _ in results
        ) or "대상 조건식"
        msg = f"편입 종목 없음 ({names_txt}) — 알림 미전송"
        logger.info(f"조건식 텔레그램 알림 스킵: {msg}")
        return {
            "sent": False,
            "skipped": True,
            "skip_reason": msg,
            "condition_count": len(results),
            "stock_count": 0,
            "message": msg,
        }

    message = build_message(results, max_stocks)
    if alert_name:
        message = f"🔔 {html.escape(str(alert_name))}\n\n{message}"
    ok = notifier.send_message(
        message, parse_mode="HTML", notification_key=notification_key,
    )
    return {
        "sent": ok,
        "condition_count": len(results),
        "stock_count": stock_count,
        "message": message,
    }
