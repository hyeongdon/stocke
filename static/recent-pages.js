(function () {
  'use strict';

  const MAX_HISTORY = 30;
  const MAX_VISIBLE = 5;
  const HOME_PATHS = new Set(['/', '/dashboard', '/static/dashboard.html']);
  const DASHBOARD_PATHS = new Set(['/dashboard', '/static/dashboard.html']);
  const ANALYSIS_PATHS = new Set(['/analysis', '/static/analysis.html']);
  const EXCLUDED_PATHS = new Set([
    '/static/login.html',
    '/static/sample-classic.html',
    '/static/sample-hts.html'
  ]);
  let history = [];
  let historyPromise = null;

  function getPageUrl(value) {
    const url = new URL(value, window.location.origin);
    if (url.origin !== window.location.origin) return null;
    url.hash = '';
    url.searchParams.sort();
    return url;
  }

  function isHomePage(url) {
    return HOME_PATHS.has(url.pathname) &&
      !(DASHBOARD_PATHS.has(url.pathname) && url.searchParams.has('tab'));
  }

  function getPageKey(url) {
    if (ANALYSIS_PATHS.has(url.pathname)) {
      const view = url.searchParams.get('view');
      return view ? `${url.pathname}?view=${view}` : url.pathname;
    }
    if (!DASHBOARD_PATHS.has(url.pathname)) return url.pathname;
    const params = new URLSearchParams();
    ['tab', 'sub', 'cand'].forEach(function (key) {
      if (url.searchParams.has(key)) params.set(key, url.searchParams.get(key));
    });
    const query = params.toString();
    return query ? `${url.pathname}?${query}` : url.pathname;
  }

  function normalizePage(entry) {
    if (
      !entry ||
      typeof entry.url !== 'string' ||
      typeof entry.title !== 'string' ||
      !Number.isFinite(entry.visitedAt)
    ) {
      return null;
    }
    const url = getPageUrl(entry.url);
    if (!url || isHomePage(url) || EXCLUDED_PATHS.has(url.pathname)) return null;
    return {
      url: `${url.pathname}${url.search}`,
      title: entry.title,
      visitedAt: entry.visitedAt,
      visitCount: Number.isSafeInteger(entry.visitCount) && entry.visitCount > 0
        ? entry.visitCount
        : 1
    };
  }

  function loadHistory() {
    if (!historyPromise) {
      historyPromise = fetch('/api/recent-pages', {
        headers: { Accept: 'application/json' }
      }).then(function (response) {
        if (!response.ok) throw new Error(`페이지 기록 조회 실패: HTTP ${response.status}`);
        return response.json();
      }).then(function (data) {
        if (!data || !Array.isArray(data.pages)) {
          throw new Error('페이지 기록 응답 형식이 올바르지 않습니다.');
        }
        history = data.pages.map(normalizePage).filter(Boolean);
        renderRecentPages();
      }).catch(function (error) {
        historyPromise = null;
        throw error;
      });
    }
    return historyPromise;
  }

  function recordPage(value, title) {
    const url = getPageUrl(value);
    if (!url || isHomePage(url) || EXCLUDED_PATHS.has(url.pathname)) return true;
    if (url.searchParams.get('embed') === '1') return true;

    const entry = {
      url: `${url.pathname}${url.search}`,
      title: title || url.pathname
    };

    const ready = document.getElementById('recentPagesList')
      ? loadHistory()
      : Promise.resolve();
    return ready.then(function () {
      return fetch('/api/recent-pages', {
        method: 'POST',
        headers: {
          Accept: 'application/json',
          'Content-Type': 'application/json'
        },
        keepalive: true,
        body: JSON.stringify(entry)
      });
    }).then(function (response) {
      if (!response.ok) throw new Error(`페이지 기록 저장 실패: HTTP ${response.status}`);
      return response.json();
    }).then(function (data) {
      const saved = normalizePage(data);
      if (!saved) throw new Error('저장된 페이지 기록 응답 형식이 올바르지 않습니다.');

      const pageKey = getPageKey(getPageUrl(saved.url));
      const existing = history.find(function (page) {
        return getPageKey(getPageUrl(page.url)) === pageKey;
      });
      if (existing) {
        const latest = saved.visitedAt >= existing.visitedAt ? saved : existing;
        latest.visitCount = Math.max(saved.visitCount, existing.visitCount);
        history = history.filter(function (page) {
          return getPageKey(getPageUrl(page.url)) !== pageKey;
        });
        history.unshift(latest);
      } else {
        history.unshift(saved);
      }

      history.sort(function (a, b) {
        return b.visitedAt - a.visitedAt;
      });
      history = history.slice(0, MAX_HISTORY);
      renderRecentPages();
      return true;
    }).catch(function (error) {
      console.error('자주 방문한 페이지 정보를 저장하지 못했습니다.', error);
      showError('자주 방문한 페이지 정보를 저장하지 못했습니다.');
      return false;
    });
  }

  function recordCurrentPage() {
    const url = getPageUrl(window.location.href);
    if (!url || DASHBOARD_PATHS.has(url.pathname)) return true;
    if (ANALYSIS_PATHS.has(url.pathname)) return true;
    return recordPage(url.href, document.title.trim());
  }

  function formatVisitedAt(timestamp) {
    return new Intl.DateTimeFormat('ko-KR', {
      month: 'numeric',
      day: 'numeric',
      hour: '2-digit',
      minute: '2-digit'
    }).format(new Date(timestamp));
  }

  function showError(message) {
    const container = document.getElementById('recentPagesList');
    if (container) container.textContent = message;
  }

  function renderRecentPages() {
    const container = document.getElementById('recentPagesList');
    if (!container) return;

    const pages = history
      .filter(function (entry) {
        const url = getPageUrl(entry.url);
        return url && !isHomePage(url);
      })
      .sort(function (a, b) {
        return b.visitCount - a.visitCount || b.visitedAt - a.visitedAt;
      })
      .slice(0, MAX_VISIBLE);

    if (pages.length === 0) {
      container.textContent = '페이지를 방문하면 방문 횟수 순으로 표시됩니다.';
      return;
    }

    const fragment = document.createDocumentFragment();
    pages.forEach(function (page) {
      const link = document.createElement('a');
      link.className = 'home-recent-item';
      link.href = page.url;

      const title = document.createElement('span');
      title.className = 'home-recent-title';
      title.textContent = page.title;

      const visitedAt = document.createElement('span');
      visitedAt.className = 'home-recent-time';
      visitedAt.textContent = `방문 ${page.visitCount}회 · ${formatVisitedAt(page.visitedAt)}`;

      link.append(title, visitedAt);
      fragment.appendChild(link);
    });

    container.replaceChildren(fragment);
  }

  window.StockeRecentPages = { recordPage: recordPage };

  document.addEventListener('DOMContentLoaded', function () {
    const recording = recordCurrentPage();
    if (recording === true && document.getElementById('recentPagesList')) {
      loadHistory().catch(function (error) {
        console.error('자주 방문한 페이지 정보를 불러오지 못했습니다.', error);
        showError('자주 방문한 페이지 정보를 불러오지 못했습니다.');
      });
    }
  });
})();
