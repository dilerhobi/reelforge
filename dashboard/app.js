/* ──────────────────────────────────────────────────────────────
   ReelForge Dashboard — app.js
   Fetches /api/data every 15 s and renders the UI
────────────────────────────────────────────────────────────── */

// ── Config ──────────────────────────────────────────────────────
const API_URL = 'data.json';
const REFRESH_MS = 15_000;

const TR_DAYS = ['Pzt', 'Sal', 'Çar', 'Per', 'Cum', 'Cmt', 'Paz'];
const TR_MONTHS = ['Ocak', 'Şubat', 'Mart', 'Nisan', 'Mayıs', 'Haziran',
  'Temmuz', 'Ağustos', 'Eylül', 'Ekim', 'Kasım', 'Aralık'];

// Status → {icon, color-var, label}
const STATUS_META = {
  PENDING: { icon: '⏳', label: 'Pending', css: 'PENDING' },
  TRANSCRIPTED: { icon: '📝', label: 'Transcripted', css: 'TRANSCRIPTED' },
  LONG_ANALYZED: { icon: '🔍', label: 'Long Analyzed', css: 'LONG_ANALYZED' },
  READY: { icon: '✅', label: 'Ready', css: 'READY' },
  BANK: { icon: '🏦', label: 'Bank', css: 'BANK' },
  PUBLISHED: { icon: '🚀', label: 'Published', css: 'PUBLISHED' },
  UPLOAD_FAILED: { icon: '❌', label: 'Upload Failed', css: 'UPLOAD_FAILED' },
  FILE_MISSING: { icon: '🚫', label: 'File Missing', css: 'FILE_MISSING' },
  ANALYSIS_FAILED: { icon: '⚠️', label: 'Analysis Failed', css: 'ANALYSIS_FAILED' },
  ERROR: { icon: '💥', label: 'Error', css: 'ERROR' },
};

const STAT_CARD_META = {
  PENDING: { icon: '⏳', accent: '#f59e0b' },
  TRANSCRIPTED: { icon: '📝', accent: '#06b6d4' },
  LONG_ANALYZED: { icon: '🔍', accent: '#10b981' },
  READY: { icon: '✅', accent: '#22c55e' },
  BANK: { icon: '🏦', accent: '#8b5cf6' },
  PUBLISHED: { icon: '🚀', accent: '#3b82f6' },
  UPLOAD_FAILED: { icon: '❌', accent: '#ef4444' },
  FILE_MISSING: { icon: '🚫', accent: '#ef4444' },
  ANALYSIS_FAILED: { icon: '⚠️', accent: '#ef4444' },
  ERROR: { icon: '💥', accent: '#ef4444' },
};

// ── State ────────────────────────────────────────────────────────
let allRows = [];
let sortCol = 'download_timestamp';
let sortDir = -1;  // -1 = desc
let filterType = 'all';
let filterStatus = 'all';
let searchQuery = '';
let calWeekOffset = 0;   // 0 = current week, -1 = last week, +1 = next week

// ── DOM refs ──────────────────────────────────────────────────────
const statsGrid = document.getElementById('stats-grid');
const tableBody = document.getElementById('table-body');
const lastUpdated = document.getElementById('last-updated');
const refreshBtn = document.getElementById('refresh-btn');
const filterPills = document.getElementById('filter-pills');
const statusFilter = document.getElementById('status-filter');
const searchInput = document.getElementById('search-input');
const resultCount = document.getElementById('result-count');
const errorBanner = document.getElementById('error-banner');
const errorMsg = document.getElementById('error-message');
const calGrid = document.getElementById('calendar-grid');
const calPrev = document.getElementById('cal-prev');
const calNext = document.getElementById('cal-next');
const calToday = document.getElementById('cal-today');
const calWeekLabel = document.getElementById('cal-week-label');

