'use strict';

// 등록 화면과 보유 중 재설계 화면에서 같은 차수 편집기를 사용한다.
window.LadderRules = (() => {
  const names = {
    instant: '가격 도달 즉시', rebound: '저점 반등', ma5: '5일선 돌파', ma10: '10일선 돌파',
    ma20: '20일선 돌파', rsi30: 'RSI 30 회복', prev_high: '전일 고가 돌파',
  };
  const help = '기준가 이하 도달 후 1분마다 확인합니다. 상한은 기준가 대비 허용 상승률입니다. 0%면 기준가까지만 허용하며 초과 시 다시 기준가 도달을 기다립니다. 확인 매수는 지정가 전량 즉시 체결(FOK) 방식입니다.';
  const rows = box => [...box.querySelectorAll('.ld-rule-row')];
  const drafts = new WeakMap();

  function label(rule) {
    if (!rule) return names.instant;
    return rule.mode === 'rebound' ? `저점 +${Number(rule.rebound_pct)}%` : names[rule.mode] || '설정 확인';
  }

  function read(box) {
    return rows(box).map(row => {
      const mode = row.querySelector('select').value;
      const rule = { mode };
      if (mode !== 'instant') rule.cap_pct = row.querySelector('[data-cap]').valueAsNumber;
      if (mode === 'rebound') rule.rebound_pct = row.querySelector('[data-rebound]').valueAsNumber;
      return rule;
    });
  }

  function sync(box) {
    let count = 0;
    rows(box).forEach(row => {
      const mode = row.querySelector('select').value;
      if (mode !== 'instant') count++;
      for (const field of row.querySelectorAll('[data-cap], [data-rebound]')) {
        const off = field.hasAttribute('data-cap') ? mode === 'instant' : mode !== 'rebound';
        field.disabled = off;
        field.parentElement.hidden = off;
      }
    });
    if (box.id === 'newRules') {
      box.parentElement.hidden = !rows(box).length;
      document.getElementById('newRuleCount').textContent = count ? `확인 매수 ${count}개` : '가격 도달 즉시';
    }
  }

  function draw(box, first, count, rules = [], gaps = null) {
    box.replaceChildren();
    const info = document.createElement('p');
    info.className = 'hint';
    info.textContent = help;
    box.append(info);
    for (let i = 0; i < count; i++) {
      const step = first + i;
      const rule = rules[i] || { mode: 'instant' };
      const row = document.createElement('div');
      row.className = 'ld-rule-row';
      row.innerHTML = `<label>${step}차 매수 조건<select required>${Object.entries(names).map(([key, text]) =>
        `<option value="${key}">${text}</option>`).join('')}</select></label>` +
        (gaps ? `<label>간격 (%)<input aria-label="${step}차 하락 간격" type="number" min="0.5" max="50" step="any" data-gap required></label>` : '') +
        `<label>반등 (%)<input aria-label="${step}차 반등률" type="number" min="0.1" max="30" step="0.01" data-rebound required></label>` +
        `<label>상한 +%<input aria-label="${step}차 상한" type="number" min="0" max="10" step="0.01" data-cap required></label>`;
      row.querySelector('select').value = rule.mode;
      if (gaps) row.querySelector('[data-gap]').value = gaps[i];
      row.querySelector('[data-cap]').value = rule.cap_pct ?? 0;
      row.querySelector('[data-rebound]').value = rule.rebound_pct ?? 2;
      box.append(row);
    }
    drafts.set(box, rows(box));
    sync(box);
  }

  // '10' 입력 중 잠시 '1'이 되어도 이미 선택한 조건을 즉시 매수로 덮어쓰지 않는다.
  function resize(box, first, count, defaultGap = null) {
    const saved = drafts.get(box) || [];
    draw(box, first, count, [], defaultGap === null ? null : Array(count).fill(defaultGap));
    rows(box).forEach((row, i) => {
      if (saved[i]) row.replaceWith(saved[i]);
      else saved[i] = row;
    });
    drafts.set(box, saved);
    sync(box);
  }

  function setGap(box, value) {
    for (const row of drafts.get(box) || []) row.querySelector('[data-gap]').value = value;
  }
  return { label, draw, read, sync, resize, setGap };
})();
