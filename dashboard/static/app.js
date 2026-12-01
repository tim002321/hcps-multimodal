// 实时数据看板 —— 原生 JS + Chart.js，无构建步骤。
// 数据流：选会话 → 拉历史 → SSE 订阅增量 → 追加到曲线。

const API = '/api/v1';
const MAX_POINTS = 6000;          // 每个通道最多留这么多点，超出丢最旧
const COLORS = ['#1f6feb', '#d29922', '#1a7f37', '#a40e26', '#6f42c1',
                '#0b7285', '#b45309', '#5c6b7a'];

const state = {
  sessionId: null,
  sessions: [],
  series: {},          // channel -> [[ts, value], ...]
  hidden: new Set(),   // 被关掉的通道
  chart: null,
  es: null,
  paused: false,
  windowSec: 60,
  lastTs: 0,
  colorOf: {},
};

const $ = (id) => document.getElementById(id);

function toast(msg, isError = false) {
  const el = $('toast');
  el.textContent = msg;
  el.className = 'toast show' + (isError ? ' err' : '');
  clearTimeout(el._timer);
  el._timer = setTimeout(() => { el.className = 'toast'; }, 3200);
}

async function api(path, options) {
  const res = await fetch(API + path, options);
  if (!res.ok) {
    let message = `HTTP ${res.status}`;
    try {
      const body = await res.json();
      if (body && body.error && body.error.message) message = body.error.message;
    } catch (_) { /* 非 JSON 错误体，保留状态码 */ }
    throw new Error(message);
  }
  if (res.status === 204) return null;
  return res.json();
}

// ------------------------------------------------------------------ 图表
function makeChart() {
  const ctx = $('chart').getContext('2d');
  state.chart = new Chart(ctx, {
    type: 'line',
    data: { datasets: [] },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      animation: false,
      parsing: false,
      normalized: true,
      interaction: { mode: 'nearest', axis: 'x', intersect: false },
      plugins: {
        legend: { display: false },
        tooltip: {
          callbacks: {
            title: (items) => items.length ? formatTime(items[0].parsed.x) : '',
            label: (item) => `${item.dataset.label}: ${fmt(item.parsed.y)}`,
          },
        },
      },
      scales: {
        x: {
          type: 'linear',
          grid: { color: 'rgba(120,130,140,0.12)' },
          ticks: { color: '#6b7280', maxRotation: 0, callback: (v) => formatTime(v) },
        },
        y: {
          grid: { color: 'rgba(120,130,140,0.12)' },
          ticks: { color: '#6b7280' },
        },
      },
    },
  });
}

function formatTime(sec) {
  if (!isFinite(sec)) return '';
  const s = Math.max(0, Math.round(sec));
  const m = Math.floor(s / 60);
  return `${m}:${String(s % 60).padStart(2, '0')}`;
}

function fmt(v) {
  if (!isFinite(v)) return '--';
  return Math.abs(v) >= 100 ? v.toFixed(1) : v.toFixed(3);
}

function channelColor(name, index) {
  if (!state.colorOf[name]) state.colorOf[name] = COLORS[index % COLORS.length];
  return state.colorOf[name];
}

function syncDatasets() {
  const names = Object.keys(state.series);
  const datasets = names.map((name, i) => ({
    label: name,
    data: state.series[name].map(([x, y]) => ({ x, y })),
    borderColor: channelColor(name, i),
    backgroundColor: channelColor(name, i),
    borderWidth: 1.6,
    pointRadius: 0,
    tension: 0.15,
    hidden: state.hidden.has(name),
  }));
  state.chart.data.datasets = datasets;
  $('chan-pill').textContent = `${names.length} 个通道`;
  renderChannelChips(names);
  renderStats();
}

function renderChannelChips(names) {
  const box = $('channels');
  box.innerHTML = '';
  names.forEach((name, i) => {
    const chip = document.createElement('span');
    chip.className = 'chip' + (state.hidden.has(name) ? ' off' : '');
    chip.innerHTML = `<span class="sw" style="background:${channelColor(name, i)}"></span>${name}`;
    chip.title = '点击隐藏 / 显示';
    chip.onclick = () => {
      if (state.hidden.has(name)) state.hidden.delete(name); else state.hidden.add(name);
      const ds = state.chart.data.datasets.find((d) => d.label === name);
      if (ds) ds.hidden = state.hidden.has(name);
      state.chart.update('none');
      renderChannelChips(names);
    };
    box.appendChild(chip);
  });
}