// ── Fetch & render ────────────────────────────────────────────────
async function fetchData() {
  refreshBtn.classList.add('spinning');
  try {
    const res = await fetch(API_URL + '?_=' + Date.now());
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();

    if (data.error) {
      showError(data.error);
      return;
    }

    allRows = data.rows || [];
    renderStats(data.stats || {}, data.total || 0);
    renderCalendar();
    renderFlowCounts(data.stats || {});
    renderTable();

    const ts = data.last_updated || 'bilinmiyor';
    lastUpdated.textContent = `Son güncelleme: ${ts}  •  DB boyutu: ${allRows.length} kayıt`;
    errorBanner.classList.add('hidden');

  } catch (err) {
    showError('API hatası: ' + err.message);
  } finally {
    refreshBtn.classList.remove('spinning');
  }
}

// ── Stats cards ───────────────────────────────────────────────────
function renderStats(stats, total) {
  const entries = Object.entries(stats).filter(([, v]) => v > 0);
  if (entries.length === 0) {
    statsGrid.innerHTML = '<p style="color:var(--text-muted); padding: 12px;">Veri yok</p>';
    return;
  }

  statsGrid.innerHTML = entries.map(([status, count]) => {
    const meta = STAT_CARD_META[status] || { icon: '❓', accent: '#666' };
    const pct = total ? Math.round((count / total) * 100) : 0;
    return `
      <div class="stat-card" style="--card-accent:${meta.accent}"
           data-filter-status="${status}" title="Sadece ${status} göster">
        <div class="stat-icon">${meta.icon}</div>
        <div class="stat-count">${count}</div>
        <div class="stat-label">${STATUS_META[status]?.label || status} &nbsp;<span style="opacity:.5;">${pct}%</span></div>
      </div>
    `;
  }).join('');

  // click on card → filter status
  statsGrid.querySelectorAll('.stat-card').forEach(card => {
    card.style.cursor = 'pointer';
    card.addEventListener('click', () => {
      const s = card.dataset.filterStatus;
      statusFilter.value = s;
      filterStatus = s;
      renderTable();
    });
  });
}

// ── Flow counts ────────────────────────────────────────────────────
function renderFlowCounts(stats) {
  ['PENDING', 'TRANSCRIPTED', 'LONG_ANALYZED', 'READY', 'PUBLISHED'].forEach(s => {
    const el = document.getElementById('flow-' + s);
    if (el) el.textContent = stats[s] ?? 0;
  });
}

// ── Table ─────────────────────────────────────────────────────────
function getFilteredRows() {
  return allRows.filter(row => {
    if (filterType === 'long' && row.is_short) return false;
    if (filterType === 'short' && !row.is_short) return false;
    if (filterStatus !== 'all' && row.post_status !== filterStatus) return false;
    if (searchQuery && !row.media_id.toLowerCase().includes(searchQuery)) return false;
    return true;
  });
}

function sortedRows(rows) {
  return [...rows].sort((a, b) => {
    let av = a[sortCol], bv = b[sortCol];
    if (av == null) av = sortDir === 1 ? '\uFFFF' : '';
    if (bv == null) bv = sortDir === 1 ? '\uFFFF' : '';
    if (typeof av === 'number' || !isNaN(Number(av))) {
      av = Number(av) || 0; bv = Number(bv) || 0;
    } else {
      av = String(av); bv = String(bv);
    }
    if (av < bv) return -1 * sortDir;
    if (av > bv) return 1 * sortDir;
    return 0;
  });
}

