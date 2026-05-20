// Popup controller for source-recorder.
//
// Calls into the service worker for state polling and to trigger a capture.
// Holds no captured HTML itself.

const $ = (id) => document.getElementById(id);

function send(type, extra = {}) {
  return new Promise((resolve) => {
    chrome.runtime.sendMessage({ type, ...extra }, (resp) => {
      void chrome.runtime.lastError;
      resolve(resp || {});
    });
  });
}

function fmtBytes(n) {
  if (n === null || n === undefined) return '—';
  if (n < 1024) return n + ' B';
  if (n < 1024 * 1024) return (n / 1024).toFixed(1) + ' KB';
  return (n / 1024 / 1024).toFixed(2) + ' MB';
}

function fmtTime(iso) {
  if (!iso) return '';
  try {
    const d = new Date(iso);
    return d.toLocaleTimeString();
  } catch { return iso; }
}

function renderRecent(items) {
  const root = $('recent');
  if (!items || items.length === 0) {
    root.innerHTML = '<div class="empty">No captures yet</div>';
    return;
  }
  root.innerHTML = '';
  for (const it of items) {
    const div = document.createElement('div');
    div.className = 'page-item';
    div.innerHTML = `
      <div class="page-row">
        <div class="page-info">
          <div class="page-title">${escapeHtml(it.title || it.url)}</div>
          <div class="page-url">${escapeHtml(it.url)}</div>
          <div class="page-meta">${fmtTime(it.t)} · rendered ${fmtBytes(it.renderedSize)} · served ${fmtBytes(it.servedSize)}</div>
        </div>
      </div>
    `;
    root.appendChild(div);
  }
}

function escapeHtml(s) {
  return String(s || '').replace(/[&<>"']/g, (c) =>
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

async function refresh() {
  const s = await send('GET_STATE');
  $('streamDot').classList.toggle('connected', !!s.connected);
  $('streamLabel').textContent = s.connected ? 'Host: connected' : 'Host: disconnected';
  $('streamFile').textContent = s.outputFile || '';
  $('captureCount').textContent = s.captureCount || 0;
  const last = (s.recent && s.recent[0]) || null;
  const lastSize = last ? (last.renderedSize || 0) + (last.servedSize || 0) : null;
  $('lastSizeKb').textContent = lastSize === null ? '—' : (lastSize / 1024).toFixed(1);
  renderRecent(s.recent || []);
}

$('captureBtn').addEventListener('click', async () => {
  const btn = $('captureBtn');
  btn.disabled = true;
  btn.textContent = 'Capturing…';
  $('ind').classList.add('recording');
  try {
    const r = await send('CAPTURE_NOW');
    if (!r.ok) {
      btn.textContent = 'Failed';
      console.warn('Capture failed:', r.error);
      setTimeout(() => { btn.textContent = 'Capture current tab'; }, 1800);
    } else {
      btn.textContent = 'Captured ✓';
      setTimeout(() => { btn.textContent = 'Capture current tab'; }, 1200);
    }
  } finally {
    btn.disabled = false;
    $('ind').classList.remove('recording');
    refresh();
  }
});

refresh();
setInterval(refresh, 1500);
