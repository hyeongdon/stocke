'use strict';

const $ = (id) => document.getElementById(id);
const DEFAULT_CODE = '005930';
const FAVORITES_KEY = 'analysisFavorites';
const FAV_FOLDERS_KEY = 'analysisFavoriteFolders';
const FAV_OPEN_KEY = 'analysisFavGroupOpen';
const UNCATEGORIZED_ID = 0;
const INTERVAL_BARS = {
  '5M': 78,
  '15M': 78,
  '1D': 504,   // 약 2년
  '1W': 260,   // 약 5년
  '1MO': 120,  // 약 10년
};
/** 방금 본 종목×간격 차트 페이로드 (메모리).
 *  FRESH 이내면 네트워크 없이 캐시만 사용(키움 대기열 안 막음).
 *  FRESH~TTL 은 캐시로 즉시 그리고, 백그라운드 갱신은 한 번만.
 */
const CHART_CACHE_FRESH_MS = 90 * 1000;
const CHART_CACHE_TTL_MS = 5 * 60 * 1000;
const CHART_CACHE_MAX = 40;
const chartPayloadCache = new Map();
const chartRevalidateInflight = new Set();

function chartCacheKey(code, interval) {
  return `${normalizeStockCode(code)}|${String(interval || '1D').toUpperCase()}`;
}

function getCachedChartEntry(code, interval) {
  const key = chartCacheKey(code, interval);
  const hit = chartPayloadCache.get(key);
  if (!hit) return null;
  const age = Date.now() - hit.at;
  if (age > CHART_CACHE_TTL_MS) {
    chartPayloadCache.delete(key);
    return null;
  }
  return { key, age, payload: hit.payload };
}

function setCachedChartPayload(code, interval, payload) {
  if (!payload || !payload.bars) return;
  const key = chartCacheKey(code, interval);
  if (chartPayloadCache.has(key)) chartPayloadCache.delete(key);
  chartPayloadCache.set(key, { at: Date.now(), payload });
  while (chartPayloadCache.size > CHART_CACHE_MAX) {
    const oldest = chartPayloadCache.keys().next().value;
    chartPayloadCache.delete(oldest);
  }
}
const MA_COLORS = {
  ma5: '#ef4444',   /* 빨강 */
  ma20: '#eab308',  /* 노랑(골드) */
  ma60: '#2563eb',  /* 파랑 — 20선·Williams %R과 구분 */
  ma120: '#a855f7', /* 보라 */
};
const MA_WIDTHS = {
  ma5: 2,
  ma20: 3,
  ma60: 3,
  ma120: 1,
};
const RSI_PERIOD = 14;
const RSI_COLOR = '#f472b6';
const MACD_FAST = 12;
const MACD_SLOW = 26;
const MACD_SIGNAL = 9;
const MACD_COLOR = '#38bdf8';
const MACD_SIGNAL_COLOR = '#f59e0b';
const WR_PERIOD = 14;
const WR_SIGNAL = 9;
const WR_COLOR = '#a78bfa';
const WR_SIGNAL_COLOR = '#f59e0b';
const SIGNAL_MARKERS = {
  RSI_OS: { text: 'RSI', color: '#ef4444' },
  WR_BUY: { text: 'W', color: '#e5e7eb' },
};

function signalMarkerColor(type) {
  if (type === 'WR_BUY' && document.documentElement.classList.contains('mode-real')) {
    return '#000000';
  }
  const meta = SIGNAL_MARKERS[type];
  return meta ? meta.color : '#e5e7eb';
}

const PANELS_KEY = 'chartOrderbookPanels';
const MAX_PANELS = 4;
const LAYOUTS = [1, 2, 4];

const state = {
  panels: [],
  activeIdx: 0,
  layout: 1,
  favorites: [],
  folders: [],
  favFilter: '',
  favOpen: true,
  favPanelOpen: true,
  groupOpen: {},
  activeFolderId: null,
  autoTimer: null,
};

const MOBILE_FAV_MQ = window.matchMedia('(max-width: 960px)');
function isMobileFavLayout() {
  return MOBILE_FAV_MQ.matches;
}

const suggest = {
  items: [],
  active: -1,
  seq: 0,
  timer: null,
};

let toastTimer = null;

function esc(s) {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function normalizeStockCode(value) {
  const raw = String(value == null ? '' : value).trim().replace(/^A/i, '');
  return /^\d{1,6}$/.test(raw) ? raw.padStart(6, '0') : '';
}

function toast(msg, isErr) {
  const el = $('toast');
  if (!el) return;
  el.textContent = msg;
  el.classList.toggle('err', !!isErr);
  el.classList.add('show');
  if (toastTimer) clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove('show'), 2800);
}

function fmtWon(n) {
  const v = Number(n);
  if (!Number.isFinite(v)) return '-';
  return Math.round(v).toLocaleString('ko-KR');
}

function fmtQty(n) {
  const v = Number(n);
  if (!Number.isFinite(v)) return '-';
  return Math.round(v).toLocaleString('ko-KR');
}

function fmtRate(n) {
  const v = Number(n);
  if (!Number.isFinite(v)) return '-';
  const sign = v > 0 ? '+' : '';
  return `${sign}${v.toFixed(2)}%`;
}

function cssVar(name, fallback) {
  const v = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  return v || fallback;
}

function chartTheme() {
  // 국내 시세 관례: 상승=빨강, 하락=파랑 (기본적분석 차트와 동일)
  return {
    bg: cssVar('--card', '#131720'),
    text: cssVar('--muted', '#7a8496'),
    grid: cssVar('--border', '#252b38'),
    up: '#ef4444',
    down: '#3b82f6',
  };
}

async function fetchJSON(url, opts) {
  const res = await fetch(url, Object.assign({
    credentials: 'same-origin',
    headers: { Accept: 'application/json' },
  }, opts || {}));
  let body = null;
  try {
    body = await res.json();
  } catch (_) {
    body = null;
  }
  if (!res.ok) {
    const detail = body && body.detail;
    const msg = Array.isArray(detail)
      ? detail.map((d) => d.msg || d).join(', ')
      : (detail || (body && body.message) || `HTTP ${res.status}`);
    const err = new Error(String(msg));
    err.status = res.status;
    err.detail = detail;
    throw err;
  }
  return body;
}

function isIntraday(interval) {
  return interval === '5M' || interval === '15M';
}

/** 키움 timestamp → Lightweight Charts time */
function toChartTime(ts, interval) {
  const raw = String(ts || '').replace('T', ' ').trim();
  const m = raw.match(/^(\d{4})-(\d{2})-(\d{2})(?:[ ](\d{2}):(\d{2})(?::(\d{2}))?)?/);
  if (!m) return null;
  const y = +m[1];
  const mo = +m[2];
  const d = +m[3];
  if (!isIntraday(interval)) {
    return `${m[1]}-${m[2]}-${m[3]}`;
  }
  const h = +(m[4] || 0);
  const mi = +(m[5] || 0);
  const se = +(m[6] || 0);
  // KST 벽시계를 UTC timestamp로 취급 → 축에 09:00~15:30 그대로 표시
  return Math.floor(Date.UTC(y, mo - 1, d, h, mi, se) / 1000);
}

/** Wilder RSI — 서버 지표와 동일 계열. 분봉 등 rsi 미포함 시 클라이언트 보정. */
function wilderRsiSeries(closes, period = RSI_PERIOD) {
  const n = closes.length;
  const out = new Array(n).fill(null);
  if (n <= period) return out;
  let gain = 0;
  let loss = 0;
  for (let i = 1; i <= period; i += 1) {
    const d = closes[i] - closes[i - 1];
    if (d >= 0) gain += d;
    else loss -= d;
  }
  let avgGain = gain / period;
  let avgLoss = loss / period;
  out[period] = avgLoss === 0 ? 100 : 100 - 100 / (1 + avgGain / avgLoss);
  for (let i = period + 1; i < n; i += 1) {
    const d = closes[i] - closes[i - 1];
    const g = d > 0 ? d : 0;
    const l = d < 0 ? -d : 0;
    avgGain = (avgGain * (period - 1) + g) / period;
    avgLoss = (avgLoss * (period - 1) + l) / period;
    out[i] = avgLoss === 0 ? 100 : 100 - 100 / (1 + avgGain / avgLoss);
  }
  return out;
}

/** EMA — null 구간은 건너뛰고 첫 period개 SMA로 시드 */
function emaSeries(values, period) {
  const out = new Array(values.length).fill(null);
  const k = 2 / (period + 1);
  let seed = [];
  let prev = null;
  for (let i = 0; i < values.length; i += 1) {
    const v = values[i];
    if (v == null) continue;
    if (prev == null) {
      seed.push(v);
      if (seed.length === period) {
        prev = seed.reduce((a, b) => a + b, 0) / period;
        out[i] = prev;
        seed = [];
      }
      continue;
    }
    prev = v * k + prev * (1 - k);
    out[i] = prev;
  }
  return out;
}

function smaSeries(values, period) {
  const out = new Array(values.length).fill(null);
  for (let i = period - 1; i < values.length; i += 1) {
    let sum = 0;
    let ok = true;
    for (let j = i - period + 1; j <= i; j += 1) {
      if (values[j] == null) { ok = false; break; }
      sum += values[j];
    }
    if (ok) out[i] = sum / period;
  }
  return out;
}

function macdSeries(closes) {
  const fast = emaSeries(closes, MACD_FAST);
  const slow = emaSeries(closes, MACD_SLOW);
  const macd = closes.map((_, i) => (fast[i] != null && slow[i] != null ? fast[i] - slow[i] : null));
  const signal = emaSeries(macd, MACD_SIGNAL);
  const hist = macd.map((m, i) => (m != null && signal[i] != null ? m - signal[i] : null));
  return { macd, signal, hist };
}

/** Williams %R (-100~0) + SMA 시그널 */
function williamsRSeries(highs, lows, closes, period = WR_PERIOD) {
  const wr = new Array(closes.length).fill(null);
  for (let i = period - 1; i < closes.length; i += 1) {
    let hh = -Infinity;
    let ll = Infinity;
    for (let j = i - period + 1; j <= i; j += 1) {
      if (highs[j] > hh) hh = highs[j];
      if (lows[j] < ll) ll = lows[j];
    }
    wr[i] = hh === ll ? -50 : ((hh - closes[i]) / (hh - ll)) * -100;
  }
  return { wr, signal: smaSeries(wr, WR_SIGNAL) };
}

function toPoints(values, times, digits = 2) {
  const f = 10 ** digits;
  const pts = [];
  values.forEach((v, i) => {
    if (v != null && Number.isFinite(v)) pts.push({ time: times[i], value: Math.round(v * f) / f });
  });
  return pts;
}

function barsToSeries(bars, interval) {
  const candles = [];
  const volumes = [];
  const maMaps = { ma5: [], ma20: [], ma60: [], ma120: [] };
  const rsiPoints = [];
  const closes = [];
  const highs = [];
  const lows = [];
  const times = [];
  let prevTime = null;

  for (const b of bars || []) {
    const time = toChartTime(b.timestamp, interval);
    if (time == null) continue;
    // Lightweight Charts는 시간이 오름차순·중복 없어야 함
    if (prevTime != null && time <= prevTime) continue;
    prevTime = time;

    const close = Number(b.close);
    if (!Number.isFinite(close) || close <= 0) continue;
    // low/high/open 결측·0 이 그대로 들어가면 가격축이 0~고점까지 벌어져 캔들이 위쪽에 납작해짐
    let open = Number(b.open);
    let high = Number(b.high);
    let low = Number(b.low);
    if (!Number.isFinite(open) || open <= 0) open = close;
    if (!Number.isFinite(high) || high <= 0) high = Math.max(open, close);
    if (!Number.isFinite(low) || low <= 0) low = Math.min(open, close);
    high = Math.max(high, open, close, low);
    low = Math.min(low, open, close, high);

    candles.push({ time, open, high, low, close });
    closes.push(close);
    highs.push(high);
    lows.push(low);
    times.push(time);
    const vol = Number(b.volume) || 0;
    volumes.push({
      time,
      value: vol,
      color: close >= open ? 'rgba(239, 68, 68, 0.42)' : 'rgba(59, 130, 246, 0.42)',
    });

    Object.keys(maMaps).forEach((key) => {
      const v = b[key];
      if (v != null && Number.isFinite(Number(v)) && Number(v) > 0) {
        maMaps[key].push({ time, value: Number(v) });
      }
    });

    if (b.rsi != null && Number.isFinite(Number(b.rsi))) {
      rsiPoints.push({ time, value: Number(b.rsi) });
    }
  }

  // API에 이평이 없으면(분봉 등) 클라이언트에서 계산
  Object.keys(maMaps).forEach((key) => {
    if (maMaps[key].length >= Math.floor(candles.length * 0.5)) return;
    maMaps[key] = toPoints(smaSeries(closes, Number(key.slice(2))), times);
  });

  // API에 rsi가 없으면(분봉 등) 클라이언트에서 계산
  let rsiSeries = rsiPoints;
  if (rsiSeries.length < Math.max(8, Math.floor(candles.length * 0.5))) {
    const computed = wilderRsiSeries(closes, RSI_PERIOD);
    rsiSeries = [];
    computed.forEach((v, i) => {
      if (v != null && Number.isFinite(v)) rsiSeries.push({ time: times[i], value: Math.round(v * 100) / 100 });
    });
  }
  const m = macdSeries(closes);
  const macd = {
    macd: toPoints(m.macd, times),
    signal: toPoints(m.signal, times),
    hist: toPoints(m.hist, times).map((p) => ({
      ...p,
      color: p.value >= 0 ? 'rgba(239, 68, 68, 0.55)' : 'rgba(59, 130, 246, 0.55)',
    })),
  };
  const w = williamsRSeries(highs, lows, closes);
  const wr = { wr: toPoints(w.wr, times), signal: toPoints(w.signal, times) };
  return { candles, volumes, maMaps, rsiSeries, macd, wr };
}