function renderTable() {
  const rows = sortedRows(getFilteredRows());
  const now = new Date();

  resultCount.textContent = `${rows.length} sonuç`;

  if (rows.length === 0) {
    tableBody.innerHTML = '<tr><td colspan="7" class="empty-cell">Eşleşen kayıt bulunamadı</td></tr>';
    return;
  }

  tableBody.innerHTML = rows.map(row => {
    const sm = STATUS_META[row.post_status] || { icon: '❓', css: 'default' };
    const isShort = row.is_short;

    // viral score bar
    const scoreRaw = parseFloat(row.viral_score);
    const scorePct = isNaN(scoreRaw) ? 0 : Math.round((scoreRaw / 10) * 100);
    const scoreTxt = isNaN(scoreRaw) ? '—' : scoreRaw.toFixed(1);
    const scoreCell = isNaN(scoreRaw)
      ? '<span style="color:var(--text-muted)">—</span>'
      : `<div class="score-cell">
           <div class="score-bar-bg">
             <div class="score-bar-fill" style="width:${scorePct}%"></div>
           </div>
           <span class="score-text">${scoreTxt}</span>
         </div>`;

    // slot
    let slotHtml = '<span style="color:var(--text-muted)">—</span>';
    if (row.post_slot) {
      const slotDate = new Date(row.post_slot);
      const diffMs = slotDate - now;
      const diffMin = diffMs / 60000;
      let cls = 'slot-past';
      if (diffMin > 60) cls = 'slot-future';
      else if (diffMin > 0) cls = 'slot-soon';
      slotHtml = `<span class="slot-text ${cls}">${row.post_slot}</span>`;
    }

    // notification
    const notifHtml = row.notification === 1
      ? '<span class="notif-on" title="Bildirim açık">🔔 Açık</span>'
      : '<span class="notif-off" title="Bildirim kapalı">🔕 —</span>';

    return `
      <tr>
        <td><span class="media-id ${isShort ? 'is-short' : ''}">${escHtml(row.media_id)}</span></td>
        <td><span class="type-badge ${isShort ? 'short' : 'long'}">${isShort ? '🎬 Short' : '📹 Long'}</span></td>
        <td><span class="status-badge status-${sm.css}">${sm.icon} ${sm.label}</span></td>
        <td>${scoreCell}</td>
        <td>${slotHtml}</td>
        <td>${notifHtml}</td>
        <td><span style="font-family:var(--mono); font-size:.77rem;">${row.downloaded_at || '—'}</span></td>
      </tr>
    `;
  }).join('');
}

// ── Calendar ─────────────────────────────────────────────────────

/**
 * Returns Monday of the week that contains `date`.
 * JS Date: 0=Sun,1=Mon,...,6=Sat  →  ISO week starts Monday
 */
function getMondayOf(date) {
  const d = new Date(date);
  const day = d.getDay();            // 0=Sun
  const delta = (day === 0) ? -6 : 1 - day;  // shift to Monday
  d.setDate(d.getDate() + delta);
  d.setHours(0, 0, 0, 0);
  return d;
}

function isoDate(d) {
  // Returns 'YYYY-MM-DD' local time
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, '0');
  const dd = String(d.getDate()).padStart(2, '0');
  return `${y}-${m}-${dd}`;
}

