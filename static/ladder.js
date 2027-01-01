'use strict';

(function () {
  const rulesUI = window.LadderRules;
  const newRules = document.getElementById('newRules');
  const conditional = p => p.next_rule && p.next_rule.mode !== 'instant';
  const STATUS_LABEL = {
    RSI_WAIT: '진입 대기',
    ACTIVE: '감시중',
    EXITING: '익절 진행',
    FULL: '차수 소진',
    PAUSED: '일시정지',
    DONE: '종료',
  };
  const RULE_LABEL = {
    S0: 'S0 수익 중 20선 50%',
    S1: 'S1 10선 50%',
    S2: 'S2 15선 25%',
    S3: 'S3 20선 잔량',
    MANUAL_HALF: '수동 50%',
    MANUAL_ALL: '수동 전량',
  };
  /** 매도사다리 규칙: L1:P12000 도달 / L1:P12000v 이탈 / L2:M20 이탈 / L2:M20^ 도달 */
  function ruleLabel(r) {
    if (RULE_LABEL[r]) return RULE_LABEL[r];
    const m = /^L(\d+):(P(\d+)(v?)|M(\d+)([+-][\d.]+)?(\^?))$/.exec(String(r || ''));
    if (!m) return r;
    if (m[3]) return '매도' + m[1] + ' ' + Number(m[3]).toLocaleString('ko-KR') + (m[4] === 'v' ? ' 이탈' : ' 도달');
    return '매도' + m[1] + ' MA' + m[5] + (m[6] ? ' ' + m[6] + '%' : '') + (m[7] === '^' ? ' 도달' : ' 이탈');
  }
  function sellLadderSide(lv) {
    if (lv && (lv.side === 'reach' || lv.side === 'break')) return lv.side;
    return lv && lv.type === 'ma' ? 'break' : 'reach';
  }
  function sellLadderArmLabel(lv) {
    if (!lv || lv.arm !== 'cross') return '';
    return sellLadderSide(lv) === 'break' ? '상회 후' : '하회 후';
  }
  function sellLadderRule(i, lv) {
    const side = sellLadderSide(lv);
    if (lv.type === 'ma') {
      const off = Number(lv.offset) || 0;
      const body = 'M' + lv.ma + (off ? (off > 0 ? '+' : '') + off : '');
      return 'L' + (i + 1) + ':' + body + (side === 'reach' ? '^' : '');
    }
    return 'L' + (i + 1) + ':P' + lv.price + (side === 'break' ? 'v' : '');
  }
  function sellLadderArmRemain(p, lv, target) {
    const price = Number(p.price) || 0;
    if (!price || !target) return '';
    const needAbove = sellLadderSide(lv) === 'break';
    if (needAbove) {
      if (price >= target) return '상회 도달';
      const diff = target - price;
      const pct = (target / price - 1) * 100;
      return '상회까지 +' + fmt(Math.round(diff)) + ' (' + fmtPct(pct) + ')';
    }
    if (price < target) return '하회 도달';
    const diff = price - target;
    const pct = (price / target - 1) * 100;
    return '하회까지 -' + fmt(Math.round(diff)) + ' (' + fmtPct(pct) + ')';
  }
  function sellLadderOn(p) {
    const sl = p && p.sell_ladder;
    return !!(sl && sl.enabled && (sl.levels || []).length);
  }
  const NEAR_PCT = 3;
  const CHART_LEN = 150;
  const REFRESH_MS = 30000;
  const MA_COLORS = { 5: '#38bdf8', 10: '#3b82f6', 20: '#9ae600', 60: '#6b7280' };
  const MA_WIDTH = { 5: 1.35, 10: 1.25, 20: 2.6, 60: 2.6 };
  const CHART_MAS = [5, 10, 20, 60];

  const state = {
    data: null,
    selectedId: null,
    pendingSelectId: null,
    filter: 'all',
    busy: false,
    quote: null,
    editingId: null,
    warmTries: 0,
    reloadTimer: null,
    fundamentals: new Map(),
    analysisMemos: new Map(),
    analysisMemoDrafts: new Map(),
    analysisMemoSaving: new Set(),
    analysisMemoAttempted: false,
    analysisMemoPromise: null,
    analysisMemoMobile: window.innerWidth <= 600,
    analysisMemoCollapsed: window.innerWidth <= 600,
  };

  // ---------- 공통 ----------
  function tickSize(p) {
    if (p < 2000) return 1;
    if (p < 5000) return 5;
    if (p < 20000) return 10;
    if (p < 50000) return 50;
    if (p < 200000) return 100;
    if (p < 500000) return 500;
    return 1000;
  }
  function tickFloor(p) {
    const t = tickSize(p);
    return Math.floor(p / t) * t;
  }
  function fmt(n) {
    return n == null || isNaN(n) ? '—' : Math.round(n).toLocaleString('ko-KR');
  }
  function parseMoney(s) {
    const digits = String(s == null ? '' : s).replace(/\D/g, '');
    return digits ? Number(digits) : 0;
  }
  function formatMoneyInput(el) {
    const raw = el.value;
    const start = el.selectionStart == null ? raw.length : el.selectionStart;
    const digitsBefore = raw.slice(0, start).replace(/\D/g, '').length;
    const n = parseMoney(raw);
    const formatted = n ? n.toLocaleString('ko-KR') : '';
    if (el.value === formatted) return;
    el.value = formatted;
    let pos = formatted.length;
    if (digitsBefore <= 0) {
      pos = 0;
    } else {
      let seen = 0;
      for (let i = 0; i < formatted.length; i++) {
        if (/\d/.test(formatted[i])) seen++;
        if (seen === digitsBefore) {
          pos = i + 1;
          break;
        }
      }
    }
    if (document.activeElement === el) el.setSelectionRange(pos, pos);
  }
  function fmtPct(n, digits) {
    if (n == null || isNaN(n)) return '—';
    const d = digits == null ? 1 : digits;
    return (n > 0 ? '+' : '') + Number(n).toFixed(d) + '%';
  }
  function cls(n) {
    return n > 0 ? 'up' : n < 0 ? 'down' : '';
  }
  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  }
  function md(iso) {
    const s = String(iso || '');
    return s.length >= 10 ? s.slice(5, 7) + '/' + s.slice(8, 10) : s;
  }
  function hm(iso) {
    const s = String(iso || '');
    return s.length >= 16 ? s.slice(5, 10).replace('-', '/') + ' ' + s.slice(11, 16) : s;
  }
  function holdLeft(ps) {
    const end = Date.parse(ps && ps.execute_at || '');
    if (!end) return '3분';
    const sec = Math.max(0, Math.round((end - Date.now()) / 1000));
    return Math.floor(sec / 60) + '분 ' + (sec % 60) + '초';
  }

  function apiError(j, status) {
    const d = j && j.detail;
    if (typeof d === 'string' && d) return d;
    if (Array.isArray(d)) {
      const msg = d.map((x) => (x && (x.msg || x.message)) || '').filter(Boolean).join(' ');
      if (msg) return msg;
    }
    return '요청 실패 (' + status + ')';
  }

  async function api(method, url, body) {
    const opt = { method, headers: {}, cache: 'no-store' };
    if (body !== undefined) {
      opt.headers['Content-Type'] = 'application/json';
      opt.body = JSON.stringify(body);
    }
    const r = await fetch(url, opt);
    if (r.status === 401) {
      location.href = '/login?next=/ladder';
      throw new Error('로그인이 필요합니다');
    }
    let j = null;
    try { j = await r.json(); } catch (e) { j = null; }
    if (!r.ok) throw new Error(apiError(j, r.status));
    return j;
  }

  function toast(msg, kind) {
    let el = document.getElementById('ldToast');
    if (!el) {
      el = document.createElement('div');
      el.id = 'ldToast';
      el.className = 'ld-toast';
      document.body.appendChild(el);
    }
    el.textContent = msg;
    el.className = 'ld-toast show ' + (kind || '');
    clearTimeout(el._t);
    el._t = setTimeout(() => { el.className = 'ld-toast'; }, 4500);
  }

  // ---------- 계산 (표시용) ----------
  function prof(p) { return p.profile || {}; }
  function canEdit(p) {
    return !!(p && p.status === 'RSI_WAIT' && !(p.fills || []).length && !p.pending_buy);
  }
  function maxSteps(p) { return prof(p).max_steps || 10; }
  function autoFills(p) { return (p.fills || []).filter((f) => !f.extra); }
  function smaOf(values, n) {
    const out = new Array(values.length).fill(null);
    let sum = 0;
    for (let i = 0; i < values.length; i++) {
      const v = Number(values[i]);
      if (!isFinite(v)) { sum = 0; continue; }
      sum += v;
      if (i >= n) sum -= Number(values[i - n]);
      if (i >= n - 1) out[i] = sum / n;
    }
    return out;
  }
  function ma(p) {
    const m = Object.assign({}, (p.market && p.market.ma) || {});
    if (m.ma5 == null) {
      const closes = ((p.market || {}).chart || {}).close || [];
      if (closes.length >= 5) m.ma5 = smaOf(closes, 5).pop();
    }
    return m;
  }
  function armPrice(p) { return p.avg ? tickFloor(p.avg * (1 + (prof(p).tp_arm_pct || 15) / 100)) : null; }

  function splitAmounts(budget, steps, mode, ratio) {
    const n = Math.max(1, steps || 1);
    const total = Math.max(0, Math.floor(Number(budget) || 0));
    const r = Number(ratio) || 1.2;
    const geometric = (mode === 'grow' || mode === 'shrink') && r > 1 && n > 1;
    if (!geometric) {
      const per = Math.floor(total / n);
      return Array(n).fill(per);
    }
    const weights = [];
    for (let i = 0; i < n; i++) {
      weights.push(mode === 'shrink' ? Math.pow(r, n - 1 - i) : Math.pow(r, i));
    }
    const totalW = weights.reduce((a, b) => a + b, 0);
    const out = weights.map((w) => Math.floor(total * w / totalW));
    out[out.length - 1] += total - out.reduce((a, b) => a + b, 0);
    return out;
  }

  function allocModeLabel(mode, ratio) {
    if (mode === 'grow') return '증가 ' + (ratio || 1.2) + '배';
    if (mode === 'shrink') return '감소 ' + (ratio || 1.2) + '배';
    return '균등';
  }

  function normalizeAllocMode(mode) {
    return mode === 'grow' || mode === 'shrink' ? mode : 'equal';
  }

  function stepAmounts(budget, steps, mode, ratio, firstBoost, firstPct) {
    const n = Math.max(1, steps || 1);
    const total = Math.max(0, Math.floor(Number(budget) || 0));
    if (firstBoost && n > 1 && total > 0) {
      const pct = Math.min(80, Math.max(5, Number(firstPct) || 20));
      const first = Math.floor(total * pct / 100);
      return [first].concat(splitAmounts(total - first, n - 1, mode, ratio));
    }
    return splitAmounts(total, n, mode, ratio);
  }

  function planAmounts(p) {
    const pr = prof(p);
    if (p.step_budgets) return p.step_budgets;
    return stepAmounts(p.budget, maxSteps(p), pr.alloc_mode, pr.alloc_ratio, pr.first_boost, pr.first_boost_pct);
  }

  function allocText(p) {
    const pr = prof(p);
    const base = allocModeLabel(pr.alloc_mode, pr.alloc_ratio);
    if (pr.first_boost) return base + ' · 1차 ' + (pr.first_boost_pct || 20) + '%';
    return base;
  }

  function buildLadder(p) {
    const auto = autoFills(p);
    const steps = maxSteps(p);
    const stepPct = prof(p).step_pct || 5;
    const amounts = planAmounts(p);
    const pr = prof(p);
    const entryPx = pr.entry_mode === 'price' && pr.entry_price > 0 ? pr.entry_price : (p.price || 0);
    const first = auto[0] ? auto[0].price : entryPx;
    const rows = [];
    let cumQty = 0, cumAmt = 0, prev = null, basis = 0;
    for (let n = 1; n <= steps; n++) {
      const f = auto[n - 1];
      let price;
      if (f) price = f.price;
      else if (n === 1) price = entryPx;
      else price = tickFloor(prev * (1 - ((p.step_gaps || [])[n - 2] || stepPct) / 100));
      const qty = f ? f.qty : (price ? Math.floor((amounts[n - 1] || 0) / price) : 0);
      if (!f && n === auto.length + 1 && p.hold && p.avg) {
        cumQty = p.hold;
        basis = p.hold * p.avg;
      }
      cumQty += qty;
      cumAmt += qty * price;
      basis += qty * price;
      rows.push({
        step: n, price, qty, amount: qty * price, cumAmt,
        fromFirst: first ? (price / first - 1) * 100 : 0,
        avgAfter: cumQty ? basis / cumQty : 0,
        fromAvg: cumQty && basis ? (price / (basis / cumQty) - 1) * 100 : null,
        state: f ? 'filled' : n === auto.length + 1 ? 'next' : 'pending',
        date: f ? md(f.at) : '',
      });
      prev = price;
    }
    (p.fills || []).filter((f) => f.extra).forEach((f, i) => {
      const amount = f.qty * f.price;
      cumQty += f.qty;
      cumAmt += amount;
      rows.push({ step: steps + i + 1, price: f.price, qty: f.qty, amount, cumAmt,
        fromFirst: first ? (f.price / first - 1) * 100 : 0,
        avgAfter: cumQty ? cumAmt / cumQty : 0,
        fromAvg: cumQty && cumAmt ? (f.price / (cumAmt / cumQty) - 1) * 100 : null,
        state: 'manual', date: md(f.at) });
    });
    return rows;
  }

  // ---------- 렌더 ----------
  function plans() { return (state.data && state.data.plans) || []; }

  function renderTop() {
    const d = state.data;
    if (!d) return;
    const toggle = document.getElementById('btnWatchToggle');
    toggle.classList.toggle('is-on', d.enabled);
    toggle.classList.toggle('is-off', !d.enabled);
    toggle.innerHTML = d.enabled
      ? '<span class="ld-btn-label-full">● 자동감시 ON</span><span class="ld-btn-label-short">● ON</span>'
      : '<span class="ld-btn-label-full">○ 자동감시 OFF</span><span class="ld-btn-label-short">○ OFF</span>';
    const badge = document.getElementById('modeBadge');
    const warn = !d.auto_trade_on ? ' · 자동매매 OFF(주문 안 됨)' : '';
    badge.textContent = (d.account_mode === 'real' ? '실전' : '모의') + ' 계좌' + warn;
    badge.classList.toggle('warn', !d.auto_trade_on || !d.enabled);
    const lj = d.last_judge || {};
    document.getElementById('lastJudge').textContent = lj.at ? '마지막 판정 ' + hm(lj.at) + ' (' + (lj.trigger || '') + ')' : '판정 기록 없음';
    const alertBtn = document.getElementById('cashAlert');
    alertBtn.disabled = false;
    alertBtn.textContent = '−3% 텔레그램 알림 ' + (d.cash_alert_enabled ? 'ON' : 'OFF');
    alertBtn.setAttribute('aria-pressed', String(!!d.cash_alert_enabled));
  }

  function renderSummary() {
    const live = plans().filter((p) => p.status !== 'DONE');
    const cashBlocked = live.filter((p) => buyBlock(p) && buyBlock(p).kind === 'no_cash').length;
    let cost = 0, budget = 0, evalAmt = 0, buyNear = 0, sellFire = 0, entryOk = 0;
    live.forEach((p) => {
      cost += (p.hold || 0) * (p.avg || 0);
      budget += p.budget || 0;
      evalAmt += p.eval_amount || 0;
      if (p.pending_sell || p.pending_buy || p.status === 'PAUSED') return;
      if (p.exit_preview && p.exit_preview.sells && p.exit_preview.sells.length) { sellFire++; return; }
      if (buyBlock(p) || collapsed(p)) return;
      if (!conditional(p) && !p.add_buy_paused && p.last_buy_date !== state.data.now.slice(0, 10) &&
          p.next_trigger && p.price && p.price <= p.next_trigger && planAmounts(p)[p.auto_steps] >= p.price) buyNear++;
      if (p.status === 'RSI_WAIT' && p.price && planAmounts(p)[0] >= p.price) {
        const pr = prof(p);
        if (pr.entry_mode === 'price' ? p.price <= pr.entry_price :
          pr.entry_mode !== 'manual' && p.market && p.market.entry && p.market.entry.ok) entryOk++;
      }
    });
    const pnl = evalAmt - cost;
    const pnlPct = cost ? (pnl / cost) * 100 : 0;
    const cards = [
      { k: '사다리', v: live.length + '개', s: ['ACTIVE', 'RSI_WAIT', 'EXITING', 'FULL'].map((st) => STATUS_LABEL[st] + ' ' + live.filter((p) => p.status === st).length).join(' · ') },
      { k: '보유 원가 / 계획', v: fmt(cost / 10000) + '만', s: '계획 ' + fmt(budget / 10000) + '만 (' + (budget ? ((cost / budget) * 100).toFixed(0) : 0) + '%)' },
      { k: '평가손익', v: '<span class="' + cls(pnl) + '">' + (pnl > 0 ? '+' : '') + fmt(pnl / 10000) + '만</span>', s: '<span class="' + cls(pnlPct) + '">' + fmtPct(pnlPct) + '</span> (보유분)' },
      { k: '예수금 부족', v: cashBlocked ? ('<span class="down">' + cashBlocked + '개</span>') : '0개', s: '추가매수 보류 ' + live.filter(p => p.add_buy_paused).length + '개 · 추세 붕괴 ' + live.filter(collapsed).length + '개' },
      { k: '지금 판정하면', v: '<span class="' + (buyNear ? 'ld-near' : '') + '">매수 ' + (buyNear + entryOk) + '</span> · <span class="' + (sellFire ? 'up' : '') + '">매도 ' + sellFire + '</span>', s: '확인 대기 ' + live.filter(p => p.add_watch).length + '개 · 조건부 매수는 제외' },
    ];
    document.getElementById('summaryCards').innerHTML = cards
      .map((c) => '<div class="ld-stat"><div class="k">' + c.k + '</div><div class="v">' + c.v + '</div><div class="s">' + c.s + '</div></div>')
      .join('');
  }

  // 펼쳤을 때만 조회한다. 하락률 변경과 가상 제외는 서버 설정에 영향을 주지 않는다.
  const cashView = { data: null, drop: 3, excluded: new Set(), generation: 0, timer: null };
  function renderCashTotal() {
    const data = cashView.data;
    const s = data.scenarios.find(item => item.drop === cashView.drop);
    const buys = s.rows.filter(r => r.amount && !cashView.excluded.has(r.id));
    const total = buys.reduce((sum, r) => sum + r.amount, 0);
    const left = data.cash - total;
    const verdict = !s.complete ? '일부 종목 미확인 · 잔액 계산 보류'
      : data.cash == null ? '잔고 재조회 필요'
      : fmt(Math.abs(left)) + (left < 0 ? '원 부족' : '원 남음');
    const excluded = s.rows.filter(r => r.amount && cashView.excluded.has(r.id)).length;
    document.getElementById('cashTotal').innerHTML =
      '<strong class="' + (!s.complete || data.cash == null || left < 0 ? 'ld-cash-warn' : '') + '">' + verdict + '</strong>' +
      '<span>가용 ' + (data.cash == null ? '미확인' : fmt(data.cash) + '원') + ' · 추가매수 ' + buys.length +
      '건 ' + fmt(total) + '원' + (excluded ? ' · 가상 제외 ' + excluded + '건 (' + fmt(s.total - total) + '원)' : '') +
      (s.rows.some(r => r.conditional) ? ' · 확인 매수 제외' : '') + '</span>';
  }
  function renderCash() {
    const d = cashView.data;
    const s = d.scenarios.find(item => item.drop === cashView.drop);
    const buttons = document.getElementById('cashDrops');
    buttons.innerHTML = d.scenarios.map(x => '<button type="button" data-drop="' + x.drop +
      '" class="btn sm' + (x === s ? ' active' : '') + '" aria-pressed="' + (x === s) + '">' +
      (x.drop ? '−' + x.drop + '%' : '현재가') + '</button>').join('');
    const el = document.getElementById('cashResult');
    if (!s.rows.length) {
      el.textContent = '점검할 보유 사다리가 없습니다. 1차 진입 대기 종목은 제외됩니다.';
      return;
    }
    const rows = s.rows.map(r => {
      const id = esc(r.id);
      const checked = cashView.excluded.has(r.id);
      return '<div class="ld-cash-row"><button type="button" class="btn sm" data-detail="' + id + '">' +
        esc(r.name) + ' 상세</button><span>가정가 ' + fmt(r.price) + ' · 다음 매수가 ' + fmt(r.trigger) + '</span>' +
        '<span>' + (r.amount ? r.step + '차 ' + fmt(r.qty) + '주 · ' + fmt(r.amount) + '원' : esc(r.reason)) + '</span>' +
        (r.amount ? '<label><input type="checkbox" data-exclude="' + id + '" ' + (checked ? 'checked' : '') +
          ' aria-label="' + esc(r.name) + ' 계산에서 제외"> 계산에서 제외</label>' : '') + '</div>';
    }).join('');
    el.innerHTML = '<div id="cashTotal"></div><div class="hint">' + esc(hm(d.as_of)) + ' 기준 · ' +
      esc(d.source) + (d.next_day ? ' · 다음 거래일 가정' : '') +
      (d.active ? '' : ' · 자동감시 또는 자동매매 OFF, 감시 가정으로 계산') +
      ' · 실제 보류는 종목 상세에서 변경하세요.</div><div class="ld-cash-rows">' + rows + '</div>';
    renderCashTotal();
  }
  async function loadCash(retry = true) {
    const gen = ++cashView.generation;
    clearTimeout(cashView.timer);
    cashView.data = null;
    const el = document.getElementById('cashResult');
    document.getElementById('cashDrops').replaceChildren();
    if (!document.getElementById('cashCheck').open) return;
    el.textContent = '가용 현금과 시세 확인 중…';
    try {
      const data = await api('GET', '/api/ladder/cash-check');
      if (gen !== cashView.generation) return;
      if (state.data && state.data.account_mode !== data.account_mode) throw new Error('계좌 모드 변경 · 새로고침하세요.');
      cashView.data = data;
      renderCash();
      if (retry && (data.cash == null || !data.scenarios[0].complete)) {
        cashView.timer = setTimeout(() => loadCash(false), 3000);
      } else {
        cashView.timer = setTimeout(() => {
          cashView.data = null;
          document.getElementById('cashDrops').replaceChildren();
          el.textContent = '조회 후 1분 경과 · 다시 계산해 주세요.';
        }, 60000);
      }
    } catch (e) {
      if (gen === cashView.generation) el.textContent = '현금 점검 실패 · ' + e.message;
    }
  }

  function dotsHtml(p) {
    const n = autoFills(p).length;
    const extra = (p.fills || []).length - n;
    const steps = maxSteps(p);
    let h = '<span class="ld-dots">';
    for (let i = 1; i <= steps; i++) {
      let c = '';
      if (i <= n) c = 'on';
      else if (i === n + 1 && p.status === 'ACTIVE') c = buyBlock(p) ? 'blocked' : 'next';
      h += '<i class="' + c + '"></i>';
    }
    for (let i = 0; i < extra; i++) h += '<i class="extra" title="수동 추가"></i>';
    return h + '</span><span class="ld-dots-label">' + n + '/' + steps + (extra ? '+' + extra : '') + '</span>';
  }

  function stageChips(p) {
    if (!(p.fills || []).length) return '<span class="hint">—</span>';
    const flags = p.sell_flags || {};
    const firing = new Set(((p.exit_preview || {}).sells || []).map((s) => s.rule));
    const chip = (rule, label) => '<span class="ld-chip ' + (flags[rule] ? 'done' : firing.has(rule) ? 'fire' : '') + '">' + label + '</span>';
    if (sellLadderOn(p)) {
      const armPct = Number((p.sell_ladder || {}).arm_pct) || 0;
      const armChip = armPct > 0
        ? ('<span class="ld-chip' + ((p.armed || (p.peak_pnl_pct || 0) >= armPct) ? ' ready' : '') + '" title="이탈 차수 익절 무장">무장 ' + fmtPct(p.peak_pnl_pct || 0, 0) + '/' + armPct + '%</span>')
        : '';
      return '<span class="ld-stage-chips">' + armChip + p.sell_ladder.levels.map((lv, i) => {
        const r = sellLadderRule(i, lv);
        const side = sellLadderSide(lv) === 'break' ? '↓' : '↑';
        return chip(r, (lv.type === 'ma' ? 'MA' + lv.ma : fmt(lv.price)) + side + ' ' + lv.pct + '%');
      }).join('') + '</span>';
    }
    const armPct = prof(p).tp_arm_pct || 15;
    const peak = p.peak_pnl_pct || 0;
    if (!p.armed) {
      const armChip = '<span class="ld-chip ' + (peak >= armPct * 0.8 ? 'ready' : '') + '" title="최고 수익률 / 무장 기준">무장 ' + fmtPct(peak, 0) + '/' + armPct + '%</span>';
      return '<span class="ld-stage-chips">' + armChip + '</span>';
    }
    return '<span class="ld-stage-chips">' + chip('S1', '10선50%') + chip('S2', '15선25%') + chip('S3', '20선잔량') + '</span>';
  }

  function buyBlock(p) {
    const b = p && p.buy_block;
    return (b && b.kind) ? b : null;
  }

  function collapsed(p) {
    const c = p && p.trend_collapse;
    return !!(c && c.hits && c.hits.length);
  }

  function pendingTag(p) {
    const block = buyBlock(p);
    if (block) {
      const why = block.reason || '자동 매수 중지';
      const label = block.kind === 'no_cash' ? '예수금부족' : '매수차단';
      return ' <span class="ld-chip block" title="' + esc(why) + '"> ' + label + '</span>';
    }
    if (collapsed(p)) return ' <span class="ld-chip block" title="' + esc((p.trend_collapse.hits || []).join(' · ')) + '">추세붕괴</span>';
    if (p.pending_buy) return ' <span class="ld-chip ready" title="매수 신호 체결 대기">매수대기</span>';
    if (p.pending_sell && p.pending_sell.status === 'HOLD') return ' <span class="ld-chip ready" title="3분 안에 취소하지 않으면 익절">익절 확인</span>';
    if (p.pending_sell && ['QUEUED', 'SENT'].includes(p.pending_sell.status)) return ' <span class="ld-chip fire" title="매도 주문 대기">매도대기</span>';
    return '';
  }

  function planNextCells(p) {
    const e = (p.market || {}).entry;
    let nextCell = '—', distCell = '—';
    if (p.status === 'RSI_WAIT') {
      const mode = prof(p).entry_mode;
      const target = prof(p).entry_price;
      if (mode === 'price' && target) {
        const dist = p.price ? (target / p.price - 1) * 100 : null;
        nextCell = '목표 ' + fmt(target) + ' <span class="sub">1차</span>';
        distCell = p.price && p.price <= target
          ? '<span class="ld-near">도달</span>'
          : '<span class="' + (dist != null && Math.abs(dist) <= NEAR_PCT ? 'ld-near' : '') + '">' + fmtPct(dist) + '</span>';
      } else {
        if (mode === 'manual') nextCell = '수동 대기';
        else if (e) nextCell = 'RSI ' + (e.r1 || e.r2 ? '✓' : '✗') + ' · GC ' + (e.g ? '✓' : e.gc && e.gc.state === 'near' ? '임박' : '✗');
        distCell = e && e.ok && mode === 'auto' ? '<span class="ld-near">충족</span>' : '<span class="hint">대기</span>';
      }
    } else if (p.status === 'ACTIVE' && p.add_buy_paused) {
      nextCell = '<span class="ld-chip block">추가매수 보류</span>';
      distCell = '<span class="hint">매도 유지</span>';
    } else if (p.status === 'ACTIVE' && collapsed(p)) {
      nextCell = '<span class="ld-chip block">추세 붕괴</span>';
      distCell = '<span class="hint">추가매수 보류 · 매도 유지</span>';
    } else if (p.status === 'ACTIVE' && buyBlock(p)) {
      const b = buyBlock(p);
      nextCell = b.kind === 'no_cash'
        ? '<span class="down">예수금 부족</span>'
        : '<span class="down">매수 차단</span>';
      distCell = '<span class="hint">매수 불가</span>';
    } else if (p.status === 'ACTIVE' && p.next_trigger) {
      const dist = p.price ? (p.next_trigger / p.price - 1) * 100 : null;
      nextCell = fmt(p.next_trigger) + ' <span class="sub">' + (p.auto_steps + 1) + '차</span>';
      distCell = '<span class="' + (dist != null && Math.abs(dist) <= NEAR_PCT ? 'ld-near' : '') + '">' + fmtPct(dist) + '</span>';
      if (conditional(p)) nextCell += '<br><span class="sub">' + rulesUI.label(p.next_rule) + '</span>';
      if (p.add_watch) distCell = '<span class="ld-near">확인 대기</span>';
    } else if (p.status === 'FULL') {
      nextCell = '<span class="down">수동 판단</span>';
    } else if (p.status === 'EXITING') {
      nextCell = '<span class="hint">매수 중지</span>';
    } else if (p.status === 'PAUSED') {
      nextCell = '<span class="hint">정지</span>';
    }
    return { nextCell, distCell };
  }

  function renderTable() {
    const rows = plans().filter((p) => state.filter === 'all' ? p.status !== 'DONE' : p.status === state.filter);
    const tbody = document.querySelector('#planTable tbody');
    const cards = document.getElementById('planCards');
    const emptyMsg = plans().length ? '해당 상태의 사다리가 없습니다' : '등록된 사다리가 없습니다 — [+ 새 사다리]로 시작하세요';
    if (!rows.length) {
      tbody.innerHTML = '<tr><td colspan="9" class="hint">' + emptyMsg + '</td></tr>';
      if (cards) cards.innerHTML = '<div class="hint" style="padding:12px">' + emptyMsg + '</div>';
      return;
    }
    tbody.innerHTML = rows.map((p) => {
      const { nextCell, distCell } = planNextCells(p);
      const editable = canEdit(p);
      const nameHtml = editable
        ? '<b class="ld-editable" data-edit="1" title="클릭해서 설정 수정">' + esc(p.name) + '</b>'
        : '<b>' + esc(p.name) + '</b>';
      return '<tr data-id="' + p.id + '" class="' + (p.id === state.selectedId ? 'selected' : '') + '">' +
        '<td>' + nameHtml + '<span class="code">' + p.code + '</span></td>' +
        '<td><span class="ld-badge ' + p.status + '">' + STATUS_LABEL[p.status] + '</span>' + pendingTag(p) +
        (editable ? ' <button type="button" class="btn sm" data-edit="1">수정</button>' : '') + '</td>' +
        '<td>' + dotsHtml(p) + '</td>' +
        '<td class="r">' + fmt(p.price) + '</td>' +
        '<td class="r">' + (p.avg ? fmt(p.avg) : '—') + '</td>' +
        '<td class="r">' + (p.hold ? '<span class="' + cls(p.pnl_pct) + '">' + fmtPct(p.pnl_pct) + '</span><span class="sub">(' + fmtPct(p.peak_pnl_pct || 0, 0) + ')</span>' : '—') + '</td>' +
        '<td class="r">' + nextCell + '</td>' +
        '<td class="r">' + distCell + '</td>' +
        '<td>' + stageChips(p) + '</td>' +
        '</tr>';
    }).join('');
    if (cards) {
      cards.innerHTML = rows.map((p) => {
        const { nextCell, distCell } = planNextCells(p);
        const editable = canEdit(p);
        const pnlHtml = p.hold
          ? '<span class="' + cls(p.pnl_pct) + '">' + fmtPct(p.pnl_pct) + '</span>'
          : '<span class="hint">—</span>';
        const nameHtml = editable
          ? '<b class="ld-editable" data-edit="1" title="클릭해서 설정 수정">' + esc(p.name) + '</b>'
          : '<b>' + esc(p.name) + '</b>';
        return '<article class="ld-plan-card' + (p.id === state.selectedId ? ' selected' : '') + '" data-id="' + p.id + '">' +
          '<div class="ld-plan-card-top">' +
            '<div class="ld-plan-card-name">' + nameHtml + '<span class="code">' + p.code + '</span></div>' +
            '<div class="ld-plan-card-right">' +
              '<span class="ld-badge ' + p.status + '">' + STATUS_LABEL[p.status] + '</span>' + pendingTag(p) +
              '<div class="ld-plan-card-pnl">' + pnlHtml + '</div>' +
            '</div>' +
          '</div>' +
          '<div class="ld-plan-card-meta">' +
            '<div><div class="k">현재가 · 평단</div><div class="v">' + fmt(p.price) + (p.avg ? ' · ' + fmt(p.avg) : '') + '</div></div>' +
            '<div><div class="k">다음 매수 · 거리</div><div class="v">' + nextCell + ' · ' + distCell + '</div></div>' +
          '</div>' +
          '<div class="ld-plan-card-foot">' +
            '<div>' + dotsHtml(p) + '</div>' +
            '<div>' + stageChips(p) +
              (editable ? ' <button type="button" class="btn sm" data-edit="1">수정</button>' : '') +
            '</div>' +
          '</div>' +
        '</article>';
      }).join('');
    }
  }

  function selectPlan(id, opts) {
    state.selectedId = id;
    renderTable();
    renderDetail();
    if (opts && opts.scrollDetail && window.innerWidth <= 768) {
      const card = document.getElementById('detailCard');
      if (card) card.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }
  }

  function entryPanel(p) {
    const pr = prof(p);
    const e = (p.market || {}).entry;
    const line = (ok, label, val, near) => '<div class="ld-cond ' + (ok ? 'ok' : near ? 'near' : 'no') + '"><span class="mark">' + (ok ? '✓' : near ? '…' : '✗') + '</span>' + label + '<span class="val">' + val + '</span></div>';
    const modeLabel = pr.entry_mode === 'manual' ? '수동 진입' : pr.entry_mode === 'price' ? '가격 도달' : '자동';
    let h = '<div class="ld-panel"><div class="ld-panel-head">1차 진입 조건 <span class="hint">' + modeLabel + '</span></div>';
    if (pr.entry_mode === 'price') {
      const target = pr.entry_price || 0;
      const reached = !!(p.price && target && p.price <= target);
      const dist = p.price && target ? (target / p.price - 1) * 100 : null;
      h += line(reached, '현재가 ≤ 매수 목표가 ' + fmt(target), '현재 ' + fmt(p.price) + ' · ' + fmtPct(dist), dist != null && Math.abs(dist) <= NEAR_PCT);
      if (p.status === 'RSI_WAIT') {
        h += reached
          ? '<div class="ld-verdict ok">목표가 도달 → 장중 감시(10분)에서 1차 매수</div>'
          : '<div class="ld-verdict wait">대기 — 장중 10분마다 현재가 확인 · 수동 매수 가능</div>';
      } else {
        const f0 = (p.fills || [])[0];
        if (f0) h += '<div class="ld-verdict ok">1차 ' + md(f0.at) + ' ' + fmt(f0.price) + ' × ' + fmt(f0.qty) + '주</div>';
      }
      return h + '</div>';
    }
    if (!e) {
      h += '<div class="hint">' + esc((p.market || {}).error || '지표 계산 불가 (일봉 61개 미만)') + '</div>';
      return h + '</div>';
    }
    const gc = e.gc || {};
    const gcVal = gc.state === 'today' ? '오늘' : gc.state === 'recent' ? gc.days_ago + '일 전' : gc.state === 'above' ? '이미 위 (' + fmtPct(gc.gap_pct) + ')' : gc.state === 'near' ? '이격 ' + fmtPct(gc.gap_pct) : gc.state === 'na' ? '데이터 부족' : '없음 (' + fmtPct(gc.gap_pct) + ')';
    h += line(e.r1, '주봉 RSI ≤ ' + pr.rsi_weekly_th + ' (' + pr.weekly_lookback_weeks + '주)', e.weekly_rsi_min != null ? '최저 ' + e.weekly_rsi_min.toFixed(1) + ' · 현재 ' + (e.weekly_rsi != null ? e.weekly_rsi.toFixed(1) : '—') : '—');
    h += '<div class="ld-cond-op">또는</div>';
    h += line(e.r2, '일봉 RSI ≤ ' + pr.rsi_daily_th + ' 저점 ' + pr.daily_low_count + '회 (' + pr.daily_lookback + '일)', e.low_count + '/' + pr.daily_low_count + '회 · 현재 ' + (e.daily_rsi != null ? e.daily_rsi.toFixed(1) : '—'), e.low_count === pr.daily_low_count - 1);
    h += '<div class="ld-cond-op">그리고</div>';
    h += line(e.g, '20일선 ↗ 60일선 GC (' + pr.gc_fresh_days + '일 이내)', gcVal, gc.state === 'near');
    if (p.status === 'RSI_WAIT') {
      if (pr.entry_mode === 'manual') h += '<div class="ld-verdict manual">수동 진입 — [1차 수동 매수] 버튼으로 매수</div>';
      else if (e.ok) h += '<div class="ld-verdict ok">현재가 기준 충족 → 15:05 판정에서 1차 매수</div>';
      else h += '<div class="ld-verdict wait">대기 — ' + (!(e.r1 || e.r2) ? 'RSI 저점 부족' : 'GC 대기') + ' · 수동 매수 가능</div>';
    } else {
      const f = (p.fills || [])[0];
      if (f) h += '<div class="ld-verdict ok">1차 ' + md(f.at) + ' ' + fmt(f.price) + ' × ' + fmt(f.qty) + '주</div>';
    }
    return h + '</div>';
  }

  function exitPanel(p) {
    const pr = prof(p);
    const m = ma(p);
    const flags = p.sell_flags || {};
    const firing = ((p.exit_preview || {}).sells || []);
    const fire = (r) => firing.some((a) => a.rule === r);
    const line = (done, f, label, val) => '<div class="ld-cond ' + (done ? 'ok' : f ? 'near' : 'no') + '"><span class="mark">' + (done ? '✓' : f ? '!' : '·') + '</span>' + label + '<span class="val">' + val + '</span></div>';
    const gap = (v) => v ? fmt(v) + ' (' + fmtPct((p.price / v - 1) * 100) + ')' : '—';
    const armPct = pr.tp_arm_pct || 15;
    let h;
    if (sellLadderOn(p)) {
      const armPct = Number((p.sell_ladder || {}).arm_pct) || 0;
      const peak = Number(p.peak_pnl_pct) || 0;
      const armFlags = p.sell_arm_flags || {};
      h = '<div class="ld-panel"><div class="ld-panel-head">매도사다리 <span class="hint">가격=장중 ' + (p.add_watch ? '1분' : '10분') + ' · MA=15:05 · 도달/이탈 · 상회·하회 확인</span></div>';
      if (armPct > 0) {
        const armedOk = !!p.armed || peak >= armPct;
        h += '<div class="ld-cond ' + (armedOk ? 'ok' : 'no') + '"><span class="mark">' + (armedOk ? '✓' : '·') + '</span>익절 무장 +' + armPct + '% (이탈 차수)<span class="val">최고 ' + fmtPct(peak) + '</span></div>';
      }
      p.sell_ladder.levels.forEach((lv, i) => {
        const r = sellLadderRule(i, lv);
        const side = sellLadderSide(lv);
        const sideTxt = side === 'break' ? '이탈' : '도달';
        const cross = lv.arm === 'cross';
        const crossArmed = !cross || !!armFlags[r];
        const t = lv.type === 'ma'
          ? ((m['ma' + lv.ma] || 0) * (1 + (Number(lv.offset) || 0) / 100) || 0)
          : Number(lv.price) || 0;
        let val;
        if (flags[r]) val = '완료';
        else if (cross && !crossArmed) val = sellLadderArmRemain(p, lv, t) || '상회/하회 대기';
        else if (side === 'break' && armPct > 0 && !(p.armed || peak >= armPct)) val = '익절무장 대기';
        else val = gap(t);
        const armTxt = sellLadderArmLabel(lv);
        const label = (i + 1) + '차 ' + (lv.type === 'ma'
          ? ('MA' + lv.ma + (lv.offset ? ' ' + (lv.offset > 0 ? '+' : '') + lv.offset + '%' : ''))
          : fmt(lv.price))
          + ' ' + sideTxt + (armTxt ? ' ·' + armTxt : '') + ' → ' + lv.pct + '%';
        h += line(flags[r], fire(r) || (cross && crossArmed && !flags[r]), label, val);
      });
      if (p.base_qty) h += '<div class="ld-cond-op">기준수량 ' + fmt(p.base_qty) + '주 (첫 매도 시점) · 마지막 차수는 잔량 전부</div>';
    } else {
    h = '<div class="ld-panel"><div class="ld-panel-head">매도 단계 <span class="hint">15:05 현재가 기준</span></div>';
    const ap = armPrice(p);
    h += '<div class="ld-cond ' + (p.armed ? 'ok' : 'no') + '"><span class="mark">' + (p.armed ? '✓' : '·') + '</span>익절 무장 +' + armPct + '%<span class="val">최고 ' + fmtPct(p.peak_pnl_pct || 0) + (ap && !p.armed ? ' · 무장가 ' + fmt(ap) : '') + '</span></div>';
    if (!p.armed) {
      h += '<div class="ld-cond-op">무장 전 매도 없음 · 무장 후: 10일선 50% → 15일선 25% → 20일선 나머지</div>';
    } else {
      h += line(flags.S1, fire('S1'), 'S1 10일선 이탈 → 50%', flags.S1 ? '완료' : gap(m.ma10));
      h += line(flags.S2, fire('S2'), 'S2 15일선 이탈 → 25%', flags.S2 ? '완료' : gap(m.ma15));
      h += line(flags.S3, fire('S3'), 'S3 20일선 이탈 → 나머지', flags.S3 ? '완료' : gap(m.ma20));
      if (p.base_qty) h += '<div class="ld-cond-op">기준수량 ' + fmt(p.base_qty) + '주 (무장 후 첫 매도 시점)</div>';
    }
    }
    if (firing.length) h += '<div class="ld-verdict wait">지금 판정하면: ' + firing.map((a) => ruleLabel(a.rule) + ' ' + fmt(a.qty) + '주').join(', ') + '</div>';
    const ps = p.pending_sell;
    if (ps && ps.status === 'HOLD') {
      h += '<div class="ld-verdict wait">익절 확인 중: ' + (ps.rules || []).map((r) => ruleLabel(r)).join(' + ') + ' ' + fmt(ps.qty) + '주 · ' + holdLeft(ps) + ' 후 자동 익절 (텔레그램에서도 취소·바로 익절)</div>';
    } else if (ps && ['QUEUED', 'SENT'].includes(ps.status)) {
      h += '<div class="ld-verdict manual">매도 ' + (ps.status === 'SENT' ? '주문 접수' : '대기') + ': ' + (ps.rules || []).map((r) => ruleLabel(r)).join(' + ') + ' ' + fmt(ps.qty) + '주</div>';
    }
    if (p.status === 'FULL') h += '<div class="ld-verdict manual">' + maxSteps(p) + '차 소진 — 추가 매수·손절은 수동 판단</div>';
    return h + '</div>';
  }

  function buyBlockPanel(p) {
    const b = buyBlock(p);
    if (!b) return '';
    const title = b.kind === 'no_cash' ? '예수금 부족 — 자동 매수 중지' : '매수 차단';
    const step = b.step ? (b.step + '차 · ') : '';
    return '<div class="ld-panel ld-panel-block"><div class="ld-panel-head">' + title + '</div>' +
      '<div class="ld-verdict manual">' + esc(step + (b.reason || '자동 매수 재시도 중지')) +
      (b.at ? ' <span class="hint">· ' + md(b.at) + '</span>' : '') +
      '</div><div class="hint">' + (b.kind === 'check_fill'
        ? '증권사 주문·체결 내역과 보유 수량을 먼저 대조하세요. 확인 전에는 차단 해제나 수동 매수를 하지 마세요.'
        : '현금이 다음 차수 1주 이상이면 자동으로 다시 감시합니다. [매수차단 해제]·재개·수동매수로도 풀 수 있습니다.') + '</div></div>';
  }

  function chartSvg(p, ladder) {
    const ch = (p.market || {}).chart;
    if (!ch || !ch.close || ch.close.length < 2) return '<div class="hint">차트 데이터 없음</div>';
    const len = Math.min(CHART_LEN, ch.close.length);
    const off = ch.close.length - len;
    const prices = ch.close.slice(off);
    const dates = ch.dates.slice(off);
    const series = {};
    CHART_MAS.forEach((n) => {
      const raw = ch['ma' + n];
      series[n] = (raw && raw.length) ? raw.slice(off) : smaOf(ch.close, n).slice(off);
    });
    const shown = ladder.filter((r) => r.state !== 'manual' && (r.state !== 'pending' || r.step <= autoFills(p).length + 3) && r.price > 0);
    const ap = p.hold && !p.armed ? armPrice(p) : null;
    const mNow = ma(p);
    const sellLevels = sellLadderOn(p)
      ? (p.sell_ladder.levels || []).map((lv, i) => {
          const price = lv.type === 'ma'
            ? ((mNow['ma' + lv.ma] || 0) * (1 + (Number(lv.offset) || 0) / 100))
            : (Number(lv.price) || 0);
          return { i, lv, price };
        }).filter((t) => t.price > 0)
      : [];
    const all = prices.concat(shown.map((r) => r.price)).concat(sellLevels.map((t) => t.price));
    if (ap) all.push(ap);
    const lo = Math.min.apply(null, all) * 0.98;
    const hi = Math.max.apply(null, all) * 1.02;
    const W = 640, H = 250, padL = 8, padR = 70, padT = 10, padB = 30;
    const x = (i) => padL + (i / (len - 1)) * (W - padL - padR);
    const y = (v) => padT + (1 - (v - lo) / (hi - lo)) * (H - padT - padB);
    const hline = (v, color, dash, label, left) => {
      let t = '<line x1="' + padL + '" x2="' + (W - padR) + '" y1="' + y(v) + '" y2="' + y(v) + '" stroke="' + color + '" stroke-width="1"' + (dash ? ' stroke-dasharray="' + dash + '"' : '') + ' opacity="0.85"/>';
      t += left
        ? '<text x="' + (padL + 4) + '" y="' + (y(v) - 3) + '" style="fill:' + color + '">' + label + '</text>'
        : '<text x="' + (W - padR + 4) + '" y="' + (y(v) + 3) + '" style="fill:' + color + '">' + label + '</text>';
      return t;
    };
    let svg = '<svg class="ld-chart" viewBox="0 0 ' + W + ' ' + H + '" preserveAspectRatio="none">';
    shown.forEach((r) => {
      const color = r.state === 'filled' ? 'var(--accent-bright)' : r.state === 'next' ? 'var(--amber)' : 'var(--border-light)';
      svg += hline(r.price, color, r.state === 'filled' ? '' : '4 4', r.step + '차 ' + fmt(r.price));
    });
    sellLevels.forEach((t) => {
      const isMa = t.lv.type === 'ma';
      const color = isMa ? '#06b6d4' : '#ec4899';
      const side = sellLadderSide(t.lv) === 'break' ? '이탈' : '도달';
      const label = isMa
        ? ('매도' + (t.i + 1) + ' MA' + t.lv.ma + (t.lv.offset ? ' ' + (t.lv.offset > 0 ? '+' : '') + t.lv.offset + '%' : '') + ' ' + side)
        : ('매도' + (t.i + 1) + ' ' + fmt(t.price) + ' ' + side);
      svg += hline(t.price, color, sellLadderSide(t.lv) === 'break' ? '2 3' : '5 4', label);
    });
    if (p.avg && p.hold) svg += hline(p.avg, 'var(--cyan)', '4 4', '평단 ' + fmt(p.avg), true);
    if (ap) svg += hline(ap, 'var(--up)', '6 3', '무장가 ' + fmt(ap), true);
    [60, 20, 10, 5].forEach((n) => {
      const s = series[n];
      const d = s.map((v, i) => v == null ? '' : (i && s[i - 1] != null ? 'L' : 'M') + x(i).toFixed(1) + ' ' + y(v).toFixed(1)).join(' ');
      const thick = n === 20 || n === 60;
      svg += '<path d="' + d + '" fill="none" stroke="' + MA_COLORS[n] + '" stroke-width="' + MA_WIDTH[n] + '" vector-effect="non-scaling-stroke" opacity="' + (thick ? '1' : '0.9') + '"/>';
    });
    svg += '<path d="' + prices.map((v, i) => (i ? 'L' : 'M') + x(i).toFixed(1) + ' ' + y(v).toFixed(1)).join(' ') + '" fill="none" stroke="var(--text)" stroke-width="1.6"/>';
    const idxOf = (iso) => dates.indexOf(String(iso || '').slice(0, 10));
    (p.fills || []).forEach((f) => {
      const i = idxOf(f.at);
      if (i < 0) return;
      svg += '<path d="M' + x(i) + ' ' + (y(f.price) + 4) + ' l-5 8 h10 z" fill="var(--accent-bright)"/>';
    });
    (p.sells || []).forEach((s) => {
      const i = idxOf(s.at);
      if (i < 0 || !s.price) return;
      svg += '<path d="M' + x(i) + ' ' + (y(s.price) - 4) + ' l-5 -8 h10 z" fill="var(--up)"/>';
      svg += '<text x="' + (x(i) - 6) + '" y="' + (y(s.price) - 14) + '" style="fill:var(--up)">' + esc((s.rules || []).join('+')) + '</text>';
    });
    svg += '<circle cx="' + x(len - 1) + '" cy="' + y(prices[len - 1]) + '" r="3.5" fill="var(--text)"/>';
    const axisY = H - padB;
    svg += '<line x1="' + padL + '" x2="' + (W - padR) + '" y1="' + axisY + '" y2="' + axisY + '" stroke="var(--border)" stroke-width="1"/>';
    const tickCount = Math.min(5, len);
    Array.from({ length: tickCount }, (_, k) => Math.round((k * (len - 1)) / (tickCount - 1))).forEach((i) => {
      const tickX = x(i);
      const date = String(dates[i] || '');
      const label = date.length >= 10 ? date.slice(2, 4) + '.' + date.slice(5, 7) + '.' + date.slice(8, 10) : date;
      svg += '<line x1="' + tickX + '" x2="' + tickX + '" y1="' + axisY + '" y2="' + (axisY + 4) + '" stroke="var(--muted)" stroke-width="1"/>';
      if (label) svg += '<text x="' + tickX + '" y="' + (H - 6) + '" text-anchor="middle">' + esc(label) + '</text>';
    });
    return svg + '</svg>';
  }

  function recovery(avg, price) {
    return price ? fmtPct(Math.max(0, (avg / price - 1) * 100), 2) : '—';
  }

  function addEffect(p) {
    if (p.status !== 'ACTIVE' || !p.hold || !p.avg || !p.next_trigger) return '';
    const px = p.price;
    const qty = px > 0 ? Math.floor(planAmounts(p)[p.auto_steps] / px) : 0;
    let h = '<section class="ld-effect"><div class="ld-effect-head"><strong>추가매수 효과</strong>';
    if (p.replan_revision) h += '<button type="button" class="btn sm" data-replan>남은 차수 재설계</button>';
    h += '</div>';
    if (p.pending_buy || p.pending_sell) return h + '<div class="hint">주문 대기 중 · 체결 확인 후 다시 계산합니다.</div></section>';
    if (conditional(p)) {
      h += '<div class="ld-rule-status"><strong>' + (p.auto_steps + 1) + '차 · ' + rulesUI.label(p.next_rule) +
        '</strong> · 기준가 ' + fmt(p.next_trigger) + '원 · 상한 ' + fmt(p.next_cap) + '원' +
        '<div>' + (p.add_watch ? '확인 대기 · ' + esc(p.add_watch.note) + ' · 1분 감시'
          : '기준가 이하 도달 후 확인 시작') + '</div></div>';
    }
    if (!qty) return h + '<div class="hint">' + (px ? '현재가로 1주 미만입니다.' : '현재가 확인 필요') + '</div></section>';
    const avg = (p.hold * p.avg + qty * px) / (p.hold + qty);
    const pnl = p.hold * (px - p.avg);
    return h + '<div class="hint">현재가 ' + fmt(px) + '원에 ' + fmt(qty) + '주 가정 · 추가 ' + fmt(px * qty) + '원</div>' +
      '<div class="ld-effect-line"><span>평단</span><b>' + fmt(p.avg) + ' → ' + fmt(avg) + '원</b></div>' +
      '<div class="ld-effect-line"><span>평가수익률</span><b>' + fmtPct((px / p.avg - 1) * 100, 2) + ' → ' + fmtPct((px / avg - 1) * 100, 2) + '</b></div>' +
      '<div class="ld-effect-line"><span>본전까지 상승률</span><b>' + recovery(p.avg, px) + ' → ' + recovery(avg, px) + '</b></div>' +
      '<div class="hint">평가손익 ' + fmt(pnl) + '원으로 동일 · 비용 제외 · 자동매수 조건과 별개</div></section>';
  }

  function renderDetail() {
    const p = plans().find((x) => x.id === state.selectedId);
    const title = document.getElementById('detailTitle');
    const body = document.getElementById('detailBody');
    const actions = document.getElementById('detailActions');
    if (!p) {
      title.textContent = '종목을 선택하세요';
      body.innerHTML = '<div class="hint">목록에서 종목을 선택하면 상세가 표시됩니다.</div>';
      actions.innerHTML = '';
      renderAnalysisMemoFloat(null);
      return;
    }
    const ladder = buildLadder(p);
    title.innerHTML = esc(p.name) + ' <span class="hint">' + p.code + '</span> <span class="ld-badge ' + p.status + '">' + STATUS_LABEL[p.status] + '</span>' + pendingTag(p);
    let btns = '';
    if (p.hold > 0 && ['ACTIVE', 'FULL'].includes(p.status)) {
      btns += '<button type="button" class="btn sm" data-act="shadow" title="기존 전략과 모의 판정을 비교합니다. 주문 없음">전략 비교</button>';
    }
    if (canEdit(p)) btns += '<button type="button" class="btn sm" data-act="edit">수정</button>';
    if (p.status === 'RSI_WAIT') btns += '<button type="button" class="btn sm primary" data-act="buy">1차 수동 매수</button>';
    if (['ACTIVE', 'FULL'].includes(p.status)) btns += '<button type="button" class="btn sm" data-act="buy">수동 추가 매수</button>';
    if (p.status === 'ACTIVE') btns += '<button type="button" class="btn sm" data-act="addBuyPause">' +
      (p.add_buy_paused ? '추가매수 보류 해제' : '추가매수만 보류') + '</button>';
    if (buyBlock(p) && p.status !== 'DONE') btns += '<button type="button" class="btn sm" data-act="clearBuyBlock" title="예수금 확보 후 자동 매수 재시도 허용">매수차단 해제</button>';
    if (p.status === 'PAUSED') btns += '<button type="button" class="btn sm" data-act="resume">재개</button>';
    else if (p.status !== 'DONE') btns += '<button type="button" class="btn sm" data-act="pause">매수·매도 정지</button>';
    if (p.pending_sell && p.pending_sell.status === 'HOLD') {
      btns += '<button type="button" class="btn sm primary" data-act="sellNow">바로 익절</button>';
      btns += '<button type="button" class="btn sm" data-act="sellCancel">이번 익절 취소</button>';
    } else {
      if (p.hold > 1) btns += '<button type="button" class="btn sm" data-act="sellHalf">50% 수동매도</button>';
      if (p.hold > 0) btns += '<button type="button" class="btn sm danger" data-act="sellAll">전량매도</button>';
    }
    if (!p.hold && p.status !== 'DONE' && !p.pending_buy) btns += '<button type="button" class="btn sm" data-act="finish">종료</button>';
    if (!p.hold) btns += '<button type="button" class="btn sm danger" data-act="delete">삭제</button>';
    actions.innerHTML = btns;

    const m = ma(p);
    const e = (p.market || {}).entry || {};
    const realized = (p.sells || []).reduce((a, s) => a + (s.pnl || 0), 0);
    const unreal = p.hold && p.avg ? p.hold * (p.price - p.avg) : 0;
    const meta = [
      { k: '현재가 · RSI(일)', v: fmt(p.price) + ' <span class="hint">· ' + (e.daily_rsi != null ? e.daily_rsi.toFixed(1) : '—') + '</span>' },
      { k: '평단 · 보유', v: p.hold ? fmt(p.avg) + ' · ' + fmt(p.hold) + '주' : '—' },
      { k: '평가손익', v: p.hold ? '<span class="' + cls(unreal) + '">' + (unreal > 0 ? '+' : '') + fmt(unreal) + ' (' + fmtPct(p.pnl_pct) + ')</span>' : '—' },
      { k: '실현손익', v: (p.sells || []).length ? '<span class="' + cls(realized) + '">' + (realized > 0 ? '+' : '') + fmt(realized) + '</span>' : '—' },
      { k: '5 / 10일선', v: fmt(m.ma5) + ' / ' + fmt(m.ma10) },
      { k: '20 / 60일선', v: fmt(m.ma20) + ' / ' + fmt(m.ma60) },
      { k: '다음 매수가', v: collapsed(p)
        ? '<span class="down">추세 붕괴 · 추가매수 보류</span>'
        : buyBlock(p)
        ? '<span class="down">' + (buyBlock(p).kind === 'no_cash' ? '예수금 부족 · 매수 불가' : '매수 차단') + '</span>'
        : (p.next_trigger ? fmt(p.next_trigger) + ' <span class="hint">' + (p.auto_steps + 1) + '차 · ' + fmt(p.next_qty) + '주</span>' : '—') },
      { k: '투입 / 예산', v: fmt(p.invested / 10000) + ' / ' + fmt(p.budget / 10000) + '만' },
      { k: '금액 분할', v: allocText(p) },
    ];
    let html = '<div class="ld-detail-meta">' + meta.map((x) => '<div><div class="k">' + x.k + '</div><div class="v">' + x.v + '</div></div>').join('') + '</div>';
    html += buyBlockPanel(p);
    html += addEffect(p);
    if (p.add_buy_paused && p.status !== 'DONE') {
      html += '<div class="ld-verdict wait">자동 추가매수 보류 중 · 수동 매수와 기존 주문은 별개입니다.</div>';
    }
    if (collapsed(p) && p.status !== 'DONE') {
      const risks = p.trend_collapse.risks || {};
      const labels = Object.keys(risks);
      html += '<div class="ld-verdict wait">추세 붕괴 · 자동 추가매수 보류 · 매도 감시 유지'
        + (p.trend_collapse.at ? ' · ' + esc(String(p.trend_collapse.at).replace('T', ' ').slice(0, 16)) : '')
        + '</div>';
      html += '<div class="ld-effect"><div class="ld-effect-head"><span>추세 위험 ' +
        (p.trend_collapse.hits || []).length + '개 · 2개부터 추가매수 보류</span></div>' +
        (labels.length
          ? labels.map((k) => '<div class="ld-effect-line"><span>' + esc(k) + '</span><b class="' +
            (risks[k] ? 'down' : '') + '">' + (risks[k] == null ? '자료 부족' : risks[k] ? '해당' : '해당 없음') +
            '</b></div>').join('')
          : '<div>' + esc((p.trend_collapse.hits || []).join(' · ')) + '</div>') +
        '</div>';
    }
    const warning = sellLadderOn(p) && window.ladderStopWarning(p, p.sell_ladder.stop_loss_price);
    if (warning) html += '<div class="ld-verdict wait">' + esc(warning) + '</div>';
    html += '<section class="ld-financial" data-financial-panel data-code="' + esc(p.code) + '" aria-label="재무 요약"></section>';
    if (p.status === 'DONE') {
      html += '<div class="ld-verdict manual">종료된 사이클' + (p.closed_at ? ' · ' + hm(p.closed_at) : '') + '</div>';
    } else {
      html += '<div class="ld-panels">' + entryPanel(p) + exitPanel(p) + '</div>';
      html += chartSvg(p, ladder);
      html += '<div class="ld-chart-legend"><span style="color:var(--text)">종가</span>' +
        '<span style="color:' + MA_COLORS[5] + '">5일선</span><span style="color:' + MA_COLORS[10] + '">10일선</span>' +
        '<span class="ld-ma-thick" style="color:' + MA_COLORS[20] + '">20일선</span><span class="ld-ma-thick" style="color:' + MA_COLORS[60] + '">60일선</span>' +
        '<span style="color:var(--cyan)">평단</span><span style="color:var(--amber)">다음 매수가</span>' +
        (sellLadderOn(p)
          ? '<span style="color:#ec4899">가격 매도</span><span style="color:#06b6d4">MA 이탈</span>'
          : '') +
        ' ▲매수 ▼매도 · 최근 ' + CHART_LEN + '거래일</div>';
    }

    html += '<div class="ld-table-scroll"><table class="ld-table ld-steps"><thead><tr><th>차수</th><th>상태</th><th class="r">매수가</th><th class="r">1차 대비</th><th class="r">수량</th><th class="r">금액</th><th class="r">누적 금액</th><th class="r">누적 평단</th><th class="r">평단 대비</th><th>체결일</th></tr></thead><tbody>';
    html += ladder.map((r) => {
      let label;
      if (r.state === 'filled') label = '체결';
      else if (r.state === 'manual') label = '수동 추가';
      else if (r.state === 'next') {
        if (buyBlock(p)) label = buyBlock(p).kind === 'no_cash' ? '예수금 부족' : '매수 차단';
        else if (p.add_buy_paused) label = '추가매수 보류';
        else if (collapsed(p)) label = '추세 붕괴 보류';
        else if (p.add_watch) label = '확인 대기';
        else label = p.status === 'ACTIVE' ? '장중 감시' : p.status === 'RSI_WAIT' ? '진입 대기' : '정지';
      }
      else label = '대기';
      const rule = (prof(p).add_rules || [])[r.step - 2];
      if (rule && rule.mode !== 'instant' && !['filled', 'manual'].includes(r.state)) {
        label += ' · ' + rulesUI.label(rule);
      }
      return '<tr class="' + r.state + '"><td>' + r.step + '차</td>' +
        '<td><span class="ld-step-state ' + r.state + '">' + label + '</span></td>' +
        '<td class="r">' + fmt(r.price) + '</td>' +
        '<td class="r">' + (r.step === 1 ? '—' : fmtPct(r.fromFirst)) + '</td>' +
        '<td class="r">' + fmt(r.qty) + '</td>' +
        '<td class="r">' + fmt(r.amount) + '</td>' +
        '<td class="r">' + fmt(r.cumAmt) + '</td>' +
        '<td class="r">' + (r.avgAfter ? fmt(r.avgAfter) : '—') + '</td>' +
        '<td class="r ' + cls(r.fromAvg) + '">' + (r.step === 1 ? '—' : fmtPct(r.fromAvg)) + '</td>' +
        '<td>' + r.date + '</td></tr>';
    }).join('');
    html += '</tbody></table></div>';
    html += '<div class="hint">누적 금액은 그 차수까지 투입한 합계입니다. ' +
      (autoFills(p).length ? '체결 전 차수는 예상 금액입니다.' : '1차 가격은 현재가 기준 예상치이고, 실제 체결가로 이후 차수가 다시 계산됩니다.') +
      '</div>';

    if ((p.sells || []).length) {
      html += '<div class="ld-sub-title">매도 내역</div><div class="ld-table-scroll"><table class="ld-table ld-steps"><thead><tr><th>규칙</th><th class="r">가격</th><th class="r">수량</th><th class="r">실현손익</th><th>일시</th></tr></thead><tbody>';
      html += p.sells.map((s) => '<tr class="sell"><td>' + esc((s.rules || []).map((r) => ruleLabel(r)).join(' + ')) + '</td><td class="r">' + fmt(s.price) + '</td><td class="r">' + fmt(s.qty) + '</td><td class="r ' + cls(s.pnl) + '">' + (s.pnl != null ? fmt(s.pnl) : '—') + '</td><td>' + hm(s.at) + '</td></tr>').join('');
      html += '</tbody></table></div>';
    }
    if (p.memo) html += '<div class="hint">메모: ' + esc(p.memo) + '</div>';
    html += '<section class="if-stock-lookup ld-investor-lookup" data-stock-code="' + esc(p.code) + '" aria-label="종목별 외국인·기관 순매수">' +
      '<div class="if-stock-title"><strong>외국인·기관 순매수</strong><label>기간 <select data-investor-days aria-label="수급 조회 기간"><option value="20" selected>20일</option><option value="60">60일</option></select></label></div>' +
      '<div class="if-stock-result" data-stock-investor-result aria-live="polite">최근 20거래일 수급 내역 조회 중...</div></section>';
    body.innerHTML = html;
    renderAnalysisMemoFloat(p);
    loadFundamentalPanel(p.code);
    window.loadStockInvestorHistory(
      body.querySelector('[data-stock-investor-result]'),
      p.code
    );
  }

  function renderAnalysisMemoFloat(plan) {
    const panel = document.getElementById('analysisMemoFloat');
    if (!panel) return;
    const code = String(plan && plan.code || '').replace(/^A/i, '').padStart(6, '0');
    if (!plan) {
      panel.hidden = true;
      panel.innerHTML = '';
      return;
    }
    const savedMemo = state.analysisMemos.get(code) || '';
    const memo = state.analysisMemoDrafts.has(code) ? state.analysisMemoDrafts.get(code) : savedMemo;
    const hasMemo = !!memo.trim();
    const memoStateLabel = hasMemo ? '메모 있음' : '메모 없음';
    const isSaving = state.analysisMemoSaving.has(code);
    const status = isSaving ? '저장 중…' : memo === savedMemo ? '메모는 이 종목에 저장됩니다.' : '수정된 내용이 있습니다.';
    panel.hidden = false;
    panel.classList.toggle('is-collapsed', state.analysisMemoCollapsed);
    panel.innerHTML = '<div class="ld-analysis-memo-head">' +
      '<div><strong>종목 메모</strong><span>' + esc(plan.name) + ' · ' + code + '</span></div>' +
      '<button type="button" class="btn sm ld-analysis-memo-toggle' + (hasMemo ? ' has-memo' : '') +
      '" data-toggle-analysis-memo aria-label="' +
      (state.analysisMemoCollapsed ? memoStateLabel + ', 메모 펼치기' : '메모 접기') + '" title="' +
      (state.analysisMemoCollapsed ? memoStateLabel + ', 메모 펼치기' : '메모 접기') + '" aria-expanded="' +
      (!state.analysisMemoCollapsed) + '">' + (state.analysisMemoCollapsed ? '✎ ' + (hasMemo ? '있음' : '없음') : '접기') + '</button></div>' +
      '<div class="ld-analysis-memo-content"' + (state.analysisMemoCollapsed ? ' hidden' : '') + '>' +
      '<textarea class="ld-analysis-memo-input" data-analysis-memo-input="' + code + '" maxlength="5000" ' +
      'aria-label="' + esc(plan.name) + ' 메모" placeholder="이 종목의 메모를 입력하세요.">' + esc(memo) + '</textarea>' +
      '<div class="ld-analysis-memo-footer"><span data-analysis-memo-status>' + status + '</span>' +
      '<span>' + memo.length.toLocaleString('ko-KR') + ' / 5,000</span></div>' +
      '<div class="ld-analysis-memo-actions"><button type="button" class="btn sm primary" data-save-analysis-memo="' +
      code + '"' + (isSaving ? ' disabled' : '') + '>저장</button>' +
      '<a class="ld-analysis-memo-link" href="/analysis?code=' + encodeURIComponent(code) + '">분석에서 보기 ↗</a></div></div>';
  }

  async function saveAnalysisMemo(code, button) {
    const panel = document.getElementById('analysisMemoFloat');
    const input = panel && panel.querySelector('[data-analysis-memo-input="' + code + '"]');
    if (!input || state.analysisMemoSaving.has(code)) return;
    const content = input.value;
    state.analysisMemoDrafts.set(code, content);
    state.analysisMemoSaving.add(code);
    button.disabled = true;
    const status = panel.querySelector('[data-analysis-memo-status]');
    if (status) status.textContent = '저장 중…';
    try {
      if (content) {
        await api('PUT', '/api/analysis/memos/' + encodeURIComponent(code), { content });
        state.analysisMemos.set(code, content);
      } else {
        await api('DELETE', '/api/analysis/memos/' + encodeURIComponent(code));
        state.analysisMemos.delete(code);
      }
      state.analysisMemoDrafts.delete(code);
      toast('종목 메모를 저장했습니다.', 'ok');
    } catch (e) {
      toast('종목 메모를 저장하지 못했습니다: ' + e.message, 'err');
    } finally {
      state.analysisMemoSaving.delete(code);
      const selected = plans().find((p) => p.id === state.selectedId);
      if (selected && String(selected.code).replace(/^A/i, '').padStart(6, '0') === code) {
        renderAnalysisMemoFloat(selected);
      }
    }
  }

  async function loadAnalysisMemos() {
    if (state.analysisMemoPromise) return state.analysisMemoPromise;
    state.analysisMemoAttempted = true;
    state.analysisMemoPromise = api('GET', '/api/analysis/preferences')
      .then((saved) => {
        const memos = new Map();
        Object.entries(saved.memos || {}).forEach(([key, text]) => {
          const code = String(key || '').replace(/^A/i, '').trim();
          if (/^\d{1,6}$/.test(code) && typeof text === 'string') {
            memos.set(code.padStart(6, '0'), text.slice(0, 5000));
          }
        });
        state.analysisMemos = memos;
        const plan = plans().find((x) => x.id === state.selectedId);
        renderAnalysisMemoFloat(plan);
      })
      .catch((e) => {
        toast('분석 메모를 불러오지 못했습니다: ' + e.message, 'err');
      })
      .finally(() => {
        state.analysisMemoPromise = null;
      });
    return state.analysisMemoPromise;
  }

  function fmtFinancialValue(value, digits) {
    const n = Number(value);
    return value == null || value === '' || !isFinite(n)
      ? '—'
      : n.toLocaleString('ko-KR', { maximumFractionDigits: digits == null ? 1 : digits });
  }

  function fmtFinancialAmount(value) {
    const n = Number(value);
    if (value == null || value === '' || !isFinite(n)) return '—';
    if (Math.abs(n) >= 10000) {
      return (n / 10000).toLocaleString('ko-KR', { maximumFractionDigits: 2 }) + '조';
    }
    return n.toLocaleString('ko-KR', { maximumFractionDigits: 1 }) + '억';
  }

  function financialPanelHtml(code, record) {
    if (!record || record.status === 'loading') {
      return '<div class="ld-financial-head"><strong>재무 요약</strong></div><div class="hint">재무정보 조회 중...</div>';
    }
    if (record.status === 'error') {
      return '<div class="ld-financial-head"><strong>재무 요약</strong></div><div class="hint">재무정보를 불러오지 못했습니다: ' +
        esc(record.error) + ' <button type="button" class="btn sm" data-financial-retry="' + esc(code) + '">다시 조회</button></div>';
    }
    const row = record.data || {};
    const values = [
      { label: 'ROE', value: row.roe == null ? '—' : fmtFinancialValue(row.roe, 2) + '%' },
      { label: 'PER · PBR', value: fmtFinancialValue(row.per, 2) + ' · ' + fmtFinancialValue(row.pbr, 2) },
      { label: 'EPS', value: row.eps == null ? '—' : fmtFinancialValue(row.eps, 0) + '원' },
      { label: '매출액', value: fmtFinancialAmount(row.revenue) },
      { label: '영업이익', value: fmtFinancialAmount(row.operating_profit) },
    ];
    const source = row.source ? ' · ' + esc(row.source) : '';
    return '<div class="ld-financial-head"><strong>재무 요약</strong><span>기준일 ' +
      esc(row.as_of_date || '—') + source + '</span></div><div class="ld-financial-grid">' +
      values.map((item) => '<div><span class="k">' + item.label + '</span><strong class="v">' + item.value + '</strong></div>').join('') +
      '</div><div class="ld-financial-note">최근 연간 재무정보입니다. 매출·영업이익 성장률과 컨센서스 추이는 현재 수집 데이터에 없어 표시하지 않습니다.</div>';
  }

  async function loadFundamentalPanel(code, force) {
    let record = force ? null : state.fundamentals.get(code);
    if (!record || (record.status !== 'loading' && Date.now() - record.loadedAt > 10 * 60 * 1000)) {
      record = { status: 'loading', loadedAt: Date.now() };
      state.fundamentals.set(code, record);
      record.promise = api('GET', '/fundamentals/' + encodeURIComponent(code))
        .then((data) => {
          record.status = 'loaded';
          record.data = data;
          record.loadedAt = Date.now();
        })
        .catch((error) => {
          record.status = 'error';
          record.error = error.message;
          record.loadedAt = Date.now();
        });
    }
    const panel = document.querySelector('#detailBody [data-financial-panel]');
    if (!panel || panel.dataset.code !== code) return;
    panel.innerHTML = financialPanelHtml(code, record);
    if (record.status === 'loading') {
      await record.promise;
      const currentPanel = document.querySelector('#detailBody [data-financial-panel]');
      if (!currentPanel || currentPanel.dataset.code !== code) return;
      currentPanel.innerHTML = financialPanelHtml(code, record);
    }
  }

  const EVENT_KIND = {
    FILL: 'buy', FILL_PX: 'buy', BUY_SIGNAL: 'buy', SELL_FILL: 'sell', SELL_HOLD: 'sell', SELL_QUEUED: 'sell', SELL_CANCEL: 'warn', BUY_FAIL: 'warn', BUY_BLOCK: 'warn', BUY_UNBLOCK: 'buy', SELL_FAIL: 'warn',
    JUDGE: 'judge', ARM: 'judge', DONE: 'sell', SYSTEM: 'info',
  };

  function renderLog() {
    const el = document.getElementById('eventLog');
    const evs = (state.data && state.data.events) || [];
    el.innerHTML = evs.map((e) => '<div class="' + (EVENT_KIND[e.kind] || 'info') + '"><span class="t">' + hm(e.ts) + '</span>' +
      (e.name ? '<b>' + esc(e.name) + '</b> ' : '') + esc(e.msg) + '</div>').join('') || '<div class="hint">이벤트 없음</div>';
  }

  function renderAll() {
    renderTop();
    renderSummary();
    renderTable();
    renderDetail();
    renderLog();
  }

  // ---------- 데이터 ----------
  let loadGen = 0;
  function scheduleReload(ms) {
    clearTimeout(state.reloadTimer);
    state.reloadTimer = setTimeout(() => {
      if (!document.hidden && !state.busy) load(false);
    }, ms);
  }

  async function load(force) {
    const gen = ++loadGen;
    try {
      const data = await api('GET', '/api/ladder/state' + (force ? '?force=true' : ''));
      if (gen !== loadGen) return;
      const changedMode = state.data && state.data.account_mode !== data.account_mode;
      state.data = data;
      if (changedMode || force) {
        cashView.excluded.clear();
        loadCash();
      }
      const ps = plans();
      if (state.pendingSelectId) {
        const want = state.pendingSelectId;
        state.pendingSelectId = null;
        if (ps.some((p) => p.id === want)) state.selectedId = want;
      }
      if (!ps.some((p) => p.id === state.selectedId)) {
        const first = ps.find((p) => p.status !== 'DONE') || ps[0];
        state.selectedId = first ? first.id : null;
      }
      renderAll();
      updateClock();
      if (force || !state.analysisMemoAttempted) loadAnalysisMemos();
      if (state.data && state.data.warming && state.warmTries < 15) {
        state.warmTries += 1;
        scheduleReload(2000);
      } else if (force) {
        state.warmTries = 0;
        scheduleReload(4000);
      } else {
        state.warmTries = 0;
      }
    } catch (e) {
      if (gen === loadGen) toast(e.message, 'err');
    }
  }

  async function run(fn, okMsg) {
    if (state.busy) return;
    state.busy = true;
    try {
      const r = await fn();
      if (okMsg) toast(typeof okMsg === 'function' ? okMsg(r) : okMsg, 'ok');
      await load(true);
      return r;
    } catch (e) {
      toast(e.message, 'err');
    } finally {
      state.busy = false;
    }
  }

  function shadowHtml(r) {
    const money = v => v == null ? '—' : fmt(v) + '원';
    const verdict = (title, d, trigger) => {
      const label = { buy: '매수', sell: '매도', hold: '보류' }[d.action];
      return `<div><span>${title}</span><strong>${label}${d.qty ? ' ' + fmt(d.qty) + '주' : ''}</strong>
        ${trigger ? `<div>추가매수 기준 ${money(trigger)}</div>` : ''}<div>${esc(d.reason)}</div></div>`;
    };
    const risks = Object.entries(r.risks);
    const hits = risks.filter(([, hit]) => hit).length;
    const incomplete = r.factors.some(f => f.hit == null);
    const rs = r.relative_pp == null ? '자료 부족' : fmtPct(r.relative_pp, 2) + 'p';
    const line = (name, value) => `<div class="ld-effect-line"><span>${esc(name)}</span><b>${esc(value)}</b></div>`;
    let html = `<div>${esc(r.date)} 확정 일봉 · ${r.live ? '장중 현재가' : '종가'} ${money(r.price)}</div>
      <div class="hint">기존 전략은 실제 주문 규칙입니다. 추세 붕괴가 켜져 있으면 자동 추가매수가 보류됩니다. 상대강도·ATR·수급 점수·순환매매는 모의 판정입니다.</div>
      ${r.live_collapse ? '<div class="ld-shadow-warn">현재 계획에 추세 붕괴 보류가 적용되어 있습니다.</div>' : ''}
      <div class="ld-shadow-pair">${verdict('기존 전략', r.original, r.trigger)}
      ${verdict('고도화 전략', r.shadow, r.dynamic_trigger)}</div>
      <section><strong>1단계 · 추가매수 위험 점검</strong>
      ${line((r.market || '시장 미확인') + ' 대비 5일 수익률', rs)}
      ${line('ATR(14) 하락 간격', '−' + r.gap_pct.toFixed(2) + '%')}
      ${line('추세 위험', hits + '개 · 2개부터 매수 보류')}
      ${risks.map(([k, v]) => line(k, v == null ? '자료 부족' : v ? '해당' : '해당 없음')).join('')}</section>
      <section><strong>2단계 · 수급 ${fmt(r.score)}점${incomplete ? ' (미확정)' : ''}</strong>
      ${r.factors.map(f => line(f.label, f.hit == null ? '자료 부족' : (f.hit ? '+' + f.weight : '0') + '점')).join('')}
      <div class="hint">80점부터 전액 · 60점부터 절반 · 40~59점은 전일 고가 돌파 후 절반 · 미확정 시 추가매수 보류</div></section>`;
    const c = r.rotation;
    html += '<section><strong>순환매매 시나리오</strong>';
    if (c) {
      html += line(`${c.step}차 +5% 목표가`, money(c.target) + (c.ready ? ' 도달' : ' 대기')) +
        line(`가상 매도 ${fmt(c.qty)}주 × ${money(c.sell_price)}`, money(c.reserve)) +
        line('해당 차수 기준 손익', money(c.lot_pnl)) +
        line('계좌 평단 기준 손익', money(c.account_pnl)) +
        (c.account_pnl < 0 ? '<div class="ld-shadow-warn">계좌 평단 기준으로는 손실이 발생합니다.</div>' : '') +
        `<div class="hint">매도대금으로 ${money(c.rebuy_price)}에 ${fmt(c.qty)}주 재매수 가정 · 수수료·세금 제외</div>`;
    } else {
      html += '<div>마지막 체결이 2차 이상 정규 매수이고 잔여 수량이 2주 이상일 때 계산합니다.</div>';
    }
    return html + '</section><div class="hint">조회 시점의 비교입니다. 이 창에서 주문을 내거나 계획·체결 내역을 바꾸지 않습니다.</div>';
  }

  let shadowRequest = 0;
  async function openShadow(p) {
    const dialog = document.getElementById('shadowDialog');
    const body = document.getElementById('shadowBody');
    const request = ++shadowRequest;
    document.getElementById('shadowTitle').textContent = (p.name || p.code) + ' · 전략 비교';
    body.textContent = '일봉·시장 지수·수급을 확인하고 있습니다…';
    dialog.showModal();
    dialog.scrollTop = 0;
    try {
      const r = await api('GET', '/api/ladder/plans/' + encodeURIComponent(p.id) + '/shadow');
      if (dialog.open && request === shadowRequest) body.innerHTML = shadowHtml(r);
    } catch (err) {
      if (dialog.open && request === shadowRequest) body.textContent = err.message || '전략 비교에 실패했습니다.';
    }
  }

  function onAction(act) {
    const p = plans().find((x) => x.id === state.selectedId);
    if (!p) return;
    const base = '/api/ladder/plans/' + p.id;
    if (act === 'shadow') return openShadow(p);
    if (act === 'edit') return openEdit(p);
    if (act === 'addBuyPause') {
      const paused = !p.add_buy_paused;
      const text = paused ? '자동 추가매수만 보류할까요?\n매도 판정은 유지하며 이미 생성된 신호·주문은 취소되지 않습니다.'
        : '자동 추가매수 보류를 해제할까요?\n다음 감시에서 조건 충족 시 주문할 수 있습니다. 기존 매수 차단은 유지합니다.';
      if (!confirm(p.name + ' · ' + text)) return;
      return run(() => api('PUT', base + '/add-buy-pause', { paused }), r =>
        (paused ? '자동 추가매수 보류' : '추가매수 보류 해제') + (r.pending_buy ? ' · 기존 매수 대기 중' : ''));
    }
    if (act === 'pause') return run(() => api('POST', base + '/pause'), '일시정지 — 자동 매수·매도 판정 중지');
    if (act === 'resume') return run(() => api('POST', base + '/resume'), '재개');
    if (act === 'clearBuyBlock') {
      if (buyBlock(p)?.kind === 'check_fill' && !confirm('증권사 체결 내역과 보유 수량을 대조했나요? 해제하면 자동 매수가 재개됩니다.')) return;
      return run(() => api('POST', base + '/clear-buy-block'), '매수 차단 해제 — 다시 감시');
    }
    if (act === 'finish') {
      if (!confirm(p.name + ' 사이클을 종료할까요?')) return;
      return run(() => api('POST', base + '/finish'), '종료');
    }
    if (act === 'delete') {
      if (!confirm(p.name + ' 계획을 삭제할까요? (기록도 삭제)')) return;
      return run(() => api('DELETE', base), '삭제');
    }
    if (act === 'buy') {
      const done = autoFills(p).length;
      const amounts = planAmounts(p);
      const slice = amounts[Math.min(done, amounts.length - 1)] || 0;
      const qty = p.price ? Math.floor(slice / p.price) : 0;
      if (!confirm(p.name + ' 수동 매수: 현재가 약 ' + fmt(p.price) + ' × ' + qty + '주 (시장가 주문)' +
        (conditional(p) ? '\n수동 매수에는 반등·돌파 조건과 지정가 상한이 적용되지 않습니다.' : ''))) return;
      return run(() => api('POST', base + '/buy'), (r) => '매수 신호 ' + r.qty + '주 @ ' + fmt(r.price) + ' — 체결 확인 중');
    }
    if (act === 'sellNow' || act === 'sellCancel') {
      const cancel = act === 'sellCancel';
      if (cancel && !confirm(p.name + ' 이번 익절을 취소할까요? 오늘은 다시 안 나가고, 다음 거래일에도 조건이 맞으면 다시 알립니다.')) return;
      if (!cancel && !confirm(p.name + ' 지금 바로 익절할까요?')) return;
      return run(() => api('POST', base + '/sell-decide', { action: cancel ? 'cancel' : 'go' }), cancel ? '이번 익절 취소' : '바로 익절');
    }
    if (act === 'sellHalf' || act === 'sellAll') {
      const all = act === 'sellAll';
      const q = all ? p.hold : Math.max(1, Math.floor(p.hold / 2));
      if (!confirm(p.name + ' ' + fmt(q) + '주 ' + (all ? '전량' : '50%') + ' 매도할까요?')) return;
      return run(() => api('POST', base + '/sell', { mode: all ? 'all' : 'half' }), (r) => '매도 대기 ' + r.qty + '주 — 손절 감시 루프에서 주문');
    }
  }

  // 편집 중 목록이 갱신돼도 처음 확인한 보유/체결 기준으로만 저장한다.
  function bindReplan() {
    const dialog = document.getElementById('replanDialog');
    const form = document.getElementById('replanForm');
    const { remaining, count, gap } = form.elements;
    const fields = document.getElementById('replanGaps');
    const preview = document.getElementById('replanPreview');
    const notice = document.getElementById('replanNotice');
    const save = document.getElementById('replanSave');
    let plan, timer, generation = 0, confirmed = null;

    function gaps() {
      return Array.from(fields.querySelectorAll('[data-gap]'), input => input.valueAsNumber);
    }
    function show(result) {
      const { before, after, error } = result;
      const first = r => r.rows[0];
      const pair = (text, fn) => '<tr><th>' + text + '</th><td>' + fn(before) + '</td><td>' + fn(after) + '</td></tr>';
      preview.innerHTML = '<table class="ld-table"><thead><tr><th>예상 비교</th><th>기존</th><th>변경 후</th></tr></thead><tbody>' +
        pair('다음 조건', r => rulesUI.label(first(r).rule)) +
        pair('다음 기준가', r => fmt(first(r).price) + '원 × ' + fmt(first(r).qty) + '주') +
        pair('다음 평단', r => fmt(first(r).avg) + '원') +
        pair('다음 본전 상승률', r => recovery(first(r).avg, first(r).price)) +
        pair('남은 매수액', r => fmt(r.amount) + '원') +
        pair('최종 평단', r => fmt(r.avg) + '원') +
        pair('최종 보유', r => fmt(r.qty) + '주') +
        '</tbody></table><div class="ld-table-scroll"><table class="ld-table"><thead><tr><th>차수</th><th>간격</th><th>조건</th><th>상한</th><th>기준가</th><th>배정액</th><th>수량</th><th>평단</th></tr></thead><tbody>' +
        after.rows.map(r => '<tr' + (r.stop_conflict || !r.qty ? ' class="ld-cash-warn"' : '') + '><td>' + r.step +
          '차</td><td>−' + r.gap + '%</td><td>' + rulesUI.label(r.rule) + '</td><td>' + fmt(r.cap) + '</td><td>' + fmt(r.price) + '</td><td>' + fmt(r.budget) + '</td><td>' +
          fmt(r.qty) + '주</td><td>' + fmt(r.avg) + '</td></tr>').join('') + '</tbody></table></div>';
      const conflict = after.rows.find(r => r.stop_conflict);
      notice.textContent = [error, conflict && (conflict.step + '차에서 손절가와 겹칩니다. 실제 감시는 매도가 우선입니다.')].filter(Boolean).join(' ');
      save.disabled = !!error;
    }
    function update() {
      const gen = ++generation;
      clearTimeout(timer);
      save.disabled = true;
      confirmed = null;
      preview.replaceChildren();
      const payload = { remaining_budget: parseMoney(remaining.value), gaps: gaps(), rules: rulesUI.read(fields), expected_revision: plan.replan_revision };
      if (!form.checkValidity() || !payload.remaining_budget || payload.remaining_budget > 1e12 ||
          count.valueAsNumber !== payload.gaps.length) {
        notice.textContent = '예산 1원~1조원, 횟수 1~' + count.max + '회, 간격 0.5~50%, 반등 0.1~30%, 상한 0~10%를 확인하세요.';
        return;
      }
      notice.textContent = '변경 전후 계산 중…';
      timer = setTimeout(async () => {
        try {
          const result = await api('POST', '/api/ladder/plans/' + plan.id + '/replan-preview', payload);
          if (gen !== generation) return;
          show(result);
          if (!result.error) confirmed = { payload, result };
        } catch (e) {
          if (gen === generation) notice.textContent = e.message;
        }
      }, 220);
    }
    function reset() {
      const n = plan.auto_steps;
      count.max = 20 - n;
      count.value = maxSteps(plan) - n;
      const assigned = planAmounts(plan).slice(n).reduce((sum, v) => sum + v, 0);
      remaining.value = fmt(Math.min(assigned, Math.max(0, plan.budget - plan.invested)));
      const values = plan.step_gaps ? plan.step_gaps.slice(n - 1) : Array(Number(count.value)).fill(prof(plan).step_pct);
      gap.value = values.every(v => v === values[0]) ? values[0] : '';
      const rules = (prof(plan).add_rules || []).slice(n - 1);
      rulesUI.draw(fields, n + 1, values.length, rules, values);
      form.querySelector('details').open = !gap.value || rules.some(rule => rule.mode !== 'instant');
      update();
    }
    form.addEventListener('input', e => {
      if (e.target === remaining) {
        if (/[^0-9,]/.test(remaining.value)) remaining.value = '';
        formatMoneyInput(remaining);
      }
      if (e.target === count && count.checkValidity()) {
        rulesUI.resize(fields, plan.auto_steps + 1, count.valueAsNumber, gap.value || gaps().at(-1));
      }
      if (e.target === gap) rulesUI.setGap(fields, gap.value);
      if (e.target.matches('[data-gap]')) gap.value = '';
      if (fields.contains(e.target)) rulesUI.sync(fields);
      update();
    });
    form.addEventListener('submit', async e => {
      e.preventDefault();
      if (!confirmed || state.busy) return;
      const {payload, result} = confirmed;
      const {before, after} = result;
      const next = after.rows[0];
      const mode = state.data.account_mode === 'real' ? '실전' : '모의';
      const text = `[${mode}] ${plan.name} 남은 차수를 변경할까요?\n` +
        `남은 예산 ${fmt(before.remaining_budget)} → ${fmt(after.remaining_budget)}원\n` +
        `총 계획 ${fmt(before.budget)} → ${fmt(after.budget)}원 · 남은 ${after.rows.length}회\n` +
        `다음 ${next.step}차 ${rulesUI.label(next.rule)} · 기준가 ${fmt(next.price)}원 × ${fmt(next.qty)}주 예상\n` +
        (next.cap ? `지정가 FOK · 상한 ${fmt(next.cap)}원\n` : '') +
        (plan.add_watch ? '저장하면 기존 확인 대기 기록을 초기화합니다.\n' : '') +
        (notice.textContent ? notice.textContent + '\n' : '') +
        (plan.price && plan.price <= next.price ? '화면 가격이 변경 후 기준가에 도달했습니다.\n' : '') +
        '기존 보류·차단은 유지합니다. 저장 시 주문은 없지만 다음 감시부터 변경된 조건을 사용합니다.';
      if (!confirm(text)) return;
      dialog.inert = true;
      try {
        let failure = '';
        const r = await run(async () => {
          try { return await api('PUT', '/api/ladder/plans/' + plan.id + '/replan', payload); }
          catch (err) { failure = err.message; throw err; }
        }, '남은 차수를 변경했습니다.');
        if (r) dialog.close();
        else {
          notice.textContent = failure || '변경을 확인할 수 없습니다. 창을 닫고 새로고침하세요.';
          confirmed = null;
          save.disabled = true;
        }
      } finally {
        dialog.inert = false;
      }
    });
    document.getElementById('replanReset').onclick = reset;
    document.getElementById('replanClose').onclick = () => dialog.close();
    dialog.addEventListener('cancel', e => { if (dialog.inert) e.preventDefault(); });
    dialog.addEventListener('close', () => { clearTimeout(timer); generation++; confirmed = null; });
    document.getElementById('detailBody').addEventListener('click', e => {
      if (!e.target.closest('[data-replan]')) return;
      plan = plans().find(p => p.id === state.selectedId);
      if (!plan || !plan.replan_revision) return;
      document.getElementById('replanTitle').textContent = plan.name + ' · 남은 차수 재설계';
      document.getElementById('replanBasis').textContent = `${plan.auto_steps}차 체결 · 보유 ${fmt(plan.hold)}주 · 평단 ${fmt(plan.avg)}원 · ${allocText(plan)} · 누적 매수 ${fmt(plan.invested)}원`;
      reset();
      dialog.showModal();
      dialog.scrollTop = 0;
    });
  }

  async function runPreview() {
    const r = await run(() => api('POST', '/api/ladder/judge?dry_run=true'));
    if (!r) return;
    const lines = (r.results || []).map((x) => {
      if (x.error) return (x.name || x.code) + ': ' + x.error;
      const acts = [];
      if (x.sells && x.sells.length) acts.push('매도 ' + x.sells.map((s) => s.rule + ' ' + s.qty + '주').join(', '));
      else if (x.buy) acts.push('매수 ' + x.buy.step + '차 ' + x.buy.qty + '주');
      if (x.notes && x.notes.length) acts.push(x.notes.join(', '));
      return (x.name || x.code) + ' @ ' + fmt(x.price) + ': ' + (acts.join(' · ') || '행동 없음');
    });
    alert('지금 현재가로 판정하면 (미리보기 · 주문 없음)\n\n' + (lines.join('\n') || '진행 중인 계획 없음'));
  }

  // ---------- 새 계획 폼 ----------
  function readForm() {
    const f = document.getElementById('newPlanForm');
    const v = (n) => f.elements[n].value;
    return {
      code: v('code').trim(),
      name: v('name').trim(),
      budget: parseMoney(v('budget')),
      memo: v('memo').trim(),
      profile: {
        entry_mode: v('entry'),
        entry_price: v('entry') === 'price' ? parseMoney(v('entryPrice')) : 0,
        rsi_weekly_th: Number(v('rsiW')) || 30,
        rsi_daily_th: Number(v('rsiD')) || 30,
        daily_lookback: parseInt(v('lookback'), 10) || 120,
        daily_low_count: parseInt(v('lowCount'), 10) || 3,
        step_pct: Number(v('step')) || 5,
        add_rules: rulesUI.read(newRules),
        max_steps: Math.min(20, Math.max(1, parseInt(v('maxSteps'), 10) || 10)),
        alloc_mode: normalizeAllocMode(v('alloc')),
        alloc_ratio: Math.min(3, Math.max(1.05, Math.round((Number(v('allocRatio')) || 1.2) * 100) / 100)),
        first_boost: !!f.elements.firstBoost.checked,
        first_boost_pct: Math.min(80, Math.max(5, Math.round((Number(v('firstBoostPct')) || 20) * 10) / 10)),
        tp_arm_pct: Number(v('arm')) || 15,
      },
    };
  }

  function allocSummary(o) {
    const pr = o.profile;
    const amounts = stepAmounts(o.budget, pr.max_steps, pr.alloc_mode, pr.alloc_ratio, pr.first_boost, pr.first_boost_pct);
    const tail = pr.max_steps + '차 ' + fmt(amounts[amounts.length - 1]) + '원';
    if (pr.first_boost) {
      return allocModeLabel(pr.alloc_mode, pr.alloc_ratio)
        + ' · 1차 ' + pr.first_boost_pct + '% ' + fmt(amounts[0]) + '원 → ' + tail;
    }
    if (pr.alloc_mode === 'grow' || pr.alloc_mode === 'shrink') {
      return allocModeLabel(pr.alloc_mode, pr.alloc_ratio) + ' · 1차 ' + fmt(amounts[0]) + '원 → ' + tail;
    }
    return '균등 · 차수당 ' + fmt(amounts[0]) + '원';
  }

  function syncAllocFields() {
    const f = document.getElementById('newPlanForm');
    if (!f || !f.elements.alloc) return;
    const mode = f.elements.alloc.value;
    const geometric = mode === 'grow' || mode === 'shrink';
    const row = f.querySelector('.ld-alloc-grow');
    if (row) row.hidden = !geometric;
    const boostRow = f.querySelector('.ld-first-boost');
    const boost = !!(f.elements.firstBoost && f.elements.firstBoost.checked);
    if (boostRow) boostRow.hidden = !boost;
    const hint = document.getElementById('allocHint');
    if (!hint) return;
    const ratio = Number(f.elements.allocRatio.value) || 1.2;
    const steps = Math.min(20, Math.max(1, parseInt(f.elements.maxSteps.value, 10) || 10));
    const pct = Math.min(80, Math.max(5, Number(f.elements.firstBoostPct.value) || 20));
    if (boost) {
      const equalPct = 100 / steps;
      let rest = '나머지는 차수마다 같은 금액입니다.';
      if (mode === 'grow') rest = '나머지는 차수가 오를수록 이전의 ' + ratio + '배입니다.';
      else if (mode === 'shrink') rest = '나머지는 차수가 오를수록 이전의 1/' + ratio + '입니다.';
      const warn = steps > 1 && pct <= equalPct
        ? (' 균등(' + equalPct.toFixed(1) + '%)보다 크지 않아 1차가 커지지 않습니다.')
        : '';
      hint.textContent = '1차는 총 투자금의 ' + pct + '%입니다. ' + rest + warn;
      return;
    }
    if (mode === 'grow') {
      hint.textContent = '1차가 가장 작고, 다음 차수는 이전 차수의 ' + ratio + '배입니다. 합계는 총 투자금입니다. 차수를 늘리면 1차 금액은 더 작아집니다.';
    } else if (mode === 'shrink') {
      hint.textContent = '1차가 가장 크고, 다음 차수는 이전 차수의 1/' + ratio + '입니다. 합계는 총 투자금입니다. 위에 많이 배분합니다.';
    } else {
      hint.textContent = '차수마다 같은 금액입니다. 차수당 = 총 투자금 ÷ 최대 차수.';
    }
  }

  function renderPreview() {
    syncAllocFields();
    const o = readForm();
    const pr = o.profile;
    const base = state.quote && state.quote.price ? state.quote.price : 0;
    const head = document.getElementById('previewSummary');
    const tbody = document.querySelector('#previewTable tbody');
    if (!base) {
      head.innerHTML = '종목코드 6자리를 입력하면 현재가로 미리보기를 계산합니다.';
      tbody.innerHTML = '';
      return;
    }
    const rows = buildLadder({ budget: o.budget, price: base, fills: [], profile: pr, status: 'RSI_WAIT' });
    const total = rows.reduce((a, r) => a + r.amount, 0);
    const last = rows[rows.length - 1];
    const q = state.quote;
    const e = q.entry;
    head.innerHTML =
      '<b>' + esc(q.name || q.code) + '</b> 현재가 ' + fmt(base) +
      (e && pr.entry_mode === 'auto' ? ' · 진입조건 ' + (e.ok ? '<span class="ld-near">충족</span>' : '미충족') + ' (주봉 RSI 최저 ' + (e.weekly_rsi_min != null ? e.weekly_rsi_min.toFixed(1) : '—') +
        ', 일봉 저점 ' + e.low_count + '회, GC ' + ((e.gc || {}).state || '—') + ')' : '') + '<br>' +
      allocSummary(o) + ' · ' + pr.max_steps + '차 매수가 <b>' + fmt(last.price) + '</b> (1차 대비 ' + fmtPct(last.fromFirst) + ')<br>' +
      '전부 체결 시 투입 ' + fmt(total) + '원, 평단 ' + fmt(last.avgAfter) + ' → +' + pr.tp_arm_pct + '% 무장가 ' + fmt(last.avgAfter * (1 + pr.tp_arm_pct / 100)) + '<br>' +
      '1차 진입: ' + (pr.entry_mode === 'auto'
        ? '(주봉 RSI ≤ ' + pr.rsi_weekly_th + ' 또는 일봉 ' + pr.daily_lookback + '일 RSI ≤ ' + pr.rsi_daily_th + ' 저점 ' + pr.daily_low_count + '회) + 20/60 GC → 15:05 매수'
        : pr.entry_mode === 'price'
          ? (pr.entry_price > 0 ? '현재가 ≤ ' + fmt(pr.entry_price) + '원 도달 시 시장가 매수 (장중 10분 감시)' : '매수 목표가를 입력하세요')
          : (state.editingId ? '수동 진입 — 저장 후 [1차 수동 매수]로 매수' : '등록 즉시 시장가 1차 매수 (정규장)'));
    syncEntryPriceHint();
    tbody.innerHTML = rows.map((r) =>
      '<tr><td>' + r.step + '차' + (r.step > 1 ? ' · ' + rulesUI.label(pr.add_rules[r.step - 2]) : '') + '</td><td class="r">' + fmt(r.price) + '</td><td class="r">' + (r.step === 1 ? '—' : fmtPct(r.fromFirst)) +
      '</td><td class="r">' + fmt(r.qty) + '</td><td class="r">' + fmt(r.amount) + '</td><td class="r">' + fmt(r.cumAmt) + '</td><td class="r">' + fmt(r.avgAfter) +
      '</td><td class="r ' + cls(r.fromAvg) + '">' + (r.step === 1 ? '—' : fmtPct(r.fromAvg)) +
      '</td><td class="r">' + fmt(r.avgAfter * (1 + pr.tp_arm_pct / 100)) + '</td></tr>'
    ).join('');
  }

  let quoteTimer = null;
  function onCodeInput() {
    const f = document.getElementById('newPlanForm');
    const code = f.elements.code.value.trim();
    clearTimeout(quoteTimer);
    if (!/^\d{6}$/.test(code)) {
      state.quote = null;
      renderPreview();
      return;
    }
    if (state.quote && state.quote.code === code) return;
    document.getElementById('previewSummary').textContent = '시세 조회 중…';
    quoteTimer = setTimeout(async () => {
      try {
        state.quote = await api('GET', '/api/ladder/quote/' + code);
        if (state.quote.name && !f.elements.name.value.trim()) f.elements.name.value = state.quote.name;
        if (state.quote.error) toast(state.quote.error, 'err');
      } catch (e) {
        state.quote = null;
        toast(e.message, 'err');
      }
      renderPreview();
    }, 400);
  }

  const suggest = { items: [], active: -1, timer: null, seq: 0 };

  function renderSuggest() {
    const ul = document.getElementById('stockSuggest');
    if (!suggest.items.length) {
      ul.innerHTML = '<li class="empty">검색 결과 없음</li>';
    } else {
      ul.innerHTML = suggest.items.map((s, i) =>
        '<li role="option" data-i="' + i + '"' + (i === suggest.active ? ' class="active" aria-selected="true"' : '') + '>' +
        '<b>' + esc(s.name) + '</b><span class="code">' + esc(s.code) + '</span><span class="mkt">' + esc(s.market) + '</span></li>'
      ).join('');
      const act = ul.querySelector('li.active');
      if (act) act.scrollIntoView({ block: 'nearest' });
    }
    ul.hidden = false;
  }

  function hideSuggest() {
    document.getElementById('stockSuggest').hidden = true;
    suggest.active = -1;
  }

  function onSearchInput() {
    const q = document.getElementById('newPlanForm').elements.search.value.trim();
    clearTimeout(suggest.timer);
    if (!q) {
      suggest.items = [];
      hideSuggest();
      return;
    }
    const seq = ++suggest.seq;
    suggest.timer = setTimeout(async () => {
      try {
        const r = await api('GET', '/api/ladder/search?q=' + encodeURIComponent(q));
        if (seq !== suggest.seq) return;
        suggest.items = r.items || [];
        suggest.active = suggest.items.length ? 0 : -1;
        renderSuggest();
      } catch (e) {
        if (seq === suggest.seq) toast(e.message, 'err');
      }
    }, 150);
  }

  function pickSuggest(i) {
    const s = suggest.items[i];
    if (!s) return;
    const f = document.getElementById('newPlanForm');
    f.elements.search.value = s.name + ' (' + s.code + ')';
    f.elements.code.value = s.code;
    f.elements.name.value = s.name;
    hideSuggest();
    onCodeInput();
    renderPreview();
  }

  function onSearchKey(e) {
    const ul = document.getElementById('stockSuggest');
    if (e.key === 'Escape') {
      if (!ul.hidden) { e.preventDefault(); hideSuggest(); }
      return;
    }
    if (e.key === 'Enter') {
      e.preventDefault();
      if (!ul.hidden && suggest.active >= 0) pickSuggest(suggest.active);
      return;
    }
    if ((e.key === 'ArrowDown' || e.key === 'ArrowUp') && suggest.items.length) {
      e.preventDefault();
      const n = suggest.items.length;
      suggest.active = ul.hidden ? 0 : (suggest.active + (e.key === 'ArrowDown' ? 1 : -1) + n) % n;
      renderSuggest();
    }
  }

  const RSI_FIELDS = ['rsiW', 'rsiD', 'lookback', 'lowCount'];

  function syncEntryFields() {
    const f = document.getElementById('newPlanForm');
    const mode = f.elements.entry.value;
    const rsiOff = mode !== 'auto';
    RSI_FIELDS.forEach((name) => { f.elements[name].disabled = rsiOff; });
    document.querySelectorAll('.ld-entry-rsi').forEach((el) => el.classList.toggle('is-off', rsiOff));
    const priceRow = f.querySelector('.ld-entry-price');
    if (priceRow) priceRow.hidden = mode !== 'price';
    syncEntryPriceHint();
  }

  function syncEntryPriceHint() {
    const f = document.getElementById('newPlanForm');
    const hint = f.querySelector('.ld-entry-price-hint');
    if (!hint) return;
    const target = parseMoney(f.elements.entryPrice.value);
    const cur = state.quote && state.quote.price ? state.quote.price : 0;
    if (!target || !cur) { hint.textContent = cur ? '현재가 ' + fmt(cur) : ''; return; }
    hint.textContent = '현재가 ' + fmt(cur) + ' 대비 ' + fmtPct((target / cur - 1) * 100) +
      (cur <= target ? ' · 이미 도달 — 다음 장중 감시에서 매수' : '');
  }

  function setFormLocked(editing) {
    const f = document.getElementById('newPlanForm');
    const search = f.querySelector('.ld-stock-search');
    const hint = document.getElementById('editLockHint');
    document.getElementById('planModalTitle').textContent = editing ? '사다리 수정' : '새 매수사다리';
    document.getElementById('planSubmit').textContent = editing ? '저장' : '등록';
    if (search) search.hidden = !!editing;
    f.elements.code.readOnly = !!editing;
    f.elements.search.disabled = !!editing;
    if (hint) hint.hidden = !editing;
  }

  function fillForm(p) {
    const f = document.getElementById('newPlanForm');
    const pr = prof(p);
    f.elements.search.value = (p.name || '') + ' (' + p.code + ')';
    f.elements.code.value = p.code || '';
    f.elements.name.value = p.name || '';
    f.elements.budget.value = String(p.budget || 0);
    formatMoneyInput(f.elements.budget);
    f.elements.alloc.value = normalizeAllocMode(pr.alloc_mode);
    f.elements.allocRatio.value = pr.alloc_ratio != null ? pr.alloc_ratio : 1.2;
    f.elements.firstBoost.checked = !!pr.first_boost;
    f.elements.firstBoostPct.value = pr.first_boost_pct != null ? pr.first_boost_pct : 20;
    f.elements.memo.value = p.memo || '';
    f.elements.entry.value = ['manual', 'price'].includes(pr.entry_mode) ? pr.entry_mode : 'auto';
    f.elements.entryPrice.value = pr.entry_price ? String(pr.entry_price) : '';
    formatMoneyInput(f.elements.entryPrice);
    f.elements.rsiW.value = pr.rsi_weekly_th != null ? pr.rsi_weekly_th : 30;
    f.elements.rsiD.value = pr.rsi_daily_th != null ? pr.rsi_daily_th : 30;
    f.elements.lookback.value = pr.daily_lookback != null ? pr.daily_lookback : 120;
    f.elements.lowCount.value = pr.daily_low_count != null ? pr.daily_low_count : 3;
    f.elements.step.value = pr.step_pct != null ? pr.step_pct : 5;
    f.elements.maxSteps.value = pr.max_steps != null ? pr.max_steps : 10;
    rulesUI.draw(newRules, 2, Number(f.elements.maxSteps.value) - 1, pr.add_rules || []);
    newRules.parentElement.open = (pr.add_rules || []).some(rule => rule.mode !== 'instant');
    f.elements.arm.value = pr.tp_arm_pct != null ? pr.tp_arm_pct : 15;
  }

  function resetForm() {
    const f = document.getElementById('newPlanForm');
    f.reset();
    rulesUI.draw(newRules, 2, Number(f.elements.maxSteps.value) - 1);
    newRules.parentElement.open = false;
    formatMoneyInput(f.elements.budget);
    state.quote = null;
    state.editingId = null;
    setFormLocked(false);
    syncEntryFields();
    syncAllocFields();
  }

  function openModal(show) {
    document.getElementById('newPlanModal').hidden = !show;
    if (show) {
      syncEntryFields();
      renderPreview();
      return;
    }
    state.editingId = null;
    setFormLocked(false);
  }

  function openNew() {
    resetForm();
    openModal(true);
  }

  function openEdit(p) {
    if (!canEdit(p)) return toast('진입 대기일 때만 수정할 수 있습니다', 'err');
    state.editingId = p.id;
    fillForm(p);
    const entry = (p.market || {}).entry || null;
    if (p.price) state.quote = { code: p.code, name: p.name, price: p.price, entry: entry };
    else state.quote = null;
    setFormLocked(true);
    openModal(true);
    if (!state.quote) onCodeInput();
  }

  async function submitForm(e) {
    e.preventDefault();
    const editingId = state.editingId;
    const o = readForm();
    if (o.profile.add_rules.length !== o.profile.max_steps - 1 || newRules.querySelector(':invalid')) {
      newRules.parentElement.open = true;
      return toast('차수와 확인 매수 조건을 확인하세요. 반등 0.1~30%, 상한 0~10%', 'err');
    }
    if (!/^\d{6}$/.test(o.code)) return toast('종목코드 6자리를 입력하세요', 'err');
    if (o.budget <= 0) return toast('총 투자금을 입력하세요', 'err');
    if (o.profile.entry_mode === 'price' && !(o.profile.entry_price > 0)) return toast('매수 목표가를 입력하세요', 'err');
    if (editingId) {
      if (state.busy) return toast('저장 중입니다', 'err');
      const cur = plans().find((x) => x.id === editingId);
      if (!canEdit(cur)) return toast('진입 대기일 때만 수정할 수 있습니다', 'err');
      const btn = document.getElementById('planSubmit');
      state.busy = true;
      if (btn) { btn.disabled = true; btn.textContent = '저장 중…'; }
      try {
        const r = await api('PATCH', '/api/ladder/plans/' + editingId, {
          name: o.name, budget: o.budget, memo: o.memo, profile: o.profile,
        });
        if (cur && r) {
          cur.name = r.name;
          cur.budget = r.budget;
          cur.memo = r.memo;
          cur.profile = r.profile;
        }
        toast((r && r.name ? r.name : o.name) + ' 설정을 저장했습니다', 'ok');
        resetForm();
        openModal(false);
        renderAll();
        load(false);
      } catch (e) {
        toast(e.message || '저장에 실패했습니다', 'err');
        if (btn) btn.textContent = '저장';
      } finally {
        state.busy = false;
        if (btn) btn.disabled = false;
      }
      return;
    }
    const manual = o.profile.entry_mode === 'manual';
    if (manual && !confirm('등록 즉시 1차 시장가 매수를 시도합니다. 계속할까요?')) return;
    const r = await run(() => api('POST', '/api/ladder/plans', Object.assign({}, o, { buy_now: manual })));
    if (!r) return;
    state.selectedId = r.plan.id;
    let msg = r.plan.name + ' 사다리 등록';
    if (r.buy) msg += ' · 1차 매수 신호 ' + r.buy.qty + '주';
    if (r.buy_error) msg += ' · 1차 매수 실패: ' + r.buy_error;
    toast(msg, r.buy_error ? 'err' : 'ok');
    resetForm();
    openModal(false);
  }

  function bind() {
    bindReplan();
    window.addEventListener('resize', () => {
      const isMobile = window.innerWidth <= 600;
      if (isMobile === state.analysisMemoMobile) return;
      state.analysisMemoMobile = isMobile;
      state.analysisMemoCollapsed = isMobile;
      renderAnalysisMemoFloat(plans().find((p) => p.id === state.selectedId));
    });
    function onPlanPick(e) {
      const editBtn = e.target.closest('[data-edit]');
      const row = e.target.closest('[data-id]');
      if (!row) return;
      selectPlan(row.dataset.id, { scrollDetail: !editBtn && !!e.target.closest('.ld-plan-card') });
      if (editBtn) {
        const p = plans().find((x) => x.id === state.selectedId);
        if (p) openEdit(p);
      }
    }
    document.querySelector('#planTable tbody').addEventListener('click', onPlanPick);
    const planCards = document.getElementById('planCards');
    if (planCards) planCards.addEventListener('click', onPlanPick);
    document.getElementById('statusFilter').addEventListener('click', (e) => {
      const b = e.target.closest('button[data-f]');
      if (!b) return;
      state.filter = b.dataset.f;
      document.querySelectorAll('#statusFilter button').forEach((x) => x.classList.toggle('active', x === b));
      renderTable();
    });
    document.getElementById('detailActions').addEventListener('click', (e) => {
      const b = e.target.closest('button[data-act]');
      if (b && !b.disabled) onAction(b.dataset.act);
    });
    document.getElementById('detailBody').addEventListener('click', (e) => {
      const b = e.target.closest('button[data-financial-retry]');
      if (b) loadFundamentalPanel(b.dataset.financialRetry, true);
    });
    document.getElementById('analysisMemoFloat').addEventListener('click', (e) => {
      const b = e.target.closest('[data-toggle-analysis-memo]');
      if (b) {
        state.analysisMemoCollapsed = !state.analysisMemoCollapsed;
        renderAnalysisMemoFloat(plans().find((p) => p.id === state.selectedId));
        return;
      }
      const saveButton = e.target.closest('[data-save-analysis-memo]');
      if (saveButton) saveAnalysisMemo(saveButton.dataset.saveAnalysisMemo, saveButton);
    });
    document.getElementById('analysisMemoFloat').addEventListener('input', (e) => {
      const input = e.target.closest('[data-analysis-memo-input]');
      if (!input) return;
      const code = input.dataset.analysisMemoInput;
      state.analysisMemoDrafts.set(code, input.value);
      const status = input.closest('.ld-analysis-memo-content').querySelector('[data-analysis-memo-status]');
      const count = input.closest('.ld-analysis-memo-content').querySelector('.ld-analysis-memo-footer span:last-child');
      const savedMemo = state.analysisMemos.get(code) || '';
      if (status) status.textContent = input.value === savedMemo ? '메모는 이 종목에 저장됩니다.' : '수정된 내용이 있습니다.';
      if (count) count.textContent = input.value.length.toLocaleString('ko-KR') + ' / 5,000';
    });
    const cashPanel = document.getElementById('cashCheck');
    const memoFloat = document.getElementById('analysisMemoFloat');
    const cashVisibility = new IntersectionObserver(([entry]) => {
      memoFloat.classList.toggle('ld-cash-overlap', cashPanel.open && entry.isIntersecting);
    });
    cashPanel.addEventListener('toggle', () => {
      if (cashPanel.open) cashVisibility.observe(cashPanel);
      else {
        cashVisibility.disconnect();
        memoFloat.classList.remove('ld-cash-overlap');
      }
      cashView.excluded.clear();
      loadCash();
    });
    document.getElementById('cashRefresh').addEventListener('click', () => {
      cashView.excluded.clear();
      loadCash();
    });
    document.getElementById('cashDrops').addEventListener('click', e => {
      const b = e.target.closest('[data-drop]');
      if (!b || !cashView.data) return;
      cashView.drop = Number(b.dataset.drop);
      renderCash();
      document.querySelector('#cashDrops [aria-pressed="true"]').focus();
    });
    document.getElementById('cashResult').addEventListener('change', e => {
      const id = e.target.dataset.exclude;
      if (!id || !cashView.data) return;
      if (e.target.checked) cashView.excluded.add(id);
      else cashView.excluded.delete(id);
      renderCashTotal();
    });
    document.getElementById('cashResult').addEventListener('click', e => {
      const b = e.target.closest('[data-detail]');
      if (!b) return;
      selectPlan(b.dataset.detail);
      document.getElementById('detailCard').scrollIntoView({block: 'center'});
    });
    document.getElementById('cashAlert').addEventListener('click', () => {
      const enabled = !state.data.cash_alert_enabled;
      const account_mode = state.data.account_mode;
      if (enabled && !confirm((account_mode === 'real' ? '실전' : '모의') +
        ' 계좌의 장중 −3% 가정 현금 부족 알림을 켤까요?\n자동감시·자동매매 ON일 때 하루 1회, 가용 현금·부족액·종목명이 설정된 텔레그램으로 전송됩니다.')) return;
      run(() => api('PUT', '/api/ladder/cash-alert', { enabled, account_mode }), '현금 부족 알림 ' + (enabled ? 'ON' : 'OFF'));
    });
    document.getElementById('btnJudge').addEventListener('click', runPreview);
    document.getElementById('btnRefresh').addEventListener('click', () => load(true));
    document.getElementById('btnWatchToggle').addEventListener('click', () => {
      const on = !(state.data && state.data.enabled);
      if (on && !confirm('매수사다리 자동 감시를 켭니다. 장중 기본 10분, 확인 대기 중 1분 간격으로 감시합니다. 장중 감시와 매일 15:05 판정에서 조건 충족 시 실제 주문이 나갑니다.')) return;
      run(() => api('POST', '/api/ladder/enabled', { enabled: on }), on ? '자동 감시 ON' : '자동 감시 OFF — 판정·주문 중지');
    });
    document.getElementById('btnNewPlan').addEventListener('click', () => openNew());
    document.getElementById('btnCloseModal').addEventListener('click', () => openModal(false));
    const modalEl = document.getElementById('newPlanModal');
    let downOnBackdrop = false;
    modalEl.addEventListener('mousedown', (e) => { downOnBackdrop = e.target === modalEl; });
    modalEl.addEventListener('click', (e) => {
      if (downOnBackdrop && e.target === modalEl) openModal(false);
      downOnBackdrop = false;
    });
    const form = document.getElementById('newPlanForm');
    rulesUI.draw(newRules, 2, Number(form.elements.maxSteps.value) - 1);
    form.elements.maxSteps.addEventListener('input', () => {
      const input = form.elements.maxSteps;
      if (input.value && input.validity.valid) rulesUI.resize(newRules, 2, input.valueAsNumber - 1);
    });
    newRules.addEventListener('input', () => rulesUI.sync(newRules));
    form.elements.budget.addEventListener('input', () => formatMoneyInput(form.elements.budget));
    form.elements.entryPrice.addEventListener('input', () => {
      formatMoneyInput(form.elements.entryPrice);
      syncEntryPriceHint();
    });
    formatMoneyInput(form.elements.budget);
    form.elements.code.addEventListener('input', onCodeInput);
    form.elements.search.addEventListener('input', onSearchInput);
    form.elements.search.addEventListener('keydown', onSearchKey);
    form.elements.search.addEventListener('focus', () => { if (suggest.items.length && form.elements.search.value.trim()) renderSuggest(); });
    form.elements.search.addEventListener('blur', hideSuggest);
    document.getElementById('stockSuggest').addEventListener('mousedown', (e) => {
      e.preventDefault();
      const li = e.target.closest('li[data-i]');
      if (li) pickSuggest(Number(li.dataset.i));
    });
    form.elements.entry.addEventListener('change', syncEntryFields);
    form.elements.alloc.addEventListener('change', syncAllocFields);
    form.elements.allocRatio.addEventListener('input', syncAllocFields);
    form.addEventListener('input', renderPreview);
    form.addEventListener('change', renderPreview);
    syncEntryFields();
    syncAllocFields();
    form.addEventListener('submit', submitForm);
  }

  function updateClock() {
    const d = new Date();
    const mins = d.getHours() * 60 + d.getMinutes();
    const target = 15 * 60 + 5;
    const el = document.getElementById('judgeClock');
    if (!el) return;
    const data = state.data || {};
    if (data.is_trading_day === false) {
      el.textContent = (data.trading_day_block_reason || '휴장') + ' · 다음 거래일 15:05';
      return;
    }
    el.textContent = mins < target ? '다음 판정 15:05 (' + Math.floor((target - mins) / 60) + '시간 ' + ((target - mins) % 60) + '분 후)' : '오늘 판정 시각 지남 · 다음 거래일 15:05';
  }

  function openFromQuery() {
    const q = new URLSearchParams(location.search);
    const planId = (q.get('plan') || '').trim();
    const keepEmbed = q.get('embed') === '1' ? '?embed=1' : '';
    if (planId) {
      history.replaceState(null, '', location.pathname + keepEmbed);
      state.pendingSelectId = planId;
      return;
    }
    const code = (q.get('code') || '').trim();
    if (q.get('from') !== 'split' || !/^\d{6}$/.test(code)) return;
    history.replaceState(null, '', location.pathname + keepEmbed);
    resetForm();
    fillForm({
      code: code,
      name: q.get('name') || '',
      budget: Number(q.get('budget')) || 0,
      memo: '차트 매수사다리 시나리오에서 등록',
      profile: {
        entry_mode: 'price',
        entry_price: Number(q.get('entry_price')) || 0,
        step_pct: Number(q.get('step_pct')) || 5,
        max_steps: Number(q.get('max_steps')) || 10,
        alloc_mode: normalizeAllocMode(q.get('alloc_mode')),
        alloc_ratio: Number(q.get('alloc_ratio')) || 1.2,
      },
    });
    if (!q.get('name')) document.getElementById('newPlanForm').elements.search.value = code;
    syncAllocFields();
    openModal(true);
    onCodeInput();
    toast('매수사다리 시나리오를 불러왔습니다. 확인 후 [등록]을 누르세요', 'ok');
  }

  bind();
  openFromQuery();
  load(false);
  updateClock();
  setInterval(() => { if (!document.hidden && !state.busy) load(false); }, REFRESH_MS);
  setInterval(updateClock, 30000);
})();