function panelTemplate(idx) {
  return `
  <section class="cob-quote-bar" aria-live="polite">
    <div class="cob-quote-main">
      <div class="cob-name-block">
        <span class="cob-panel-no" aria-hidden="true">${idx + 1}</span>
        <span class="cob-name" data-role="name">종목을 선택하세요</span>
        <span class="cob-code" data-role="code"></span>
        <button type="button" class="btn sm cob-fav-star" data-role="favStar" title="즐겨찾기 추가" aria-pressed="false" hidden>☆</button>
      </div>
      <div class="cob-price-block">
        <span class="cob-price" data-role="price">-</span>
        <span class="cob-change" data-role="change">-</span>
      </div>
    </div>
    <div class="cob-quote-meta">
      <span>거래량 <b data-role="volume">-</b></span>
      <span class="hint" data-role="chartHint"></span>
      <button type="button" class="btn sm cob-ob-panel-toggle" data-role="orderbookToggle" title="호가창 표시" aria-pressed="false">호가</button>
      <button type="button" class="btn sm cob-daily-panel-toggle" data-role="dailyToggle" title="일별 시세 표시" aria-pressed="false">시세</button>
      <button type="button" class="btn sm cob-split-toggle" data-role="splitToggle" title="매수사다리 시나리오" aria-pressed="false">매수시나리오</button>
      <button type="button" class="btn sm cob-sell-toggle" data-role="sellToggle" title="매도사다리 시나리오 (가격·이동평균선)" aria-pressed="false">매도시나리오</button>
      <button type="button" class="btn sm cob-panel-clear" data-role="clear" title="이 칸 비우기">×</button>
    </div>
  </section>
  <div class="cob-layout">
    <section class="card cob-chart-card">
      <div class="card-body cob-chart-body">
        <div class="cob-chart-stack">
          <div data-role="ohlcLegend" class="cob-ohlc-legend" hidden></div>
          <div data-role="chartHost" class="cob-chart-host" role="img" aria-label="종목 차트"></div>
          <div data-role="rsiPane" class="cob-rsi-pane">
            <div class="cob-rsi-label">RSI(14) <b data-role="rsiLatest">-</b></div>
            <div data-role="rsiHost" class="cob-rsi-host" role="img" aria-label="RSI 차트"></div>
          </div>
          <div data-role="macdPane" class="cob-rsi-pane" hidden>
            <div class="cob-rsi-label">MACD(12,26,9) <b data-role="macdLatest" class="cob-macd">-</b> 시그널 <b data-role="macdSignalLatest" class="cob-sig">-</b></div>
            <div data-role="macdHost" class="cob-rsi-host" role="img" aria-label="MACD 차트"></div>
          </div>
          <div data-role="wrPane" class="cob-rsi-pane" hidden>
            <div class="cob-rsi-label">Williams %R(14) <b data-role="wrLatest" class="cob-wr">-</b> 시그널(9) <b data-role="wrSignalLatest" class="cob-sig">-</b></div>
            <div data-role="wrHost" class="cob-rsi-host" role="img" aria-label="Williams %R 차트"></div>
          </div>
        </div>
        <div data-role="chartEmpty" class="cob-empty">검색 또는 즐겨찾기에서 종목을 선택하세요</div>
        <div data-role="chartStatus" class="cob-status" hidden></div>
      </div>
    </section>
  </div>
  <div class="cob-market-row" data-role="marketRow" hidden>
    <aside class="card cob-orderbook-card" data-role="orderbookCard" hidden>
      <div class="card-head cob-ob-head">
        <h3>호가 <span class="hint" data-role="obHint">10호가</span></h3>
      </div>
      <div class="cob-ob-totals" data-role="obTotals" hidden>
        <span>매도량 <b data-role="askTotal">-</b></span>
        <span>매수량 <b data-role="bidTotal">-</b></span>
      </div>
      <div class="card-body cob-orderbook-body" data-role="orderbookBody">
        <div class="cob-empty sm">조회 후 표시됩니다</div>
      </div>
    </aside>
    <section class="card cob-daily-card" data-role="dailyCard" hidden>
      <div class="card-head cob-daily-head">
        <h3>시세</h3>
        <div class="cob-daily-tabs" role="tablist" aria-label="시세 구분">
          <button type="button" class="cob-daily-tab active" data-role="dailyTabDaily" aria-selected="true">일별</button>
        </div>
      </div>
      <div class="card-body cob-daily-body" data-role="dailyBody">
        <div class="cob-empty sm">조회 후 표시됩니다</div>
      </div>
    </section>
  </div>
  <section class="card cob-split-card" data-role="splitCard" hidden></section>
  <section class="card cob-split-card cob-sell-card" data-role="sellCard" hidden></section>`;
}

class Panel {
  constructor(idx, root) {
    this.idx = idx;
    this.root = root;
    this.code = '';
    this.name = '';
    this.interval = '1D';
    this.loading = false;
    this.loadSeq = 0;
    this.loadedKey = '';
    this.chart = null;
    this.rsiChart = null;
    this.macdChart = null;
    this.wrChart = null;
    this.candleSeries = null;
    this.overlaySeries = null;
    this.volumeSeries = null;
    this.rsiSeries = null;
    this.macdSeries = null;
    this.macdSignalSeries = null;
    this.macdHistSeries = null;
    this.wrSeries = null;
    this.wrSignalSeries = null;
    this.maSeries = {};
    this.lastBars = [];
    this.dailyBars = [];
    this.resizeObs = null;
    this.syncingRange = false;
    this.obCentered = false;
    this.showOrderbook = false;
    this.showDailyQuotes = false;
    this.lastSnap = null;
    this.prevClose = null;
    this.split = null;
    this.sell = null;
    this.vpCanvas = null;
    this.vpDrawn = false;
    this.vpRaf = null;
    this.lastPayload = null;
    this.padSeries = [];
    this.hoverIdx = null;
    this.syncingCrosshair = false;
  }

  /** 사다리 가격선용 — 오토스케일에 영향 주지 않음 */
  priceLineSeries() {
    return this.overlaySeries || this.candleSeries;
  }

  el(role) {
    return this.root.querySelector(`[data-role="${role}"]`);
  }

  isVisible() {
    return !this.root.hidden;
  }

  destroyChart() {
    if (this.resizeObs) {
      this.resizeObs.disconnect();
      this.resizeObs = null;
    }
    this.allCharts().forEach((c) => {
      try { c.remove(); } catch (_) { /* ignore */ }
    });
    if (this.vpCanvas) this.vpCanvas.remove();
    this.vpCanvas = null;
    this.vpDrawn = false;
    if (this.vpRaf) {
      cancelAnimationFrame(this.vpRaf);
      this.vpRaf = null;
    }
    this.chart = null;
    this.rsiChart = null;
    this.macdChart = null;
    this.wrChart = null;
    this.candleSeries = null;
    this.overlaySeries = null;
    this.volumeSeries = null;
    this.rsiSeries = null;
    this.macdSeries = null;
    this.macdSignalSeries = null;
    this.macdHistSeries = null;
    this.wrSeries = null;
    this.wrSignalSeries = null;
    this.maSeries = {};
    this.padSeries = [];
    this.lastPayload = null;
    this.hoverIdx = null;
    this.showHoverValues(null);
    if (this.split) this.split.onChartDestroyed();
    if (this.sell) this.sell.onChartDestroyed();
  }

  allCharts() {
    return [this.chart, this.rsiChart, this.macdChart, this.wrChart].filter(Boolean);
  }

  clearChartData(message) {
    this.lastBars = [];
    this.hoverIdx = null;
    this.showHoverValues(null);
    [
      this.candleSeries, this.volumeSeries, this.rsiSeries,
      this.macdSeries, this.macdSignalSeries, this.macdHistSeries,
      this.wrSeries, this.wrSignalSeries,
      ...Object.values(this.maSeries),
      ...(this.padSeries || []),
    ].forEach((s) => {
      if (s) s.setData([]);
    });
    this.scheduleVolumeProfile();
    ['rsiLatest', 'macdLatest', 'macdSignalLatest', 'wrLatest', 'wrSignalLatest'].forEach((r) => {
      const el = this.el(r);
      if (el) el.textContent = '-';
    });
    const hint = this.el('chartHint');
    if (hint) hint.textContent = '';
    const empty = this.el('chartEmpty');
    if (empty) {
      empty.hidden = !message;
      empty.textContent = message || '';
    }
  }

  chartHostFor(chart) {
    if (!chart) return null;
    if (chart === this.chart) return this.el('chartHost');
    if (chart === this.rsiChart) return this.el('rsiHost');
    if (chart === this.macdChart) return this.el('macdHost');
    if (chart === this.wrChart) return this.el('wrHost');
    return null;
  }

  /** 숨김·0높이 보조차트는 time scale 동기화에서 제외 (MACD 토글 시 메인 구간이 깨지는 원인) */
  isChartLive(chart) {
    const host = this.chartHostFor(chart);
    if (!host) return false;
    if (chart !== this.chart) {
      const pane = host.closest('.cob-rsi-pane');
      if (pane && pane.hidden) return false;
    }
    const { width, height } = host.getBoundingClientRect();
    return width > 2 && height > 2;
  }

  syncVisibleRange(source) {
    if (!source || this.syncingRange) return;
    if (!this.isChartLive(source)) return;
    this.syncingRange = true;
    try {
      const range = source.timeScale().getVisibleLogicalRange();
      if (
        range
        && Number.isFinite(range.from)
        && Number.isFinite(range.to)
        && range.to - range.from >= 1
      ) {
        this.allCharts().forEach((c) => {
          if (c === source || !this.isChartLive(c)) return;
          try { c.timeScale().setVisibleLogicalRange(range); } catch (_) { /* ignore */ }
        });
      }
    } catch (_) { /* ignore */ }
    this.syncingRange = false;
  }

  /** 표시 봉 기준 유효 가격 범위 (0·결측 제외) */
  barPriceRange() {
    const bars = this.lastBars || [];
    let lo = Infinity;
    let hi = -Infinity;
    bars.forEach((b) => {
      const l = Number(b.low);
      const h = Number(b.high);
      const c = Number(b.close);
      if (l > 0 && l < lo) lo = l;
      if (h > 0 && h > hi) hi = h;
      if (c > 0) {
        if (c < lo) lo = c;
        if (c > hi) hi = c;
      }
    });
    if (!(lo < hi) || !Number.isFinite(lo)) return null;
    return { lo, hi };
  }

  /** 메인 차트 기준으로 보조지표 구간을 맞추고, 깨진 줌이면 fitContent */
  realignTimeScale() {
    if (!this.chart) return;
    try {
      const range = this.chart.timeScale().getVisibleLogicalRange();
      const n = (this.lastBars && this.lastBars.length) || 0;
      const broken = !range
        || !Number.isFinite(range.from)
        || !Number.isFinite(range.to)
        || range.to - range.from < Math.min(10, Math.max(1, n * 0.2))
        || (n > 0 && (range.from > n + 5 || range.from < -n));
      if (broken && n > 0) this.chart.timeScale().fitContent();
    } catch (_) { /* ignore */ }
    try {
      this.chart.priceScale('right').applyOptions({ autoScale: true });
    } catch (_) { /* ignore */ }
    this.syncVisibleRange(this.chart);
  }

  syncPriceScaleWidth() {
    const charts = this.allCharts().filter((c) => this.isChartLive(c));
    if (!charts.length) return;
    charts.forEach((c) => c.applyOptions({ rightPriceScale: { minimumWidth: 0 } }));
    const w = Math.max(...charts.map((c) => {
      try { return c.priceScale('right').width(); } catch (_) { return 0; }
    }));
    if (w > 0) charts.forEach((c) => c.applyOptions({ rightPriceScale: { minimumWidth: w } }));
  }

  resizeCharts() {
    [
      [this.chart, 'chartHost'],
      [this.rsiChart, 'rsiHost'],
      [this.macdChart, 'macdHost'],
      [this.wrChart, 'wrHost'],
    ].forEach(([c, role]) => {
      const el = this.el(role);
      if (!c || !el) return;
      const { width, height } = el.getBoundingClientRect();
      if (width > 0 && height > 0) c.applyOptions({ width: Math.floor(width), height: Math.floor(height) });
    });
    this.syncPriceScaleWidth();
    this.scheduleVolumeProfile();
  }

  isVolumeProfileOn() {
    return !!$('togVp')?.checked;
  }

  clearVolumeProfileCanvas() {
    if (!this.vpDrawn) return;
    const canvas = this.vpCanvas;
    if (!canvas) {
      this.vpDrawn = false;
      return;
    }
    const ctx = canvas.getContext('2d');
    if (ctx) {
      ctx.setTransform(1, 0, 0, 1, 0, 0);
      ctx.clearRect(0, 0, canvas.width, canvas.height);
    }
    this.vpDrawn = false;
  }

  scheduleVolumeProfile() {
    // 꺼져 있으면 줌/리사이즈 경로에서도 누적·좌표 계산을 하지 않음
    if (!this.isVolumeProfileOn()) {
      if (this.vpRaf) {
        cancelAnimationFrame(this.vpRaf);
        this.vpRaf = null;
      }
      this.clearVolumeProfileCanvas();
      return;
    }
    if (this.vpRaf) return;
    this.vpRaf = requestAnimationFrame(() => {
      this.vpRaf = null;
      this.drawVolumeProfile();
    });
  }

  /** 매물대: 보이는 구간의 봉 거래량을 고가~저가에 균등 분배해 가격대별로 누적 */
  drawVolumeProfile() {
    const canvas = this.vpCanvas;
    const host = this.el('chartHost');
    if (!canvas || !host || !this.chart || !this.candleSeries) return;
    if (!this.isVolumeProfileOn()) {
      this.clearVolumeProfileCanvas();
      return;
    }
    const bars = this.lastBars || [];
    if (!bars.length) {
      this.clearVolumeProfileCanvas();
      return;
    }
    const { width, height } = host.getBoundingClientRect();
    const dpr = window.devicePixelRatio || 1;
    canvas.width = Math.max(1, Math.floor(width * dpr));
    canvas.height = Math.max(1, Math.floor(height * dpr));
    canvas.style.width = `${width}px`;
    canvas.style.height = `${height}px`;
    const ctx = canvas.getContext('2d');
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, width, height);

    let from = 0;
    let to = bars.length - 1;
    const range = this.chart.timeScale().getVisibleLogicalRange();
    if (range) {
      from = Math.max(0, Math.floor(range.from));
      to = Math.min(bars.length - 1, Math.ceil(range.to));
    }
    let lo = Infinity;
    let hi = -Infinity;
    for (let i = from; i <= to; i += 1) {
      const l = Number(bars[i].low) || Number(bars[i].close);
      const h = Number(bars[i].high) || Number(bars[i].close);
      if (l > 0 && l < lo) lo = l;
      if (h > hi) hi = h;
    }
    if (!(hi > lo)) {
      this.vpDrawn = false;
      return;
    }

    const n = 24;
    const step = (hi - lo) / n;
    const up = new Array(n).fill(0);
    const down = new Array(n).fill(0);
    for (let i = from; i <= to; i += 1) {
      const b = bars[i];
      const vol = Number(b.volume) || 0;
      if (vol <= 0) continue;
      const close = Number(b.close);
      const l = Number(b.low) || close;
      const h = Number(b.high) || close;
      const target = close >= Number(b.open) ? up : down;
      const i0 = Math.min(n - 1, Math.max(0, Math.floor((l - lo) / step)));
      const i1 = Math.min(n - 1, Math.max(0, Math.floor((h - lo) / step)));
      const share = vol / (i1 - i0 + 1);
      for (let k = i0; k <= i1; k += 1) target[k] += share;
    }
    const totals = up.map((v, k) => v + down[k]);
    const max = Math.max(...totals);
    if (!(max > 0)) {
      this.vpDrawn = false;
      return;
    }
    const poc = totals.indexOf(max);

