/* phone — scout's SMS console (Hologram SIM in the rover's modem).
   Renders into #phonePane. Talks to /api/phone/* (see phone_channel.py).
   Uses app.js globals httpBase() + toast(); withAuth() when the build has it.
   Polls the local SMS log every 10 s so inbound texts toast even with the
   drawer closed; status (SIM / carrier / cell location) every 30 s. */
(() => {
  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const base = () => (typeof httpBase === 'function' ? httpBase() : '');
  const hdrs = (h) => (typeof withAuth === 'function' ? withAuth(h) : h);
  const say = (m, k) => (typeof toast === 'function' ? toast(m, k) : console.log(m));
  const MAX = 480;
  let lastId = 0, msgs = [], st = null, primed = false;

  const api = async (path, opts = {}) => {
    const r = await fetch(`${base()}${path}`, { ...opts, headers: hdrs({ 'Content-Type': 'application/json', ...(opts.headers || {}) }) });
    const body = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(body.error || body.detail || `HTTP ${r.status}`);
    return body;
  };

  const when = (ts) => {
    const t = Date.parse(String(ts || '').replace(' ', 'T') + (/[zZ+]/.test(String(ts).slice(10)) ? '' : 'Z'));
    if (!t) return '';
    const s = (Date.now() - t) / 1000;
    if (s < 60) return 'just now';
    if (s < 3600) return `${Math.floor(s / 60)} min ago`;
    if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
    return new Date(t).toLocaleDateString();
  };
  const STATUS = { replied: 'replied', sent: 'accepted by Hologram', error: 'failed', echo: 'own test', ignored: 'ignored',
                   awaiting_sender: 'finding sender…', received: 'received' };

  function skeleton(host) {
    host.innerHTML = `
      <div class="sms-head">
        <div><div class="sms-num" id="smsNum">—</div><small id="smsSim" class="env-hint">loading…</small></div>
        <span class="sms-dot" id="smsDot" title="modem"></span>
      </div>
      <div class="sms-thread" id="smsThread"><small class="env-hint">no texts yet</small></div>
      <div class="sms-compose">
        <input id="smsTo" list="smsPeers" placeholder="to: +1 555 123 4567" autocomplete="off" />
        <datalist id="smsPeers"></datalist>
        <textarea id="smsText" rows="2" maxlength="${MAX}" placeholder="message from scout's number…"></textarea>
        <div class="sms-actions">
          <small class="env-hint" id="smsCount">0/${MAX}</small>
          <button class="chip" id="smsDevice" title="deliver this text TO the rover's own modem (diagnostic)">→ modem</button>
          <button class="chip on" id="smsSend">send SMS</button>
        </div>
      </div>
      <details class="sms-setup" id="smsSetup">
        <summary>Receiving texts (webhook)</summary>
        <div id="smsHook"></div>
      </details>`;
    $('smsText').oninput = () => { $('smsCount').textContent = `${$('smsText').value.length}/${MAX}`; };
    $('smsSend').onclick = send;
    $('smsDevice').onclick = toModem;
    $('smsText').onkeydown = (e) => { if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) send(); };
  }

  function renderStatus() {
    if (!st || !$('smsNum')) return;
    $('smsNum').textContent = st.number || 'no number';
    const s = st.sim || {};
    const dot = $('smsDot');
    dot.className = `sms-dot ${s.online ? 'on' : s.sim_state === 'LIVE' ? 'idle' : 'off'}`;
    dot.title = s.online ? 'modem online' : 'modem offline (texts queue until it reconnects)';
    if (!st.configured) { $('smsSim').textContent = 'HOLOGRAM_API_KEY not set'; return; }
    if (s.error) { $('smsSim').textContent = `Hologram: ${s.error}`; return; }
    const loc = s.cell_location;
    const where = loc ? ` · <a href="https://www.openstreetmap.org/?mlat=${loc.lat}&mlon=${loc.lon}#map=12/${loc.lat}/${loc.lon}" target="_blank" rel="noopener">cell ≈ ${(+loc.lat).toFixed(3)}, ${(+loc.lon).toFixed(3)} ±${Math.round((loc.range_m || 0) / 1000)} km</a>` : '';
    const seen = s.online ? 'online now' : s.session_end ? `last online ${when(s.session_end)}` : 'never seen';
    const gb = s.data_used_bytes ? ` · ${(s.data_used_bytes / 1e9).toFixed(2)} GB this cycle` : '';
    $('smsSim').innerHTML = `SIM ${esc(s.sim_state || '?')}${s.pending && s.pending.length ? ' (' + esc(s.pending.join(', ')) + ')' : ''} · ${esc(s.network || '?')} ${esc(s.rat || '')} · ${seen}${gb}${where}`;

    const hook = st.webhook_url;
    const poll = st.poll_seconds > 0
      ? `Backup: polling Hologram every ${st.poll_seconds} s ${st.poller_alive ? '✓' : '(not running)'}${st.poll_last_ok ? ` · last ok ${when(new Date(+st.poll_last_ok * 1000).toISOString())}` : ''}${st.poll_last_error ? ` · last error: ${esc(st.poll_last_error.split(' ').slice(1).join(' '))}` : ''}`
      : 'Polling off (HOLOGRAM_POLL_SECONDS=0): webhook only.';
    $('smsHook').innerHTML = `
      ${hook ? `<div class="sms-hook"><code id="smsHookUrl">${esc(hook)}</code><button class="chip" id="smsCopy">copy</button></div>` : '<small class="env-hint">Set HOLOGRAM_WEBHOOK_SECRET to get a webhook URL.</small>'}
      <ol class="env-hint sms-steps">
        <li>Hologram dashboard → <b>Alerts</b> → New alert.</li>
        <li>Event tag <code>${esc(st.webhook_tag)}</code> (an SMS reached the SIM), SIM <b>${esc(st.number)}</b>.</li>
        <li>Action: <b>Webhook</b>, method POST, URL above. Leave the body as Hologram's default.</li>
      </ol>
      <small class="env-hint">${poll}</small><br/>
      <small class="env-hint">Full agent for: ${st.allowed_numbers.length ? esc(st.allowed_numbers.join(', ')) : '<b>nobody yet</b> (set HOLOGRAM_ALLOWED_NUMBERS)'} · everyone else: ${st.public_mode === 'ignore' ? 'ignored' : 'chat-only reply'}</small>`;
    const c = $('smsCopy');
    if (c) c.onclick = () => navigator.clipboard.writeText(hook).then(() => say('webhook URL copied', 'ok'));
  }

  function renderThread() {
    const host = $('smsThread'); if (!host) return;
    if (!msgs.length) { host.innerHTML = '<small class="env-hint">no texts yet: text the number above, or send one below</small>'; return; }
    const atBottom = host.scrollHeight - host.scrollTop - host.clientHeight < 40;
    host.innerHTML = msgs.slice().reverse().map((m) => {
      const cls = m.direction === 'in' ? 'in' : m.direction === 'out' ? 'out' : 'dev';
      const who = m.direction === 'in' ? (m.peer || 'unknown') : m.direction === 'out' ? `→ ${m.peer}` : '→ modem';
      const bad = m.status === 'error' ? ' bad' : '';
      return `<div class="sms-msg ${cls}${bad}" ${m.peer && m.direction === 'in' ? `data-peer="${esc(m.peer)}"` : ''} title="${esc(m.detail || '')}">
        <div class="sms-meta">${esc(who)} · ${when(m.ts)}${m.source && m.direction !== 'in' ? ' · ' + esc(m.source) : ''} · <span>${esc(STATUS[m.status] || m.status)}</span></div>
        <div class="sms-body">${esc(m.body)}</div>
        ${m.detail && (m.status === 'error' || m.status === 'awaiting_sender') ? `<div class="sms-detail">${esc(m.detail)}</div>` : ''}
      </div>`;
    }).join('');
    host.querySelectorAll('.sms-msg[data-peer]').forEach((el) => { el.onclick = () => { $('smsTo').value = el.dataset.peer; $('smsText').focus(); }; });
    if (atBottom || !primed) host.scrollTop = host.scrollHeight;
    const peers = [...new Set(msgs.filter((m) => m.peer && m.direction !== 'to_device').map((m) => m.peer))];
    $('smsPeers').innerHTML = peers.map((p) => `<option value="${esc(p)}">`).join('');
    if (!$('smsTo').value && peers.length) $('smsTo').value = peers[0];
  }

  async function loadStatus() {
    try { st = await api('/api/phone/status'); renderStatus(); } catch (e) { if ($('smsSim')) $('smsSim').textContent = `phone API: ${e.message}`; }
  }

  async function loadMessages() {
    try {
      const { messages } = await api('/api/phone/messages?limit=80');
      const fresh = messages.filter((m) => m.id > lastId);
      if (primed) fresh.filter((m) => m.direction === 'in').reverse()
        .forEach((m) => say(`📱 SMS from ${m.peer || 'unknown'}: ${m.body.slice(0, 80)}`, 'ok'));
      if (messages.length) lastId = Math.max(lastId, ...messages.map((m) => m.id));
      const changed = fresh.length || JSON.stringify(messages.map((m) => [m.id, m.status, m.peer])) !== JSON.stringify(msgs.map((m) => [m.id, m.status, m.peer]));
      msgs = messages; primed = true;
      if (changed) renderThread();
    } catch (_) { /* auth not ready yet / server restarting */ }
  }

  async function send() {
    const to = $('smsTo').value.trim(), text = $('smsText').value.trim();
    if (!to || !text) return say('need a number and a message', 'err');
    $('smsSend').disabled = true;
    try { await api('/api/phone/send', { method: 'POST', body: JSON.stringify({ to, text }) }); $('smsText').value = ''; $('smsText').oninput(); say(`sent to ${to}`, 'ok'); }
    catch (e) { say(`SMS failed: ${e.message}`, 'err'); }
    finally { $('smsSend').disabled = false; loadMessages(); }
  }

  async function toModem() {
    const text = $('smsText').value.trim() || `scout modem check ${new Date().toLocaleTimeString()}`;
    try { await api('/api/phone/device', { method: 'POST', body: JSON.stringify({ text }) }); say('queued for the rover\'s modem', 'ok'); }
    catch (e) { say(`modem SMS failed: ${e.message}`, 'err'); }
    finally { loadMessages(); }
  }

  function boot() {
    const host = $('phonePane'); if (!host) return;
    skeleton(host);
    loadStatus(); loadMessages();
    setInterval(loadMessages, 10000);
    setInterval(() => { if (host.offsetParent !== null) loadStatus(); }, 30000);
    // refresh the moment the pane is opened
    new IntersectionObserver((es) => es.forEach((e) => { if (e.isIntersecting) { loadStatus(); loadMessages(); } })).observe(host);
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot); else boot();
})();
