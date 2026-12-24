'use strict';

// 매도사다리 편집, 호가 차트 연결, 매수사다리 상세에 같은 기준을 적용한다.
window.ladderStopWarning = function (plan, stopPrice) {
  const stop = Number(stopPrice);
  const next = Number(plan && plan.next_trigger);
  if (!(stop > 0) || !plan || plan.status === 'DONE') return '';
  if (plan.avg > 0 && stop >= plan.avg) return '주의: 손절가가 평단 이상이라 손절 조건이 작동하지 않습니다.';
  if (plan.status !== 'ACTIVE' || !(next > 0) || next > stop || !(plan.hold > 0)) return '';
  if ((plan.sell_flags || {})['SL:P' + stop]) return '';
  return '주의: 다음 매수가 ' + next.toLocaleString('ko-KR') + '원이 손절가 ' +
    stop.toLocaleString('ko-KR') + '원 이하입니다. 두 조건이 겹치면 손절이 우선합니다.';
};
