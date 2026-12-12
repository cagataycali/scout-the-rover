/* 
scout dashboard — client logic.
WS chat streaming · camera polling · telemetry · joystick · voice · config.
*/
'use strict';

const $ = (id) => document.getElementById(id);
const LS = window.localStorage;
// cache-buster of this build (Cloudflare caches /js + /css for hours, keyed by ?v=)
const ASSET_V = ((document.querySelector('script[src*="js/app.js"]') || {}).src || '').split('v=')[1] || '1';
const authToken = () => (window.SCOUT_TOKEN || LS.getItem('scout_token') || '');
const withAuth = (h = {}) => (authToken() ? { ...h, Authorization: `Bearer ${authToken()}` } : h);


// connection config 
// WS URL is a parameter: ?ws=... query → localStorage → page origin.
function defaultBase() {
  const q = new URLSearchParams(location.search).get('ws');
  if (q) return q.replace(/\/$/, '');
  const saved = LS.getItem('scout_ws');
  if (saved) return saved.replace(/\/$/, '');
  return location.origin; // e.g. http://host:8080
}
function httpBase() {
  let b = defaultBase();
  if (b.startsWith('ws://')) b = 'http://' + b.slice(5);
  else if (b.startsWith('wss://')) b = 'https://' + b.slice(6);
  return b;
}
function wsBase() {
  let b = defaultBase();
  if (b.startsWith('http://')) return 'ws://' + b.slice(7);
  if (b.startsWith('https://')) return 'wss://' + b.slice(8);
  return b;
}

// toasts 
function toast(msg, kind = '') {
  const host = $('toastHost');
  const el = document.createElement('div');
  el.className = `toast ${kind}`;
  el.textContent = msg;
  host.appendChild(el);
  setTimeout(() => { el.style.opacity = '0'; el.style.transition = 'opacity .3s'; }, 2200);
  setTimeout(() => el.remove(), 2600);
}

// chat log
const chatLog = $('chatLog');
const nearBottom = () => chatLog.scrollHeight - chatLog.scrollTop - chatLog.clientHeight < 80;
function scrollChat(force) { if (force || nearBottom()) chatLog.scrollTop = chatLog.scrollHeight; }
function addMsg(text, cls, md) {
  const el = document.createElement('div');
  el.className = `msg ${cls}` + (md ? ' md' : '');
  if (md) el.innerHTML = renderMd(text); else el.textContent = text;
  chatLog.insertBefore(el, typingEl.isConnected ? typingEl : null);
  scrollChat(true);
  return el;
}

