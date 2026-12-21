'use strict';

/* ===== Ops 헬스 (/ops/health) — dashboard.js 의 $, esc, fetchJSON 사용 ===== */
const OPS_HEALTH_MIN_INTERVAL_MS = 30000;
const OPS_ENGINE_ORDER = [
  ['scanner', '스캐너'],
  ['buy_executor', '매수'],
  ['stop_loss', '동기화'],
];
const OPS_STATE_META = {
  ok: { cls: 'on', label: '정상' },
  lagging: { cls: 'warn', label: '지연' },
  stopped: { cls: 'off', label: '중지' },
  failed: { cls: 'error', label: '장애' },
};
const OPS_LEVEL_LABEL = { ok: '정상', info: '정상', warn: '경고', critical: '장애' };

let _opsHealth = null;
let _opsHealthAt = 0;
let _opsHealthInflight = null;

function opsAgeText(sec) {
  if (sec == null) return '기록 없음';
  const s = Math.round(Number(sec));
  if (s < 60) return `${s}초 전`;
  return `${Math.floor(s / 60)}분 ${s % 60}초 전`;
}

/** 활동 배너의 엔진 배지 — 헬스 데이터가 없으면 null (기존 ON/OFF 배지 사용) */
function opsEngineBadges() {
  const engine = _opsHealth && _opsHealth.engine;
  if (!engine) return null;
  return OPS_ENGINE_ORDER.map(([key, label]) => {
    const e = engine[key] || {};
    const meta = OPS_STATE_META[e.state] || OPS_STATE_META.stopped;
    const tip = [
      `${label} · ${meta.label}`,
      e.last_mode ? `모드 ${e.last_mode}` : '',
      `마지막 사이클 ${opsAgeText(e.age_sec)}`,
      e.stale_threshold_sec ? `임계 ${Math.round(e.stale_threshold_sec)}초` : '',
    ].filter(Boolean).join(' · ');
    return `<span class="pill ${meta.cls}" title="${esc(tip)}">${esc(label)} ${esc(meta.label)}</span>`;
  }).join('');
}

function renderOpsHealthStrip() {
  const el = $('opsHealthStrip');
  if (!el) return;
  const h = _opsHealth;
  if (!h) {
    el.className = 'ops-health-strip';
    el.innerHTML = '';
    return;
  }
  const level = h.level || 'ok';
  el.className = `ops-health-strip lvl-${level}`;
  const issues = (h.issues || []).filter((i) => i.level !== 'info');
  const issueHtml = issues.length
    ? `<ul class="ops-issues">${issues.slice(0, 4).map((i) => (
      `<li class="lvl-${esc(i.level)}">${esc(i.message)}</li>`
    )).join('')}</ul>`
    : '';
  const pos = h.positions || {};
  const drift = (pos.missing_in_account || []).length;
  const extDb = (pos.missing_in_db || []).length;
  const facts = [
    pos.account_snapshot_at ? `잔고 ${opsAgeText(pos.balance_age_sec)}` : '잔고 미조회',
    drift ? `불일치 ${drift}` : null,
    extDb ? `DB외 보유 ${extDb}` : null,
    (h.auth || {}).token_valid === false ? '토큰 무효' : null,
    (h.api_rate_limit || {}).status ? `API ${String(h.api_rate_limit.status).toUpperCase()}` : null,
  ].filter(Boolean).join(' · ');
  const alert = (h.recent_alerts || [])[0];
  const alertHtml = alert
    ? `<span class="hint" title="${esc(alert.message)}">최근 알림 ${esc((alert.ts || '').slice(11, 16))} · ${esc(alert.message).slice(0, 60)}</span>`
    : '';
  el.innerHTML = `
    <div class="ops-head">
      <span class="ops-dot"></span>
      <strong>운영 ${esc(OPS_LEVEL_LABEL[level] || level)}</strong>
      <span class="ops-summary">${esc(h.summary || '')}</span>
    </div>
    <div class="ops-facts hint">${esc(facts)}</div>
    ${issueHtml}
    ${alertHtml}`;
}

async function loadOpsHealth(force = false) {
  if (!$('opsHealthStrip')) return _opsHealth;
  const now = Date.now();
  if (!force && _opsHealth && now - _opsHealthAt < OPS_HEALTH_MIN_INTERVAL_MS) return _opsHealth;
  if (_opsHealthInflight) return _opsHealthInflight;
  _opsHealthInflight = (async () => {
    try {
      _opsHealth = await fetchJSON('/ops/health', { timeoutMs: 15000 });
      _opsHealthAt = Date.now();
    } catch (e) {
      // 헬스 조회 실패 자체가 장애 신호 — 이전 값을 유지하되 표시
      const el = $('opsHealthStrip');
      if (el) {
        el.className = 'ops-health-strip lvl-warn';
        el.innerHTML = '<div class="ops-head"><span class="ops-dot"></span><strong>운영 상태 조회 실패</strong></div>';
      }
      return _opsHealth;
    } finally {
      _opsHealthInflight = null;
    }
    renderOpsHealthStrip();
    return _opsHealth;
  })();
  return _opsHealthInflight;
}
