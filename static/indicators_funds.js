(() => {
  const $ = (id) => document.getElementById(id);
  let rows = [];
  let range = 250;
  let fundChart;
  let forcedChart;
  let indexByKey = {};
  /** @type {Record<string, Map<string, number>>} */
  let yearPointMaps = {};

  const jo = (v) => (v == null ? null : v / 1e6);
  const eok = (v) => (v == null ? null : v / 100);
  const INDEX_KEYS = [
    { key: 'kospi', tone: 'kospi', digits: 2 },
    { key: 'kosdaq', tone: 'kosdaq', digits: 2 },
    { key: 'nasdaq', tone: 'nasdaq', digits: 2 },
    { key: 'hy-oas', tone: 'hy', digits: 2, unit: '%' },
  ];

  function esc(s) {
    return String(s ?? '').replace(/[&<>"']/g, (c) => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    }[c]));
  }

  function fmt(n, digits) {
    if (n == null || Number.isNaN(Number(n))) return '—';
    return Number(n).toLocaleString('ko-KR', { minimumFractionDigits: digits, maximumFractionDigits: digits });
  }

  function delta(n, digits, unit) {
    if (n == null || Number.isNaN(Number(n))) return '<span>—</span>';
    const cls = n > 0 ? 'ind-pos' : (n < 0 ? 'ind-neg' : '');
    const sign = n > 0 ? '+' : '';
    return `<span class="${cls}">${sign}${fmt(n, digits)}${unit}</span>`;
  }

  function lastWith(key, skip = 0) {
    let seen = 0;
    for (let i = rows.length - 1; i >= 0; i -= 1) {
      if (rows[i][key] != null) {
        if (seen === skip) return rows[i];
        seen += 1;
      }
    }
    return null;
  }

  function diff(key) {
    const a = lastWith(key);
    const b = lastWith(key, 1);
    if (!a || !b) return null;
    return a[key] - b[key];
  }

  function tile(label, date, value, sub, tone) {
    return `<div class="ind-fund-tile tone-${tone}">
      <div class="ind-fund-tile-head">
        <div class="lbl">${esc(label)}</div>
        <div class="ind-fund-date">${esc(date || '—')}</div>
      </div>
      <div class="val">${value}</div>
      <div class="chg">${sub}</div>
    </div>`;
  }

  function pickIndex(key) {
    return indexByKey[String(key || '').toLowerCase()] || null;
  }

  function buildPointMap(pts) {
    const map = new Map();
    if (!Array.isArray(pts)) return map;
    pts.forEach((p) => {
      if (!p || p.date == null || p.close == null) return;
      const close = Number(p.close);
      if (!Number.isFinite(close) || close <= 0) return;
      map.set(String(p.date), close);
    });
    return map;
  }

  function pointMap(key) {
    const k = String(key || '').toLowerCase();
    if (yearPointMaps[k] && yearPointMaps[k].size) return yearPointMaps[k];
    return buildPointMap(pickIndex(k)?.year_points);
  }

  function alignedSeries(view, key) {
    const map = pointMap(key);
    if (map.size) {
      return view.map((r) => {
        const v = map.get(String(r.date));
        return v == null ? null : v;
      });
    }
    // year_points 없을 때 스파크용 year_closes를 오른쪽 정렬로라도 겹침
    const closes = (pickIndex(key)?.year_closes || [])
      .map(Number)
      .filter((n) => Number.isFinite(n) && n > 0);
    if (closes.length < 2) return view.map(() => null);
    const out = view.map(() => null);
    const n = Math.min(view.length, closes.length);
    for (let i = 0; i < n; i += 1) {
      out[view.length - n + i] = closes[closes.length - n + i];
    }
    return out;
  }

  /** 구간 첫 유효값=100으로 재지수화해 예탁금·신용과 형태를 겹쳐 비교. */
  function rebase100(series) {
    let base = null;
    for (let i = 0; i < series.length; i += 1) {
      if (series[i] != null && Number.isFinite(series[i]) && series[i] > 0) {
        base = series[i];
        break;
      }
    }
    if (base == null) return series.map(() => null);
    return series.map((v) => (v == null ? null : (v / base) * 100));
  }

  function renderIndexTiles() {
    const el = $('indexTiles');
    if (!el) return;
    const parts = INDEX_KEYS.map((spec) => {
      const it = pickIndex(spec.key);
      if (!it || it.value == null) {
        return tile(spec.key.toUpperCase(), '—', '—', '조회 대기', spec.tone);
      }
      const unit = spec.unit || '';
      const chg = it.change;
      const pct = it.change_pct;
      const sub = [
        delta(chg, 2, unit === '%' ? '%p' : ''),
        pct == null ? '' : `(${pct > 0 ? '+' : ''}${fmt(pct, 2)}%)`,
      ].filter(Boolean).join(' ');
      const stamp = it.as_of || it.updated_at || it.date || '';
      return tile(
        it.label || spec.key,
        stamp ? String(stamp).replace('T', ' ').slice(0, 16) : '실시간',
        `${fmt(it.value, spec.digits)}${unit}`,
        sub || '—',
        spec.tone,
      );
    });
    el.innerHTML = parts.join('');
  }

  function renderTiles() {
    const dep = lastWith('deposit');
    const cr = lastWith('credit');
    const unc = lastWith('uncollected');
    const fs = lastWith('forced_sale_pct');
    if (!dep && !cr) {
      $('fundTiles').innerHTML = '<div class="ind-empty">데이터가 없습니다.</div>';
      return;
    }
    const d = jo(diff('deposit'));
    const c = jo(diff('credit'));
    const u = jo(diff('uncollected'));
    $('fundTiles').innerHTML = [
      tile(
        '투자자예탁금',
        dep?.date,
        `${fmt(jo(dep?.deposit), 2)}조`,
        `전일 대비 ${delta(d, 2, '조')}`,
        'deposit',
      ),
      tile(
        '신용융자 잔고',
        cr?.date,
        `${fmt(jo(cr?.credit), 2)}조`,
        `${delta(c, 2, '조')} · 코스피 ${fmt(jo(cr?.credit_kospi), 1)} / 코스닥 ${fmt(jo(cr?.credit_kosdaq), 1)}`,
        'credit',
      ),
      tile(
        '위탁매매 미수금',
        unc?.date,
        `${fmt(jo(unc?.uncollected), 2)}조`,
        `전일 대비 ${delta(u, 2, '조')}`,
        'uncollected',
      ),
      tile(
        '반대매매 비중',
        fs?.date,
        `${fmt(fs?.forced_sale_pct, 1)}%`,
        `반대매매 ${fmt(eok(fs?.forced_sale), 0)}억원`,
        'forced',
      ),
    ].join('');
  }

  function visibleRows() {
    return range > 0 ? rows.slice(-range) : rows;
  }

  function chartColor(name, fallback) {
    return getComputedStyle(document.body).getPropertyValue(name).trim() || fallback;
  }

  function renderCharts() {
    const view = visibleRows();
    const labels = view.map((r) => r.date.slice(2));
    const axisTicks = { color: chartColor('--ind-chart-label', '#94a3b8'), font: { size: 10 } };
    const gridColor = chartColor('--ind-chart-grid', 'rgba(255,255,255,0.06)');
    const depositColor = chartColor('--ind-deposit', '#38bdf8');
    const creditColor = chartColor('--ind-credit', '#f472b6');
    const forcedColor = chartColor('--ind-forced', '#f87171');
    const forcedFill = chartColor('--ind-forced-fill', 'rgba(248,113,113,.42)');
    const uncollectedColor = chartColor('--ind-uncollected', '#fbbf24');
    const kospiColor = chartColor('--ind-kospi', '#60a5fa');
    const kosdaqColor = chartColor('--ind-kosdaq', '#34d399');
    const kospiIdx = rebase100(alignedSeries(view, 'kospi'));
    const kosdaqIdx = rebase100(alignedSeries(view, 'kosdaq'));
    const hasIndexOverlay = kospiIdx.some((v) => v != null) || kosdaqIdx.some((v) => v != null);

    if (fundChart) fundChart.destroy();
    fundChart = new Chart($('fundChart').getContext('2d'), {
      type: 'line',
      data: {
        labels,
        datasets: [
          { label: '투자자예탁금(조)', data: view.map((r) => jo(r.deposit)), borderColor: depositColor, yAxisID: 'y', tension: 0.28, borderWidth: 2.5, pointRadius: 0, pointHoverRadius: 3, spanGaps: true },
          { label: '신용융자(조)', data: view.map((r) => jo(r.credit)), borderColor: creditColor, yAxisID: 'y1', tension: 0.28, borderWidth: 2.5, pointRadius: 0, pointHoverRadius: 3, spanGaps: true },
          ...(hasIndexOverlay ? [
            { label: '코스피(기준=100)', data: kospiIdx, borderColor: kospiColor, borderDash: [5, 4], yAxisID: 'y2', tension: 0.28, borderWidth: 2, pointRadius: 0, pointHoverRadius: 3, spanGaps: true },
            { label: '코스닥(기준=100)', data: kosdaqIdx, borderColor: kosdaqColor, borderDash: [5, 4], yAxisID: 'y2', tension: 0.28, borderWidth: 2, pointRadius: 0, pointHoverRadius: 3, spanGaps: true },
          ] : []),
        ],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        interaction: { mode: 'index', intersect: false },
        plugins: {
          legend: {
            position: 'top',
            align: 'start',
            labels: { color: chartColor('--text-secondary', '#cbd5e1'), usePointStyle: true, pointStyle: 'line', boxWidth: 22, boxHeight: 8, padding: 16, font: { size: 10, weight: '600' } },
          },
          tooltip: {
            backgroundColor: chartColor('--ind-tooltip-bg', '#131720'),
            titleColor: chartColor('--text', '#e8edf5'),
            bodyColor: chartColor('--text-secondary', '#b4bcc9'),
            borderColor: chartColor('--border', '#252b38'),
            borderWidth: 1,
            padding: 10,
            displayColors: true,
            usePointStyle: true,
            callbacks: {
              label(ctx) {
                const v = ctx.parsed?.y;
                if (v == null || Number.isNaN(v)) return `${ctx.dataset.label}: —`;
                if (ctx.dataset.yAxisID === 'y2') return `${ctx.dataset.label}: ${v.toFixed(1)}`;
                return `${ctx.dataset.label}: ${Number(v).toLocaleString('ko-KR', { maximumFractionDigits: 2 })}`;
              },
            },
          },
        },
        scales: {
          x: { border: { display: false }, ticks: { ...axisTicks, maxRotation: 0, autoSkip: true, maxTicksLimit: 8 }, grid: { display: false } },
          y: { position: 'left', border: { display: false }, ticks: axisTicks, grid: { color: gridColor }, title: { display: true, text: '예탁금', color: depositColor, font: { size: 10, weight: '600' } } },
          y1: { position: 'right', border: { display: false }, ticks: axisTicks, grid: { drawOnChartArea: false }, title: { display: true, text: '신용융자', color: creditColor, font: { size: 10, weight: '600' } } },
          ...(hasIndexOverlay ? {
            y2: {
              position: 'right',
              display: true,
              border: { display: false },
              ticks: { ...axisTicks, callback: (v) => `${v}` },
              grid: { drawOnChartArea: false },
              title: { display: true, text: '지수=100', color: kospiColor, font: { size: 10, weight: '600' } },
            },
          } : {}),
        },
      },
    });

    if (forcedChart) forcedChart.destroy();
    forcedChart = new Chart($('forcedChart').getContext('2d'), {
      data: {
        labels,
        datasets: [
          { type: 'bar', label: '반대매매(억원)', data: view.map((r) => eok(r.forced_sale)), backgroundColor: forcedFill, hoverBackgroundColor: forcedColor, borderRadius: 3, borderSkipped: false, maxBarThickness: 9, yAxisID: 'y' },
          { type: 'line', label: '비중(%)', data: view.map((r) => r.forced_sale_pct), borderColor: uncollectedColor, yAxisID: 'y1', tension: 0.28, borderWidth: 2.5, pointRadius: 0, pointHoverRadius: 3, spanGaps: true },
          ...(hasIndexOverlay ? [
            { type: 'line', label: '코스피(기준=100)', data: kospiIdx, borderColor: kospiColor, borderDash: [5, 4], yAxisID: 'y2', tension: 0.28, borderWidth: 2, pointRadius: 0, pointHoverRadius: 3, spanGaps: true },
            { type: 'line', label: '코스닥(기준=100)', data: kosdaqIdx, borderColor: kosdaqColor, borderDash: [5, 4], yAxisID: 'y2', tension: 0.28, borderWidth: 2, pointRadius: 0, pointHoverRadius: 3, spanGaps: true },
          ] : []),
        ],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        interaction: { mode: 'index', intersect: false },
        plugins: {
          legend: {
            position: 'top',
            align: 'start',
            labels: { color: chartColor('--text-secondary', '#cbd5e1'), usePointStyle: true, pointStyle: 'line', boxWidth: 22, boxHeight: 8, padding: 16, font: { size: 10, weight: '600' } },
          },
          tooltip: {
            backgroundColor: chartColor('--ind-tooltip-bg', '#131720'),
            titleColor: chartColor('--text', '#e8edf5'),
            bodyColor: chartColor('--text-secondary', '#b4bcc9'),
            borderColor: chartColor('--border', '#252b38'),
            borderWidth: 1,
            padding: 10,
            displayColors: true,
            usePointStyle: true,
            callbacks: {
              label(ctx) {
                const v = ctx.parsed?.y;
                if (v == null || Number.isNaN(v)) return `${ctx.dataset.label}: —`;
                if (ctx.dataset.yAxisID === 'y2') return `${ctx.dataset.label}: ${v.toFixed(1)}`;
                return `${ctx.dataset.label}: ${Number(v).toLocaleString('ko-KR', { maximumFractionDigits: 2 })}`;
              },
            },
          },
        },
        scales: {
          x: { border: { display: false }, ticks: { ...axisTicks, maxRotation: 0, autoSkip: true, maxTicksLimit: 6 }, grid: { display: false } },
          y: { position: 'left', border: { display: false }, ticks: axisTicks, grid: { color: gridColor } },
          y1: { position: 'right', border: { display: false }, ticks: axisTicks, grid: { drawOnChartArea: false } },
          ...(hasIndexOverlay ? {
            y2: {
              position: 'right',
              display: true,
              border: { display: false },
              ticks: axisTicks,
              grid: { drawOnChartArea: false },
              title: { display: true, text: '지수=100', color: kospiColor, font: { size: 10, weight: '600' } },
            },
          } : {}),
        },
      },
    });
  }

  function setRange(next) {
    range = next;
    document.querySelectorAll('.ind-range-btn').forEach((btn) => {
      btn.classList.toggle('active', Number(btn.getAttribute('data-range')) === range);
    });
    if (rows.length) renderCharts();
  }

  async function loadIndices() {
    try {
      const r = await fetch('/market/indices');
      const d = await r.json();
      if (!r.ok) throw new Error(d.detail || `HTTP ${r.status}`);
      indexByKey = {};
      (d.indices || []).forEach((it) => {
        const key = String((it && it.key) || '').toLowerCase();
        if (key) indexByKey[key] = it;
      });
      renderIndexTiles();
    } catch (e) {
      if ($('indexTiles')) {
        $('indexTiles').innerHTML = `<div class="ind-empty">지수 오류: ${esc(e.message || e)}</div>`;
      }
    }
  }

  async function loadYearOverlay() {
    try {
      const r = await fetch('/indicators/index-year');
      const d = await r.json();
      if (!r.ok || !d.success) throw new Error(d.detail || `HTTP ${r.status}`);
      yearPointMaps = {};
      Object.entries(d.series || {}).forEach(([key, pts]) => {
        yearPointMaps[String(key).toLowerCase()] = buildPointMap(pts);
      });
    } catch (_e) {
      yearPointMaps = {};
    }
  }

  async function load() {
    try {
      const r = await fetch('/indicators/market-funds');
      const d = await r.json();
      if (!r.ok || !d.success) throw new Error(d.detail || `HTTP ${r.status}`);
      rows = d.rows || [];
      const at = d.updated_at ? String(d.updated_at).replace('T', ' ').slice(0, 16) : '—';
      const lastDate = rows.length ? rows[rows.length - 1].date : '';
      $('fundsUpdated').innerHTML = d.stale
        ? `<span class="ind-stale">최신 조회 실패 · ${esc(lastDate || at)}까지 저장본 표시</span>`
        : `수집 ${esc(at)}`;
      renderTiles();
      renderCharts();
    } catch (e) {
      $('fundTiles').innerHTML = `<div class="ind-empty">오류: ${esc(e.message || e)}</div>`;
    }
    await Promise.all([loadIndices(), loadYearOverlay()]);
    if (rows.length) renderCharts();
  }

  document.querySelectorAll('.ind-range-btn').forEach((btn) => {
    btn.addEventListener('click', () => setRange(Number(btn.getAttribute('data-range'))));
  });
  $('btnRefresh')?.addEventListener('click', load);
  let chartTheme = document.body.classList.contains('mode-real') ? 'real' : 'dark';
  new MutationObserver(() => {
    const nextTheme = document.body.classList.contains('mode-real') ? 'real' : 'dark';
    if (nextTheme !== chartTheme) {
      chartTheme = nextTheme;
      if (rows.length) renderCharts();
    }
  }).observe(document.body, { attributes: true, attributeFilter: ['class'] });
  load();
})();