    let plotW = width;
    try { plotW = width - this.chart.priceScale('right').width(); } catch (_) { /* ignore */ }
    const maxW = plotW * 0.28;
    for (let k = 0; k < n; k += 1) {
      if (!totals[k]) continue;
      const yTop = this.candleSeries.priceToCoordinate(lo + step * (k + 1));
      const yBot = this.candleSeries.priceToCoordinate(lo + step * k);
      if (yTop == null || yBot == null) continue;
      const y = Math.min(yTop, yBot) + 1;
      const h = Math.max(1, Math.abs(yBot - yTop) - 2);
      const wUp = (up[k] / max) * maxW;
      const wDown = (down[k] / max) * maxW;
      const alpha = k === poc ? 0.55 : 0.28;
      ctx.fillStyle = `rgba(239, 68, 68, ${alpha})`;
      ctx.fillRect(0, y, wUp, h);
      ctx.fillStyle = `rgba(59, 130, 246, ${alpha})`;
      ctx.fillRect(wUp, y, wDown, h);
      if (k === poc) {
        ctx.strokeStyle = 'rgba(250, 204, 21, 0.8)';
        ctx.lineWidth = 1;
        ctx.strokeRect(0.5, y + 0.5, wUp + wDown, h - 1);
      }
    }
    this.vpDrawn = true;
  }

  isOscEnabled(togId) {
    return !$(togId) || $(togId).checked;
  }

  chartSharedOpts() {
    const theme = chartTheme();
    return {
      layout: {
        background: { type: 'solid', color: theme.bg },
        textColor: theme.text,
      },
      grid: {
        vertLines: { color: theme.grid },
        horzLines: { color: theme.grid },
      },
      crosshair: { mode: LightweightCharts.CrosshairMode.Normal },
      rightPriceScale: { borderColor: theme.grid },
      handleScroll: { vertTouchDrag: false },
    };
  }

  chartSubOpts() {
    const theme = chartTheme();
    const shared = this.chartSharedOpts();
    return {
      ...shared,
      layout: { ...shared.layout, attributionLogo: false },
      timeScale: {
        borderColor: theme.grid,
        timeVisible: isIntraday(this.interval),
        secondsVisible: false,
        visible: true,
      },
    };
  }

  addPadSeries(chart) {
    if (!chart) return;
    if (!this.padSeries) this.padSeries = [];
    this.padSeries.push(chart.addLineSeries({
      visible: false,
      priceLineVisible: false,
      lastValueVisible: false,
      crosshairMarkerVisible: false,
    }));
  }

  observeChartHost(el) {
    if (!el) return;
    if (!this.resizeObs) {
      this.resizeObs = new ResizeObserver(() => this.resizeCharts());
    }
    try { this.resizeObs.observe(el); } catch (_) { /* ignore */ }
  }

  bindTimeSync(chart) {
    if (!chart) return;
    chart.timeScale().subscribeVisibleLogicalRangeChange(() => this.syncVisibleRange(chart));
    chart.subscribeCrosshairMove((param) => this.onCrosshairMove(chart, param));
  }

  /** 봉 인덱스 기준 조회 테이블 — 모든 차트가 같은 time 축(pad 시리즈)을 공유하므로 logical == 인덱스 */
  buildHoverIndex(candles, volumes, maMaps, rsiSeries, macd, wr) {
    const byTime = (pts) => {
      const m = new Map();
      (pts || []).forEach((p) => m.set(p.time, p.value));
      return m;
    };
    const ma = {};
    Object.keys(maMaps || {}).forEach((k) => { ma[k] = byTime(maMaps[k]); });
    this.hoverIdx = {
      candles,
      volume: byTime(volumes),
      ma,
      rsi: byTime(rsiSeries),
      macd: byTime(macd.macd),
      macdSignal: byTime(macd.signal),
      wr: byTime(wr.wr),
      wrSignal: byTime(wr.signal),
    };
  }

  seriesForChart(chart) {
    if (chart === this.chart) return this.candleSeries;
    if (chart === this.rsiChart) return this.rsiSeries;
    if (chart === this.macdChart) return this.macdSeries;
    if (chart === this.wrChart) return this.wrSeries;
    return null;
  }

  valueForChart(chart, i) {
    const idx = this.hoverIdx;
    const c = idx.candles[i];
    if (chart === this.chart) return c.close;
    if (chart === this.rsiChart) return idx.rsi.get(c.time);
    if (chart === this.macdChart) return idx.macd.get(c.time);
    if (chart === this.wrChart) return idx.wr.get(c.time);
    return null;
  }

  onCrosshairMove(source, param) {
    if (this.syncingCrosshair) return;
    const idx = this.hoverIdx;
    const n = idx ? idx.candles.length : 0;
    const i = param && param.point && param.logical != null ? Math.round(param.logical) : -1;
    const inside = n > 0 && i >= 0 && i < n;
    this.syncingCrosshair = true;
    try {
      this.allCharts().forEach((c) => {
        if (c === source || !this.isChartLive(c)) return;
        try {
          const s = this.seriesForChart(c);
          const v = inside ? this.valueForChart(c, i) : null;
          if (inside && s && v != null) c.setCrosshairPosition(v, idx.candles[i].time, s);
          else c.clearCrosshairPosition();
        } catch (_) { /* ignore */ }
      });
    } finally {
      this.syncingCrosshair = false;
    }
    this.showHoverValues(inside ? i : null);
    if (inside) this.placeHoverLegend(source, param.point);
  }

  /** 툴팁을 커서 옆에 배치 — 차트 밖으로 나가면 반대편으로 뒤집음 */
  placeHoverLegend(source, point) {
    const legend = this.el('ohlcLegend');
    const host = this.chartHostFor(source);
    const stack = legend && legend.parentElement;
    if (!legend || !host || !stack || legend.hidden) return;
    const sr = stack.getBoundingClientRect();
    const hr = host.getBoundingClientRect();
    const x = hr.left - sr.left + point.x;
    const y = hr.top - sr.top + point.y;
    const gap = 16;
    const w = legend.offsetWidth;
    const h = legend.offsetHeight;
    let left = x + gap;
    if (left + w > sr.width - 4) left = x - gap - w;
    let top = y + gap;
    if (top + h > sr.height - 4) top = y - gap - h;
    legend.style.left = `${Math.max(4, left)}px`;
    legend.style.top = `${Math.max(4, top)}px`;
  }

  /** 마우스 위치 봉의 가격·지표 표시. i=null 이면 범례 숨기고 지표 라벨은 최신값 복원 */
  showHoverValues(i) {
    const legend = this.el('ohlcLegend');
    const idx = this.hoverIdx;
    const fix = (v, d) => (v != null && Number.isFinite(Number(v)) ? Number(v).toFixed(d) : '-');
    const setText = (role, v) => {
      const el = this.el(role);
      if (el) el.textContent = v;
    };
    if (i == null || !idx || !idx.candles[i]) {
      if (legend) legend.hidden = true;
      const last = idx && idx.candles.length ? idx.candles[idx.candles.length - 1].time : null;
      if (last == null) return;
      setText('rsiLatest', fix(idx.rsi.get(last), 1));
      setText('macdLatest', fix(idx.macd.get(last), 2));
      setText('macdSignalLatest', fix(idx.macdSignal.get(last), 2));
      setText('wrLatest', fix(idx.wr.get(last), 1));
      setText('wrSignalLatest', fix(idx.wrSignal.get(last), 1));
      return;
    }
    const c = idx.candles[i];
    const t = c.time;
    setText('rsiLatest', fix(idx.rsi.get(t), 1));
    setText('macdLatest', fix(idx.macd.get(t), 2));
    setText('macdSignalLatest', fix(idx.macdSignal.get(t), 2));
    setText('wrLatest', fix(idx.wr.get(t), 1));
    setText('wrSignalLatest', fix(idx.wrSignal.get(t), 1));
    if (!legend) return;

    const prev = i > 0 ? idx.candles[i - 1].close : null;
    const chg = prev ? ((c.close - prev) / prev) * 100 : null;
    const tone = (v) => (v == null || v === 0 ? '' : (v > 0 ? 'up' : 'down'));
    const px = (v) => `<b class="${tone(prev != null ? v - prev : null)}">${fmtQty(v)}</b>`;
    let dateTxt;
    if (typeof t === 'number') {
      const d = new Date(t * 1000);
      const p2 = (x) => String(x).padStart(2, '0');
      dateTxt = `${d.getUTCFullYear()}-${p2(d.getUTCMonth() + 1)}-${p2(d.getUTCDate())} ${p2(d.getUTCHours())}:${p2(d.getUTCMinutes())}`;
    } else {
      dateTxt = String(t);
    }
    const maParts = Object.keys(idx.ma)
      .filter((k) => document.querySelector(`.cob-ma input[data-ma="${k}"]:checked`))
      .map((k) => {
        const v = idx.ma[k].get(t);
        return v != null
          ? `<div class="cob-ohlc-row"><span style="color:${MA_COLORS[k]}">${k.toUpperCase()}</span><b>${fmtQty(v)}</b></div>`
          : '';
      })
      .filter(Boolean);
    const rsi = idx.rsi.get(t);
    const row = (label, val) => `<div class="cob-ohlc-row"><span>${label}</span><span>${val}</span></div>`;
    legend.innerHTML = `
      <div class="cob-ohlc-date">${esc(dateTxt)}</div>
      ${row('시가', px(c.open))}
      ${row('고가', px(c.high))}
      ${row('저가', px(c.low))}
      ${row('종가', `${px(c.close)}${chg != null ? ` <b class="${tone(chg)}">${fmtRate(chg)}</b>` : ''}`)}
      ${row('거래량', `<b>${fmtQty(idx.volume.get(t))}</b>`)}
      ${rsi != null ? row('RSI', `<b class="cob-ohlc-rsi">${fix(rsi, 1)}</b>`) : ''}
      ${maParts.join('')}`;
    legend.hidden = false;
  }

  ensureMainChart() {
    if (this.chart) return this.chart;
    const host = this.el('chartHost');
    if (!host) return null;
    if (typeof LightweightCharts === 'undefined') {
      this.setChartStatus('Lightweight Charts 로드 실패', true);
      return null;
    }

    const theme = chartTheme();
    const sharedOpts = this.chartSharedOpts();
    const wonFormat = { type: 'price', precision: 0, minMove: 1 };
    const chart = LightweightCharts.createChart(host, {
      ...sharedOpts,
      layout: { ...sharedOpts.layout, attributionLogo: true },
      timeScale: {
        borderColor: theme.grid,
        timeVisible: isIntraday(this.interval),
        secondsVisible: false,
      },
    });

    this.candleSeries = chart.addCandlestickSeries({
      upColor: theme.up,
      downColor: theme.down,
      borderUpColor: theme.up,
      borderDownColor: theme.down,
      wickUpColor: theme.up,
      wickDownColor: theme.down,
      priceFormat: wonFormat,
      priceLineVisible: false,
      autoscaleInfoProvider: (original) => {
        const dataRange = this.barPriceRange();
        const res = original();
        if (!dataRange) return res;
        if (!res || !res.priceRange) {
          return { priceRange: { minValue: dataRange.lo, maxValue: dataRange.hi } };
        }
        let minV = res.priceRange.minValue;
        let maxV = res.priceRange.maxValue;
        if (!(minV > 0) || minV < dataRange.lo * 0.5) minV = dataRange.lo;
        if (!(maxV > minV) || maxV > dataRange.hi * 1.5) maxV = dataRange.hi;
        return { priceRange: { minValue: minV, maxValue: maxV } };
      },
    });
    this.volumeSeries = chart.addHistogramSeries({
      priceFormat: { type: 'volume' },
      priceScaleId: '',
    });
    this.volumeSeries.priceScale().applyOptions({ scaleMargins: { top: 0.78, bottom: 0 } });
    chart.priceScale('right').applyOptions({
      scaleMargins: { top: 0.08, bottom: 0.22 },
      autoScale: true,
    });
    this.chart = chart;
    this.overlaySeries = chart.addLineSeries({
      color: 'rgba(0,0,0,0)',
      lineWidth: 1,
      lastValueVisible: false,
      priceLineVisible: false,
      crosshairMarkerVisible: false,
      autoscaleInfoProvider: () => null,
    });

    Object.keys(MA_COLORS).forEach((key) => {
      this.maSeries[key] = chart.addLineSeries({
        color: MA_COLORS[key],
        lineWidth: MA_WIDTHS[key] || 1,
        priceLineVisible: false,
        lastValueVisible: false,
        crosshairMarkerVisible: false,
        priceFormat: wonFormat,
        autoscaleInfoProvider: () => null,
      });
    });

    this.bindTimeSync(chart);
    chart.timeScale().subscribeVisibleLogicalRangeChange(() => this.scheduleVolumeProfile());

    if (!this.vpCanvas) {
      const vp = document.createElement('canvas');
      vp.className = 'cob-vp-canvas';
      host.appendChild(vp);
      this.vpCanvas = vp;
    }

    const stack = host.closest('.cob-chart-stack') || host;
    this.observeChartHost(stack);
    this.observeChartHost(host);
    this.resizeCharts();
    return chart;
  }

  ensureRsiChart() {
    if (this.rsiChart) return;
    const rsiHost = this.el('rsiHost');
    if (!rsiHost || typeof LightweightCharts === 'undefined') return;
    const rsiChart = LightweightCharts.createChart(rsiHost, this.chartSubOpts());
    rsiChart.priceScale('right').applyOptions({ scaleMargins: { top: 0.12, bottom: 0.08 } });
    const rsiSeries = rsiChart.addLineSeries({
      color: RSI_COLOR,
      lineWidth: 2,
      priceLineVisible: false,
      lastValueVisible: true,
      crosshairMarkerVisible: true,
      priceFormat: { type: 'custom', formatter: (v) => Number(v).toFixed(1) },
    });
    rsiSeries.createPriceLine({ price: 70, color: 'rgba(239, 68, 68, 0.45)', lineWidth: 1, lineStyle: LightweightCharts.LineStyle.Dashed, axisLabelVisible: true, title: '70' });
    rsiSeries.createPriceLine({ price: 30, color: '#ef4444', lineWidth: 1, lineStyle: LightweightCharts.LineStyle.Solid, axisLabelVisible: true, title: '30' });
    rsiSeries.createPriceLine({ price: 50, color: 'rgba(148, 163, 184, 0.35)', lineWidth: 1, lineStyle: LightweightCharts.LineStyle.Dotted, axisLabelVisible: false });
    this.rsiChart = rsiChart;
    this.rsiSeries = rsiSeries;
    this.addPadSeries(rsiChart);
    this.bindTimeSync(rsiChart);
    this.observeChartHost(rsiHost);
  }

  ensureMacdChart() {
    if (this.macdChart) return;
    const macdHost = this.el('macdHost');
    if (!macdHost || typeof LightweightCharts === 'undefined') return;
    const macdChart = LightweightCharts.createChart(macdHost, this.chartSubOpts());
    macdChart.priceScale('right').applyOptions({ scaleMargins: { top: 0.15, bottom: 0.08 } });
    const macdFmt = { type: 'custom', formatter: (v) => Number(v).toFixed(Math.abs(v) >= 100 ? 0 : 2) };
    this.macdHistSeries = macdChart.addHistogramSeries({
      priceLineVisible: false,
      lastValueVisible: false,
      priceFormat: macdFmt,
    });
    this.macdSeries = macdChart.addLineSeries({
      color: MACD_COLOR,
      lineWidth: 2,
      priceLineVisible: false,
      lastValueVisible: true,
      priceFormat: macdFmt,
    });
    this.macdSignalSeries = macdChart.addLineSeries({
      color: MACD_SIGNAL_COLOR,
      lineWidth: 1,
      priceLineVisible: false,
      lastValueVisible: true,
      priceFormat: macdFmt,
    });
    this.macdSeries.createPriceLine({ price: 0, color: 'rgba(148, 163, 184, 0.35)', lineWidth: 1, lineStyle: LightweightCharts.LineStyle.Dotted, axisLabelVisible: false });
    this.macdChart = macdChart;
    this.addPadSeries(macdChart);
    this.bindTimeSync(macdChart);
    this.observeChartHost(macdHost);
  }

  ensureWrChart() {
    if (this.wrChart) return;
    const wrHost = this.el('wrHost');
    if (!wrHost || typeof LightweightCharts === 'undefined') return;
    const wrChart = LightweightCharts.createChart(wrHost, this.chartSubOpts());
    wrChart.priceScale('right').applyOptions({ scaleMargins: { top: 0.12, bottom: 0.08 } });
    const wrFmt = { type: 'custom', formatter: (v) => Number(v).toFixed(1) };
    this.wrSeries = wrChart.addLineSeries({
      color: WR_COLOR,
      lineWidth: 2,
      priceLineVisible: false,
      lastValueVisible: true,
      priceFormat: wrFmt,
    });
    this.wrSignalSeries = wrChart.addLineSeries({
      color: WR_SIGNAL_COLOR,
      lineWidth: 1,
      priceLineVisible: false,
      lastValueVisible: true,
      priceFormat: wrFmt,
    });
    this.wrSeries.createPriceLine({ price: -20, color: 'rgba(239, 68, 68, 0.45)', lineWidth: 1, lineStyle: LightweightCharts.LineStyle.Dashed, axisLabelVisible: true, title: '-20' });
    this.wrSeries.createPriceLine({ price: -80, color: 'rgba(59, 130, 246, 0.45)', lineWidth: 1, lineStyle: LightweightCharts.LineStyle.Dashed, axisLabelVisible: true, title: '-80' });
    this.wrChart = wrChart;
    this.addPadSeries(wrChart);
    this.bindTimeSync(wrChart);
    this.observeChartHost(wrHost);
  }

  /** 메인 + 켜진 보조지표만 생성 (꺼진 MACD/WR 등은 클릭 전까지 인스턴스 없음) */
  ensureChart() {
    if (typeof LightweightCharts === 'undefined') {
      this.setChartStatus('Lightweight Charts 로드 실패', true);
      return null;
    }
    this.ensureMainChart();
    if (this.isOscEnabled('togRsi')) this.ensureRsiChart();
    if (this.isOscEnabled('togMacd')) this.ensureMacdChart();
    if (this.isOscEnabled('togWr')) this.ensureWrChart();
    return this.chart;
  }

  /** 이미 그려진 봉으로 보조지표 시리즈만 채움 (lazy 생성 직후) */
  fillOscillatorSeries() {
    const bars = this.lastBars || [];
    if (!bars.length) return;
    const { candles, rsiSeries, macd, wr } = barsToSeries(bars, this.interval);
    if (this.rsiSeries) this.rsiSeries.setData(rsiSeries || []);
    if (this.macdHistSeries) this.macdHistSeries.setData(macd.hist);
    if (this.macdSeries) this.macdSeries.setData(macd.macd);
    if (this.macdSignalSeries) this.macdSignalSeries.setData(macd.signal);
    if (this.wrSeries) this.wrSeries.setData(wr.wr);
    if (this.wrSignalSeries) this.wrSignalSeries.setData(wr.signal);
    const pad = candles.map((c) => ({ time: c.time }));
    (this.padSeries || []).forEach((s) => s.setData(pad));
    this.setLatestText('macdLatest', macd.macd, 2);
    this.setLatestText('macdSignalLatest', macd.signal, 2);
    this.setLatestText('wrLatest', wr.wr, 1);
    this.setLatestText('wrSignalLatest', wr.signal, 1);
    const latest = rsiSeries.length ? rsiSeries[rsiSeries.length - 1].value : null;
    const rsiEl = this.el('rsiLatest');
    if (rsiEl) rsiEl.textContent = latest != null ? Number(latest).toFixed(1) : '-';
  }

  setChartStatus(msg, tone) {
    const el = this.el('chartStatus');
    if (!el) return;
    if (!msg) {
      el.hidden = true;
      el.textContent = '';
      el.classList.remove('err', 'warn');
      return;
    }
    const kind = tone === true ? 'err' : (tone === 'warn' || tone === 'err' ? tone : '');
    el.hidden = false;
    el.textContent = msg;
    el.classList.toggle('err', kind === 'err');
    el.classList.toggle('warn', kind === 'warn');
  }

  applyMaVisibility() {
    Object.keys(this.maSeries).forEach((key) => {
      const series = this.maSeries[key];
      if (!series) return;
      const checked = !!document.querySelector(`.cob-ma input[data-ma="${key}"]:checked`);
      series.applyOptions({ visible: checked });
    });
  }

  applyRsiVisibility() {
    const had = { rsi: !!this.rsiChart, macd: !!this.macdChart, wr: !!this.wrChart };
    let n = 0;
    [['togRsi', 'rsiPane'], ['togMacd', 'macdPane'], ['togWr', 'wrPane']].forEach(([tog, role]) => {
      const on = !$(tog) || $(tog).checked;
      const pane = this.el(role);
      if (pane) pane.hidden = !on;
      if (!on) return;
      n += 1;
      if (!this.chart) return;
      if (tog === 'togRsi') this.ensureRsiChart();
      else if (tog === 'togMacd') this.ensureMacdChart();
      else if (tog === 'togWr') this.ensureWrChart();
    });
    if ((!had.rsi && this.rsiChart) || (!had.macd && this.macdChart) || (!had.wr && this.wrChart)) {
      this.fillOscillatorSeries();
    }
    // 보조지표가 늘어도 메인 캔들 영역이 잠식되지 않도록 차트 본문 높이를 보강
    const body = this.root.querySelector('.cob-chart-body');
    if (body) {
      const panels = this.root.closest('.cob-panels');
      const base = panels?.classList.contains('layout-4') ? 340 : 520;
      const extra = Math.max(0, n - 1) * 108;
      body.style.minHeight = `${base + extra}px`;
    }
    this.resizeCharts();
    // 숨겨져 있던 MACD/WR 차트가 리사이즈되며 보낸 잘못된 logical range가 메인을 덮지 않게 복구
    requestAnimationFrame(() => {
      this.resizeCharts();
      this.realignTimeScale();
      if (this.split && this.split.open) this.split.drawLines();
      if (this.sell && this.sell.open) this.sell.drawLines();
    });
  }

  setLatestText(role, points, digits) {
    const el = this.el(role);
    if (!el) return;
    const last = points && points.length ? points[points.length - 1].value : null;
    el.textContent = last != null ? Number(last).toFixed(digits) : '-';
  }

  renderChartData(payload) {
    const empty = this.el('chartEmpty');
    const bars = (payload && payload.bars) || [];
    this.lastBars = bars;
    this.lastPayload = payload || null;

    if (!bars.length) {
      this.clearChartData('차트 데이터가 없습니다');
      this.setChartStatus('차트 데이터가 없습니다', true);
      return;
    }

    this.ensureChart();
    if (!this.candleSeries) return;

    const { candles, volumes, maMaps, rsiSeries, macd, wr } = barsToSeries(bars, this.interval);
    if (!candles.length) {
      this.clearChartData('표시할 봉이 없습니다');
      this.setChartStatus('표시할 봉이 없습니다', true);
      return;
    }

    if (empty) empty.hidden = true;
    if (this.interval === '1D') {
      this.dailyBars = bars.slice(-40);
      this.renderDailyQuotes(this.dailyBars);
    }
    const timeOpts = { timeVisible: isIntraday(this.interval), secondsVisible: false };
    this.allCharts().forEach((c) => c.applyOptions({ timeScale: timeOpts }));

    this.candleSeries.setData(candles);
    this.volumeSeries.setData(volumes);
    Object.keys(this.maSeries).forEach((key) => {
      this.maSeries[key].setData(maMaps[key] || []);
    });
    if (this.rsiSeries) this.rsiSeries.setData(rsiSeries || []);
    if (this.macdHistSeries) this.macdHistSeries.setData(macd.hist);
    if (this.macdSeries) this.macdSeries.setData(macd.macd);
    if (this.macdSignalSeries) this.macdSignalSeries.setData(macd.signal);
    if (this.wrSeries) this.wrSeries.setData(wr.wr);
    if (this.wrSignalSeries) this.wrSignalSeries.setData(wr.signal);
    const pad = candles.map((c) => ({ time: c.time }));
    (this.padSeries || []).forEach((s) => s.setData(pad));
    this.buildHoverIndex(candles, volumes, maMaps, rsiSeries, macd, wr);
    this.showHoverValues(null);
    this.setLatestText('macdLatest', macd.macd, 2);
    this.setLatestText('macdSignalLatest', macd.signal, 2);
    this.setLatestText('wrLatest', wr.wr, 1);
    this.setLatestText('wrSignalLatest', wr.signal, 1);
    this.applySignalMarkers(payload, bars);
    this.applyMaVisibility();
    this.applyRsiVisibility();
    this.chart.timeScale().fitContent();
    this.realignTimeScale();
    requestAnimationFrame(() => {
      this.realignTimeScale();
      this.syncPriceScaleWidth();
      this.scheduleVolumeProfile();
    });

    const latest = rsiSeries.length ? rsiSeries[rsiSeries.length - 1].value : null;
    const rsiEl = this.el('rsiLatest');
    if (rsiEl) rsiEl.textContent = latest != null ? Number(latest).toFixed(1) : '-';

    const warn = payload && payload.warning;
    this.setChartStatus(warn || '', warn ? 'warn' : '');
    const hint = this.el('chartHint');
    if (hint) {
      const range = payload.date_range && payload.date_range.length
        ? ` · ${payload.date_range.join('~')}`
        : '';
      const rsiTxt = latest != null ? ` · RSI ${Number(latest).toFixed(1)}` : '';
      hint.textContent = `${payload.interval || this.interval} · ${candles.length}봉${range}${rsiTxt}`;
    }
    if (this.split) this.split.onChartReady();
    if (this.sell) this.sell.onChartReady();
  }

  applySignalMarkers(payload, bars) {
    if (!this.candleSeries || typeof this.candleSeries.setMarkers !== 'function') return;
    const markers = [];
    if (this.interval === '1D' || this.interval === '1W') {
      const seen = new Set();
      ((payload && payload.signals) || []).forEach((s) => {
        const meta = SIGNAL_MARKERS[s.type];
        const bar = bars[s.idx];
        if (!meta || !bar) return;
        const time = toChartTime(bar.timestamp, this.interval);
        const key = `${s.type}|${time}`;
        if (time == null || seen.has(key)) return;
        seen.add(key);
        markers.push({ time, position: 'belowBar', shape: 'arrowUp', color: signalMarkerColor(s.type), text: meta.text });
      });
      markers.sort((a, b) => (a.time < b.time ? -1 : a.time > b.time ? 1 : 0));
    }
    this.candleSeries.setMarkers(markers);
  }

  renderQuote(snap) {
    const name = (snap && snap.stock_name) || this.name || '';
    const code = (snap && snap.stock_code) || this.code || '';
    this.name = name;
    if (code) this.code = normalizeStockCode(code);

    this.el('name').textContent = name || (code ? `종목 ${code}` : '종목을 선택하세요');
    this.el('code').textContent = code || '';
    const priceEl = this.el('price');
    priceEl.textContent = snap ? fmtWon(snap.current_price) : '-';

    const changeEl = this.el('change');
    let diff = Number(snap && snap.price_diff);
    const rateRaw = snap && snap.change_rate;
    const rate = Number(String(rateRaw == null ? '' : rateRaw).replace(/[+%]/g, ''));
    // 등락률 부호를 우선 (과거 API가 price_diff를 절댓값으로 주던 경우 보정)
    if (Number.isFinite(diff) && Number.isFinite(rate) && rate !== 0 && Math.sign(diff) !== Math.sign(rate)) {
      diff = Math.sign(rate) * Math.abs(diff);
    }
    let cls = 'flat';
    if (Number.isFinite(rate) && rate !== 0) cls = rate > 0 ? 'up' : 'down';
    else if (Number.isFinite(diff) && diff !== 0) cls = diff > 0 ? 'up' : 'down';
    priceEl.className = `cob-price ${cls}`;
    changeEl.className = `cob-change ${cls}`;
    if (!snap) {
      changeEl.textContent = '-';
    } else {
      const diffText = Number.isFinite(diff) ? `${diff > 0 ? '+' : ''}${fmtWon(diff)}` : '-';
      const rateText = Number.isFinite(rate) ? fmtRate(rate) : (rateRaw != null ? String(rateRaw) : '-');
      changeEl.textContent = `${diffText} (${rateText})`;
    }

    this.el('volume').textContent = snap ? fmtQty(snap.volume) : '-';
    if (this.split && snap) this.split.setCurrentPrice(snap.current_price);
    if (this.sell && snap) this.sell.setCurrentPrice(snap.current_price);
  }

  syncMarketRowVisibility() {
    const row = this.el('marketRow');
    const obCard = this.el('orderbookCard');
    const dailyCard = this.el('dailyCard');
    const obBtn = this.el('orderbookToggle');
    const dailyBtn = this.el('dailyToggle');
    if (obCard) obCard.hidden = !this.showOrderbook;
    if (dailyCard) dailyCard.hidden = !this.showDailyQuotes;
    if (obBtn) {
      obBtn.classList.toggle('on', this.showOrderbook);
      obBtn.setAttribute('aria-pressed', this.showOrderbook ? 'true' : 'false');
    }
    if (dailyBtn) {
      dailyBtn.classList.toggle('on', this.showDailyQuotes);
      dailyBtn.setAttribute('aria-pressed', this.showDailyQuotes ? 'true' : 'false');
    }
    if (row) {
      row.hidden = !(this.showOrderbook || this.showDailyQuotes);
      row.classList.toggle('only-ob', this.showOrderbook && !this.showDailyQuotes);
      row.classList.toggle('only-daily', this.showDailyQuotes && !this.showOrderbook);
    }
  }

  setOrderbookOpen(on) {
    const next = !!on;
    if (this.showOrderbook === next) {
      this.syncMarketRowVisibility();
      return;
    }
    this.showOrderbook = next;
    this.syncMarketRowVisibility();
    if (this.showOrderbook) {
      this.obCentered = false;
      this.renderOrderbook(this.lastSnap);
      // 접혀 있을 땐 스냅샷을 안 치므로, 열 때 없으면 조회
      if (this.code && !this.lastSnap) {
        this.loadSnapshot(this.code, this.loadSeq);
      }
    }
  }

  setDailyQuotesOpen(on) {
    const next = !!on;
    if (this.showDailyQuotes === next) {
      this.syncMarketRowVisibility();
      return;
    }
    this.showDailyQuotes = next;
    this.syncMarketRowVisibility();
    if (this.showDailyQuotes) {
      this.renderDailyQuotes(this.dailyBars);
      if (this.code && !(this.dailyBars && this.dailyBars.length) && this.interval !== '1D') {
        this.loadDailyQuotes(this.code, this.loadSeq);
      }
    }
  }

  pricePctText(price) {
    const px = Number(price);
    const prev = Number(this.prevClose);
    if (!Number.isFinite(px) || !Number.isFinite(prev) || prev <= 0) {
      return { priceText: fmtWon(px), pctText: '', cls: '' };
    }
    const pct = ((px - prev) / prev) * 100;
    const cls = pct > 0 ? 'up' : pct < 0 ? 'down' : 'flat';
    const sign = pct > 0 ? '+' : '';
    return {
      priceText: fmtWon(px),
      pctText: `${sign}${pct.toFixed(2)}%`,
      cls,
    };
  }

  renderOrderbook(snap) {
    if (arguments.length) this.lastSnap = snap;
    const data = arguments.length ? snap : this.lastSnap;

    if (data) {
      const cur = Number(data.current_price);
      let diff = Number(data.price_diff);
      const rate = Number(String(data.change_rate == null ? '' : data.change_rate).replace(/[+%]/g, ''));
      if (Number.isFinite(diff) && Number.isFinite(rate) && rate !== 0 && Math.sign(diff) !== Math.sign(rate)) {
        diff = Math.sign(rate) * Math.abs(diff);
      }
      if (Number.isFinite(cur) && Number.isFinite(diff)) this.prevClose = cur - diff;
      else if (Number.isFinite(cur) && Number.isFinite(rate) && rate !== -100) {
        this.prevClose = cur / (1 + rate / 100);
      }
    }

    // 닫혀 있으면 DOM 재생성 스킵 (자동갱신 비용 절감)
    if (!this.showOrderbook) return;

    const body = this.el('orderbookBody');
    const hint = this.el('obHint');
    const totals = this.el('obTotals');
    if (!body) return;

    const rows = (data && data.orderbook) || [];
    if (!rows.length) {
      body.innerHTML = `<div class="cob-empty sm">${data ? '호가 없음' : '조회 후 표시됩니다'}</div>`;
      if (hint) hint.textContent = '10호가';
      if (totals) totals.hidden = true;
      return;
    }

    const maxQty = Math.max(
      1,
      ...rows.map((r) => Math.max(Number(r.ask_qty) || 0, Number(r.bid_qty) || 0)),
    );
    const asks = [...rows]
      .filter((r) => Number(r.ask_price) > 0)
      .sort((a, b) => (Number(b.ask_price) || 0) - (Number(a.ask_price) || 0));
    const bids = [...rows]
      .filter((r) => Number(r.bid_price) > 0)
      .sort((a, b) => (Number(b.bid_price) || 0) - (Number(a.bid_price) || 0));
    const askTotal = asks.reduce((s, r) => s + (Number(r.ask_qty) || 0), 0);
    const bidTotal = bids.reduce((s, r) => s + (Number(r.bid_qty) || 0), 0);
    const midPrice = data.current_price != null ? fmtWon(data.current_price) : '-';

    const askRows = asks.map((r) => {
      const qty = Number(r.ask_qty) || 0;
      const w = Math.round((qty / maxQty) * 100);
      const p = this.pricePctText(r.ask_price);
      return `<tr class="cob-ob-ask">
        <td class="qty ask"><span class="cob-ob-bar ask" style="width:${w}%"></span><span class="cob-ob-qty">${fmtQty(qty)}</span></td>
        <td class="price ${p.cls}"><span class="cob-ob-px">${p.priceText}</span>${p.pctText ? `<span class="cob-ob-pct">${p.pctText}</span>` : ''}</td>
        <td class="qty bid empty"></td>
      </tr>`;
    }).join('');

    const bidRows = bids.map((r) => {
      const qty = Number(r.bid_qty) || 0;
      const w = Math.round((qty / maxQty) * 100);
      const p = this.pricePctText(r.bid_price);
      return `<tr class="cob-ob-bid">
        <td class="qty ask empty"></td>
        <td class="price ${p.cls}"><span class="cob-ob-px">${p.priceText}</span>${p.pctText ? `<span class="cob-ob-pct">${p.pctText}</span>` : ''}</td>
        <td class="qty bid"><span class="cob-ob-bar bid" style="width:${w}%"></span><span class="cob-ob-qty">${fmtQty(qty)}</span></td>
      </tr>`;
    }).join('');

    const prevScroll = body.scrollTop;
    body.innerHTML = `<table class="cob-ob-table cob-ob-ladder">
      <thead>
        <tr>
          <th class="ask">매도잔량</th>
          <th>호가</th>
          <th class="bid">매수잔량</th>
        </tr>
      </thead>
      <tbody>
        ${askRows}
        <tr class="cob-ob-mid"><td colspan="3">현재가 ${esc(midPrice)}</td></tr>
        ${bidRows}
      </tbody>
    </table>`;

    if (!this.obCentered) {
      const mid = body.querySelector('.cob-ob-mid');
      if (mid && body.scrollHeight > body.clientHeight) {
        body.scrollTop = Math.max(0, mid.offsetTop - (body.clientHeight - mid.offsetHeight) / 2);
        this.obCentered = true;
      }
    } else {
      body.scrollTop = prevScroll;
    }

    if (hint) {
      const live = data.orderbook_live === false ? ' · 추정/폴백' : '';
      hint.textContent = `${rows.length}호가${live}`;
    }
    const askEl = this.el('askTotal');
    const bidEl = this.el('bidTotal');
    if (askEl) askEl.textContent = fmtQty(askTotal);
    if (bidEl) bidEl.textContent = fmtQty(bidTotal);
    if (totals) totals.hidden = false;
  }

  fmtDailyDate(ts) {
    if (!ts) return '-';
    const s = String(ts);
    const m = s.match(/(\d{4})-(\d{2})-(\d{2})/) || s.match(/(\d{4})(\d{2})(\d{2})/);
    if (m) return `${m[1].slice(2)}. ${m[2]}. ${m[3]}.`;
    const d = new Date(ts);
    if (Number.isNaN(d.getTime())) return '-';
    const yy = String(d.getFullYear()).slice(2);
    const mm = String(d.getMonth() + 1).padStart(2, '0');
    const dd = String(d.getDate()).padStart(2, '0');
    return `${yy}. ${mm}. ${dd}.`;
  }

  renderDailyQuotes(bars) {
    if (arguments.length) this.dailyBars = Array.isArray(bars) ? bars : [];
    if (!this.showDailyQuotes) return;
    const body = this.el('dailyBody');
    if (!body) return;
    const list = Array.isArray(this.dailyBars) ? this.dailyBars.slice() : [];
    if (!list.length) {
      body.innerHTML = `<div class="cob-empty sm">조회 후 표시됩니다</div>`;
      return;
    }

    // 최신일이 위로
    const sorted = list
      .map((b, i) => ({ b, i, close: Number(b.close) }))
      .filter((x) => Number.isFinite(x.close) && x.close > 0)
      .sort((a, b) => {
        const ta = String(a.b.timestamp || '');
        const tb = String(b.b.timestamp || '');
        if (ta !== tb) return tb.localeCompare(ta);
        return b.i - a.i;
      });

    const byAsc = [...sorted].reverse();
    const rowsHtml = sorted.map((item, idx) => {
      const b = item.b;
      const close = Number(b.close);
      const open = Number(b.open);
      const high = Number(b.high);
      const ascIdx = byAsc.length - 1 - idx;
      const prevClose = ascIdx > 0 ? Number(byAsc[ascIdx - 1].b.close) : NaN;
      let diff = Number.isFinite(prevClose) ? close - prevClose : NaN;
      let rate = Number.isFinite(prevClose) && prevClose > 0 ? (diff / prevClose) * 100 : NaN;
      let cls = 'flat';
      let arrow = '';
      if (Number.isFinite(diff) && diff > 0) { cls = 'up'; arrow = '▲'; }
      else if (Number.isFinite(diff) && diff < 0) { cls = 'down'; arrow = '▼'; }
      const diffText = Number.isFinite(diff)
        ? `${arrow}${Math.abs(diff) > 0 ? fmtWon(Math.abs(diff)) : '0'}`
        : '-';
      const rateText = Number.isFinite(rate) ? `${rate > 0 ? '+' : ''}${rate.toFixed(2)}%` : '';
      return `<tr>
        <td class="date">${esc(this.fmtDailyDate(b.timestamp))}</td>
        <td class="close ${cls}">${fmtWon(close)}</td>
        <td class="chg ${cls}">${diffText}${rateText ? ` <span class="pct">${rateText}</span>` : ''}</td>
        <td class="open">${fmtWon(open)}</td>
        <td class="high">${fmtWon(high)}</td>
      </tr>`;
    }).join('');

    body.innerHTML = `<table class="cob-daily-table">
      <thead>
        <tr>
          <th>날짜</th>
          <th>종가</th>
          <th>전일대비</th>
          <th>시가</th>
          <th>고가</th>
        </tr>
      </thead>
      <tbody>${rowsHtml}</tbody>
    </table>`;
  }

  async loadDailyQuotes(code, seq) {
    // 일봉 차트는 renderChartData에서 일별 시세를 채움
    if (this.interval === '1D') return;
    try {
      const data = await fetchJSON(
        `/fundamentals/${encodeURIComponent(code)}/chart?interval=1D&bars=40`,
      );
      if (seq !== this.loadSeq) return;
      this.dailyBars = (data && data.bars) || [];
      this.renderDailyQuotes(this.dailyBars);
    } catch (_) {
      if (seq !== this.loadSeq) return;
      this.dailyBars = [];
      this.renderDailyQuotes([]);
    }
  }

  renderFavStar() {
    const btn = this.el('favStar');
    if (!btn) return;
    btn.hidden = !this.code;
    const on = state.favorites.some((f) => f.code === this.code);
    btn.textContent = on ? '★' : '☆';
    btn.title = on ? '즐겨찾기 해제' : '즐겨찾기 추가';
    btn.setAttribute('aria-pressed', on ? 'true' : 'false');
    btn.classList.toggle('on', on);
  }

  setName(name) {
    this.name = name;
    this.el('name').textContent = name || (this.code ? `종목 ${this.code}` : '종목을 선택하세요');
    if (this.idx === state.activeIdx) syncSearchBox();
  }

  async fetchChartPayload(code) {
    const bars = INTERVAL_BARS[this.interval] || 189;
    return fetchJSON(
      `/fundamentals/${encodeURIComponent(code)}/chart?interval=${encodeURIComponent(this.interval)}&bars=${bars}`,
    );
  }

  async loadChart(code, seq) {
    const cached = getCachedChartEntry(code, this.interval);
    if (cached) {
      if (seq !== this.loadSeq) return;
      this.renderChartData(cached.payload);
      // 신선하면 재조회 안 함 — 장중 라이브 보강이 키움 슬롯을 잡아 다음 종목을 느리게 만들던 원인
      if (cached.age <= CHART_CACHE_FRESH_MS) return;
      if (chartRevalidateInflight.has(cached.key)) return;
      chartRevalidateInflight.add(cached.key);
      this.fetchChartPayload(code)
        .then((data) => {
          setCachedChartPayload(code, this.interval, data);
          if (seq !== this.loadSeq) return;
          this.renderChartData(data);
          if (!this.lastSnap) this.fillQuoteFromChartBars();
        })
        .catch(() => {})
        .finally(() => chartRevalidateInflight.delete(cached.key));
      return;
    }
    const data = await this.fetchChartPayload(code);
    if (seq !== this.loadSeq) return;
    setCachedChartPayload(code, this.interval, data);
    this.renderChartData(data);
  }

  /** 스냅샷 전에 차트 종가로 상단 시세를 채워 체감 공백을 줄인다 */
  fillQuoteFromChartBars() {
    if (this.lastSnap) return;
    const bars = this.lastBars || [];
    if (!bars.length) return;
    const last = bars[bars.length - 1];
    const prev = bars.length > 1 ? bars[bars.length - 2] : null;
    const close = Number(last.close) || 0;
    const prevClose = prev ? Number(prev.close) || 0 : 0;
    let diff = 0;
    let rate = 0;
    if (close && prevClose) {
      diff = close - prevClose;
      rate = (diff / prevClose) * 100;
    }
    this.renderQuote({
      stock_code: this.code,
      stock_name: this.name,
      current_price: close,
      price_diff: diff,
      change_rate: Number.isFinite(rate) ? rate.toFixed(2) : '0',
      volume: Number(last.volume) || 0,
    });
  }

  async loadSnapshot(code, seq) {
    const data = await fetchJSON(`/stocks/${encodeURIComponent(code)}/snapshot`);
    if (seq !== this.loadSeq) return;
    this.renderQuote(data);
    this.renderOrderbook(data);
    this.updateLiveCandle(data);
  }

  async loadName(code, seq) {
    try {
      const row = await fetchJSON(`/fundamentals/${encodeURIComponent(code)}`);
      if (seq !== this.loadSeq) return;
      if (row && row.stock_name) {
        this.setName(row.stock_name);
        const fav = state.favorites.find((f) => f.code === code);
        if (fav && !fav.name) {
          fav.name = row.stock_name;
          renderFavorites();
        }
      }
    } catch (_) { /* 이름 보강 실패는 무시 */ }
  }

  async load(code, { quiet } = {}) {
    const c = normalizeStockCode(code);
    if (!c) {
      toast('종목코드 6자리를 입력하세요', true);
      return;
    }

    if (c !== this.code) {
      this.name = (state.favorites.find((f) => f.code === c) || {}).name || '';
      this.lastSnap = null;
      this.renderQuote(null);
      this.renderOrderbook(null);
      this.renderDailyQuotes([]);
      this.clearChartData('');
    }
    this.code = c;
    if (this.split) this.split.setCode(c);
    if (this.sell) this.sell.setCode(c);
    this.loading = true;
    this.loadSeq += 1;
    this.loadedKey = `${c}|${this.interval}`;
    this.obCentered = false;
    const seq = this.loadSeq;
    this.el('code').textContent = c;
    this.renderFavStar();
    persistPanels();
    renderFavorites();
    if (this.idx === state.activeIdx) syncSearchBox();
    // 로딩 오버레이는 띄우지 않음(.cob-empty display:flex가 [hidden]을 덮어 차트 위에 남는 문제 방지)
    this.setChartStatus('');

    try {
      // 호가가 열려 있으면 차트·스냅샷을 함께 시작(직렬이면 키움 대기+왕복이 두 번)
      // 닫혀 있으면 차트만 — 스냅샷으로 슬롯을 안 씀
      const chartTask = this.loadChart(c, seq);
      const snapTask = this.showOrderbook
        ? this.loadSnapshot(c, seq).catch(() => {})
        : null;
      await chartTask;
      if (seq !== this.loadSeq) return;
      this.fillQuoteFromChartBars();
      markUpdated();

      // 이름·일별·(진행 중)스냅샷은 로딩 플래그를 붙잡지 않음
      const secondary = [this.loadName(c, seq)];
      if (snapTask) secondary.push(snapTask);
      if (this.showDailyQuotes) {
        secondary.push(this.loadDailyQuotes(c, seq).catch(() => {}));
      }
      Promise.all(secondary).then(() => {
        if (seq === this.loadSeq) markUpdated();
      });
    } catch (e) {
      if (seq !== this.loadSeq) return;
      const msg = (e && (e.detail || e.message)) || '조회 실패';
      this.setChartStatus(String(msg), true);
      if (!quiet) toast(String(msg), true);
      if (!this.lastBars.length) this.clearChartData('조회 실패');
    } finally {
      if (seq === this.loadSeq) this.loading = false;
    }
  }

  clear() {
    this.loadSeq += 1;
    this.loading = false;
    this.loadedKey = '';
    this.destroyChart();
    this.code = '';
    this.name = '';
    if (this.split) this.split.setCode('');
    if (this.sell) this.sell.setCode('');
    this.lastBars = [];
    this.dailyBars = [];
    this.lastSnap = null;
    this.prevClose = null;
    this.renderQuote(null);
    this.renderOrderbook(null);
    this.renderDailyQuotes([]);
    const empty = this.el('chartEmpty');
    if (empty) {
      empty.hidden = false;
      empty.textContent = '검색 또는 즐겨찾기에서 종목을 선택하세요';
    }
    this.setChartStatus('');
    const hint = this.el('chartHint');
    if (hint) hint.textContent = '';
    ['rsiLatest', 'macdLatest', 'macdSignalLatest', 'wrLatest', 'wrSignalLatest'].forEach((r) => {
      const el = this.el(r);
      if (el) el.textContent = '-';
    });
    this.renderFavStar();
    persistPanels();
    renderFavorites();
    if (this.idx === state.activeIdx) syncSearchBox();
  }

  updateLiveCandle(snap) {
    const price = Number(snap && snap.current_price) || 0;
    const bars = this.lastBars;
    if (!price || !bars.length || !this.candleSeries) return;
    const last = bars[bars.length - 1];
    if (!last.partial) return;
    const time = toChartTime(last.timestamp, this.interval);
    if (time == null) return;
    last.close = price;
    last.high = Math.max(Number(last.high) || price, price);
    last.low = Math.min(Number(last.low) || price, price);
    this.candleSeries.update({
      time, open: Number(last.open) || price, high: last.high, low: last.low, close: price,
    });
    const vol = Number(snap.volume) || 0;
    if (this.interval === '1D' && vol > 0 && this.volumeSeries) {
      last.volume = vol;
      this.volumeSeries.update({
        time,
        value: vol,
        color: price >= Number(last.open) ? 'rgba(239, 68, 68, 0.42)' : 'rgba(59, 130, 246, 0.42)',
      });
    }
  }

  async refreshSnapshot() {
    const c = this.code;
    // 호가가 닫혀 있으면 키움 스냅샷을 치지 않음 (자동갱신 한도 절약)
    if (!c || this.loading || !this.showOrderbook) return false;
    const seq = this.loadSeq;
    try {
      const data = await fetchJSON(`/stocks/${encodeURIComponent(c)}/snapshot`);
      if (seq !== this.loadSeq) return false;
      this.renderQuote(data);
      this.renderOrderbook(data);
      this.updateLiveCandle(data);
      return true;
    } catch (_) {
      /* 자동갱신 실패는 조용히 */
      return false;
    }
  }
}

