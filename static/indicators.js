(() => {
  const $ = (id) => document.getElementById(id);
  let chart;
  let cache = [];
  let view = [];
  let sort = { key: null, dir: 'desc' };
  let grain = 'mti';
  let selectedItem = null;
  let representativeSeq = 0;
  const stockSearch = { items: [], active: -1, timer: null, seq: 0 };

  const GRAIN_HINT = {
    mti: '산업코드(세분) · 동일 테마를 HS 단위로 나눔',
    tag: '테마 태그 · 하위 산업코드 합산',
    hs: 'HS 4단위(호) · 바스켓에 등록된 코드',
    hs6: 'HS 6단위(소호) · 4단위 하위 품목',
    hs10: 'HS 10단위(HSK) · 배치 --hs-depth 10 수집분',
  };
  const isHs = (g) => g === 'hs' || g === 'hs6' || g === 'hs10';

  function wonUsd(n) {
    if (n == null || Number.isNaN(Number(n))) return '—';
    const v = Number(n);
    const abs = Math.abs(v);
    if (abs >= 1e9) return `${(v / 1e9).toFixed(2)}B`;
    if (abs >= 1e6) return `${(v / 1e6).toFixed(1)}M`;
    if (abs >= 1e3) return `${(v / 1e3).toFixed(0)}K`;
    return v.toFixed(0);
  }

  function pct(n) {
    if (n == null || Number.isNaN(Number(n))) return '—';
    const v = Number(n);
    const cls = v > 0 ? 'ind-pos' : (v < 0 ? 'ind-neg' : '');
    const sign = v > 0 ? '+' : '';
    return `<span class="${cls}">${sign}${v.toFixed(1)}%</span>`;
  }

  function rowLabel(it) {
    if (grain === 'mti') {
      return `<div class="ind-name">${esc(it.mti_name || it.label || it.grain_key)}</div>
        <div class="ind-sub"><code>${esc(it.mti_code || it.grain_key)}</code> · ${esc(it.tag || '—')}</div>`;
    }
    if (isHs(grain)) {
      const tags = (it.tags || it.meta?.tags || []).join(', ') || '—';
      return `<div class="ind-name">HS ${esc(it.hs_code || it.grain_key)}</div>
        <div class="ind-sub">${esc(it.label || '')} · ${esc(tags)}</div>`;
    }
    const mtis = (it.meta?.mti_codes || []).join(', ');
    return `<div class="ind-name">${esc(it.tag || it.label || it.grain_key)}</div>
      <div class="ind-sub">${mtis ? `산업 ${esc(mtis)}` : '테마 합산'}</div>`;
  }

  function headerCols() {
    if (grain === 'mti') return '산업코드 / 명';
    if (isHs(grain)) return 'HS 품목';
    return '테마 태그';
  }

  function renderTable(items, latestPeriod) {
    const el = $('tradeTableBody');
    if (!items.length) {
      el.innerHTML = '<div class="ind-empty">데이터가 없습니다. 배치 재집계 후 새로고침하세요.</div>';
      return;
    }
    if (sort.key) {
      const dir = sort.dir === 'asc' ? 1 : -1;
      items = [...items].sort((a, b) => {
        const va = a.latest?.[sort.key];
        const vb = b.latest?.[sort.key];
        const na = va == null || Number.isNaN(Number(va));
        const nb = vb == null || Number.isNaN(Number(vb));
        if (na || nb) return na === nb ? 0 : (na ? 1 : -1);
        return (Number(va) - Number(vb)) * dir;
      });
    }
    view = items;
    const th = (key, label) => {
      const mark = sort.key === key ? (sort.dir === 'asc' ? ' ▲' : ' ▼') : '';
      return `<th class="num" data-sort="${key}" style="cursor:pointer;" title="클릭하여 정렬">${label}${mark}</th>`;
    };
    const rows = items.map((it, idx) => {
      const L = it.latest || {};
      return `<tr data-idx="${idx}">
        <td>${rowLabel(it)}</td>
        <td class="num">${wonUsd(L.exp_usd)}</td>
        <td class="num">${pct(L.exp_yoy)}</td>
        <td class="num">${pct(L.exp_mom)}</td>
        <td class="num">${wonUsd(L.imp_usd)}</td>
        <td class="num">${pct(L.imp_yoy)}</td>
      </tr>`;
    }).join('');
    el.innerHTML = `<table class="ind-tbl"><thead><tr>
      <th>${headerCols()}</th>${th('exp_usd', '수출')}${th('exp_yoy', 'YoY')}${th('exp_mom', 'MoM')}
      ${th('imp_usd', '수입')}${th('imp_yoy', '수입YoY')}
    </tr></thead><tbody>${rows}</tbody></table>
    <div class="hint" style="margin-top:8px;">기준월 ${esc(latestPeriod || '—')} · 행 클릭 → 우측 시계열 · 헤더 클릭 → 정렬</div>`;
    el.querySelectorAll('th[data-sort]').forEach((h) => {
      h.addEventListener('click', () => {
        const key = h.getAttribute('data-sort');
        if (sort.key !== key) sort = { key, dir: 'desc' };
        else if (sort.dir === 'desc') sort = { key, dir: 'asc' };
        else sort = { key: null, dir: 'desc' };
        renderTable(cache, latestPeriod);
      });
    });
    el.querySelectorAll('tr[data-idx]').forEach((tr) => {
      tr.addEventListener('click', () => {
        el.querySelectorAll('tr').forEach((x) => x.classList.remove('active'));
        tr.classList.add('active');
        const i = Number(tr.getAttribute('data-idx'));
        selectedItem = view[i];
        drawChart(selectedItem);
        loadRepresentativeStock(selectedItem);
      });
    });
    const first = el.querySelector('tr[data-idx="0"]');
    if (first) first.click();
  }

  function drawChart(item, stockBars = []) {
    if (!item) return;
    const labels = (item.series || []).map((s) => s.period_yyyymm);
    const exp = (item.series || []).map((s) => s.exp_usd);
    const imp = (item.series || []).map((s) => s.imp_usd);
    const closeByMonth = new Map((stockBars || []).map((bar) => {
      const month = String(bar.timestamp || '').slice(0, 7).replace('-', '');
      return [month, Number(bar.close) || null];
    }));
    const stockPrices = labels.map((period) => closeByMonth.get(period) ?? null);
    const mappingName = $('tradeStockSearch').dataset.stockName;
    const mappingCode = $('tradeStockSearch').dataset.stockCode;
    const title = item.label || item.mti_name || item.tag || item.grain_key || '';
    const code = item.mti_code || item.hs_code || '';
    $('chartHint').textContent = `${title}${code ? ` (${code})` : ''} · 월별 수출/수입 (USD)`;
    const ctx = $('tradeChart').getContext('2d');
    if (chart) chart.destroy();
    const styles = getComputedStyle(document.body);
    const labelColor = styles.getPropertyValue('--text-secondary').trim() || '#cbd5e1';
    const gridColor = styles.getPropertyValue('--border').trim() || 'rgba(255,255,255,.1)';
    const datasets = [
      { label: '수출 (USD)', data: exp, borderColor: '#0284c7', tension: 0.2, pointRadius: 2, yAxisID: 'yTrade' },
      { label: '수입 (USD)', data: imp, borderColor: '#b45309', tension: 0.2, pointRadius: 2, yAxisID: 'yTrade' },
    ];
    if (mappingCode) {
      datasets.push({
        label: `${mappingName || '대표종목'} (${mappingCode}) 종가 (원)`,
        data: stockPrices,
        borderColor: '#7c3aed',
        backgroundColor: '#7c3aed',
        tension: 0.2,
        pointRadius: 2,
        spanGaps: true,
        yAxisID: 'yPrice',
      });
    }
    chart = new Chart(ctx, {
      type: 'line',
      data: {
        labels,
        datasets,
      },
      options: {
        responsive: true,
        plugins: { legend: { labels: { color: labelColor } } },
        scales: {
          x: { ticks: { color: labelColor, maxRotation: 0, autoSkip: true, maxTicksLimit: 8 }, grid: { color: gridColor } },
          yTrade: {
            type: 'linear',
            position: 'left',
            title: { display: true, text: '수출입 (USD)', color: labelColor },
            ticks: { color: labelColor, callback: (v) => wonUsd(v) },
            grid: { color: gridColor },
          },
          yPrice: {
            type: 'linear',
            position: 'right',
            display: Boolean(mappingCode),
            title: { display: Boolean(mappingCode), text: '종가 (원)', color: labelColor },
            ticks: { color: labelColor, callback: (v) => Number(v).toLocaleString('ko-KR') },
            grid: { drawOnChartArea: false },
          },
        },
      },
    });
  }

  async function responseJson(response) {
    let data = {};
    try { data = await response.json(); } catch (_) {}
    if (!response.ok || data.success === false) {
      throw new Error(data.detail || `HTTP ${response.status}`);
    }
    return data;
  }

  function hideStockSuggestions() {
    $('tradeStockSuggestions').hidden = true;
    $('tradeStockSearch').setAttribute('aria-expanded', 'false');
    stockSearch.active = -1;
  }

  function renderStockSuggestions() {
    const list = $('tradeStockSuggestions');
    const input = $('tradeStockSearch');
    if (!stockSearch.items.length) {
      list.innerHTML = '<li>검색 결과가 없습니다.</li>';
    } else {
      list.innerHTML = stockSearch.items.map((item, index) =>
        `<li role="option" aria-selected="${index === stockSearch.active}" data-stock-index="${index}">
          <strong>${esc(item.name)}</strong><span>${esc(item.code)}</span><small>${esc(item.market || '')}</small>
        </li>`
      ).join('');
    }
    list.hidden = false;
    input.setAttribute('aria-expanded', 'true');
  }

  function searchStocks() {
    const query = $('tradeStockSearch').value.trim();
    const seq = ++stockSearch.seq;
    $('tradeStockSearch').dataset.stockCode = '';
    $('tradeStockSearch').dataset.stockName = '';
    clearTimeout(stockSearch.timer);
    if (!query) {
      stockSearch.items = [];
      hideStockSuggestions();
      return;
    }
    stockSearch.timer = setTimeout(async () => {
      try {
        const response = await fetch(`/api/ladder/search?q=${encodeURIComponent(query)}&limit=10`);
        const data = await responseJson(response);
        if (seq !== stockSearch.seq) return;
        stockSearch.items = data.items || [];
        stockSearch.active = stockSearch.items.length ? 0 : -1;
        renderStockSuggestions();
      } catch (error) {
        if (seq !== stockSearch.seq) return;
        stockSearch.items = [];
        stockSearch.active = -1;
        $('tradeStockSuggestions').innerHTML = `<li class="ind-stock-error">${esc(error.message || error)}</li>`;
        $('tradeStockSuggestions').hidden = false;
      }
    }, 180);
  }

  async function loadRepresentativeStock(item) {
    const seq = ++representativeSeq;
    const input = $('tradeStockSearch');
    const clearButton = $('btnClearRepresentativeStock');
    const hint = $('tradeStockHint');
    const params = new URLSearchParams({ grain: item.grain, grain_key: item.grain_key });
    clearTimeout(stockSearch.timer);
    stockSearch.seq += 1;
    stockSearch.items = [];
    input.value = '';
    input.dataset.stockCode = '';
    input.dataset.stockName = '';
    clearButton.hidden = true;
    hideStockSuggestions();
    hint.textContent = '대표종목 매핑 조회 중…';
    try {
      const mapResponse = await fetch(`/indicators/trade/representative-stock?${params}`);
      const mapping = (await responseJson(mapResponse)).item;
      if (seq !== representativeSeq) return;
      if (!mapping) {
        hint.textContent = '대표종목을 검색해 선택하면 업종별로 저장됩니다.';
        drawChart(item);
        return;
      }

      input.value = `${mapping.stock_name} (${mapping.stock_code})`;
      input.dataset.stockCode = mapping.stock_code;
      input.dataset.stockName = mapping.stock_name;
      clearButton.hidden = false;
      hint.textContent = `${mapping.stock_name} (${mapping.stock_code}) 주가 조회 중…`;
      drawChart(item);

      const priceResponse = await fetch(
        `/indicators/trade/stock-monthly?stock_code=${encodeURIComponent(mapping.stock_code)}&bars=36`
      );
      const priceData = await responseJson(priceResponse);
      if (seq !== representativeSeq) return;
      if (!Array.isArray(priceData.bars) || !priceData.bars.length) {
        throw new Error('월봉 주가 데이터가 없습니다.');
      }
      drawChart(item, priceData.bars);
      hint.textContent = `${mapping.stock_name} (${mapping.stock_code}) · 월봉 종가 · 오른쪽 축 (원)`;
    } catch (error) {
      if (seq !== representativeSeq) return;
      drawChart(item);
      hint.textContent = `대표종목 주가 조회 실패: ${error.message || error}`;
    }
  }

  async function chooseRepresentativeStock(stock) {
    if (!selectedItem) return;
    hideStockSuggestions();
    const input = $('tradeStockSearch');
    const hint = $('tradeStockHint');
    const seq = representativeSeq;
    input.value = `${stock.name} (${stock.code})`;
    hint.textContent = '대표종목 매핑 저장 중…';
    try {
      const response = await fetch('/indicators/trade/representative-stock', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          grain: selectedItem.grain,
          grain_key: selectedItem.grain_key,
          stock_code: stock.code,
          stock_name: stock.name,
        }),
      });
      await responseJson(response);
      if (seq !== representativeSeq) return;
      await loadRepresentativeStock(selectedItem);
    } catch (error) {
      if (seq !== representativeSeq) return;
      hint.textContent = `대표종목 저장 실패: ${error.message || error}`;
    }
  }

  async function clearRepresentativeStock() {
    if (!selectedItem) return;
    const hint = $('tradeStockHint');
    const seq = representativeSeq;
    const params = new URLSearchParams({
      grain: selectedItem.grain,
      grain_key: selectedItem.grain_key,
    });
    hint.textContent = '대표종목 매핑 해제 중…';
    try {
      const response = await fetch(`/indicators/trade/representative-stock?${params}`, { method: 'DELETE' });
      await responseJson(response);
      if (seq !== representativeSeq) return;
      await loadRepresentativeStock(selectedItem);
    } catch (error) {
      if (seq !== representativeSeq) return;
      hint.textContent = `대표종목 매핑 해제 실패: ${error.message || error}`;
    }
  }

  function esc(s) {
    return String(s ?? '').replace(/[&<>"']/g, (c) => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    }[c]));
  }

  function setGrain(next) {
    grain = next;
    document.querySelectorAll('.ind-grain-btn').forEach((btn) => {
      btn.classList.toggle('active', btn.getAttribute('data-grain') === grain);
    });
    load();
  }

  async function load() {
    selectedItem = null;
    representativeSeq += 1;
    clearTimeout(stockSearch.timer);
    stockSearch.seq += 1;
    $('tradeStockSearch').value = '';
    $('tradeStockSearch').dataset.stockCode = '';
    $('tradeStockSearch').dataset.stockName = '';
    $('btnClearRepresentativeStock').hidden = true;
    $('tradeStockHint').textContent = '업종 행을 선택해 대표종목을 연결하세요.';
    $('tradeHint').textContent = '조회 중…';
    try {
      const r = await fetch(`/indicators/trade/latest?grain=${encodeURIComponent(grain)}&limit_tags=${grain === 'hs6' || grain === 'hs10' ? 300 : 80}`);
      const d = await r.json();
      if (!d.success) throw new Error(d.detail || 'fail');
      cache = d.items || [];
      $('latestPeriod').textContent = d.latest_period || '—';
      $('tradeHint').textContent = `${GRAIN_HINT[grain] || ''} · ${cache.length}건`;
      renderTable(cache, d.latest_period);
    } catch (e) {
      $('tradeHint').textContent = '조회 실패';
      $('tradeTableBody').innerHTML = `<div class="ind-empty">오류: ${esc(e.message || e)}</div>`;
    }
  }

  document.querySelectorAll('.ind-grain-btn').forEach((btn) => {
    btn.addEventListener('click', () => setGrain(btn.getAttribute('data-grain')));
  });
  $('tradeStockSearch').addEventListener('input', searchStocks);
  $('tradeStockSearch').addEventListener('keydown', (event) => {
    if (event.key === 'Escape') {
      hideStockSuggestions();
      return;
    }
    if (!stockSearch.items.length || !['ArrowDown', 'ArrowUp', 'Enter'].includes(event.key)) return;
    event.preventDefault();
    if (event.key === 'ArrowDown') {
      stockSearch.active = (stockSearch.active + 1) % stockSearch.items.length;
      renderStockSuggestions();
    } else if (event.key === 'ArrowUp') {
      stockSearch.active = (stockSearch.active - 1 + stockSearch.items.length) % stockSearch.items.length;
      renderStockSuggestions();
    } else {
      chooseRepresentativeStock(stockSearch.items[stockSearch.active]);
    }
  });
  $('tradeStockSearch').addEventListener('blur', () => setTimeout(hideStockSuggestions, 120));
  $('tradeStockSuggestions').addEventListener('mousedown', (event) => {
    event.preventDefault();
    const option = event.target.closest('[data-stock-index]');
    if (option) chooseRepresentativeStock(stockSearch.items[Number(option.dataset.stockIndex)]);
  });
  $('btnClearRepresentativeStock').addEventListener('click', clearRepresentativeStock);
  $('btnRefresh')?.addEventListener('click', load);
  load();
})();
