(() => {
  // HS코드 → 업종(네이버 업종) 수동 매핑 입력 화면
  const $ = (id) => document.getElementById(id);
  const API = '/indicators/trade/hs-industry-map';
  // 같은 묶음(prefix) 자릿수 — 한 행의 업종을 같은 묶음의 빈 칸에 채우는 용도
  const GROUP_DIGITS = { hs6: 4, hs10: 6 };
  const GRAIN_NAME = { hs6: 'HS 6단위', hs10: 'HS 10단위' };

  let grain = 'hs10';
  let filter = 'all';
  let query = '';
  let items = [];
  let industries = [];
  let meta = { latest: null, from: null };
  let itemByCode = new Map();
  let byCode = new Map();
  let byLabel = new Map();
  let byName = new Map();
  let searchTimer = null;
  let loadSeq = 0;

  function esc(s) {
    return String(s ?? '').replace(/[&<>"']/g, (c) => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    }[c]));
  }

  function wonUsd(n) {
    if (n == null || Number.isNaN(Number(n))) return '—';
    const v = Number(n);
    const abs = Math.abs(v);
    if (abs >= 1e9) return `${(v / 1e9).toFixed(2)}B`;
    if (abs >= 1e6) return `${(v / 1e6).toFixed(1)}M`;
    if (abs >= 1e3) return `${(v / 1e3).toFixed(0)}K`;
    return v.toFixed(0);
  }

  async function api(method, url, body) {
    const opts = { method };
    if (body) {
      opts.headers = { 'Content-Type': 'application/json' };
      opts.body = JSON.stringify(body);
    }
    const r = await fetch(url, opts);
    let d = null;
    try { d = await r.json(); } catch (e) { /* 본문 없음 */ }
    if (!r.ok || !d || d.success === false) {
      let detail = d && d.detail;
      if (Array.isArray(detail)) detail = detail.map((x) => x.msg || '').filter(Boolean).join(', ');
      throw new Error(detail || `HTTP ${r.status}`);
    }
    return d;
  }

  // ── 업종 인덱스 ───────────────────────────────────────────
  const industryLabel = (code, name) => `${code} ${name}`;

  function indLabel(it) {
    if (!it.industry_code) return '';
    const name = it.industry_name || (byCode.get(it.industry_code) || {}).name || '';
    return industryLabel(it.industry_code, name);
  }

  function buildIndustryIndex() {
    byCode = new Map();
    byLabel = new Map();
    byName = new Map();
    industries.forEach((g) => {
      byCode.set(g.code, g);
      byLabel.set(industryLabel(g.code, g.name), g.code);
      byName.set(g.name, g.code);
    });
    $('hsMapIndustryList').innerHTML = industries
      .map((g) => `<option value="${esc(industryLabel(g.code, g.name))}"></option>`)
      .join('');
  }

  // 입력 문자열 → 업종코드. 빈 문자열이면 '' (지우기), 해석 불가면 null.
  function resolveIndustry(text) {
    const t = String(text || '').trim();
    if (!t) return '';
    if (byLabel.has(t)) return byLabel.get(t);
    if (/^\d+$/.test(t)) return byCode.has(t) ? t : null;
    const lead = t.match(/^(\d+)\s/);
    if (lead && byCode.has(lead[1])) return lead[1];
    if (byName.has(t)) return byName.get(t);
    const hits = industries.filter((g) => g.name.includes(t));
    return hits.length === 1 ? hits[0].code : null;
  }

  // ── 목록·필터 ────────────────────────────────────────────
  function visibleItems() {
    const q = query.trim().toLowerCase();
    return items.filter((it) => {
      if (filter === 'todo' && it.industry_code) return false;
      if (filter === 'done' && !it.industry_code) return false;
      if (!q) return true;
      const hay = `${it.hs_code} ${it.name} ${it.industry_name || ''} ${it.note || ''} ${it.ref || ''}`.toLowerCase();
      return hay.includes(q);
    });
  }

  function updateProgress() {
    const total = items.length;
    const mapped = items.filter((it) => it.industry_code).length;
    const totalExp = items.reduce((s, it) => s + (it.t12_exp_usd || 0), 0);
    const mappedExp = items.reduce((s, it) => s + (it.industry_code ? (it.t12_exp_usd || 0) : 0), 0);
    const share = totalExp > 0 ? (mappedExp / totalExp) * 100 : 0;
    const done = total ? (mapped / total) * 100 : 0;
    $('hsMapProgress').innerHTML =
      `입력 ${mapped} / ${total} (${done.toFixed(0)}%)`
      + `<span class="ind-map-sub">수출 커버리지 ${share.toFixed(1)}% · 기준 ${esc(meta.from || '—')}~${esc(meta.latest || '—')}</span>`
      + `<span class="ind-map-bar"><i style="width:${done.toFixed(1)}%"></i></span>`;
  }

  function rowHtml(it) {
    const group = GROUP_DIGITS[grain];
    const groupLabel = group ? `HS${group}` : '';
    const fillBtn = group
      ? `<button type="button" class="ind-map-fill" data-act="fill" title="이 업종을 같은 ${groupLabel}(${esc(it.hs_code.slice(0, group))}) 하위의 미입력 코드에 적용">같은 ${groupLabel} ↧</button>`
      : '';
    const sub = grain === 'hs10' ? `HS6 ${esc(it.hs_code.slice(0, 6))}` : `HS4 ${esc(it.hs_code.slice(0, 4))}`;
    return `<tr data-code="${esc(it.hs_code)}">
      <td><code>${esc(it.hs_code)}</code><div class="ind-sub">${sub}</div></td>
      <td class="ind-map-name"><div class="ind-name">${esc(it.name || '—')}</div>${it.ref ? `<div class="ind-sub">참고 ${esc(it.ref)}</div>` : ''}</td>
      <td class="num">${wonUsd(it.t12_exp_usd)}</td>
      <td><input type="text" class="ind-map-input ind-map-ind${it.industry_code ? ' saved' : ''}" list="hsMapIndustryList" value="${esc(indLabel(it))}" placeholder="업종 코드/이름" autocomplete="off"></td>
      <td><input type="text" class="ind-map-input ind-map-note" value="${esc(it.note || '')}" maxlength="200" placeholder="비고"></td>
      <td class="ind-map-act">${fillBtn}<span class="ind-map-status"></span></td>
    </tr>`;
  }

  function render() {
    const rows = visibleItems();
    const el = $('hsMapBody');
    $('hsMapHint').textContent =
      `${GRAIN_NAME[grain] || grain} · ${rows.length}건 표시 · 업종 칸에 코드나 이름 일부를 입력해 후보에서 고르세요. Enter 로 확정하고 다음 행으로 이동합니다.`;
    updateProgress();
    if (!items.length) {
      el.innerHTML = '<div class="ind-empty">HS 데이터가 없습니다. 수출입 배치(--hs-depth 10) 실행 후 새로고침하세요.</div>';
      return;
    }
    if (!rows.length) {
      el.innerHTML = '<div class="ind-empty">조건에 맞는 항목이 없습니다.</div>';
      return;
    }
    el.innerHTML = `<table class="ind-tbl ind-map-tbl"><thead><tr>
      <th>HS 코드</th><th>품명 / 기존 HS4 참고</th><th class="num">12개월 수출</th><th>업종</th><th>비고</th><th></th>
    </tr></thead><tbody>${rows.map(rowHtml).join('')}</tbody></table>`;
  }

  // ── 행 갱신·저장 ─────────────────────────────────────────
  function setStatus(tr, text, cls) {
    const s = tr.querySelector('.ind-map-status');
    if (!s) return;
    s.textContent = text || '';
    s.className = `ind-map-status${cls ? ` ${cls}` : ''}`;
  }

  function syncRow(tr, it) {
    const ind = tr.querySelector('.ind-map-ind');
    const note = tr.querySelector('.ind-map-note');
    ind.value = indLabel(it);
    ind.classList.remove('invalid');
    ind.classList.toggle('saved', !!it.industry_code);
    note.value = it.note || '';
  }

  async function save(tr, it, industryCode, note) {
    setStatus(tr, '저장 중…', '');
    try {
      const d = await api('PUT', API, {
        hs_code: it.hs_code,
        industry_code: industryCode || null,
        note: String(note || '').trim() || null,
      });
      it.industry_code = d.industry_code;
      it.industry_name = d.industry_name;
      it.note = d.note;
      syncRow(tr, it);
      setStatus(tr, d.deleted ? '삭제됨' : '✓ 저장됨', 'ok');
      updateProgress();
    } catch (e) {
      setStatus(tr, e.message || '저장 실패', 'err');
    }
  }

  async function onIndustryChange(tr, it, input) {
    const resolved = resolveIndustry(input.value);
    if (resolved === null) {
      input.classList.add('invalid');
      setStatus(tr, '업종을 확인하세요', 'err');
      return;
    }
    input.classList.remove('invalid');
    if (resolved === (it.industry_code || '')) {
      input.value = indLabel(it); // 표기만 정규화
      return;
    }
    await save(tr, it, resolved, tr.querySelector('.ind-map-note').value);
  }

  async function onNoteChange(tr, it, input) {
    const next = input.value.trim();
    if (next === (it.note || '')) return;
    await save(tr, it, it.industry_code || '', next);
  }

  async function fillGroup(tr, it) {
    const digits = GROUP_DIGITS[grain];
    if (!digits) return;
    if (!it.industry_code) {
      setStatus(tr, '먼저 업종을 입력하세요', 'err');
      return;
    }
    const prefix = it.hs_code.slice(0, digits);
    const targets = items.filter(
      (x) => x.hs_code !== it.hs_code && x.hs_code.startsWith(prefix) && !x.industry_code,
    );
    if (!targets.length) {
      setStatus(tr, '채울 빈 칸 없음', '');
      return;
    }
    const ok = window.confirm(`HS ${prefix} 하위 미입력 ${targets.length}개에 '${it.industry_name}'을(를) 적용할까요?`);
    if (!ok) return;
    setStatus(tr, '적용 중…', '');
    try {
      const d = await api('POST', `${API}/bulk`, {
        hs_codes: targets.map((x) => x.hs_code),
        industry_code: it.industry_code,
      });
      const applied = new Set(d.applied || []);
      items.forEach((x) => {
        if (applied.has(x.hs_code)) {
          x.industry_code = d.industry_code;
          x.industry_name = d.industry_name;
        }
      });
      $('hsMapBody').querySelectorAll('tr[data-code]').forEach((row) => {
        if (applied.has(row.dataset.code)) syncRow(row, itemByCode.get(row.dataset.code));
      });
      setStatus(tr, `✓ ${applied.size}개 적용`, 'ok');
      updateProgress();
    } catch (e) {
      setStatus(tr, e.message || '적용 실패', 'err');
    }
  }

  // ── 이벤트 (표 내용은 다시 그려지므로 위임) ──────────────────
  function bindTable() {
    const el = $('hsMapBody');
    el.addEventListener('change', (e) => {
      const input = e.target;
      const tr = input.closest && input.closest('tr[data-code]');
      if (!tr) return;
      const it = itemByCode.get(tr.dataset.code);
      if (!it) return;
      if (input.classList.contains('ind-map-ind')) onIndustryChange(tr, it, input);
      else if (input.classList.contains('ind-map-note')) onNoteChange(tr, it, input);
    });
    el.addEventListener('click', (e) => {
      const btn = e.target.closest && e.target.closest('[data-act="fill"]');
      if (!btn) return;
      const tr = btn.closest('tr[data-code]');
      const it = tr && itemByCode.get(tr.dataset.code);
      if (it) fillGroup(tr, it);
    });
    el.addEventListener('keydown', (e) => {
      if (e.key !== 'Enter') return;
      const input = e.target;
      if (!input.classList || !(input.classList.contains('ind-map-ind') || input.classList.contains('ind-map-note'))) return;
      const cls = input.classList.contains('ind-map-ind') ? '.ind-map-ind' : '.ind-map-note';
      const tr = input.closest('tr');
      // datalist 선택이 반영된 뒤에 확정·이동
      setTimeout(() => {
        input.blur();
        const next = tr && tr.nextElementSibling;
        const target = next && next.querySelector(cls);
        if (target) target.focus();
      }, 0);
    });
  }

  async function load() {
    const seq = ++loadSeq;
    $('hsMapBody').textContent = '불러오는 중...';
    try {
      const d = await api('GET', `${API}?grain=${encodeURIComponent(grain)}`);
      if (seq !== loadSeq) return; // 더 최근 요청이 있음
      items = d.items || [];
      industries = d.industries || [];
      meta = { latest: d.latest_period, from: d.window_from };
      itemByCode = new Map(items.map((it) => [it.hs_code, it]));
      buildIndustryIndex();
      render();
    } catch (e) {
      if (seq !== loadSeq) return;
      $('hsMapProgress').textContent = '조회 실패';
      $('hsMapBody').innerHTML = `<div class="ind-empty">오류: ${esc(e.message || e)}</div>`;
    }
  }

  document.querySelectorAll('[data-map-grain]').forEach((btn) => {
    btn.addEventListener('click', () => {
      grain = btn.getAttribute('data-map-grain');
      document.querySelectorAll('[data-map-grain]').forEach((b) => {
        b.classList.toggle('active', b === btn);
      });
      load();
    });
  });
  document.querySelectorAll('[data-map-filter]').forEach((btn) => {
    btn.addEventListener('click', () => {
      filter = btn.getAttribute('data-map-filter');
      document.querySelectorAll('[data-map-filter]').forEach((b) => {
        b.classList.toggle('active', b === btn);
      });
      render();
    });
  });
  $('hsMapSearch').addEventListener('input', (e) => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
      query = e.target.value;
      render();
    }, 120);
  });
  $('btnRefresh')?.addEventListener('click', load);

  bindTable();
  load();
})();