function readLocalFavorites() {
  try {
    const raw = localStorage.getItem(FAVORITES_KEY);
    if (!raw) return [];
    const saved = JSON.parse(raw);
    if (!Array.isArray(saved)) return [];
    return saved
      .map((item) => {
        const code = normalizeStockCode(item && typeof item === 'object' ? item.code : item);
        const name = String((item && item.name) || '');
        const folderId = item && item.folder_id != null ? Number(item.folder_id) : null;
        return code ? { code, name, folder_id: Number.isFinite(folderId) ? folderId : null } : null;
      })
      .filter(Boolean);
  } catch (_) {
    return [];
  }
}

function readLocalFolders() {
  try {
    const raw = localStorage.getItem(FAV_FOLDERS_KEY);
    if (!raw) return [];
    const saved = JSON.parse(raw);
    if (!Array.isArray(saved)) return [];
    return saved
      .map((item) => {
        const id = Number(item && item.id);
        const name = String((item && item.name) || '').trim();
        if (!Number.isFinite(id) || id <= 0 || !name) return null;
        return { id, name, sort_order: Number(item.sort_order) || 0 };
      })
      .filter(Boolean);
  } catch (_) {
    return [];
  }
}

function readGroupOpen() {
  try {
    const raw = localStorage.getItem(FAV_OPEN_KEY);
    if (!raw) return {};
    const saved = JSON.parse(raw);
    return saved && typeof saved === 'object' ? saved : {};
  } catch (_) {
    return {};
  }
}