// Small, safe markdown: everything is HTML-escaped first, then **bold**, *italic*, `code`,
// ```fences```, [links](https://…), #-headings and -/1. lists are turned back into markup.
const escHtml = (s) => String(s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
function renderMd(src) {
  const code = [];
  let s = String(src || '').replace(/```[\w-]*\n?([\s\S]*?)(?:```|$)/g, (_, c) => { code.push(c.replace(/\n$/, '')); return `\u0000${code.length - 1}\u0000`; });
  s = escHtml(s)
    .replace(/`([^`\n]+)`/g, '<code>$1</code>')
    .replace(/\*\*([^*\n]+)\*\*/g, '<b>$1</b>')
    .replace(/(^|[\s(])\*([^*\n]+)\*(?=[\s).,!?:;]|$)/g, '$1<i>$2</i>')
    .replace(/\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>');
  const out = []; let list = null, para = [];
  const flushPara = () => { if (para.length) { out.push(`<p>${para.join('<br>')}</p>`); para = []; } };
  const closeList = () => { if (list) { out.push(`</${list}>`); list = null; } };
  for (const ln of s.split('\n')) {
    let m;
    if ((m = ln.match(/^\s*[-*•]\s+(.*)/)) || (m = ln.match(/^\s*\d+[.)]\s+(.*)/))) {
      const kind = /^\s*\d/.test(ln) ? 'ol' : 'ul';
      flushPara(); if (list !== kind) { closeList(); out.push(`<${kind}>`); list = kind; }
      out.push(`<li>${m[1]}</li>`); continue;
    }
    closeList();
    if ((m = ln.match(/^#{1,4}\s+(.*)/))) { flushPara(); out.push(`<p class="md-h">${m[1]}</p>`); continue; }
    if (!ln.trim()) { flushPara(); continue; }
    para.push(ln);
  }
  flushPara(); closeList();
  return out.join('').replace(/\u0000(\d+)\u0000/g, (_, i) => `<pre><code>${escHtml(code[+i])}</code></pre>`);
}

// tool calls → expandable cards: name + one-line args, photos inline, input/result on tap
const toolEls = {};        // tool id → card
function argLine(input) {
  if (input == null) return '';
  if (typeof input === 'string') return input.slice(0, 90);
  return Object.entries(input).map(([k, v]) => `${k}=${typeof v === 'object' ? JSON.stringify(v) : v}`).join(' ').slice(0, 90);
}
function toolCard(id, name, opts = {}) {
  let el = id && toolEls[id];
  if (!el) {
    el = document.createElement('div');
    el.className = 'tool-card running';
    el.innerHTML = `<button class="tc-head" type="button"><span class="spin"></span><span class="tc-name"></span><span class="tc-args"></span><span class="tc-chev">${window.ScoutIcons ? ScoutIcons.icon('chevron') : '▾'}</span></button>
      <div class="tc-imgs"></div><div class="tc-body"><pre class="tc-in"></pre><pre class="tc-out"></pre></div>`;
    el.querySelector('.tc-head').onclick = () => el.classList.toggle('open');
    el.querySelector('.tc-name').textContent = name || 'tool';
    if (opts.voice) el.classList.add('voice');
    chatLog.insertBefore(el, typingEl.isConnected ? typingEl : null);
    if (id) toolEls[id] = el;
    scrollChat(true);
  }
  return el;
}
function toolUpdate(m) {
  const el = toolCard(m.id, m.name);
  if (m.name) el.querySelector('.tc-name').textContent = m.name;
  if (m.input !== undefined) {
    el.querySelector('.tc-args').textContent = argLine(m.input);
    el.querySelector('.tc-in').textContent = typeof m.input === 'string' ? m.input : JSON.stringify(m.input, null, 2);
  }
  if (m.status && m.status !== 'start' && m.status !== 'input') {
    el.classList.remove('running');
    el.classList.add(m.status === 'error' ? 'error' : 'done');
    const out = el.querySelector('.tc-out');
    out.textContent = (m.result || '') + (m.n_images && !(m.images || []).length ? `\n[${m.n_images} image${m.n_images > 1 ? 's' : ''}]` : '');
    const imgs = el.querySelector('.tc-imgs');
    (m.images || []).forEach((src) => {
      const im = document.createElement('img'); im.src = src; im.alt = `${m.name || 'tool'} image`;
      im.onclick = () => openLightbox(src);
      imgs.appendChild(im);
    });
    scrollChat();
  }
  return el;
}
function openLightbox(src) {
  const lb = document.createElement('div'); lb.className = 'lightbox';
  lb.innerHTML = `<img alt="" />`; lb.querySelector('img').src = src;
  lb.onclick = () => lb.remove(); document.body.appendChild(lb);
}

// "scout is thinking…" row while a turn runs (until the first words or tool call arrive)
const typingEl = document.createElement('div');
typingEl.className = 'typing'; typingEl.innerHTML = '<span></span><span></span><span></span><em>thinking</em>';
let turnBusy = false;
function setBusy(b) {
  turnBusy = b;
  if (b && !typingEl.isConnected) { chatLog.appendChild(typingEl); scrollChat(true); }
  if (!b && typingEl.isConnected) typingEl.remove();
  $('chatPane').classList.toggle('busy', b);
}

// WebSocket chat
let chatWs = null;
let curBotEl = null;       // streaming assistant bubble
let curBotText = '';
let reasonEl = null;       // faded reasoning block of the current turn

function setConn(state) {
  const s = $('connState');
  s.textContent = state;
  s.className = state === 'online' ? 'live' : (state === 'offline' ? 'off' : '');
}

function connectChat() {
  try { if (chatWs) { chatWs.onclose = null; chatWs.close(); } } catch (_) {}
  const url = `${wsBase()}/ws/chat` + (authToken() ? `?token=${encodeURIComponent(authToken())}` : '');
  setConn('connecting…');
  chatWs = new WebSocket(url);

  chatWs.onopen = () => { setConn('online'); };
  chatWs.onclose = () => { setConn('offline'); if (turnBusy) { setBusy(false); addMsg('connection dropped mid-turn — scout may still be working; reload to see the result', 'sys'); } setTimeout(connectChat, 2500); };
  chatWs.onerror = () => { setConn('offline'); };

  chatWs.onmessage = (ev) => {
    let m; try { m = JSON.parse(ev.data); } catch { return; }
    switch (m.type) {
      case 'token': {
        if (!curBotEl) { curBotEl = addMsg('', 'bot', true); curBotText = ''; }
        curBotText += m.data || '';
        curBotEl.innerHTML = renderMd(curBotText);
        scrollChat();
        break;
      }
      case 'tool': {
        if (m.status === 'start') { curBotEl = null; curBotText = ''; }   // words after a tool go below it
        toolUpdate(m);
        break;
      }
      case 'reasoning': {
        if (!reasonEl) { reasonEl = addMsg('', 'reason'); reasonEl.dataset.text = ''; }
        reasonEl.dataset.text += m.data || '';
        reasonEl.textContent = reasonEl.dataset.text;
        scrollChat();
        break;
      }
      case 'done': {
        if (!curBotText && m.text) {
          if (curBotEl) curBotEl.innerHTML = renderMd(m.text); else addMsg(m.text, 'bot', true);
        }
        curBotEl = null; curBotText = ''; reasonEl = null;
        setBusy(false);
        break;
      }
      case 'error': {
        addMsg('⚠ ' + m.error, 'sys err');
        curBotEl = null; reasonEl = null;
        setBusy(false);
        break;
      }
      case 'control_ack': break;
    }
  };
}

function sendChat(textArg) {
  const inp = $('cmdInput');
  const text = (typeof textArg === 'string' ? textArg : inp.value).trim();
  if (!text) return;
  if (!chatWs || chatWs.readyState !== 1) { toast('not connected', 'err'); return; }
  showPane('chat');
  addMsg(text, 'user');
  chatWs.send(JSON.stringify({ type: 'chat', text }));
  if (typeof textArg !== 'string') inp.value = '';
  curBotEl = null; reasonEl = null;
  setBusy(true);
}

$('btnSend').addEventListener('click', () => sendChat());
$('cmdInput').addEventListener('keydown', (e) => { if (e.key === 'Enter' && !e.isComposing) sendChat(); });
document.querySelectorAll('[data-suggest]').forEach((b) => b.addEventListener('click', () => sendChat(b.dataset.suggest)));

// conversation so far (the server's dashboard agent is shared by every tab and device)
async function loadHistory() {
  try {
    const r = await fetch(`${httpBase()}/api/chat/history`, { headers: withAuth() });
    if (!r.ok) return;
    const { items = [] } = await r.json();
    if (!items.length || chatLog.querySelector('.msg.user, .msg.bot, .tool-card')) return;
    const sep = document.createElement('div'); sep.className = 'msg sys hist-sep'; sep.textContent = 'earlier';
    chatLog.appendChild(sep);
    items.forEach((it) => {
      if (it.kind === 'user') addMsg(it.text, 'user');
      else if (it.kind === 'bot') addMsg(it.text, 'bot', true);
      else if (it.kind === 'tool') toolUpdate({ ...it, status: it.status === 'start' ? 'success' : it.status });
    });
    $('chatPane').classList.add('has-history');
    scrollChat(true);
  } catch {}
}

// voice-session tool calls show up as cards too (no inputs/results on that stream)
window.ScoutChat = {
  voiceTool(m) { const el = toolCard(m.id || `v${Date.now()}`, m.name, { voice: true }); setTimeout(() => { el.classList.remove('running'); el.classList.add('done'); }, 1500); },
};

// chat | activity tabs
function showPane(which) {
  document.querySelectorAll('.ptab').forEach((t) => t.classList.toggle('on', t.dataset.pane === which));
  $('chatLog').classList.toggle('hidden', which !== 'chat');
  $('actLog').classList.toggle('hidden', which !== 'activity');
  if (which === 'activity') { actSeen(); pollActivity(); }
}
document.querySelectorAll('.ptab').forEach((t) => t.addEventListener('click', () => showPane(t.dataset.pane)));

// activity feed: what thinker / telegram did (voice_bridge log), newest first, polled
let actLastId = 0, actSeenId = +(LS.getItem('scout_act_seen') || 0), actTimer = null;
const SRC_ICON = { thinker: 'thinker', telegram: 'telegram', agent: 'chat', manual: 'activity' };
function relTime(iso) {
  const t = Date.parse(iso || ''); if (!t) return '';
  const s = (Date.now() - t) / 1000;
  if (s < 60) return 'now';
  if (s < 3600) return `${Math.floor(s / 60)}m`;
  if (s < 86400) return `${Math.floor(s / 3600)}h`;
  return new Date(t).toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
}
function actSeen() {
  actSeenId = Math.max(actSeenId, actLastId); LS.setItem('scout_act_seen', actSeenId);
  $('actBadge').classList.add('hidden');
}
async function pollActivity() {
  clearTimeout(actTimer);
  try {
    const r = await fetch(`${httpBase()}/api/activity?after=${actLastId}&limit=${actLastId ? 50 : 40}`, { headers: withAuth() });
    const { items = [] } = r.ok ? await r.json() : {};
    const log = $('actLog');
    if (!actLastId && !items.length) log.innerHTML = '<div class="msg sys">nothing in the last 7 days — when the thinker or Telegram do something, it shows up here</div>';
    if (items.length && !actLastId) log.innerHTML = '';
    items.slice().reverse().forEach((it) => {           // oldest of the batch first, each prepended
      const el = document.createElement('div');
      el.className = `act act-${it.source}` + (it.importance >= 2 ? ' urgent' : '');
      const ico = window.ScoutIcons ? ScoutIcons.icon(SRC_ICON[it.source] || 'activity') : '';
      el.innerHTML = `<div class="act-meta">${ico}<span class="act-src"></span><time></time></div><div class="act-body"></div>`;
      el.querySelector('.act-src').textContent = it.source;
      const tm = el.querySelector('time'); tm.dateTime = it.ts || ''; tm.textContent = relTime(it.ts);
      tm.title = it.ts ? new Date(it.ts).toLocaleString() : '';
      const body = el.querySelector('.act-body');
      if (it.action) { const b = document.createElement('b'); b.textContent = it.action; body.appendChild(b);
        if (it.why) { const w = document.createElement('span'); w.className = 'act-why'; w.textContent = it.why; body.appendChild(w); } }
      else body.textContent = it.text || '';
      log.insertBefore(el, log.firstChild);
    });
    if (items.length) actLastId = Math.max(actLastId, ...items.map((i) => i.id));
    log.querySelectorAll('time').forEach((t) => { t.textContent = relTime(t.dateTime); });
    const unseen = actLastId > actSeenId;
    if ($('actLog').classList.contains('hidden')) {
      $('actBadge').classList.toggle('hidden', !unseen);
    } else actSeen();
    window.dispatchEvent(new CustomEvent('scout-activity', { detail: items }));
  } catch {}
  actTimer = setTimeout(pollActivity, document.hidden ? 30000 : 8000);
}

// telemetry — pushed by /ws/cam twice a second; this poll is the slow fallback
let lastTelemetry = null, lastTeleAt = 0, lampClickAt = 0;
function renderTelemetry(d) {
  lastTelemetry = d; lastTeleAt = Date.now();
  const bat = d.battery ?? d.battery_level ?? '--';
  $('vBattery').textContent = (bat === '--') ? '--' : `${Math.round(bat)}%`;
  const pillB = $('pillBattery');
  pillB.className = 'pill' + (bat !== '--' && bat < 15 ? ' crit' : (bat !== '--' && bat < 30 ? ' warn' : ''));
  pillB.title = bat === '--' ? 'battery' : `battery ${Math.round(bat)}%`;
  if (window.ScoutIcons) $('icoBattery').innerHTML = ScoutIcons.battery(bat === '--' ? 0 : bat);
  const sig = d.signal_level ?? d.signal;
  $('vSignal').textContent = sig != null ? `${sig}/5` : '--';
  $('pillSignal').title = sig != null ? `signal ${sig}/5` : 'signal';
  $('pillSignal').className = 'pill' + (sig != null && sig <= 1 ? ' warn' : '');
  if (window.ScoutIcons) $('icoSignal').innerHTML = ScoutIcons.signal(sig ?? 0);
  // indoors there is never a fix: grey, not an alarm (and hidden on phones, see CSS)
  const gpsOk = (d.gps_signal ?? 0) > 0 && (d.latitude ?? 1000) !== 1000;
  $('vGps').textContent = gpsOk ? 'fix' : 'no fix';
  $('pillGps').className = 'pill' + (gpsOk ? ' ok' : ' muted');
  if ((typeof d.lamp === 'number' || typeof d.lamp === 'boolean') && Date.now() - lampClickAt > 4000) {
    lampOn = !!d.lamp; $('btnLamp').classList.toggle('on', lampOn);   // keep the lamp chip honest
  }
  const spd = +(d.speed ?? 0);
  $('hudSpeed').textContent = `${(Number.isFinite(spd) ? spd : 0).toFixed(1)} m/s`;
  $('hudOrient').textContent = `${Math.round(d.orientation ?? 0)}°`;
}
async function pollTelemetry() {
  if (Date.now() - lastTeleAt < 4000) return;        // the camera socket is delivering it
  try {
    const r = await fetch(`${httpBase()}/api/telemetry`, { headers: withAuth() });
    if (!r.ok) throw 0;
    renderTelemetry(await r.json());
  } catch {
    $('vBattery').textContent = '--';
  }
}

// camera — one WebSocket (/ws/cam) pushes JPEG frames from the media hub, sized for this
// screen: the big view ~8 fps, the picture-in-picture at half rate. Polling is the fallback.
let frontFirst = true; // which cam is the big one
const bigView = () => (frontFirst ? 'front' : 'rear');
let camWs = null, camFails = 0, camPolling = false, camPollTimer = null;
const camStat = { front: { at: 0, fps: 0, still: 0, times: [] }, rear: { at: 0, fps: 0, still: 0, times: [] } };
let showBoxes = LS.getItem('scout_boxes') !== '0';

function camCfg() {
  const W = $('camFront').clientWidth || 640;
  const want = Math.round(W * Math.min(2, window.devicePixelRatio || 1) / 160) * 160;
  return { type: 'cfg', big: bigView(), w_big: Math.max(480, Math.min(1600, want)), w_pip: 400, fps: 8, dets: showBoxes };
}
function sendCamCfg() { if (camWs && camWs.readyState === 1) camWs.send(JSON.stringify(camCfg())); }

function showFrame(view, blob, still) {
  const el = view === bigView() ? $('camFront') : $('camRear');
  const url = URL.createObjectURL(blob);
  const prev = el.dataset.url;
  el.onload = () => { if (prev && prev !== el.dataset.url) URL.revokeObjectURL(prev); };
  el.src = url; el.dataset.url = url;
  const st = camStat[view], now = performance.now();
  // frames per second over the last 2 s (a burst of two frames can't spike it)
  st.times.push(now);
  while (st.times.length && now - st.times[0] > 2000) st.times.shift();
  st.fps = st.times.length >= 3 ? (st.times.length - 1) * 1000 / Math.max(500, now - st.times[0]) : 0;
  st.at = now; st.still = still;
}

function connectCam() {
  if (camPolling || document.hidden) return;
  try { if (camWs) { camWs.onclose = null; camWs.close(); } } catch {}
  camWs = new WebSocket(`${wsBase()}/ws/cam` + (authToken() ? `?token=${encodeURIComponent(authToken())}` : ''));
  camWs.binaryType = 'arraybuffer';
  camWs.onopen = () => { sendCamCfg(); };
  camWs.onmessage = (ev) => {
    if (typeof ev.data === 'string') {
      let m; try { m = JSON.parse(ev.data); } catch { return; }
      if (m.type === 'dets') drawBoxes(m);
      else if (m.type === 'tele' && m.data) renderTelemetry(m.data);
      return;
    }
    camFails = 0;
    const dv = new DataView(ev.data);
    showFrame(dv.getUint8(0) ? 'rear' : 'front', new Blob([new Uint8Array(ev.data, 5)], { type: 'image/jpeg' }), dv.getUint32(1));
  };
  camWs.onclose = () => {
    camWs = null;
    if (document.hidden) return;                       // reopened on visibilitychange
    if (++camFails >= 4) { camPolling = true; pollCameras(); toast('camera stream unavailable — polling instead', 'err'); return; }
    setTimeout(connectCam, 800 * camFails);
  };
}

// fallback: the old request-per-frame path through the SDK
async function pollCam(view, imgEl) {
  try {
    const r = await fetch(`${httpBase()}/api/frame/${view}`, { headers: withAuth() });
    if (!r.ok) return;
    const d = await r.json();
    const b64 = d[`${view}_frame`];
    if (b64) { imgEl.src = `data:image/jpeg;base64,${b64}`; const st = camStat[view]; st.at = performance.now(); st.still = 0; }
  } catch {}
}
function pollCameras() {
  clearTimeout(camPollTimer);
  if (!camPolling) return;
  if (!document.hidden) { pollCam(bigView(), $('camFront')); pollCam(frontFirst ? 'rear' : 'front', $('camRear')); }
  camPollTimer = setTimeout(pollCameras, 700);
}

document.addEventListener('visibilitychange', () => {
  if (document.hidden) { try { if (camWs) camWs.close(); } catch {} }
  else if (_booted && !camPolling && !camWs) connectCam();
});
let camResizeT = null;
window.addEventListener('resize', () => { clearTimeout(camResizeT); camResizeT = setTimeout(sendCamCfg, 400); });

// frame health: fps on the tag, and a loud STALE / FROZEN overlay when the picture stops
// (a frozen frame looks exactly like a still room — you must not drive on it)
function camHealth() {
  const st = camStat[bigView()], now = performance.now();
  const age = st.at ? (now - st.at) : Infinity;
  const frozen = st.still > 2500 ? st.still + (st.at ? now - st.at : 0) : 0;
  const stale = age > 2500;
  const wrap = document.querySelector('.camera-wrap');
  const bad = _booted && (stale || frozen > 0);
  wrap.classList.toggle('stale', bad);
  const secs = Math.round((stale ? age : frozen) / 1000);
  $('camStale').textContent = !bad ? '' : !st.at ? 'waiting for camera…' : stale ? `no new frames · ${secs}s` : `picture frozen · ${secs}s`;
  $('camTag').textContent = `${bigView().toUpperCase()}${st.fps && !bad ? ` · ${Math.round(st.fps)} fps` : ''}`;
}
setInterval(camHealth, 500);

function updateCamTag() { camHealth(); }
function swapCams() {
  frontFirst = !frontFirst;
  const a = $('camFront'), b = $('camRear');           // swap the pictures now, the stream follows
  [a.src, b.src] = [b.src, a.src]; [a.dataset.url, b.dataset.url] = [b.dataset.url, a.dataset.url];
  clearBoxes(); updateCamTag(); sendCamCfg();
  if (camPolling) pollCameras();
}

$('btnSwap').addEventListener('click', swapCams);
// tap the small PIP to promote it to the big view
$('camRear').addEventListener('click', swapCams);

// YOLO boxes over the big view (normalized boxes → the object-fit:cover picture)
let boxesClearT = null;
function clearBoxes() { $('camBoxes').innerHTML = ''; }
function drawBoxes(m) {
  clearTimeout(boxesClearT);
  boxesClearT = setTimeout(clearBoxes, 1500);
  const host = $('camBoxes');
  if (!showBoxes || m.cam !== bigView() || m.age_ms > 1500) { clearBoxes(); return; }
  const img = $('camFront'), W = img.clientWidth, H = img.clientHeight;
  const iw = img.naturalWidth || 16, ih = img.naturalHeight || 9;
  const sc = Math.max(W / iw, H / ih), dw = iw * sc, dh = ih * sc, ox = (W - dw) / 2, oy = (H - dh) / 2;
  host.innerHTML = '';
  (m.dets || []).forEach((d) => {
    const [x1, y1, x2, y2] = d.box;
    const el = document.createElement('div'); el.className = 'cbox';
    el.style.left = `${ox + x1 * dw}px`; el.style.top = `${oy + y1 * dh}px`;
    el.style.width = `${(x2 - x1) * dw}px`; el.style.height = `${(y2 - y1) * dh}px`;
    const lb = document.createElement('span'); lb.textContent = `${d.cls} ${Math.round((d.conf || 0) * 100)}%`;
    el.appendChild(lb); host.appendChild(el);
  });
}
function setBoxes(on) {
  showBoxes = on; LS.setItem('scout_boxes', on ? '1' : '0');
  $('btnBoxes').classList.toggle('on', on);
  if (!on) clearBoxes();
  sendCamCfg();
}
$('btnBoxes').addEventListener('click', () => setBoxes(!showBoxes));
$('btnBoxes').classList.toggle('on', showBoxes);

// lamp toggle
let lampOn = false;
$('btnLamp').addEventListener('click', async () => {
  lampOn = !lampOn; lampClickAt = Date.now();
  $('btnLamp').classList.toggle('on', lampOn);
  try {
    await fetch(`${httpBase()}/api/lamp`, {
      method: 'POST', headers: withAuth({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({ on: lampOn }),
    });
  } catch { toast('lamp failed', 'err'); }
});

// snapshot: the full-resolution frame straight from the rover, not the resized stream
$('btnSnap').addEventListener('click', async () => {
  const view = bigView();
  let href = $('camFront').src;
  try {
    const r = await fetch(`${httpBase()}/api/frame/${view}`, { headers: withAuth() });
    const d = r.ok ? await r.json() : {};
    if (d[`${view}_frame`]) href = `data:image/jpeg;base64,${d[`${view}_frame`]}`;
  } catch {}
  const a = document.createElement('a');
  a.href = href; a.download = `scout-${view}-${new Date().toISOString().replace(/[:.]/g, '-')}.jpg`; a.click();
  toast('snapshot saved', 'ok');
});

// joystick (touch + mouse)
const joyDock = $('joyDock'), joy = $('joystick'), knob = $('joyKnob');
let joyActive = false, joyTimer = null;
let curLinear = 0, curAngular = 0;
let manualAt = 0;                                   // last time this screen sent a drive command

// Drive mode: the joystick dock. On phones it takes the chat's place below the camera.
function setDriveMode(on) {
  joyDock.classList.toggle('show', on);
  document.body.classList.toggle('drive-mode', on);
  $('btnJoy').classList.toggle('on', on);
  setTimeout(sendCamCfg, 250);                      // the camera may have changed size
}
$('btnJoy').addEventListener('click', () => setDriveMode(!joyDock.classList.contains('show')));
$('btnJoyHide').addEventListener('click', () => setDriveMode(false));

// The server keeps only the newest command and stops the rover ~0.45 s after they stop coming.
function sendDrive() {
  if (curLinear === 0 && curAngular === 0) return;
  if (chatWs && chatWs.readyState === 1) {
    chatWs.send(JSON.stringify({ type: 'control', linear: curLinear, angular: curAngular, duration: 0.3 }));
    manualAt = Date.now();
  }
  updateHudCmd();
}
function sendManualStop() {                         // let go of the stick / keys: stop the manual drive only
  if (chatWs && chatWs.readyState === 1) chatWs.send(JSON.stringify({ type: 'stop' }));
  updateHudCmd();
}
// STOP button / Space: stop now AND hold every agent's motion for 5 s (shared emergency stop)
function emergencyStop() {
  KEYS.w = KEYS.a = KEYS.s = KEYS.d = false;
  if (kbTimer) { clearInterval(kbTimer); kbTimer = null; }
  clearInterval(joyTimer); joyTimer = null; joyActive = false;
  joyReset();
  if (chatWs && chatWs.readyState === 1) chatWs.send(JSON.stringify({ type: 'estop' }));
  else toast('not connected — STOP not sent', 'err');
  toast('STOP — agents held for 5 s', 'err');
}

// HUD: an arrow + percentage for the command this screen is sending
const ARROWS = ['↑', '↗', '→', '↘', '↓', '↙', '←', '↖'];
function updateHudCmd() {
  const el = $('hudCmd'); if (!el) return;
  const mag = Math.max(Math.abs(curLinear), Math.abs(curAngular));
  if (!mag) { el.classList.add('hidden'); return; }
  const a = Math.atan2(curAngular, curLinear);                       // 0 = forward, +π/2 = turn right
  el.textContent = `${ARROWS[(Math.round(a / (Math.PI / 4)) + 8) % 8]} ${Math.round(mag * 100)}%`;
  el.classList.remove('hidden');
}

function joyMove(clientX, clientY) {
  const rect = joy.getBoundingClientRect();
  const cx = rect.left + rect.width / 2, cy = rect.top + rect.height / 2;
  let dx = clientX - cx, dy = clientY - cy;
  const R = rect.width / 2 - knob.offsetWidth / 2;
  const dist = Math.hypot(dx, dy);
  if (dist > R) { dx = dx / dist * R; dy = dy / dist * R; }
  knob.style.transform = `translate(${dx}px, ${dy}px)`;
  // the speed slider scales the stick too (it used to only affect the keyboard)
  curAngular = +(dx / R * driveSpeed).toFixed(2);     // right knob = turn right (server corrects sign)
  curLinear = +(-dy / R * driveSpeed).toFixed(2);     // up = +linear (forward)
  updateHudCmd();
}
function joyReset() {
  knob.style.transform = 'translate(0,0)';
  curLinear = 0; curAngular = 0;
  updateHudCmd();
}
function joyStreamStart() {
  if (joyTimer) return;
  joyTimer = setInterval(sendDrive, 150);
}
function joyStreamStop() {
  clearInterval(joyTimer); joyTimer = null;
  sendManualStop();
}

function pStart(e) { joyActive = true; joyStreamStart(); pMove(e); sendDrive(); }
function pMove(e) {
  if (!joyActive) return;
  const t = e.touches ? e.touches[0] : e;
  joyMove(t.clientX, t.clientY);
  e.preventDefault();
}
function pEnd() { if (!joyActive) return; joyActive = false; joyReset(); joyStreamStop(); }

joy.addEventListener('touchstart', pStart, { passive: false });
joy.addEventListener('touchmove', pMove, { passive: false });
joy.addEventListener('touchend', pEnd);
joy.addEventListener('touchcancel', pEnd);
joy.addEventListener('mousedown', pStart);
window.addEventListener('mousemove', pMove);
window.addEventListener('mouseup', () => { if (joyActive) pEnd(); });

$('btnEstop').addEventListener('click', emergencyStop);

// ─── WASD keyboard driving ──────────────────────────────────────────────
// W/S = forward/back, A/D = turn left/right, Space = emergency STOP.
// Hold multiple keys to combine (e.g. W+D = forward-right arc).
// Speed is adjustable: [ / ] step down/up, 1-5 set presets, Shift = turbo.
const KEYS = { w:false, a:false, s:false, d:false };
let driveSpeed = +(LS.getItem('scout_drive_speed') || 0.55);   // 0..1
let kbTimer = null;
const SPEED_STEPS = [0.20, 0.35, 0.55, 0.80, 1.00];

function setDriveSpeed(v) {
  driveSpeed = Math.max(0.1, Math.min(1, +v.toFixed(2)));
  LS.setItem('scout_drive_speed', driveSpeed);
  const el = $('driveSpeedHud');
  if (el) el.textContent = `${Math.round(driveSpeed * 100)}%`;
  const sl = $('driveSpeedSlider');
  if (sl) sl.value = String(driveSpeed);
}

function kbComputeAndStream() {
  // turbo with Shift
  const spd = KEYS._turbo ? Math.min(1, driveSpeed * 1.4) : driveSpeed;
  let lin = (KEYS.w ? 1 : 0) - (KEYS.s ? 1 : 0);
  let ang = (KEYS.d ? 1 : 0) - (KEYS.a ? 1 : 0);  // D=right(+) A=left(-); server corrects hardware sign
  curLinear = +(lin * spd).toFixed(2);
  curAngular = +(ang * spd).toFixed(2);
  if (curLinear === 0 && curAngular === 0) {
    if (kbTimer) { clearInterval(kbTimer); kbTimer = null; sendManualStop(); }   // only if we were driving
    updateHudCmd();
    return;
  }
  sendDrive();
  if (!kbTimer) kbTimer = setInterval(sendDrive, 150);
}

function isTypingTarget(t) {
  const tag = (t && t.tagName || '').toLowerCase();
  return tag === 'input' || tag === 'textarea' || (t && t.isContentEditable);
}

window.addEventListener('keydown', (e) => {
  if (isTypingTarget(e.target)) return;        // don't hijack chat/config typing
  const k = e.key.toLowerCase();
  if (k in KEYS) { KEYS[k] = true; KEYS._turbo = e.shiftKey; kbComputeAndStream(); e.preventDefault(); return; }
  if (k === ' ') { emergencyStop(); e.preventDefault(); return; }
  if (k === '[') { setDriveSpeed(driveSpeed - 0.1); e.preventDefault(); return; }
  if (k === ']') { setDriveSpeed(driveSpeed + 0.1); e.preventDefault(); return; }
  if (k >= '1' && k <= '5') { setDriveSpeed(SPEED_STEPS[+k - 1]); e.preventDefault(); return; }
});
window.addEventListener('keyup', (e) => {
  if (isTypingTarget(e.target)) return;
  const k = e.key.toLowerCase();
  if (k in KEYS) { KEYS[k] = false; KEYS._turbo = e.shiftKey; kbComputeAndStream(); e.preventDefault(); }
});
// stop driving if the tab loses focus (prevents runaway rover)
window.addEventListener('blur', () => {
  KEYS.w = KEYS.a = KEYS.s = KEYS.d = false; kbComputeAndStream();
  if (joyActive) pEnd();
});

// optional speed slider wiring (if present in DOM)
(function () {
  const sl = $('driveSpeedSlider');
  if (sl) { sl.addEventListener('input', () => setDriveSpeed(+sl.value)); }
  setDriveSpeed(driveSpeed);
})();

// Who is driving? When the wheels turn and nobody on this screen is steering, a banner names
// the driver — this chat's agent turn, the thinker (when its drive switch is on), or "on its own"
// (Telegram / voice / another screen) — with STOP right there.
let movingSince = 0, lastThinkerAct = null;
window.addEventListener('scout-activity', (e) => {
  const t = (e.detail || []).filter((i) => i.source === 'thinker').sort((a, b) => b.id - a.id)[0];
  if (t && (!lastThinkerAct || t.id > lastThinkerAct.id)) lastThinkerAct = t;
});
function personaOn(name) {
  const sn = window.ScoutPersonas && ScoutPersonas.snapshot;
  return !!(sn && sn.personas && sn.personas[name] && sn.personas[name].on);
}
function autonomyCheck() {
  const t = lastTelemetry || {};
  const fresh = Date.now() - lastTeleAt < 3000;
  const moving = fresh && ((+t.rpm_max || 0) > 3 || Math.abs(+t.speed || 0) > 0.05);
  const manual = Date.now() - manualAt < 1500;
  movingSince = moving && !manual ? (movingSince || Date.now()) : 0;
  const thinkerArmed = personaOn('thinker') && personaOn('thinker_drive');
  const show = !!movingSince && Date.now() - movingSince > 500;
  $('camBanner').classList.toggle('hidden', !show);
  if (show) {
    $('camBannerWho').textContent = turnBusy ? 'scout is driving (your chat)' : thinkerArmed ? 'the thinker is driving' : 'rover moving — not from this screen';
    const recent = lastThinkerAct && Date.now() - Date.parse(lastThinkerAct.ts) < 120000;
    $('camBannerWhy').textContent = thinkerArmed && recent && !turnBusy ? (lastThinkerAct.action || lastThinkerAct.text || '') : 'STOP halts it and holds every agent for 5 s';
    $('cbDriveOff').classList.toggle('hidden', !thinkerArmed || turnBusy);
  }
  $('camArmed').classList.toggle('hidden', !thinkerArmed || show);
}
setInterval(autonomyCheck, 400);

async function thinkerDriveOff() {
  try {
    const r = await fetch(`${httpBase()}/api/personas/thinker_drive`, {
      method: 'POST', headers: withAuth({ 'Content-Type': 'application/json' }), body: JSON.stringify({ action: 'off' }),
    });
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    toast('thinker drive off — it can still watch and report', 'ok');
  } catch (e) { toast('could not turn thinker drive off: ' + e.message, 'err'); }
  if (window.ScoutPersonas) ScoutPersonas.refresh();
}
$('cbStop').addEventListener('click', emergencyStop);
$('cbDriveOff').addEventListener('click', () => { emergencyStop(); thinkerDriveOff(); });
$('camArmed').addEventListener('click', () => { if (confirm('Stop the thinker from moving the rover? It keeps observing and reporting.')) thinkerDriveOff(); });

// voice (browser mic ↔ /ws/voice)
// The AudioContext runs at the device's native rate (forcing 16 kHz breaks Firefox and was the
// wrong rate for OpenAI Realtime, which wants 24 kHz). The server's voice_meta says which rate
// the model takes (in_rate) and which it speaks (rate); the mic is resampled to in_rate here.
let voiceWs = null, audioCtx = null, micStream = null, micNode = null, micSrc = null, micSink = null;
let playTime = 0, voiceRate = 24000, voiceInRate = 0, voiceOn = false, micLive = false;
const voicePlaying = new Set();          // scheduled AudioBufferSourceNodes (flushed on barge-in)
const voiceLines = {};                   // transcript content_id → chat bubble
let resample = null;

function setMicState(state) {               // off | connecting | live
  const b = $('btnMic');
  b.classList.toggle('connecting', state === 'connecting');
  b.classList.toggle('rec', state === 'live');
  b.title = state === 'live' ? 'voice on — tap to stop' : state === 'connecting' ? 'connecting voice…' : 'talk to scout';
}

// Streaming resampler: box-filter decimation going down (48k → 24k/16k), linear interpolation going up.
function makeResampler(from, to) {
  if (!from || !to || from === to) return (x) => x;
  const ratio = from / to;
  let carry = new Float32Array(0), pos = 0;
  return (input) => {
    const buf = new Float32Array(carry.length + input.length);
    buf.set(carry); buf.set(input, carry.length);
    const out = [];
    if (ratio >= 1) {
      while (pos + ratio <= buf.length) {
        const a = Math.floor(pos), b = Math.max(a + 1, Math.floor(pos + ratio));
        let s = 0; for (let i = a; i < b; i++) s += buf[i];
        out.push(s / (b - a)); pos += ratio;
      }
    } else {
      while (pos + 1 < buf.length) {
        const a = Math.floor(pos), f = pos - a;
        out.push(buf[a] * (1 - f) + buf[a + 1] * f); pos += ratio;
      }
    }
    const keep = Math.floor(pos);
    carry = buf.slice(keep); pos -= keep;
    return Float32Array.from(out);
  };
}

// Echo guard with barge-in. Browsers' echoCancellation often misses Web Audio playback (it is
// not a WebRTC stream), so scout heard itself and answered its own words. While scout's voice is
// playing, the mic sends silence unless it is clearly louder than scout's echo for ~0.2 s: that is
// you talking over it → stop playback at once and send the last 0.4 s so the model hears it all.
const echoGuard = { level: 0, loud: 0, barged: false, warmUntil: 0, inWindow: false, preroll: [], dropAudio: false, dropSince: 0 };
const EG = { tail: 0.35, warm: 0.5, ratio: 2.0, minRms: 0.02, hold: 0.2, preroll: 0.4 };

function scoutSpeaking() {
  return !!audioCtx && playTime > audioCtx.currentTime - EG.tail;
}

function toI16(x) {
  const i16 = new Int16Array(x.length);
  for (let i = 0; i < x.length; i++) {
    const s = Math.max(-1, Math.min(1, x[i]));
    i16[i] = s < 0 ? s * 0x8000 : s * 0x7fff;
  }
  return i16;
}

function echoVerdict(f32) {          // 'open' | 'echo' | 'barge'
  const g = echoGuard, now = audioCtx.currentTime, secs = f32.length / audioCtx.sampleRate;
  if (!scoutSpeaking()) { g.inWindow = false; g.loud = 0; return 'open'; }
  if (!g.inWindow) { g.inWindow = true; g.barged = false; g.loud = 0; g.warmUntil = now + EG.warm; }
  if (g.barged) return 'open';
  let e = 0; for (let i = 0; i < f32.length; i++) e += f32[i] * f32[i];
  const rms = Math.sqrt(e / Math.max(1, f32.length));
  if (now < g.warmUntil) { g.level = Math.max(g.level * 0.97, rms); return 'echo'; }
  const thr = Math.max(EG.minRms, EG.ratio * g.level);
  if (rms > thr) {
    g.loud += secs;
    if (g.loud >= EG.hold) { g.barged = true; g.loud = 0; return 'barge'; }
    return 'echo';
  }
  g.loud = Math.max(0, g.loud - secs);
  g.level = Math.max(rms, g.level * Math.pow(0.5, secs / 1.5));   // echo peak, 1.5 s half-life
  return 'echo';
}

function sendMic(f32) {
  if (!micLive || !voiceWs || voiceWs.readyState !== 1) return;
  const verdict = echoVerdict(f32);
  const x = resample(f32);
  if (!x.length) return;
  const g = echoGuard;
  if (verdict === 'echo') {                          // scout's own voice: remember it, send silence
    g.preroll.push(x);
    let n = g.preroll.reduce((a, c) => a + c.length, 0);
    while (g.preroll.length && n - g.preroll[0].length >= EG.preroll * voiceInRate) n -= g.preroll.shift().length;
    voiceWs.send(new Int16Array(x.length).buffer);
    return;
  }
  if (verdict === 'barge') {                         // you talked over scout: hush now, send what it missed
    flushPlayback();
    g.dropAudio = true; g.dropSince = Date.now();    // ignore the rest of that reply
    for (const c of g.preroll) voiceWs.send(toI16(c).buffer);
  }
  g.preroll = [];
  voiceWs.send(toI16(x).buffer);
}

async function startMic() {
  resample = makeResampler(audioCtx.sampleRate, voiceInRate);
  micSrc = audioCtx.createMediaStreamSource(micStream);
  micSink = audioCtx.createGain(); micSink.gain.value = 0; micSink.connect(audioCtx.destination);
  try {
    await audioCtx.audioWorklet.addModule(`js/mic-worklet.js?v=${ASSET_V}`);
    micNode = new AudioWorkletNode(audioCtx, 'mic-tap');
    micNode.port.onmessage = (e) => sendMic(e.data);
  } catch (_) {                                  // older Safari: no AudioWorklet
    micNode = audioCtx.createScriptProcessor(2048, 1, 1);
    micNode.onaudioprocess = (e) => sendMic(e.inputBuffer.getChannelData(0));
  }
  micSrc.connect(micNode); micNode.connect(micSink);
  micLive = true;
}

async function startVoice() {
  if (voiceOn) return;
  voiceOn = true; voiceInRate = 0; micLive = false;
  Object.assign(echoGuard, { level: 0, loud: 0, barged: false, inWindow: false, preroll: [], dropAudio: false });
  setMicState('connecting');
  // Created inside the tap so iOS lets it make sound; native rate, no sampleRate option.
  audioCtx = new (window.AudioContext || window.webkitAudioContext)();
  try { await audioCtx.resume(); } catch {}
  try {
    micStream = await navigator.mediaDevices.getUserMedia({ audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true } });
  } catch { toast('mic permission denied', 'err'); stopVoice(true); return; }
  if (!voiceOn) return;                           // tapped off while the permission prompt was up

  voiceWs = new WebSocket(`${wsBase()}/ws/voice` + (authToken() ? `?token=${encodeURIComponent(authToken())}` : ''));
  voiceWs.binaryType = 'arraybuffer';
  voiceWs.onmessage = async (ev) => {
    let m; try { m = JSON.parse(ev.data); } catch { return; }
    if (m.type === 'voice_meta') {
      voiceRate = m.rate || 24000;
      if (!voiceInRate) {                         // first meta = session ready → open the mic
        voiceInRate = m.in_rate || m.rate || 24000;
        try { await startMic(); setMicState('live'); toast('listening…', 'ok'); }
        catch (e) { toast('mic failed: ' + e.message, 'err'); stopVoice(true); }
      }
    }
    else if (m.type === 'response_start') { echoGuard.dropAudio = false; }
    else if (m.type === 'audio') {
      // after you talked over scout, drop the rest of that reply until the next one starts
      // (4 s cap in case the server never saw it as an interruption)
      if (echoGuard.dropAudio && Date.now() - echoGuard.dropSince < 4000) return;
      echoGuard.dropAudio = false;
      playPcm(m.data);
    }
    else if (m.type === 'barge_in') { flushPlayback(); echoGuard.dropAudio = false; }
    else if (m.type === 'transcript') { voiceTranscript(m); }
    else if (m.type === 'tool' && m.status === 'start' && window.ScoutChat) { window.ScoutChat.voiceTool(m); }
    else if (m.type === 'error') { toast(m.error, 'err'); }
  };
  voiceWs.onclose = () => { if (voiceOn) { stopVoice(true); toast('voice ended'); } };
  voiceWs.onerror = () => { toast('voice connection error', 'err'); };
}

function voiceTranscript(m) {
  const id = `${m.role}:${m.id || 'x'}`;
  let line = voiceLines[id];
  if (!line) {
    if (!m.text && !m.final) return;
    line = voiceLines[id] = { el: addMsg('', m.role === 'assistant' ? 'bot voice' : 'user voice'), text: '' };
  }
  line.text = m.final ? (m.text || line.text) : line.text + (m.text || '');
  line.el.textContent = line.text;
  if (m.final) delete voiceLines[id];
  chatLog.scrollTop = chatLog.scrollHeight;
}

function playPcm(b64) {
  if (!audioCtx) return;
  const bin = atob(b64);
  const len = bin.length >> 1;
  if (!len) return;
  const buf = audioCtx.createBuffer(1, len, voiceRate);
  const ch = buf.getChannelData(0);
  for (let i = 0; i < len; i++) {
    const lo = bin.charCodeAt(i * 2), hi = bin.charCodeAt(i * 2 + 1);
    let v = (hi << 8) | lo; if (v >= 0x8000) v -= 0x10000;
    ch[i] = v / 0x8000;
  }
  const node = audioCtx.createBufferSource();
  node.buffer = buf; node.connect(audioCtx.destination);
  const now = audioCtx.currentTime;
  if (playTime < now + 0.03) playTime = now + 0.03;   // small cushion against crackle
  node.start(playTime); playTime += buf.duration;
  voicePlaying.add(node); node.onended = () => voicePlaying.delete(node);
}

// barge-in: you spoke over scout → drop everything still queued so it stops talking at once
function flushPlayback() {
  voicePlaying.forEach((n) => { try { n.stop(); } catch {} });
  voicePlaying.clear();
  playTime = 0;
}

function stopVoice(silent) {
  voiceOn = false; micLive = false;
  setMicState('off');
  flushPlayback();
  try { if (micSrc) micSrc.disconnect(); } catch {}
  try { if (micNode) { micNode.disconnect(); if (micNode.port) micNode.port.onmessage = null; } } catch {}
  try { if (micStream) micStream.getTracks().forEach(t => t.stop()); } catch {}
  try { if (voiceWs && voiceWs.readyState <= 1) { if (voiceWs.readyState === 1) voiceWs.send(JSON.stringify({ type: 'stop' })); voiceWs.close(); } } catch {}
  try { if (audioCtx) audioCtx.close(); } catch {}
  audioCtx = null; micStream = null; micNode = null; micSrc = null; micSink = null; playTime = 0; voiceWs = null;
  Object.keys(voiceLines).forEach((k) => delete voiceLines[k]);
  if (!silent) toast('voice off');
}

$('btnMic').addEventListener('click', () => { voiceOn ? stopVoice() : startVoice(); });

// settings drawer 
const drawer = $('drawer'), scrim = $('drawerScrim');
// drawer tabs: Agent · Personas · Access · Advanced (Save & apply only where there is something to save)
function showDrawerTab(name) {
  document.querySelectorAll('.dtab').forEach((t) => t.classList.toggle('on', t.dataset.dtab === name));
  document.querySelectorAll('.dpane').forEach((p) => p.classList.toggle('hidden', p.dataset.dpane !== name));
  $('drawerFoot').classList.toggle('hidden', name === 'personas' || name === 'access');
  LS.setItem('scout_dtab', name);
  if (name === 'personas' && window.ScoutPersonas) ScoutPersonas.renderSection();
  if (name === 'access') { loadPasskeys(); loadTokens(); }
}
document.querySelectorAll('.dtab').forEach((t) => t.addEventListener('click', () => showDrawerTab(t.dataset.dtab)));

function openDrawer(tab) {
  loadConfig(); drawer.classList.remove('hidden'); scrim.classList.remove('hidden');
  showDrawerTab(typeof tab === 'string' ? tab : (LS.getItem('scout_dtab') || 'agent'));
}
function closeDrawer() { drawer.classList.add('hidden'); scrim.classList.add('hidden'); }
$('btnSettings').addEventListener('click', () => openDrawer());
$('btnCloseDrawer').addEventListener('click', closeDrawer);
$('btnCloseDrawer2').addEventListener('click', closeDrawer);
scrim.addEventListener('click', closeDrawer);

// passkey management (multi-admin)
function passkeyMsg(t, err) {
  const el = $('passkeyMsg'); if (!el) return;
  el.textContent = t || ''; el.className = 'passkey-msg' + (err ? ' err' : '');
}

async function loadPasskeys() {
  const sec = $('passkeySection'); if (!sec) return;
  const list = $('passkeyList');
  if (!window.ScoutAuth) { sec.style.display = 'none'; return; }
  try {
    const creds = await ScoutAuth.listCredentials();
    sec.style.display = '';
    list.innerHTML = '';
    creds.forEach((c) => {
      const row = document.createElement('div');
      row.className = 'passkey-row' + (c.current ? ' current' : '');
      const when = c.created ? new Date(c.created * 1000).toLocaleDateString() : '';
      row.innerHTML = `
        <input class="pk-name" value="${(c.name || 'passkey').replace(/"/g, '&quot;')}" data-id="${c.id}" aria-label="passkey name" />
        <span class="pk-meta">${c.current ? 'this device · ' : ''}added ${when}</span>
        <button class="pk-del icon-btn" data-id="${c.id}" title="revoke" aria-label="revoke">${ScoutIcons.icon('close')}</button>`;
      list.appendChild(row);
    });
    // rename on blur/enter
    list.querySelectorAll('.pk-name').forEach((inp) => {
      const save = async () => {
        try { await ScoutAuth.renameCredential(inp.dataset.id, inp.value.trim()); passkeyMsg('✓ renamed'); }
        catch (e) { passkeyMsg('✗ ' + e.message, true); }
      };
      inp.addEventListener('blur', save);
      inp.addEventListener('keydown', (e) => { if (e.key === 'Enter') inp.blur(); });
    });
    // delete
    list.querySelectorAll('.pk-del').forEach((btn) => {
      btn.addEventListener('click', async () => {
        if (!confirm('Revoke this passkey? That device will no longer be able to drive scout.')) return;
        try {
          await ScoutAuth.deleteCredential(btn.dataset.id);
          passkeyMsg('✓ revoked');
          loadPasskeys();
        } catch (e) { passkeyMsg('✗ ' + e.message, true); }
      });
    });
  } catch (e) {
    // auth disabled or unavailable → hide section
    sec.style.display = 'none';
  }
}

(function wirePasskeyAdd() {
  const btn = $('btnAddPasskey'); if (!btn) return;
  btn.addEventListener('click', async () => {
    const label = prompt('Name this passkey (e.g. "Cagatay\'s iPhone", "YubiKey-blue"):', 'new passkey');
    if (label === null) return;
    btn.disabled = true; passkeyMsg('Waiting for your authenticator…');
    try {
      await ScoutAuth.enrollAdditional(label.trim() || 'passkey');
      passkeyMsg('✓ passkey enrolled');
      loadPasskeys();
    } catch (e) { passkeyMsg('✗ ' + (e.message || 'failed'), true); }
    finally { btn.disabled = false; }
  });
})();

// device tokens (⚙️ Access): list / create / revoke — passkey sessions only (server enforces)
function tokMsg(t, err) { const el = $('tokMsg'); el.textContent = t || ''; el.className = 'passkey-msg' + (err ? ' err' : ''); }
function shortDate(sec) { return sec ? new Date(sec * 1000).toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' }) : ''; }
async function loadTokens() {
  const list = $('tokenList');
  try {
    const r = await fetch(`${httpBase()}/api/auth/tokens`, { headers: withAuth() });
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    const d = await r.json();
    $('tokenSection').classList.toggle('readonly', !d.can_manage);
    list.innerHTML = '';
    if (!d.can_manage) { list.innerHTML = '<div class="token-empty">Sign in with a passkey on this device to manage device tokens.</div>'; return; }
    if (!d.tokens.length) list.innerHTML = '<div class="token-empty">No device tokens yet.</div>';
    d.tokens.forEach((t) => {
      const row = document.createElement('div'); row.className = 'token-row' + (t.expired ? ' expired' : '');
      const used = t.last_used ? `used ${relTime(new Date(t.last_used * 1000).toISOString())}` : 'not used since restart';
      row.innerHTML = `<span class="tk-name"></span><span class="tk-meta">${t.expired ? 'expired' : 'expires ' + shortDate(t.exp)} · ${used}</span>`
        + `<button class="icon-btn tk-del" title="revoke" aria-label="revoke"></button>`;
      row.querySelector('.tk-name').textContent = t.name;
      const del = row.querySelector('.tk-del'); del.innerHTML = ScoutIcons.icon('close');
      del.addEventListener('click', async () => {
        if (!confirm(`Revoke "${t.name}"? Anything using this token stops working immediately.`)) return;
        try {
          const rr = await fetch(`${httpBase()}/api/auth/tokens/revoke`, { method: 'POST', headers: withAuth({ 'Content-Type': 'application/json' }), body: JSON.stringify({ jti: t.jti }) });
          if (!rr.ok) throw new Error((await rr.json().catch(() => ({}))).detail || `HTTP ${rr.status}`);
          tokMsg(`✓ revoked "${t.name}"`); loadTokens();
        } catch (e) { tokMsg('✗ ' + e.message, true); }
      });
      list.appendChild(row);
    });
  } catch (e) { list.innerHTML = ''; tokMsg('✗ could not load tokens: ' + e.message, true); }
}
$('btnTokMint').addEventListener('click', async () => {
  const name = $('tokName').value.trim();
  if (!name) { $('tokName').focus(); tokMsg('give it a name first', true); return; }
  try {
    const r = await fetch(`${httpBase()}/api/auth/tokens`, { method: 'POST', headers: withAuth({ 'Content-Type': 'application/json' }), body: JSON.stringify({ name, days: +$('tokDays').value }) });
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || `HTTP ${r.status}`);
    const d = await r.json();
    $('tokNewVal').textContent = d.token; $('tokNew').classList.remove('hidden');
    $('tokName').value = ''; tokMsg(`✓ created "${d.name}", expires ${shortDate(d.exp)}`); loadTokens();
  } catch (e) { tokMsg('✗ ' + e.message, true); }
});
$('btnTokCopy').addEventListener('click', async () => {
  try { await navigator.clipboard.writeText($('tokNewVal').textContent); toast('token copied', 'ok'); }
  catch { const rg = document.createRange(); rg.selectNodeContents($('tokNewVal')); const sel = getSelection(); sel.removeAllRanges(); sel.addRange(rg); toast('selected — copy it', 'ok'); }
});

// model picker: the provider's real model list, plus "custom…" for anything else
async function loadModels(current) {
  const sel = $('cfgModelSel'), inp = $('cfgModel');
  const fill = (ids, cur) => {
    sel.innerHTML = '';
    const list = ids.includes(cur) || !cur ? ids : [cur, ...ids];
    list.forEach((id) => { const o = document.createElement('option'); o.value = o.textContent = id; sel.appendChild(o); });
    const o = document.createElement('option'); o.value = '__custom'; o.textContent = 'custom…'; sel.appendChild(o);
    sel.value = cur || (list[0] || '__custom');
    inp.classList.toggle('hidden', sel.value !== '__custom');
  };
  fill([], current);
  try {
    const r = await fetch(`${httpBase()}/api/models`, { headers: withAuth() });
    const m = await r.json();
    fill(m.text_models || [], m.current || current);
    $('cfgProvider').textContent = m.provider || '';
    $('effortField').classList.toggle('hidden', m.provider !== 'openai');
    const vs = $('cfgVoiceModel'); const vcur = m.voice_current || '';
    vs.innerHTML = '<option value="">provider default</option>';
    [...new Set([...(m.voice_models || []), ...(vcur ? [vcur] : [])])].forEach((id) => { const o = document.createElement('option'); o.value = o.textContent = id; vs.appendChild(o); });
    vs.value = vcur;
    if (m.error) $('cfgModelHint').textContent = m.error;
  } catch { /* keep the current value + custom */ }
}
$('cfgModelSel').addEventListener('change', () => {
  const custom = $('cfgModelSel').value === '__custom';
  $('cfgModel').classList.toggle('hidden', !custom);
  if (custom) $('cfgModel').focus();
});
function chosenModel() { const v = $('cfgModelSel').value; return v === '__custom' ? $('cfgModel').value.trim() : v; }

// model badge (chat header): which brain is answering
function setModelBadge(id) {
  const b = $('modelBadge'); if (!b) return;
  b.textContent = id || ''; b.classList.toggle('hidden', !id); b.title = id ? `model: ${id} — tap to change` : '';
}
$('modelBadge').addEventListener('click', () => openDrawer('agent'));

let _envState = {}, _envOrig = {}, _loadedPrompt = '';
async function loadConfig() {
  $('cfgWsUrl').value = LS.getItem('scout_ws') || defaultBase();
  try {
    const r = await fetch(`${httpBase()}/api/config`, { headers: withAuth() });
    const c = await r.json();
    $('cfgPrompt').value = _loadedPrompt = c.system_prompt || '';
    $('cfgPromptTag').textContent = c.is_default_prompt ? 'default' : 'customized';
    $('cfgModel').value = c.model_id || '';
    loadModels(c.model_id || '');
    setModelBadge(c.model_id);
    $('cfgEffort').value = c.reasoning_effort || '';
    $('cfgVoiceProvider').value = c.voice_provider || 'openai';
    $('cfgVoiceName').value = c.voice_name || '';
    $('cfgSdkUrl').value = c.rover_sdk_url || '';
    _envState = { ...(c.env || {}) }; _envOrig = { ...(c.env || {}) };
    const vs = $('cfgVoiceModel');      // keep the saved voice model selectable even if the model list fails
    if (c.voice_model && ![...vs.options].some((o) => o.value === c.voice_model)) { const o = document.createElement('option'); o.value = o.textContent = c.voice_model; vs.appendChild(o); }
    vs.value = c.voice_model || '';
    renderEnv();
  } catch { toast('config load failed', 'err'); }
}

function renderEnv() {
  const list = $('envList'); list.innerHTML = '';
  Object.keys(_envState).sort().forEach((k) => {
    if (k.startsWith('#')) return;
    const row = document.createElement('div');
    row.className = 'env-row';
    row.innerHTML = `<span class="ek" title="${k}">${k}</span>`;
    const inp = document.createElement('input');
    inp.value = _envState[k] || '';
    inp.dataset.key = k;
    inp.placeholder = 'value';
    row.appendChild(inp);
    list.appendChild(row);
  });
}

$('btnEnvAdd').addEventListener('click', () => {
  const k = $('envNewKey').value.trim(); const v = $('envNewVal').value;
  if (!k) return;
  _envState[k] = v;
  $('envNewKey').value = ''; $('envNewVal').value = '';
  renderEnv();
});

$('btnResetPrompt').addEventListener('click', async () => {
  try {
    await fetch(`${httpBase()}/api/config`, {
      method: 'POST', headers: withAuth({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({ reset_prompt: true }),
    });
    await loadConfig();
    toast('prompt reset', 'ok');
  } catch { toast('reset failed', 'err'); }
});

$('btnSaveCfg').addEventListener('click', async () => {
  // ws url is client-side
  const ws = $('cfgWsUrl').value.trim();
  if (ws) { LS.setItem('scout_ws', ws); }

  // only env values that were edited or added (sending the whole list used to overwrite the model picked above)
  const env = {};
  document.querySelectorAll('#envList input').forEach((inp) => {
    if (inp.value !== (_envOrig[inp.dataset.key] ?? null)) env[inp.dataset.key] = inp.value;
  });

  const model = chosenModel();
  if (!model) { toast('pick a model (or type a custom id)', 'err'); showDrawerTab('agent'); return; }
  const body = {
    model_id: model,
    reasoning_effort: $('cfgEffort').value,
    voice_provider: $('cfgVoiceProvider').value,
    voice_model: $('cfgVoiceModel').value,
    voice_name: $('cfgVoiceName').value.trim(),
    rover_sdk_url: $('cfgSdkUrl').value.trim(),
    env,
  };
  // only send the prompt when it was edited (sending it unchanged used to mark it "customized")
  if ($('cfgPrompt').value !== _loadedPrompt) body.system_prompt = $('cfgPrompt').value;
  try {
    const r = await fetch(`${httpBase()}/api/config`, {
      method: 'POST', headers: withAuth({ 'Content-Type': 'application/json' }),
      body: JSON.stringify(body),
    });
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || `HTTP ${r.status}`);
    setModelBadge(model);
    toast('saved — next message uses the new settings', 'ok');
    closeDrawer();
    // reconnect chat in case ws url changed
    connectChat();
  } catch (e) { toast('save failed: ' + e.message, 'err'); }
});

// boot — deferred until the auth gate releases (auth.js calls window.scoutBoot)
let _booted = false;
window.scoutBoot = function scoutBoot() {
  if (_booted) return; _booted = true;
  connectChat();
  loadHistory();
  pollActivity();
  pollTelemetry(); setInterval(pollTelemetry, 2000);
  connectCam();
  fetch(`${httpBase()}/api/config`, { headers: withAuth() }).then((r) => r.ok && r.json()).then((c) => c && setModelBadge(c.model_id)).catch(() => {});
};
// Fallback: if auth.js isn't present / gate never runs, boot after a tick.
setTimeout(() => { if (!_booted && document.getElementById('authGate') && document.getElementById('authGate').classList.contains('hidden')) window.scoutBoot(); }, 50);
// If there's no gate element at all (auth removed), boot immediately.
if (!document.getElementById('authGate')) window.scoutBoot();