function renderStats() {
  const box = $('stats');
  box.innerHTML = '';
  Object.keys(state.series).forEach((name, i) => {
    const data = state.series[name];
    if (!data.length) return;
    const values = data.map((p) => p[1]);
    const mean = values.reduce((a, b) => a + b, 0) / values.length;
    const last = values[values.length - 1];
    const div = document.createElement('div');
    div.className = 'stat';
    div.innerHTML = `<div class="k" title="${name}">
        <span style="display:inline-block;width:8px;height:8px;border-radius:50%;
          background:${channelColor(name, i)};margin-right:5px"></span>${name}</div>
      <div class="v">${fmt(last)}</div>
      <div class="k">均值 ${fmt(mean)} · ${values.length} 点</div>`;
    box.appendChild(div);
  });
}

function pushPoints(byChannel) {
  let added = 0;
  for (const [channel, points] of Object.entries(byChannel)) {
    const arr = state.series[channel] || (state.series[channel] = []);
    for (const [ts, value] of points) {
      arr.push([ts, Number(value)]);
      if (ts > state.lastTs) state.lastTs = ts;
      added++;
    }
    if (arr.length > MAX_POINTS) arr.splice(0, arr.length - MAX_POINTS);
  }
  if (!added) return;
  syncDatasets();
  updateXRange();
  state.chart.update('none');
  $('point-hint').textContent = ` · 最近 ${formatTime(state.lastTs)}`;
}

function updateXRange() {
  if (!state.chart || !state.lastTs) return;
  const right = state.lastTs;
  const left = Math.max(0, right - state.windowSec);
  state.chart.options.scales.x.min = left;
  state.chart.options.scales.x.max = right;
}

// ------------------------------------------------------------------ 会话
async function loadSessions(keepSelection = true) {
  try {
    state.sessions = await api('/sessions?limit=100');
  } catch (exc) {
    toast('拉取会话失败：' + exc.message, true);
    return;
  }
  const sel = $('sessions');
  const current = keepSelection ? state.sessionId : null;
  sel.innerHTML = '';
  if (!state.sessions.length) {
    sel.innerHTML = '<option value="">（暂无会话）</option>';
    return;
  }
  for (const s of state.sessions) {
    const opt = document.createElement('option');
    opt.value = s.id;
    const label = [s.subject || '未命名', s.task, s.id].filter(Boolean).join(' · ');
    opt.textContent = `${label}（${s.sample_count} 点）`;
    sel.appendChild(opt);
  }
  const pick = current && state.sessions.some((s) => s.id === current)
    ? current : state.sessions[0].id;
  sel.value = pick;
  if (pick !== state.sessionId) selectSession(pick);
}

async function selectSession(sessionId) {
  if (!sessionId) return;
  state.sessionId = sessionId;
  state.series = {};
  state.hidden.clear();
  state.lastTs = 0;
  state.colorOf = {};
  closeStream();
  syncDatasets();
  state.chart.update('none');

  await loadHistory();
  await loadFiles();
  connectStream();
}

async function loadHistory() {
  setEmpty(false);
  try {
    const data = await api(`/sessions/${state.sessionId}/samples?limit=4000`);
    const series = data.series || {};
    Object.keys(series).forEach((name) => {
      state.series[name] = series[name].map(([ts, v]) => [Number(ts), Number(v)]);
      const last = state.series[name][state.series[name].length - 1];
      if (last && last[0] > state.lastTs) state.lastTs = last[0];
    });
    syncDatasets();
    updateXRange();
    state.chart.update('none');
    const empty = !Object.keys(series).length;
    setEmpty(empty);
    if (!empty) $('point-hint').textContent = ` · 已有 ${data.points} 点`;
  } catch (exc) {
    toast('拉取历史数据失败：' + exc.message, true);
  }
}

function setEmpty(show) {
  $('empty').style.display = show ? 'flex' : 'none';
}

// ------------------------------------------------------------------ SSE
function closeStream() {
  if (state.es) { state.es.close(); state.es = null; }
  setConn('idle', '未连接');
}