function saveGroupOpen() {
  try {
    localStorage.setItem(FAV_OPEN_KEY, JSON.stringify(state.groupOpen || {}));
  } catch (_) { /* ignore */ }
}

function persistLocalFavorites() {
  try {
    localStorage.setItem(FAVORITES_KEY, JSON.stringify(
      state.favorites.map((f) => ({ code: f.code, name: f.name || '', folder_id: f.folder_id ?? null })),
    ));
    localStorage.setItem(FAV_FOLDERS_KEY, JSON.stringify(state.folders || []));
  } catch (_) { /* ignore */ }
}

function mergeFavorites(primary, secondary) {
  const map = new Map();
  [...(primary || []), ...(secondary || [])].forEach((item) => {
    const code = normalizeStockCode(item && item.code);
    if (!code) return;
    const prev = map.get(code);
    const name = String((item && item.name) || (prev && prev.name) || '');
    const folderId = item && item.folder_id != null
      ? Number(item.folder_id)
      : (prev ? prev.folder_id : null);
    map.set(code, {
      code,
      name,
      folder_id: Number.isFinite(folderId) ? folderId : null,
    });
  });
  return [...map.values()].sort((a, b) => {
    const an = a.name || a.code;
    const bn = b.name || b.code;
    return an.localeCompare(bn, 'ko');
  });
}

