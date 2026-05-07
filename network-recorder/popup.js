// popup.js - UI controller. Talks to the background service worker only.

const $ = (id) => document.getElementById(id);

function send(type, payload = {}) {
  return new Promise((resolve) => {
    chrome.runtime.sendMessage({ type, ...payload }, (resp) => resolve(resp || {}));
  });
}

async function refreshState() {
  const s = await send('GET_STATE');
  const dot = $('statusDot');
  const txt = $('statusText');
  const btn = $('toggleBtn');
  if (s.recording) {
    dot.classList.add('recording');
    btn.classList.add('recording');
    btn.textContent = 'Stop recording';
    txt.textContent = 'Recording network activity';
    $('modeSelect').disabled = true;
    $('scopeSelect').disabled = true;
    $('captureParamsCheck').disabled = true;
  } else {
    dot.classList.remove('recording');
    btn.classList.remove('recording');
    btn.textContent = 'Start recording';
    txt.textContent = 'Idle';
    $('modeSelect').disabled = false;
    $('scopeSelect').disabled = false;
    $('captureParamsCheck').disabled = false;
  }
  
  if (s.recordingMode) {
    $('modeSelect').value = s.recordingMode;
  }
  if (s.recordingScope) {
    $('scopeSelect').value = s.recordingScope;
  }
  if (s.captureParams !== undefined) {
    $('captureParamsCheck').checked = s.captureParams;
  }
  
  $('paramsGroup').style.display = $('modeSelect').value === 'capture_requests' ? 'block' : 'none';

  $('navCount').textContent = s.navigationCount || 0;
  $('reqCount').textContent = s.requestCount || 0;
}

$('modeSelect').addEventListener('change', () => {
  $('paramsGroup').style.display = $('modeSelect').value === 'capture_requests' ? 'block' : 'none';
  chrome.storage.local.set({ recordingMode: $('modeSelect').value });
});

$('scopeSelect').addEventListener('change', () => {
  chrome.storage.local.set({ recordingScope: $('scopeSelect').value });
});

$('captureParamsCheck').addEventListener('change', () => {
  chrome.storage.local.set({ captureParams: $('captureParamsCheck').checked });
});

async function refreshPages() {
  const { navigations = [] } = await send('GET_NAVIGATIONS');
  const wrap = $('pages');
  wrap.innerHTML = '';
  if (navigations.length === 0) {
    const e = document.createElement('div');
    e.className = 'empty';
    e.textContent = 'No pages recorded yet.';
    wrap.appendChild(e);
    return;
  }
  for (const nav of navigations) {
    const item = document.createElement('div');
    item.className = 'page-item';

    const row = document.createElement('div');
    row.className = 'page-row';

    const info = document.createElement('div');
    info.className = 'page-info';

    const title = document.createElement('div');
    title.className = 'page-title';
    title.textContent = nav.title || hostnameOf(nav.url) || nav.url || '(untitled)';

    const urlDiv = document.createElement('div');
    urlDiv.className = 'page-url';
    urlDiv.textContent = nav.url || '';

    const meta = document.createElement('div');
    meta.className = 'page-meta';
    meta.textContent = new Date(nav.startedAt).toLocaleString();

    info.appendChild(title);
    info.appendChild(urlDiv);
    info.appendChild(meta);

    const actions = document.createElement('div');
    actions.className = 'page-actions';

    const viewBtn = document.createElement('button');
    viewBtn.className = 'icon-btn';
    viewBtn.textContent = 'View';

    const exportBtn = document.createElement('button');
    exportBtn.className = 'icon-btn';
    exportBtn.textContent = 'Export';

    actions.appendChild(viewBtn);
    actions.appendChild(exportBtn);

    row.appendChild(info);
    row.appendChild(actions);
    item.appendChild(row);

    const reqList = document.createElement('div');
    reqList.className = 'requests-list';
    item.appendChild(reqList);

    viewBtn.addEventListener('click', async () => {
      if (reqList.classList.contains('open')) {
        reqList.classList.remove('open');
        return;
      }
      reqList.innerHTML = '<div class="empty">Loading...</div>';
      reqList.classList.add('open');
      
      const s = await send('GET_STATE');
      const reqCmd = s.recordingMode === 'collect_domains' ? 'GET_DOMAINS_FOR_PAGE' : 'GET_REQUESTS_FOR_PAGE';
      const response = await send(reqCmd, { pageId: nav.pageId });
      const data = s.recordingMode === 'collect_domains' ? (response.domains || []) : (response.requests || []);
      
      reqList.innerHTML = '';
      if (data.length === 0) {
        reqList.innerHTML = '<div class="empty">No records captured.</div>';
        return;
      }
      for (const r of data) {
        const row = document.createElement('div');
        row.className = 'req';
        const method = document.createElement('span');
        method.className = 'method';
        method.textContent = r.method || '';
        const url = document.createElement('span');
        url.className = 'url';
        url.textContent = r.toDomain ? r.toDomain : shortenUrl(r.url);
        url.title = r.toDomain ? r.toDomain : r.url;
        const status = document.createElement('span');
        status.className = 'status ' + (r.failed ? 'err' : (r.status >= 400 ? 'err' : (r.status > 0 ? 'ok' : 'pending')));
        
        if (r.toDomain) { // Collect domains mode
           method.textContent = 'DOMAIN';
           url.textContent = r.toDomain;
           status.textContent = '';
        } else {
           status.textContent = r.failed ? 'ERR' : (r.status || '...');
        }
        
        row.appendChild(method);
        row.appendChild(url);
        row.appendChild(status);
        reqList.appendChild(row);
      }
    });

    exportBtn.addEventListener('click', async () => {
      const { content, error, type, filename } = await send('EXPORT_DATA', { pageId: nav.pageId });
      if (error) { alert('Export failed: ' + error); return; }
      const fName = filename ? filename : `page-${safeName(nav.title || hostnameOf(nav.url) || 'capture')}-${nav.pageId}`;
      downloadFile(content, type, fName);
    });

    wrap.appendChild(item);
  }
}