function setConn(kind, text) {
  $('conn-dot').className = 'dot ' + kind;
  $('conn-text').textContent = text;
}

function connectStream() {
  if (!state.sessionId) return;
  setConn('warn', '连接中');
  const url = `${API}/sessions/${state.sessionId}/stream`;
  const es = new EventSource(url);
  state.es = es;

  es.addEventListener('hello', () => setConn('ok', '已连接'));
  es.addEventListener('samples', (ev) => {
    if (state.paused) return;
    try {
      const payload = JSON.parse(ev.data);
      if (payload.channels) pushPoints(payload.channels);
    } catch (exc) {
      console.warn('解析 SSE 数据失败', exc);
    }
  });
  es.onerror = () => {
    // EventSource 会自己重连，这里只更新状态，不手动重建
    setConn('err', '连接中断，重试中');
  };
  es.onopen = () => setConn('ok', '已连接');
}

// ------------------------------------------------------------------ 文件
async function loadFiles() {
  if (!state.sessionId) return;
  try {
    const files = await api(`/files?session_id=${encodeURIComponent(state.sessionId)}&limit=50`);
    const ul = $('files');
    ul.innerHTML = '';
    if (!files.length) {
      ul.innerHTML = '<li class="hint">这次会话还没有上传文件</li>';
      return;
    }
    for (const f of files) {
      const li = document.createElement('li');
      const size = f.size_bytes > 1048576
        ? (f.size_bytes / 1048576).toFixed(1) + ' MB'
        : (f.size_bytes / 1024).toFixed(0) + ' KB';
      li.innerHTML = `<span class="name" title="${f.filename}">${f.filename}</span>
        <span class="meta">${size}</span>
        <a href="${API}/files/${f.id}/download" target="_blank" rel="noopener">下载</a>`;
      ul.appendChild(li);
    }
  } catch (exc) {
    toast('拉取文件列表失败：' + exc.message, true);
  }
}

function uploadFile() {
  const input = $('file');
  if (!input.files.length) return;
  const file = input.files[0];
  const form = new FormData();
  form.append('file', file);
  if (state.sessionId) form.append('session_id', state.sessionId);

  const bar = $('progress');
  const fill = bar.querySelector('i');
  bar.style.display = 'block';
  fill.style.width = '0%';
  $('upload-btn').disabled = true;

  const xhr = new XMLHttpRequest();
  xhr.open('POST', `${API}/files`);
  xhr.upload.onprogress = (ev) => {
    if (ev.lengthComputable) fill.style.width = (ev.loaded / ev.total * 100).toFixed(0) + '%';
  };
  xhr.onload = () => {
    bar.style.display = 'none';
    $('upload-btn').disabled = false;
    if (xhr.status === 201) {
      toast('上传完成：' + file.name);
      input.value = '';
      loadFiles();
    } else {
      let msg = `上传失败（HTTP ${xhr.status}）`;
      try { msg = JSON.parse(xhr.responseText).error.message || msg; } catch (_) {}
      toast(msg, true);
    }
  };
  xhr.onerror = () => {
    bar.style.display = 'none';
    $('upload-btn').disabled = false;
    toast('上传失败：网络错误', true);
  };
  xhr.send(form);
}

// ------------------------------------------------------------------ 启动
async function boot() {
  makeChart();
  $('version').textContent = '';
  try {
    const health = await fetch('/health').then((r) => r.json());
    $('version').textContent = 'v' + health.version;
  } catch (_) { /* 健康检查失败不影响主流程 */ }

  $('sessions').onchange = (e) => selectSession(e.target.value);
  $('refresh-sessions').onclick = () => loadSessions(true);
  $('window').onchange = (e) => {
    state.windowSec = Number(e.target.value);
    updateXRange();
    state.chart.update('none');
  };
  $('pause').onclick = () => {
    state.paused = !state.paused;
    $('pause').textContent = state.paused ? '继续' : '暂停';
    toast(state.paused ? '已暂停曲线（数据仍在后台接收）' : '已恢复');
  };
  $('upload-btn').onclick = uploadFile;
  $('file').onchange = () => {
    $('upload-btn').disabled = !$('file').files.length;
  };

  await loadSessions(false);
}

document.addEventListener('DOMContentLoaded', boot);