function mergeFolders(primary, secondary) {
  const map = new Map();
  [...(primary || []), ...(secondary || [])].forEach((item) => {
    const id = Number(item && item.id);
    const name = String((item && item.name) || '').trim();
    if (!Number.isFinite(id) || id <= 0 || !name) return;
    if (!map.has(id)) {
      map.set(id, { id, name, sort_order: Number(item.sort_order) || 0 });
    }
  });
  return [...map.values()].sort((a, b) => (a.sort_order - b.sort_order) || a.id - b.id);
}

async function loadFavoritesList() {
  let remoteFavs = [];
  let remoteFolders = [];
  try {
    const saved = await fetchJSON('/api/analysis/preferences');
    remoteFolders = (saved.folders || []).map((item) => ({
      id: Number(item.id),
      name: String(item.name || ''),
      sort_order: Number(item.sort_order) || 0,
    })).filter((item) => Number.isFinite(item.id) && item.id > 0 && item.name);
    remoteFavs = (saved.favorites || []).map((item) => ({
      code: normalizeStockCode(item.code),
      name: String(item.name || ''),
      folder_id: item.folder_id == null ? null : Number(item.folder_id),
    })).filter((item) => item.code);
  } catch (_) {
    /* 로그인·API 실패 시 로컬만 사용 */
  }
  state.folders = mergeFolders(remoteFolders, readLocalFolders());
  const folderIds = new Set(state.folders.map((f) => f.id));
  state.favorites = mergeFavorites(remoteFavs, readLocalFavorites()).map((f) => ({
    ...f,
    folder_id: f.folder_id != null && folderIds.has(f.folder_id) ? f.folder_id : null,
  }));
  state.groupOpen = { ...readGroupOpen() };
  if (state.groupOpen[UNCATEGORIZED_ID] == null) state.groupOpen[UNCATEGORIZED_ID] = true;
  state.folders.forEach((f) => {
    if (state.groupOpen[f.id] == null) state.groupOpen[f.id] = true;
  });
  persistLocalFavorites();
  renderFavorites();
  return state.favorites;
}

function filteredFavorites() {
  const q = String(state.favFilter || '').trim().toLowerCase();
  if (!q) return state.favorites;
  return state.favorites.filter((f) => {
    const name = String(f.name || '').toLowerCase();
    const folder = state.folders.find((x) => x.id === f.folder_id);
    const folderName = folder ? folder.name.toLowerCase() : '미분류';
    return f.code.includes(q) || name.includes(q) || folderName.includes(q);
  });
}

function folderGroups(favs) {
  const byId = new Map();
  state.folders.forEach((f) => {
    byId.set(f.id, { id: f.id, name: f.name, items: [] });
  });
  const uncategorized = { id: UNCATEGORIZED_ID, name: '미분류', items: [] };
  favs.forEach((f) => {
    if (f.folder_id != null && byId.has(f.folder_id)) byId.get(f.folder_id).items.push(f);
    else uncategorized.items.push(f);
  });
  const groups = state.folders.map((f) => byId.get(f.id));
  const q = String(state.favFilter || '').trim();
  if (q) {
    const matched = groups.filter((g) => g.items.length);
    if (uncategorized.items.length) matched.push(uncategorized);
    return matched;
  }
  // 미분류가 비어 있으면 숨김 — 기본 '보유종목' 폴더만 있어도 보이게
  if (uncategorized.items.length) groups.push(uncategorized);
  return groups;
}

function favItemHtml(f) {
  const activeCode = state.panels.length ? activePanel().code : '';
  const isActive = f.code === activeCode;
  const shown = !isActive && state.layout > 1 && visiblePanels().some((p) => p.code === f.code);
  const cls = (isActive ? ' active' : '') + (shown ? ' shown' : '');
  const name = f.name || f.code;
  return `<div class="cob-fav-item${cls}" role="treeitem" aria-selected="${isActive}" data-code="${esc(f.code)}" title="${esc(f.code)}">
    <button type="button" class="cob-fav-item-main" data-code="${esc(f.code)}">
      <span class="cob-fav-item-name">${esc(name)}</span>
      <span class="cob-fav-item-code">${esc(f.code)}</span>
    </button>
    <div class="cob-fav-item-actions">
      <button type="button" class="cob-fav-item-move" data-move="${esc(f.code)}" title="폴더 이동">이동</button>
      <button type="button" class="cob-fav-item-remove" data-remove="${esc(f.code)}" title="즐겨찾기에서 빼기">빼기</button>
    </div>
  </div>`;
}

function resolveActiveFolder(groups) {
  if (state.activeFolderId == null) return null;
  return groups.find((g) => g.id === state.activeFolderId) || null;
}

function renderMobileFolderList(groups) {
  return groups.map((g) => {
    const canEdit = g.id !== UNCATEGORIZED_ID;
    const actions = canEdit
      ? `<div class="cob-fav-group-actions">
          <button type="button" class="btn sm" data-rename-folder="${g.id}" title="이름 변경">✎</button>
          <button type="button" class="btn sm" data-del-folder="${g.id}" title="폴더 삭제">×</button>
        </div>`
      : '';
    return `<div class="cob-fav-group cob-fav-folder-pick" data-group="${g.id}">
      <div class="cob-fav-group-head">
        <button type="button" class="cob-fav-group-toggle" data-open-folder="${g.id}" aria-label="${esc(g.name)} 폴더 열기">
          <span class="cob-fav-group-ico" aria-hidden="true">${canEdit ? '📂' : '☆'}</span>
          <span class="cob-fav-group-name">${esc(g.name)}</span>
          <span class="cob-fav-group-count">${g.items.length}</span>
          <span class="cob-fav-group-enter" aria-hidden="true">›</span>
        </button>
        ${actions}
      </div>
    </div>`;
  }).join('');
}

function renderMobileStockList(group) {
  const canEdit = group.id !== UNCATEGORIZED_ID;
  const items = group.items.length
    ? group.items.map(favItemHtml).join('')
    : `<div class="cob-fav-empty" style="padding:10px 6px;">비어 있음</div>`;
  return `<div class="cob-fav-drill" data-group="${group.id}">
    <div class="cob-fav-drill-head">
      <button type="button" class="cob-fav-back" data-fav-back title="폴더 목록">←</button>
      <div class="cob-fav-drill-title">
        <span class="cob-fav-group-ico" aria-hidden="true">${canEdit ? '📂' : '☆'}</span>
        <span class="cob-fav-group-name">${esc(group.name)}</span>
        <span class="cob-fav-group-count">${group.items.length}</span>
      </div>
    </div>
    <div class="cob-fav-group-items cob-fav-drill-items">${items}</div>
  </div>`;
}

function renderDesktopGroups(groups) {
  return groups.map((g) => {
    const open = state.groupOpen[g.id] !== false;
    const canEdit = g.id !== UNCATEGORIZED_ID;
    const actions = canEdit
      ? `<div class="cob-fav-group-actions">
          <button type="button" class="btn sm" data-rename-folder="${g.id}" title="이름 변경">✎</button>
          <button type="button" class="btn sm" data-del-folder="${g.id}" title="폴더 삭제">×</button>
        </div>`
      : '';
    const items = g.items.length
      ? g.items.map(favItemHtml).join('')
      : `<div class="cob-fav-empty" style="padding:10px 6px;">비어 있음</div>`;
    return `<div class="cob-fav-group${open ? '' : ' is-collapsed'}" data-group="${g.id}">
      <div class="cob-fav-group-head">
        <button type="button" class="cob-fav-group-toggle" data-toggle-group="${g.id}" aria-expanded="${open}">
          <span class="cob-fav-group-ico" aria-hidden="true">${canEdit ? '📂' : '☆'}</span>
          <span class="cob-fav-group-name">${esc(g.name)}</span>
          <span class="cob-fav-group-count">${g.items.length}</span>
          <span class="cob-fav-group-chevron" aria-hidden="true"></span>
        </button>
        ${actions}
      </div>
      <div class="cob-fav-group-items">${items}</div>
    </div>`;
  }).join('');
}