function hostnameOf(url) {
  try { return new URL(url).hostname; } catch { return ''; }
}

function shortenUrl(url) {
  try {
    const u = new URL(url);
    const p = u.pathname.length > 40 ? u.pathname.slice(0, 38) + '...' : u.pathname;
    return u.hostname + p + (u.search ? u.search.slice(0, 20) : '');
  } catch {
    return url;
  }
}

function safeName(s) {
  return String(s).replace(/[^a-z0-9_-]+/gi, '_').slice(0, 40);
}

function downloadFile(content, type, filename) {
  let blobStr = typeof content === 'string' ? content : JSON.stringify(content, null, 2);
  const blob = new Blob([blobStr], { type });
  const reader = new FileReader();
  reader.onload = () => {
    chrome.downloads.download({
      url: reader.result,
      filename,
      saveAs: true,
    });
  };
  reader.readAsDataURL(blob);
}

// ---------- Wire up controls ----------

$('toggleBtn').addEventListener('click', async () => {
  const s = await send('GET_STATE');
  if (s.recording) {
    await send('STOP');
  } else {
    const mode = $('modeSelect').value;
    const scope = $('scopeSelect').value;
    const captureParams = $('captureParamsCheck').checked;
    let targetTabId = null;

    if (scope === 'current') {
      const tabs = await chrome.tabs.query({ active: true, currentWindow: true });
      if (tabs.length > 0) {
        targetTabId = tabs[0].id;
      }
    }

    await send('START', { mode, scope, captureParams, targetTabId });
  }
  await refreshState();
  await refreshPages();
});

$('clearBtn').addEventListener('click', async () => {
  if (!confirm('Delete all recorded pages and requests?')) return;
  await send('CLEAR');
  await refreshState();
  await refreshPages();
});

$('exportAllBtn').addEventListener('click', async () => {
  const { content, error, type, filename } = await send('EXPORT_DATA', { pageId: null });
  if (error) { alert('Export failed: ' + error); return; }
  const stamp = new Date().toISOString().replace(/[:.]/g, '-');
  const fName = filename ? filename : `network-recording-${stamp}`;
  downloadFile(content, type, fName);
});

async function refreshStreamingStatus() {
  const s = await send('NATIVE_STATUS');
  const dot = $('streamDot');
  const label = $('streamLabel');
  const fileEl = $('streamFile');
  if (s.connected) {
    dot.classList.add('connected');
    label.textContent = 'Streaming host connected';
    if (s.outputFile) {
      fileEl.textContent = s.outputFile;
      fileEl.style.display = 'block';
    } else {
      fileEl.style.display = 'none';
    }
  } else {
    dot.classList.remove('connected');
    label.textContent = 'Streaming host not connected — run install.bat to set up';
    fileEl.style.display = 'none';
  }
}

// ---------- Init + light polling ----------

(async () => {
  await refreshState();
  await refreshPages();
  await refreshStreamingStatus();
})();

setInterval(refreshState, 1500);
setInterval(refreshStreamingStatus, 3000);