function renderCalendar() {
  if (!calGrid) return;

  const today = new Date();
  today.setHours(0, 0, 0, 0);

  // Start of the displayed week (Monday)
  const baseMonday = getMondayOf(today);
  baseMonday.setDate(baseMonday.getDate() + calWeekOffset * 7);

  // Build 7 day dates for this week
  const weekDays = Array.from({ length: 7 }, (_, i) => {
    const d = new Date(baseMonday);
    d.setDate(d.getDate() + i);
    return d;
  });

  // Week label
  const startDay = weekDays[0];
  const endDay = weekDays[6];
  const sameMonth = startDay.getMonth() === endDay.getMonth();
  calWeekLabel.textContent = sameMonth
    ? `${startDay.getDate()} – ${endDay.getDate()} ${TR_MONTHS[endDay.getMonth()]} ${endDay.getFullYear()}`
    : `${startDay.getDate()} ${TR_MONTHS[startDay.getMonth()]} – ${endDay.getDate()} ${TR_MONTHS[endDay.getMonth()]} ${endDay.getFullYear()}`;

  // Index events by date string 'YYYY-MM-DD'
  const eventsByDate = {};
  for (const row of allRows) {
    if (!row.post_slot) continue;
    if (row.post_status === 'BANK') continue;
    // post_slot format: 'YYYY-MM-DD HH:MM'
    const dateKey = row.post_slot.slice(0, 10);
    if (!eventsByDate[dateKey]) eventsByDate[dateKey] = [];
    eventsByDate[dateKey].push(row);
  }

  // Sort events within each day by time
  for (const key of Object.keys(eventsByDate)) {
    eventsByDate[key].sort((a, b) => (a.post_slot > b.post_slot ? 1 : -1));
  }

  // Render day columns
  calGrid.innerHTML = weekDays.map(day => {
    const key = isoDate(day);
    const isToday = key === isoDate(today);
    const events = eventsByDate[key] || [];
    const hasEvt = events.length > 0;

    const dayNameIdx = (day.getDay() + 6) % 7;   // Mon=0 … Sun=6
    const dayName = TR_DAYS[dayNameIdx];
    const dayNum = day.getDate();

    const eventsHtml = hasEvt
      ? events.map(row => {
        const time = row.post_slot.slice(11, 16);          // 'HH:MM'
        const isShort = row.is_short;
        const isPub = row.post_status === 'PUBLISHED';
        let cls = isPub ? 'ev-published' : (isShort ? 'ev-short' : 'ev-long');

        // Shorten media_id for display: last 8 chars + type icon
        const shortId = escHtml(row.media_id.slice(-14));
        const icon = isPub ? '🚀' : (isShort ? '🎬' : '📹');
        const notif = row.notification === 1 ? '🔔' : '';

        return `<div class="cal-event ${cls}" title="${escHtml(row.media_id)}  •  ${row.post_status}">
            <span class="cal-event-time">${time}</span>
            <span class="cal-event-id">${icon} ${shortId}</span>
            ${notif ? `<span class="cal-event-notif">${notif}</span>` : ''}
          </div>`;
      }).join('')
      : `<span class="cal-empty-msg">–</span>`;

    return `
      <div class="cal-day${isToday ? ' cal-today' : ''}${hasEvt ? ' cal-has-events' : ''}"
           data-date="${key}">
        <div class="cal-day-head">
          <span class="cal-day-name">${dayName}</span>
          <span class="cal-day-num">${dayNum}</span>
        </div>
        <div class="cal-events">${eventsHtml}</div>
      </div>
    `;
  }).join('');
}

// ── Sort headers ─────────────────────────────────────────────────
document.querySelectorAll('th.sortable').forEach(th => {
  th.addEventListener('click', () => {
    const col = th.dataset.col;
    if (sortCol === col) sortDir *= -1;
    else { sortCol = col; sortDir = -1; }

    document.querySelectorAll('th.sortable').forEach(t => t.classList.remove('sorted'));
    th.classList.add('sorted');
    th.querySelector('.sort-icon').textContent = sortDir === 1 ? '↑' : '↓';

    renderTable();
  });
});

// ── Filter pills ─────────────────────────────────────────────────
filterPills.addEventListener('click', e => {
  const pill = e.target.closest('.pill');
  if (!pill) return;
  filterPills.querySelectorAll('.pill').forEach(p => p.classList.remove('active'));
  pill.classList.add('active');
  filterType = pill.dataset.filter;
  renderTable();
});

// ── Status filter ─────────────────────────────────────────────────
statusFilter.addEventListener('change', () => {
  filterStatus = statusFilter.value;
  renderTable();
});

// ── Search ────────────────────────────────────────────────────────
searchInput.addEventListener('input', () => {
  searchQuery = searchInput.value.toLowerCase().trim();
  renderTable();
});

// ── Refresh button ────────────────────────────────────────────────
refreshBtn.addEventListener('click', fetchData);

// ── Error helper ─────────────────────────────────────────────────
function showError(msg) {
  errorMsg.textContent = msg;
  errorBanner.classList.remove('hidden');
}

// ── Util ─────────────────────────────────────────────────────────
function escHtml(s) {
  return String(s)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;');
}

// ── Calendar navigation ───────────────────────────────────────────
calPrev.addEventListener('click', () => { calWeekOffset--; renderCalendar(); });
calNext.addEventListener('click', () => { calWeekOffset++; renderCalendar(); });
calToday.addEventListener('click', () => { calWeekOffset = 0; renderCalendar(); });

// ── Boot ─────────────────────────────────────────────────────────
fetchData();
setInterval(fetchData, REFRESH_MS);