function renderFavorites() {
  const folder = $('favFolder');
  const list = $('favList');
  const count = $('favCount');
  if (count) count.textContent = String(state.favorites.length);
  state.panels.forEach((p) => p.renderFavStar());
  if (folder) {
    folder.classList.toggle('is-collapsed', !state.favOpen);
    folder.classList.toggle('is-mobile-drill', isMobileFavLayout() && state.activeFolderId != null);
  }

  if (!list) return;
  const favs = filteredFavorites();
  const groups = folderGroups(favs);
  if (!state.favorites.length && !state.folders.length) {
    state.activeFolderId = null;
    list.innerHTML = `<div class="cob-fav-empty">기본적분석에서 ★로 추가하거나<br>+ 로 폴더를 만드세요</div>`;
    return;
  }
  if (!favs.length && String(state.favFilter || '').trim()) {
    list.innerHTML = `<div class="cob-fav-empty">검색 결과 없음</div>`;
    return;
  }
  if (!groups.length) {
    state.activeFolderId = null;
    list.innerHTML = `<div class="cob-fav-empty">기본적분석에서 ★로 추가하거나<br>+ 로 폴더를 만드세요</div>`;
    return;
  }

  if (isMobileFavLayout()) {
    const active = resolveActiveFolder(groups);
    if (active) {
      list.innerHTML = renderMobileStockList(active);
      return;
    }
    state.activeFolderId = null;
    list.innerHTML = renderMobileFolderList(groups);
    return;
  }

  state.activeFolderId = null;
  list.innerHTML = renderDesktopGroups(groups);
}

function setFavPanelOpen(open) {
  state.favPanelOpen = !!open;
  const main = $('cobMain');
  const btn = $('btnFavToggle');
  if (main) main.classList.toggle('fav-collapsed', !state.favPanelOpen);
  if (btn) {
    btn.setAttribute('aria-expanded', state.favPanelOpen ? 'true' : 'false');
    btn.textContent = state.favPanelOpen ? '★ 폴더' : '★ 폴더 열기';
  }
  state.panels.forEach((p) => p.resizeCharts());
}

function ensureFolderPickerStyle() {
  if (document.getElementById('folder-picker-style')) return;
  const style = document.createElement('style');
  style.id = 'folder-picker-style';
  style.textContent = `
.fp-backdrop{position:fixed;inset:0;background:rgba(0,0,0,.55);z-index:10000;display:flex;align-items:flex-end;justify-content:center}
@media(min-width:700px){.fp-backdrop{align-items:center}}
.fp-sheet{background:#1b1f27;color:#e6e9ef;width:100%;max-width:520px;max-height:80vh;overflow:auto;border-radius:16px 16px 0 0;padding:16px;box-sizing:border-box}
@media(min-width:700px){.fp-sheet{border-radius:16px}}
.fp-title{font-weight:700;font-size:16px;margin-bottom:12px}
.fp-grid{display:grid;grid-template-columns:repeat(2,1fr);gap:10px}
.fp-card{background:#262b36;border:2px solid transparent;border-radius:12px;padding:16px 12px;font-size:15px;color:inherit;text-align:left;cursor:pointer;min-height:56px;word-break:break-all}
.fp-card:active{transform:scale(.97)}
.fp-card.current{border-color:#f5c542}
.fp-card.new{border:2px dashed #4a5263;color:#9aa4b8}
.fp-cancel{margin-top:14px;width:100%;padding:12px;border-radius:10px;border:none;background:#333a48;color:#e6e9ef;font-size:15px}`;
  document.head.appendChild(style);
}

/** @returns {Promise<{type:'folder',id:number|null}|{type:'new'}|null>} null=취소 */
function showFolderCardPicker({ title, folders, currentId, allowNew }) {
  ensureFolderPickerStyle();
  return new Promise((resolve) => {
    const backdrop = document.createElement('div');
    backdrop.className = 'fp-backdrop';
    const sheet = document.createElement('div');
    sheet.className = 'fp-sheet';
    const head = document.createElement('div');
    head.className = 'fp-title';
    head.textContent = title;
    const grid = document.createElement('div');
    grid.className = 'fp-grid';
    const done = (v) => { backdrop.remove(); resolve(v); };
    const addCard = (label, cls, value) => {
      const b = document.createElement('button');
      b.type = 'button';
      b.className = `fp-card ${cls}`;
      b.textContent = label;
      b.addEventListener('click', () => done(value));
      grid.appendChild(b);
    };
    addCard('미분류', currentId == null ? 'current' : '', { type: 'folder', id: null });
    folders.forEach((f) => addCard(`📁 ${f.name}`, f.id === currentId ? 'current' : '', { type: 'folder', id: f.id }));
    if (allowNew) addCard('＋ 새 폴더', 'new', { type: 'new' });
    const cancel = document.createElement('button');
    cancel.type = 'button';
    cancel.className = 'fp-cancel';
    cancel.textContent = '취소';
    cancel.addEventListener('click', () => done(null));
    backdrop.addEventListener('click', (e) => { if (e.target === backdrop) done(null); });
    sheet.append(head, grid, cancel);
    backdrop.appendChild(sheet);
    document.body.appendChild(backdrop);
  });
}

async function createFavoriteFolder() {
  const name = window.prompt('새 폴더 이름');
  if (name == null) return;
  const trimmed = name.trim();
  if (!trimmed) {
    toast('폴더 이름을 입력하세요', true);
    return;
  }
  try {
    const row = await fetchJSON('/api/analysis/favorite-folders', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: trimmed }),
    });
    state.folders = mergeFolders(state.folders, [row]);
    state.groupOpen[row.id] = true;
    saveGroupOpen();
    persistLocalFavorites();
    renderFavorites();
    toast(`폴더 "${row.name}" 추가`);
    return row;
  } catch (e) {
    toast((e && (e.detail || e.message)) || '폴더 추가 실패', true);
  }
}

async function renameFavoriteFolder(folderId) {
  const folder = state.folders.find((f) => f.id === folderId);
  if (!folder) return;
  const name = window.prompt('폴더 이름 변경', folder.name);
  if (name == null) return;
  const trimmed = name.trim();
  if (!trimmed) {
    toast('폴더 이름을 입력하세요', true);
    return;
  }
  try {
    const row = await fetchJSON(`/api/analysis/favorite-folders/${folderId}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: trimmed }),
    });
    folder.name = row.name;
    persistLocalFavorites();
    renderFavorites();
  } catch (e) {
    toast((e && (e.detail || e.message)) || '이름 변경 실패', true);
  }
}

async function deleteFavoriteFolder(folderId) {
  const folder = state.folders.find((f) => f.id === folderId);
  if (!folder) return;
  if (!window.confirm(`"${folder.name}" 폴더를 삭제할까요?\n안의 종목은 미분류로 이동합니다.`)) return;
  try {
    await fetchJSON(`/api/analysis/favorite-folders/${folderId}`, { method: 'DELETE' });
    state.folders = state.folders.filter((f) => f.id !== folderId);
    state.favorites.forEach((f) => {
      if (f.folder_id === folderId) f.folder_id = null;
    });
    if (state.activeFolderId === folderId) state.activeFolderId = null;
    delete state.groupOpen[folderId];
    saveGroupOpen();
    persistLocalFavorites();
    renderFavorites();
    toast('폴더 삭제됨 · 종목은 미분류');
  } catch (e) {
    toast((e && (e.detail || e.message)) || '폴더 삭제 실패', true);
  }
}

async function removeFavorite(code) {
  const fav = state.favorites.find((f) => f.code === code);
  if (!fav) {
    toast('즐겨찾기에 없는 종목입니다', true);
    return;
  }
  const label = fav.name || code;
  if (!window.confirm(`${label} 을(를) 즐겨찾기에서 뺄까요?`)) return;
  try {
    await fetchJSON(`/api/analysis/favorites/${encodeURIComponent(code)}`, { method: 'DELETE' });
  } catch (e) {
    toast((e && (e.detail || e.message)) || '즐겨찾기 빼기 실패', true);
    return;
  }
  state.favorites = state.favorites.filter((f) => f.code !== code);
  persistLocalFavorites();
  renderFavorites();
  toast(`${label} 즐겨찾기에서 뺌`);
}

async function moveFavoriteToFolder(code) {
  const fav = state.favorites.find((f) => f.code === code);
  if (!fav) {
    toast('즐겨찾기에 없는 종목입니다', true);
    return;
  }
  if (!state.folders.length) {
    const make = window.confirm('이동할 폴더가 없습니다. 새 폴더를 만들까요?');
    if (!make) return;
    await createFavoriteFolder();
    if (!state.folders.length) return;
  }
  const picked = await showFolderCardPicker({
    title: '이동할 폴더',
    folders: state.folders,
    currentId: fav.folder_id ?? null,
    allowNew: false,
  });
  if (!picked) return;
  const folderId = picked.id;
  try {
    const row = await fetchJSON(`/api/analysis/favorites/${encodeURIComponent(code)}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ folder_id: folderId }),
    });
    fav.folder_id = row.folder_id == null ? null : Number(row.folder_id);
    if (fav.folder_id != null) state.groupOpen[fav.folder_id] = true;
    persistLocalFavorites();
    renderFavorites();
    const dest = fav.folder_id == null
      ? '미분류'
      : ((state.folders.find((f) => f.id === fav.folder_id) || {}).name || '폴더');
    toast(`${fav.name || code} → ${dest}`);
  } catch (e) {
    toast((e && (e.detail || e.message)) || '이동 실패', true);
  }
}

async function toggleCurrentFavorite(panel) {
  const p = panel || activePanel();
  const code = p.code;
  if (!code) return;
  const existing = state.favorites.find((f) => f.code === code);
  if (existing) {
    if (!window.confirm(`${existing.name || code} 즐겨찾기를 해제할까요?`)) return;
    try {
      await fetchJSON(`/api/analysis/favorites/${encodeURIComponent(code)}`, { method: 'DELETE' });
    } catch (e) {
      toast((e && (e.detail || e.message)) || '즐겨찾기 해제 실패', true);
      return;
    }
    state.favorites = state.favorites.filter((f) => f.code !== code);
    persistLocalFavorites();
    renderFavorites();
    toast(`${existing.name || code} 즐겨찾기 해제`);
    return;
  }

  const picked = await showFolderCardPicker({
    title: '추가할 폴더',
    folders: state.folders,
    currentId: null,
    allowNew: true,
  });
  if (!picked) return;
  let folderId = picked.id ?? null;
  if (picked.type === 'new') {
    const row = await createFavoriteFolder();
    if (!row) return;
    folderId = row.id;
  }
  const name = p.name || '';
  try {
    await fetchJSON(`/api/analysis/favorites/${encodeURIComponent(code)}`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ stock_name: name, folder_id: folderId }),
    });
  } catch (e) {
    toast((e && (e.detail || e.message)) || '즐겨찾기 저장 실패', true);
    return;
  }
  state.favorites.push({ code, name, folder_id: folderId });
  if (folderId != null) state.groupOpen[folderId] = true;
  persistLocalFavorites();
  renderFavorites();
  const dest = folderId == null
    ? '미분류'
    : ((state.folders.find((f) => f.id === folderId) || {}).name || '폴더');
  toast(`${name || code} → ${dest} 추가`);
}

function activePanel() {
  return state.panels[state.activeIdx] || state.panels[0];
}

function chartActiveCode() {
  const panel = activePanel();
  return normalizeStockCode(panel && panel.code);
}
window.chartActiveCode = chartActiveCode;

function visiblePanels() {
  return state.panels.slice(0, state.layout);
}

function syncSearchBox() {
  const search = $('codeSearch');
  if (!search || document.activeElement === search) return;
  const p = activePanel();
  if (!p || !p.code) {
    search.value = '';
    return;
  }
  search.value = p.name ? `${p.name} (${p.code})` : p.code;
}

function readSavedPanels() {
  try {
    const saved = JSON.parse(localStorage.getItem(PANELS_KEY) || 'null');
    return saved && typeof saved === 'object' ? saved : null;
  } catch (_) {
    return null;
  }
}

function persistPanels() {
  if (!state.panels.length) return;
  const payload = {
    layout: state.layout,
    active: state.activeIdx,
    panels: state.panels.map((p) => ({ code: p.code, interval: p.interval })),
  };
  try {
    localStorage.setItem(PANELS_KEY, JSON.stringify(payload));
  } catch (_) { /* ignore */ }
  syncUrl();
}

function syncUrl() {
  const url = new URL(location.href);
  const codes = visiblePanels().map((p) => p.code);
  url.searchParams.delete('code');
  url.searchParams.delete('codes');
  url.searchParams.delete('layout');
  if (state.layout === 1) {
    if (codes[0]) url.searchParams.set('code', codes[0]);
  } else {
    url.searchParams.set('layout', String(state.layout));
    if (codes.some(Boolean)) url.searchParams.set('codes', codes.join(','));
  }
  history.replaceState(null, '', url);
}

function setIntervalActive(interval) {
  document.querySelectorAll('.cob-interval[data-interval]').forEach((btn) => {
    btn.classList.toggle('active', btn.dataset.interval === interval);
  });
}

function setMaDefaults(interval) {
  const monthly = interval === '1MO';
  document.querySelectorAll('.cob-ma input[data-ma]').forEach((input) => {
    input.checked = input.dataset.ma === 'ma60'
      || (!monthly && (input.dataset.ma === 'ma5' || input.dataset.ma === 'ma20'));
  });
  state.panels.forEach((p) => p.applyMaVisibility());
}

function setActivePanel(idx) {
  const next = Math.max(0, Math.min(idx, state.layout - 1));
  const changed = next !== state.activeIdx;
  state.activeIdx = next;
  state.panels.forEach((p) => {
    p.root.classList.toggle('active', p.idx === next);
  });
  setIntervalActive(activePanel().interval);
  setMaDefaults(activePanel().interval);
  syncSearchBox();
  if (changed) {
    renderFavorites();
    persistPanels();
  }
}

function setLayout(n) {
  const layout = LAYOUTS.includes(n) ? n : 1;
  state.layout = layout;
  const host = $('cobPanels');
  if (host) {
    LAYOUTS.forEach((l) => host.classList.toggle(`layout-${l}`, l === layout));
    host.classList.toggle('multi', layout > 1);
  }
  state.panels.forEach((p) => {
    p.root.hidden = p.idx >= layout;
  });
  document.querySelectorAll('.cob-layout-btn').forEach((btn) => {
    const on = Number(btn.dataset.layout) === layout;
    btn.classList.toggle('active', on);
    btn.setAttribute('aria-pressed', on ? 'true' : 'false');
  });
  if (state.activeIdx >= layout) state.activeIdx = 0;
  setActivePanel(state.activeIdx);
  const loads = [];
  visiblePanels().forEach((p) => {
    if (p.code && p.loadedKey !== `${p.code}|${p.interval}`) loads.push(p.load(p.code, { quiet: true }));
    requestAnimationFrame(() => {
      p.resizeCharts();
      p.realignTimeScale();
    });
  });
  persistPanels();
  renderFavorites();
  return Promise.allSettled(loads);
}

function buildPanels() {
  const host = $('cobPanels');
  if (!host) return;
  host.innerHTML = '';
  state.panels = [];
  for (let i = 0; i < MAX_PANELS; i += 1) {
    const root = document.createElement('div');
    root.className = 'cob-panel';
    root.dataset.panel = String(i);
    root.innerHTML = panelTemplate(i);
    host.appendChild(root);
    const panel = new Panel(i, root);
    if (window.SplitPlanner) panel.split = new window.SplitPlanner(panel);
    if (window.SellPlanner) panel.sell = new window.SellPlanner(panel);
    state.panels.push(panel);

    root.addEventListener('pointerdown', () => {
      if (state.activeIdx !== i) setActivePanel(i);
    }, true);
    panel.el('favStar')?.addEventListener('click', () => toggleCurrentFavorite(panel));
    panel.el('clear')?.addEventListener('click', (e) => {
      e.stopPropagation();
      panel.clear();
    });
    panel.el('orderbookToggle')?.addEventListener('click', (e) => {
      e.stopPropagation();
      panel.setOrderbookOpen(!panel.showOrderbook);
    });
    panel.el('dailyToggle')?.addEventListener('click', (e) => {
      e.stopPropagation();
      panel.setDailyQuotesOpen(!panel.showDailyQuotes);
    });
    panel.syncMarketRowVisibility();
  }
}

function markUpdated() {
  const el = $('lastUpdated');
  if (!el) return;
  el.textContent = new Date().toLocaleTimeString('ko-KR', {
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    hour12: false,
  });
}

function loadAll(code, opts) {
  return activePanel().load(code, opts);
}

let refreshing = false;
async function refreshVisibleSnapshots() {
  if (refreshing) return;
  refreshing = true;
  let any = false;
  try {
    // 키움 한도 절약: 활성 칸만 (숨은 칸·비활성 칸은 스킵)
    const p = activePanel();
    if (p && p.isVisible() && await p.refreshSnapshot()) any = true;
  } finally {
    refreshing = false;
  }
  if (any) markUpdated();
}

function setupAutoRefresh() {
  if (state.autoTimer) {
    clearInterval(state.autoTimer);
    state.autoTimer = null;
  }
  const on = $('autoRefresh') && $('autoRefresh').checked;
  if (!on) return;
  state.autoTimer = setInterval(() => {
    if (document.hidden) return;
    refreshVisibleSnapshots();
  }, 10000);
}

function hideSuggest() {
  const ul = $('stockSuggest');
  const input = $('codeSearch');
  if (ul) ul.hidden = true;
  if (input) input.setAttribute('aria-expanded', 'false');
  suggest.active = -1;
}

function renderSuggest() {
  const ul = $('stockSuggest');
  if (!ul) return;
  if (!suggest.items.length) {
    ul.innerHTML = '<li class="empty">검색 결과 없음</li>';
    ul.hidden = false;
    $('codeSearch')?.setAttribute('aria-expanded', 'true');
    return;
  }
  ul.innerHTML = suggest.items.map((s, i) => {
    const on = i === suggest.active ? ' active' : '';
    return `<li class="${on.trim()}" role="option" data-idx="${i}" aria-selected="${i === suggest.active}">
      <span class="name">${esc(s.name || s.code)}</span>
      <span class="code">${esc(s.code)}</span>
      <span class="mkt">${esc(s.market || '')}</span>
    </li>`;
  }).join('');
  ul.hidden = false;
  $('codeSearch')?.setAttribute('aria-expanded', 'true');
}

function loadPicked(code, name) {
  const c = normalizeStockCode(code);
  if (!c) return Promise.resolve();
  const p = activePanel();
  if ($('codeSearch')) $('codeSearch').value = name ? `${name} (${c})` : c;
  hideSuggest();
  const promise = p.load(c);
  if (name) p.setName(name);
  return promise;
}

function pickSuggest(i) {
  const s = suggest.items[i];
  if (!s) return;
  loadPicked(s.code, s.name || '');
}

function onSearchInput() {
  const q = ($('codeSearch')?.value || '').trim();
  clearTimeout(suggest.timer);
  if (!q) {
    suggest.items = [];
    hideSuggest();
    return;
  }
  // 숫자만 6자리면 자동완성 없이 코드로 바로 쓸 수 있게 둠
  const onlyCode = normalizeStockCode(q.replace(/\D/g, ''));
  if (/^\d{6}$/.test(q.trim()) && onlyCode) {
    suggest.items = [];
    hideSuggest();
    return;
  }
  const seq = ++suggest.seq;
  suggest.timer = setTimeout(async () => {
    try {
      const data = await fetchJSON(`/api/ladder/search?q=${encodeURIComponent(q)}&limit=12`);
      if (seq !== suggest.seq) return;
      suggest.items = data.items || [];
      suggest.active = suggest.items.length ? 0 : -1;
      renderSuggest();
    } catch (_) {
      if (seq === suggest.seq) {
        suggest.items = [];
        hideSuggest();
      }
    }
  }, 160);
}

async function resolveAndLoad(raw) {
  const text = String(raw || '').trim();
  if (!text) {
    toast('종목명 또는 코드를 입력하세요', true);
    return;
  }
  // "삼성전자 (005930)" / 숫자 코드
  const fromParen = text.match(/\((\d{4,6})\)\s*$/);
  if (fromParen) {
    await loadAll(fromParen[1]);
    return;
  }
  const digits = text.replace(/\D/g, '');
  if (/^\d{4,6}$/.test(digits) && !/[가-힣a-zA-Z]/.test(text)) {
    await loadAll(digits);
    return;
  }
  try {
    const data = await fetchJSON(`/api/ladder/search?q=${encodeURIComponent(text)}&limit=8`);
    const items = data.items || [];
    if (!items.length) {
      toast('검색 결과가 없습니다', true);
      return;
    }
    const exact = items.find((s) => String(s.name || '').replace(/\s/g, '') === text.replace(/\s/g, ''))
      || items.find((s) => normalizeStockCode(s.code) === normalizeStockCode(text));
    const pick = exact || items[0];
    await loadPicked(pick.code, pick.name || '');
  } catch (e) {
    toast((e && e.message) || '검색 실패', true);
  }
}

function onSearchKey(e) {
  const ul = $('stockSuggest');
  if (e.key === 'Escape') {
    if (ul && !ul.hidden) {
      e.preventDefault();
      hideSuggest();
    }
    return;
  }
  if (e.key === 'Enter') {
    e.preventDefault();
    if (ul && !ul.hidden && suggest.active >= 0 && suggest.items.length) {
      pickSuggest(suggest.active);
      return;
    }
    resolveAndLoad($('codeSearch')?.value);
    return;
  }
  if ((e.key === 'ArrowDown' || e.key === 'ArrowUp') && suggest.items.length) {
    e.preventDefault();
    const n = suggest.items.length;
    const open = ul && !ul.hidden;
    suggest.active = open
      ? (suggest.active + (e.key === 'ArrowDown' ? 1 : -1) + n) % n
      : 0;
    renderSuggest();
  }
}

function applyMaLegendColors() {
  document.querySelectorAll('[data-ma-swatch]').forEach((el) => {
    const key = el.dataset.maSwatch;
    const color = MA_COLORS[key];
    if (!color) return;
    el.style.setProperty('--ma-swatch', color);
  });
  document.querySelectorAll('.cob-ma input[data-ma]').forEach((input) => {
    const color = MA_COLORS[input.dataset.ma];
    if (color) input.style.accentColor = color;
  });
}

function bindEvents() {
  applyMaLegendColors();
  $('btnLoad')?.addEventListener('click', () => resolveAndLoad($('codeSearch')?.value));
  $('btnRefresh')?.addEventListener('click', () => {
    const p = activePanel();
    if (p.code) p.load(p.code);
    else resolveAndLoad($('codeSearch')?.value);
  });
  $('codeSearch')?.addEventListener('input', onSearchInput);
  $('codeSearch')?.addEventListener('keydown', onSearchKey);
  // 포커스 시 기존 검색어 전체 선택 → 바로 타이핑하면 덮어씀 (지우지 않아도 됨)
  $('codeSearch')?.addEventListener('focus', (e) => {
    const el = e.target;
    el.dataset.selectAll = '1';
    requestAnimationFrame(() => {
      if (el.dataset.selectAll === '1') el.select();
    });
    if (suggest.items.length) renderSuggest();
  });
  $('codeSearch')?.addEventListener('mousedown', (e) => {
    // 이미 포커스된 상태에서 클릭하면 캐럿 위치 지정 허용
    if (document.activeElement === e.target) e.target.dataset.selectAll = '0';
  });
  $('codeSearch')?.addEventListener('mouseup', (e) => {
    // 클릭으로 포커스될 때 mouseup이 선택을 풀지 않도록
    if (e.target.dataset.selectAll === '1') e.preventDefault();
  });
  $('stockSuggest')?.addEventListener('mousedown', (e) => {
    const li = e.target.closest('li[data-idx]');
    if (!li) return;
    e.preventDefault();
    pickSuggest(Number(li.dataset.idx));
  });
  document.addEventListener('click', (e) => {
    if (e.target.closest('.cob-search-wrap')) return;
    hideSuggest();
  });
  $('autoRefresh')?.addEventListener('change', setupAutoRefresh);

  document.querySelectorAll('.cob-layout-btn').forEach((btn) => {
    btn.addEventListener('click', () => setLayout(Number(btn.dataset.layout)));
  });

  document.querySelectorAll('.cob-interval[data-interval]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const iv = btn.dataset.interval;
      const p = activePanel();
      if (!iv || iv === p.interval) return;
      p.interval = iv;
      setIntervalActive(iv);
      setMaDefaults(iv);
      persistPanels();
      if (p.code) p.load(p.code, { quiet: true });
    });
  });

  document.querySelectorAll('.cob-ma input[data-ma]').forEach((input) => {
    input.addEventListener('change', () => state.panels.forEach((p) => p.applyMaVisibility()));
  });
  $('togVp')?.addEventListener('change', () => state.panels.forEach((p) => p.scheduleVolumeProfile()));
  ['togRsi', 'togMacd', 'togWr'].forEach((id) => {
    $(id)?.addEventListener('change', () => state.panels.forEach((p) => p.applyRsiVisibility()));
  });

  $('btnFavToggle')?.addEventListener('click', () => setFavPanelOpen(!state.favPanelOpen));
  $('btnFavFolder')?.addEventListener('click', () => {
    state.favOpen = !state.favOpen;
    $('btnFavFolder')?.setAttribute('aria-expanded', state.favOpen ? 'true' : 'false');
    renderFavorites();
  });
  $('btnFavAddFolder')?.addEventListener('click', () => createFavoriteFolder());
  $('btnFavRefresh')?.addEventListener('click', async () => {
    await loadFavoritesList();
    toast(`즐겨찾기 ${state.favorites.length}종목 · 폴더 ${state.folders.length}`);
  });
  $('favFilter')?.addEventListener('input', (e) => {
    state.favFilter = e.target.value || '';
    renderFavorites();
  });
  $('favList')?.addEventListener('click', async (e) => {
    const backBtn = e.target.closest('[data-fav-back]');
    if (backBtn) {
      state.activeFolderId = null;
      renderFavorites();
      return;
    }
    const openFolder = e.target.closest('[data-open-folder]');
    if (openFolder) {
      const id = Number(openFolder.dataset.openFolder);
      state.activeFolderId = Number.isFinite(id) ? id : null;
      renderFavorites();
      return;
    }
    const toggle = e.target.closest('[data-toggle-group]');
    if (toggle) {
      const id = Number(toggle.dataset.toggleGroup);
      state.groupOpen[id] = state.groupOpen[id] === false;
      saveGroupOpen();
      renderFavorites();
      return;
    }
    const renameBtn = e.target.closest('[data-rename-folder]');
    if (renameBtn) {
      await renameFavoriteFolder(Number(renameBtn.dataset.renameFolder));
      return;
    }
    const delBtn = e.target.closest('[data-del-folder]');
    if (delBtn) {
      await deleteFavoriteFolder(Number(delBtn.dataset.delFolder));
      return;
    }
    const removeItemBtn = e.target.closest('[data-remove]');
    if (removeItemBtn) {
      e.stopPropagation();
      await removeFavorite(removeItemBtn.dataset.remove);
      return;
    }
    const moveBtn = e.target.closest('[data-move]');
    if (moveBtn) {
      e.stopPropagation();
      await moveFavoriteToFolder(moveBtn.dataset.move);
      return;
    }
    const itemBtn = e.target.closest('.cob-fav-item-main');
    if (!itemBtn) return;
    const code = itemBtn.dataset.code;
    const fav = state.favorites.find((f) => f.code === code);
    loadPicked(code, (fav && fav.name) || '');
  });

  const onFavLayoutChange = () => {
    if (!isMobileFavLayout()) state.activeFolderId = null;
    renderFavorites();
  };
  if (typeof MOBILE_FAV_MQ.addEventListener === 'function') {
    MOBILE_FAV_MQ.addEventListener('change', onFavLayoutChange);
  } else if (typeof MOBILE_FAV_MQ.addListener === 'function') {
    MOBILE_FAV_MQ.addListener(onFavLayoutChange);
  }

  document.addEventListener('visibilitychange', () => {
    if (!document.hidden && $('autoRefresh')?.checked) refreshVisibleSnapshots();
  });
}

/** 저장된 칸 구성 + URL(?code= / ?codes=&layout=) 병합 */
function restorePanels() {
  const saved = readSavedPanels();
  const params = new URLSearchParams(location.search);
  let layout = saved && LAYOUTS.includes(Number(saved.layout)) ? Number(saved.layout) : 1;
  let active = saved ? Number(saved.active) || 0 : 0;
  const savedPanels = (saved && Array.isArray(saved.panels)) ? saved.panels : [];
  state.panels.forEach((p, i) => {
    const sp = savedPanels[i] || {};
    p.code = normalizeStockCode(sp.code);
    p.interval = INTERVAL_BARS[sp.interval] ? sp.interval : '1D';
  });

  const urlLayout = Number(params.get('layout'));
  const urlCodes = String(params.get('codes') || '').split(',').map(normalizeStockCode);
  const urlCode = normalizeStockCode(params.get('code'));
  if (params.get('codes') != null) {
    layout = LAYOUTS.includes(urlLayout) ? urlLayout : Math.min(MAX_PANELS, Math.max(1, urlCodes.length));
    if (layout === 3) layout = 4;
    state.panels.forEach((p, i) => { p.code = urlCodes[i] || ''; });
  } else if (urlCode) {
    if (LAYOUTS.includes(urlLayout)) layout = urlLayout;
    const target = Math.min(Math.max(active, 0), layout - 1);
    state.panels[target].code = urlCode;
    active = target;
  }

  if (!state.panels.some((p) => p.code)) {
    state.panels[0].code = state.favorites.length ? state.favorites[0].code : DEFAULT_CODE;
  }
  state.panels.forEach((p) => {
    if (p.code) p.name = (state.favorites.find((f) => f.code === p.code) || {}).name || '';
  });
  state.activeIdx = Math.min(Math.max(active, 0), layout - 1);
  return layout;
}

async function init() {
  buildPanels();
  bindEvents();
  setFavPanelOpen(true);
  setupAutoRefresh();
  await loadFavoritesList();
  await setLayout(restorePanels());
}

// 분석 화면(부모)이 첫 차트 로드 이후로 다른 탭 프리패치를 미루는 데 사용
window.chartReady = new Promise((resolve) => {
  const run = () => init().catch((e) => console.error('차트 초기화 실패', e)).finally(resolve);
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', run);
  } else {
    run();
  }
});
