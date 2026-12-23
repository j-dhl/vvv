'use strict';

// ---------------------------------------------------------------- transport

async function api(path, { method = 'GET', body = null, timeout = 120000 } = {}) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeout);
  let res;
  try {
    res = await fetch(path, {
      method,
      signal: controller.signal,
      headers: { 'X-Venice-Deck': '1', ...(body ? { 'Content-Type': 'application/json' } : {}) },
      body: body ? JSON.stringify(body) : undefined,
    });
  } catch (err) {
    // A server that stopped, or a request that hung, should say so in English
    // rather than surface "Failed to fetch" from the browser.
    throw new Error(err && err.name === 'AbortError'
      ? 'the local server took too long to answer'
      : 'cannot reach the local server. Reopen Venice Deck.');
  } finally {
    clearTimeout(timer);
  }
  const text = await res.text();
  let data = {};
  try { data = text ? JSON.parse(text) : {}; } catch { data = { error: text.slice(0, 200) }; }
  if (!res.ok) throw new Error(data.error || `request failed (${res.status})`);
  return data;
}

const $ = (sel) => document.querySelector(sel);
const el = (tag, cls, text) => {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined) node.textContent = text;
  return node;
};

const fmtDate = (ts) => (ts ? new Date(ts * 1000).toLocaleString(undefined, {
  month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit',
}) : 'never');

const fmtNumber = (value) => Number(value).toLocaleString(undefined, { maximumFractionDigits: 2 });

const state = {
  me: null,
  role: 'user',
  models: [],
  threads: [],
  thread: null,
  messages: [],
  controller: null,
};

// ------------------------------------------------------------------ markdown

function escapeHtml(text) {
  // Quotes too: some of this lands in an attribute, not just in text.
  return String(text ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function inline(text) {
  return escapeHtml(text)
    .replace(/`([^`]+)`/g, '<code>$1</code>')
    .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')
    .replace(/\n/g, '<br>');
}

function renderMarkdown(text) {
  return text.split('```').map((chunk, index) => {
    if (index % 2 === 1) {
      const nl = chunk.indexOf('\n');
      const code = nl >= 0 ? chunk.slice(nl + 1) : chunk;
      return `<pre title="click to copy"><code>${escapeHtml(code.replace(/\n$/, ''))}</code></pre>`;
    }
    return chunk.split(/\n{2,}/)
      .filter((para) => para.trim())
      .map((para) => `<p>${inline(para.trim())}</p>`)
      .join('');
  }).join('');
}

// ---------------------------------------------------------------------- boot

async function boot() {
  try {
    state.me = await api('/api/me');
  } catch (err) {
    $('#roleLine').textContent = 'not authorised';
    setStatus(err.message, true);
    return;
  }
  state.role = state.me.role;
  $('#roleLine').textContent = state.me.role;
  paintKeyStatus(state.me.keys);
  paintStats(state.me.stats);
  $('#buildLine').textContent = [state.me.version ? `v${state.me.version}` : '',
    state.me.build ? `build ${state.me.build}` : ''].filter(Boolean).join(' ');
  gate();
  await Promise.allSettled([loadModels(), loadThreads()]);
  const cached = readCachedCredits();
  if (cached) { paintCredits(cached); creditFetchedAt = cached.at || 0; }
  refreshCredits({ silent: true });
  if (state.role === 'owner') { loadAudit(); paintVault(); loadConsole(); }
  $('#prompt').focus();
}

function paintKeyStatus(keys) {
  const set = keys && keys.inference;
  $('#keyDot').className = 'dot ' + (set ? 'on' : 'off');
  $('#keyText').textContent = set ? `key ${set}` : 'no API key';
}

function paintStats(stats) {
  if (!stats) return;
  $('#statRequests').textContent = stats.requests ?? '—';
  $('#statTokens').textContent = (stats.tokens_in || stats.tokens_out)
    ? `${stats.tokens_in} in / ${stats.tokens_out} out` : '0';
  $('#statLatency').textContent = stats.avg_ms ? `${(stats.avg_ms / 1000).toFixed(2)}s` : '—';
}

function gate() {
  const tokensBtn = document.querySelector('[data-panel="tokens"]');
  const settingsBtn = document.querySelector('[data-panel="settings"]');
  tokensBtn.disabled = !(state.role === 'owner' || state.role === 'admin');
  settingsBtn.disabled = state.role !== 'owner';
  if (state.role === 'admin') {
    document.querySelectorAll('#mintRole option[value="admin"], #mintRole option[value="owner"]')
      .forEach((opt) => { opt.disabled = true; });
  }
}

// --------------------------------------------------------------------- panels

function showPanel(name) {
  document.querySelectorAll('.panel').forEach((panel) => panel.classList.remove('is-active'));
  $(`#panel-${name}`).classList.add('is-active');
  document.querySelectorAll('.iconbtn').forEach((btn) => {
    btn.classList.toggle('is-active', btn.dataset.panel === name);
  });
  if (name === 'tokens') loadTokens();
  if (name === 'settings') { loadAudit(); paintVault(); loadConsole(); }
}

document.querySelectorAll('.iconbtn').forEach((btn) => {
  btn.addEventListener('click', () => {
    if (btn.disabled) return;
    const target = btn.classList.contains('is-active') ? 'chat' : btn.dataset.panel;
    showPanel(target);
  });
});

// --------------------------------------------------------------------- models

async function loadModels() {
  const select = $('#model');
  select.innerHTML = '<option value="">loading</option>';
  try {
    const { data } = await api('/api/models?full=1');
    state.models = data || [];
    if (!state.models.length) {
      select.innerHTML = '<option value="">no models returned</option>';
      return;
    }
    select.innerHTML = '';
    for (const model of state.models) {
      const opt = el('option', null, model.name || model.id);
      opt.value = model.id;
      const bits = [];
      if (model.context) bits.push(`${Math.round(model.context / 1000)}k ctx`);
      if (model.pricing && typeof model.pricing.in === 'number' && typeof model.pricing.out === 'number') {
        bits.push(`$${model.pricing.in} in / $${model.pricing.out} out per 1M tokens`);
      }
      opt.title = bits.join(' · ') || model.id;
      select.appendChild(opt);
    }
    select.value = state.thread && state.thread.model
      ? state.thread.model
      : (state.models.find((m) => /uncensored/i.test(m.id)) || state.models[0]).id;
  } catch (err) {
    select.innerHTML = '<option value="">model list unavailable</option>';
    setStatus(err.message, true);
  }
}

$('#refreshModels').addEventListener('click', loadModels);

// -------------------------------------------------------------------- threads

async function loadThreads() {
  try {
    const { data } = await api('/api/threads');
    state.threads = data || [];
    paintThreads();
    if (!state.thread && state.threads.length) await openThread(state.threads[0].tid);
  } catch (err) {
    $('#threadList').innerHTML = `<div class="threads-empty bad">${escapeHtml(err.message)}</div>`;
  }
}

function paintThreads() {
  const list = $('#threadList');
  list.innerHTML = '';
  if (!state.threads.length) {
    list.innerHTML = '<div class="threads-empty">No saved chats yet.</div>';
    return;
  }
  for (const thread of state.threads) {
    const row = el('div', 'threaditem' + (state.thread && state.thread.tid === thread.tid ? ' is-active' : ''));
    const name = el('span', 'name', thread.title || 'Untitled');
    name.title = `${thread.title || ''}\n${fmtDate(thread.uat)} · ${thread.count} messages`;
    row.appendChild(name);

    const drop = el('button', 'drop', '×');
    drop.title = 'Delete chat';
    drop.addEventListener('click', async (event) => {
      event.stopPropagation();
      try {
        await api(`/api/threads/${thread.tid}`, { method: 'DELETE' });
        if (state.thread && state.thread.tid === thread.tid) {
          state.thread = null;
          state.messages = [];
          clearThreadView();
        }
        await loadThreads();
      } catch (err) { setStatus(err.message, true); }
    });
    row.appendChild(drop);

    row.addEventListener('click', () => openThread(thread.tid));
    row.addEventListener('dblclick', () => beginRename(row, thread));
    list.appendChild(row);
  }
}

function beginRename(row, thread) {
  const input = document.createElement('input');
  input.value = thread.title || '';
  row.innerHTML = '';
  row.appendChild(input);
  input.focus();
  input.select();
  const commit = async () => {
    const title = input.value.trim();
    if (title && title !== thread.title) {
      try { await api(`/api/threads/${thread.tid}`, { method: 'POST', body: { title } }); }
      catch (err) { setStatus(err.message, true); }
    }
    await loadThreads();
  };
  input.addEventListener('blur', commit);
  input.addEventListener('keydown', (event) => {
    if (event.key === 'Enter') input.blur();
    if (event.key === 'Escape') { input.value = thread.title || ''; input.blur(); }
  });
}

function clearThreadView() {
  const thread = $('#thread');
  thread.innerHTML = '';
  const empty = el('div', 'empty');
  empty.innerHTML = `<h1>Ask anything.</h1><p>Requests leave this Mac through your own Venice API key,
    billed to your own credits. Conversations stay on this machine.</p>`;
  thread.appendChild(empty);
  setStatus('');
  $('#chatMeta').textContent = '';
}

async function openThread(tid) {
  if (state.controller) state.controller.abort();
  try {
    const { data } = await api(`/api/threads/${tid}`);
    state.thread = data;
    state.messages = (data.messages || []).map((m) => ({ role: m.role, content: m.content }));
    $('#thread').innerHTML = '';
    if (data.model) $('#model').value = data.model;
    for (const message of data.messages || []) {
      addMessage(message.role, message.content, false);
    }
    if (!(data.messages || []).length) clearThreadView();
    showPanel('chat');
    paintThreads();
    $('#thread').scrollTop = $('#thread').scrollHeight;
  } catch (err) {
    setStatus(err.message, true);
  }
}

async function newThread() {
  try {
    const { data } = await api('/api/threads', { method: 'POST', body: { model: $('#model').value } });
    state.thread = data;
    state.messages = [];
    clearThreadView();
    showPanel('chat');
    await loadThreads();
    $('#prompt').focus();
  } catch (err) {
    setStatus(err.message, true);
  }
}

$('#newThread').addEventListener('click', newThread);

$('#exportThread').addEventListener('click', () => {
  if (!state.thread) return;
  const lines = [`# ${state.thread.title || 'Venice Deck chat'}`,
    `_${new Date(state.thread.iat * 1000).toLocaleString()} · ${state.thread.model || ''}_`, ''];
  for (const message of state.thread.messages || []) {
    lines.push(`## ${message.role === 'user' ? 'You' : 'Venice'}`, '', message.content, '');
  }
  const blob = new Blob([lines.join('\n')], { type: 'text/markdown' });
  const link = document.createElement('a');
  link.href = URL.createObjectURL(blob);
  link.download = `${(state.thread.title || 'venice-deck').replace(/[^\w\s-]/g, '').trim() || 'chat'}.md`;
  link.click();
  URL.revokeObjectURL(link.href);
});

// ----------------------------------------------------------------------- chat

function setStatus(text, bad = false) {
  const node = $('#chatStatus');
  node.textContent = text || '';
  node.classList.toggle('bad', Boolean(bad));
}

function addMessage(role, text, scroll = true) {
  const empty = $('#threadEmpty');
  if (empty) empty.remove();
  const wrap = el('div', `msg ${role}`);
  wrap.appendChild(el('div', 'who', role === 'user' ? 'YOU' : 'VD'));
  const body = el('div', 'body');
  body.innerHTML = role === 'user' ? escapeHtml(text).replace(/\n/g, '<br>') : renderMarkdown(text);
  wrap.appendChild(body);
  $('#thread').appendChild(wrap);
  if (scroll) $('#thread').scrollTop = $('#thread').scrollHeight;
  return body;
}

$('#thread').addEventListener('click', async (event) => {
  const pre = event.target.closest('pre');
  if (!pre) return;
  const code = pre.querySelector('code');
  if (!code) return;
  try {
    await navigator.clipboard.writeText(code.textContent);
    setStatus('code copied');
    setTimeout(() => setStatus(''), 1400);
  } catch { setStatus('copy failed', true); }
});

async function send() {
  if (state.controller) return;
  const prompt = $('#prompt').value.trim();
  const model = $('#model').value;
  if (!prompt || !model) return;
  if (!state.thread) {
    await newThread();
    if (!state.thread) return;
  }

  addMessage('user', prompt);
  state.messages.push({ role: 'user', content: prompt });
  $('#prompt').value = '';
  autosize();

  const target = addMessage('assistant', '');
  target.innerHTML = '<span class="cursor"></span>';
  let buffer = '';
  let text = '';
  const controller = new AbortController();
  state.controller = controller;
  $('#send').disabled = true;
  $('#send').textContent = 'Stop';
  setStatus('thinking');
  $('#chatMeta').textContent = '';

  try {
    const res = await fetch('/api/chat', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Venice-Deck': '1' },
      body: JSON.stringify({
        model,
        thread_id: state.thread.tid,
        messages: state.messages,
        system: $('#system').value.trim() || undefined,
        temperature: Number($('#temperature').value || 0.7),
      }),
      signal: controller.signal,
    });

    if (!res.ok || !res.body) {
      const raw = await res.text();
      let message = raw;
      try { message = JSON.parse(raw).error || raw; } catch { /* keep raw */ }
      throw new Error(String(message).slice(0, 400));
    }

    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    const started = performance.now();
    let meta = null;

    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const events = buffer.split('\n\n');
      buffer = events.pop();
      for (const event of events) {
        const line = event.split('\n').find((l) => l.startsWith('data:'));
        if (!line) continue;
        const payload = line.slice(5).trim();
        if (payload === '[DONE]') continue;
        let parsed;
        try { parsed = JSON.parse(payload); } catch { continue; }
        if (parsed.error) throw new Error(parsed.error.message || JSON.stringify(parsed.error));
        if (parsed.venice_deck) { meta = parsed.venice_deck; continue; }
        const choice = parsed.choices && parsed.choices[0];
        const delta = choice && choice.delta ? choice.delta.content : null;
        if (delta) {
          text += delta;
          target.innerHTML = renderMarkdown(text) + '<span class="cursor"></span>';
          $('#thread').scrollTop = $('#thread').scrollHeight;
        }
      }
    }

    target.innerHTML = renderMarkdown(text || '_empty response_');
    state.messages.push({ role: 'assistant', content: text });
    const secs = ((performance.now() - started) / 1000).toFixed(1);
    const tin = meta && meta.tin ? meta.tin : '?';
    const tout = meta && meta.tout ? meta.tout : '?';
    let cost = '';
    const tinN = Number(tin);
    const toutN = Number(tout);
    if (Number.isFinite(tinN) && Number.isFinite(toutN)) {
      const m = state.models.find((x) => x.id === model);
      if (m && m.pricing && typeof m.pricing.in === 'number' && typeof m.pricing.out === 'number') {
        const est = (tinN / 1e6) * m.pricing.in + (toutN / 1e6) * m.pricing.out;
        cost = ` · ≈$${est < 0.01 ? est.toFixed(4) : fmtNumber(est)}`;
      }
    }
    const bal = meta && meta.bal_diem ? ` · DIEM ${meta.bal_diem}` : '';
    $('#chatMeta').textContent = `${tin} in / ${tout} out · ${secs}s${cost}${bal}`;
    setStatus(text ? '' : 'empty response');
    if (state.thread) {
      state.thread.messages = (state.thread.messages || []).concat([
        { role: 'user', content: prompt },
        { role: 'assistant', content: text },
      ]);
      if (!state.thread.title || state.thread.title === 'New chat') {
        state.thread.title = prompt.slice(0, 60);
      }
    }
    refreshCredits({ silent: true });
    loadStats();
    loadThreads();
  } catch (err) {
    if (err.name === 'AbortError') {
      target.innerHTML = renderMarkdown(text || '_stopped_');
      if (text) state.messages.push({ role: 'assistant', content: text });
      setStatus('stopped');
    } else {
      target.innerHTML = `<p class="bad">${escapeHtml(err.message)}</p>`;
      setStatus(err.message, true);
      state.messages.pop();
    }
  } finally {
    state.controller = null;
    $('#send').disabled = false;
    $('#send').textContent = 'Send';
  }
}

$('#send').addEventListener('click', () => {
  if (state.controller) { state.controller.abort(); return; }
  send();
});

$('#toggleSystem').addEventListener('click', () => {
  const wrap = $('#systemWrap');
  wrap.classList.toggle('hidden');
  if (!wrap.classList.contains('hidden')) $('#system').focus();
});

const promptBox = $('#prompt');
function autosize() {
  promptBox.style.height = 'auto';
  promptBox.style.height = Math.min(promptBox.scrollHeight, 200) + 'px';
}
promptBox.addEventListener('input', autosize);
promptBox.addEventListener('keydown', (event) => {
  if (event.key === 'Enter' && !event.shiftKey) {
    event.preventDefault();
    if (!state.controller) send();
  }
});

document.addEventListener('keydown', (event) => {
  if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'n') {
    event.preventDefault();
    newThread();
  }
  if (event.key === 'Escape' && state.controller) state.controller.abort();
});

// --------------------------------------------------------------------- tokens

const rolePill = (role) => `<span class="pill ${role}">${role}</span>`;

async function loadTokens() {
  const tbody = $('#tokenTable tbody');
  try {
    const { data, now: nowSecs } = await api('/api/tokens');
    tbody.innerHTML = '';
    if (!data.length) {
      tbody.innerHTML = '<tr><td colspan="8" class="hint">no tokens minted yet</td></tr>';
      return;
    }
    const clock = nowSecs || Math.floor(Date.now() / 1000);
    for (const row of data) {
      const expired = row.exp && clock > row.exp;
      const exhausted = (row.lim && row.uses >= row.lim) || (row.daily && row.today >= row.daily);
      const label = row.revoked ? 'revoked' : expired ? 'expired' : exhausted ? 'capped' : 'active';
      const tr = el('tr');
      tr.innerHTML = `
        <td>${escapeHtml(row.label)}<br><code>${row.tid}</code></td>
        <td>${rolePill(row.role)}</td>
        <td>${fmtDate(row.iat)}</td>
        <td>${row.exp ? fmtDate(row.exp) : 'never'}</td>
        <td>${row.uses}${row.lim ? ' / ' + row.lim : ''}</td>
        <td>${row.today}${row.daily ? ' / ' + row.daily : ''}</td>
        <td>${label === 'active' ? '<span class="pill">active</span>' : `<span class="pill dead">${label}</span>`}</td>
        <td></td>`;
      const actions = tr.lastElementChild;

      const copy = el('button', 'btn ghost', 'Copy');
      copy.addEventListener('click', async () => {
        try {
          const full = await api('/api/tokens?reveal=1');
          const match = full.data.find((r) => r.tid === row.tid);
          if (match) {
            await navigator.clipboard.writeText(match.token);
            copy.textContent = 'Copied';
            setTimeout(() => { copy.textContent = 'Copy'; }, 1200);
          }
        } catch (err) { setStatus(err.message, true); }
      });
      actions.appendChild(copy);

      if (!row.revoked) {
        const revoke = el('button', 'btn danger', 'Revoke');
        revoke.addEventListener('click', async () => {
          revoke.disabled = true;
          try {
            await api('/api/tokens/revoke', { method: 'POST', body: { tid: row.tid } });
            loadTokens();
          } catch (err) { setStatus(err.message, true); revoke.disabled = false; }
        });
        actions.appendChild(revoke);
      }
      tbody.appendChild(tr);
    }
  } catch (err) {
    tbody.innerHTML = `<tr><td colspan="8" class="bad">${escapeHtml(err.message)}</td></tr>`;
  }
}

$('#mintForm').addEventListener('submit', async (event) => {
  event.preventDefault();
  const models = $('#mintModels').value.split(',').map((m) => m.trim()).filter(Boolean);
  const button = event.target.querySelector('button[type="submit"]');
  button.disabled = true;
  try {
    const data = await api('/api/tokens', {
      method: 'POST',
      body: {
        label: $('#mintLabel').value.trim() || 'token',
        role: $('#mintRole').value,
        days: Number($('#mintDays').value || 0),
        max_uses: Number($('#mintUses').value || 0),
        daily: Number($('#mintDaily').value || 0),
        models: models.length ? models : null,
      },
    });
    $('#mintToken').textContent = data.token;
    $('#mintOut').classList.remove('hidden');
    $('#mintLabel').value = '';
    loadTokens();
  } catch (err) {
    setStatus(err.message, true);
  } finally {
    button.disabled = false;
  }
});

$('#copyToken').addEventListener('click', async () => {
  await navigator.clipboard.writeText($('#mintToken').textContent);
  $('#copyToken').textContent = 'Copied';
  setTimeout(() => { $('#copyToken').textContent = 'Copy'; }, 1200);
});

// ------------------------------------------------------------------- settings

function paintVault() {
  if (state.role !== 'owner') return;
  api('/api/keys').then((data) => {
    $('#keyInference').placeholder = data.inference || 'paste key';
    $('#keyAdmin').placeholder = data.admin || 'paste key (optional)';
    $('#vaultLine').textContent = data.vault === 'keychain'
      ? 'Stored in the macOS Keychain, service "venice-deck".'
      : 'Stored in a 0600 file (Keychain CLI unavailable).';
  }).catch(() => {});
}

document.querySelectorAll('[data-save]').forEach((button) => {
  button.addEventListener('click', async () => {
    const kind = button.dataset.save;
    const input = kind === 'inference' ? $('#keyInference') : $('#keyAdmin');
    button.disabled = true;
    try {
      const result = await api('/api/keys', { method: 'POST', body: { kind, value: input.value } });
      input.value = '';
      const me = await api('/api/me');
      paintKeyStatus(me.keys);
      paintVault();
      await loadModels();
      setStatus(`${kind} key saved${result.probe ? ' · ' + result.probe : ''}`);
    } catch (err) {
      setStatus(err.message, true);
    } finally {
      button.disabled = false;
    }
  });
});

document.querySelectorAll('[data-clear]').forEach((button) => {
  button.addEventListener('click', async () => {
    const kind = button.dataset.clear;
    if (!window.confirm(`Remove the ${kind} key from this Mac?`)) return;
    try {
      await api('/api/keys', { method: 'DELETE', body: { kind } });
      const me = await api('/api/me');
      paintKeyStatus(me.keys);
      paintVault();
      setStatus(`${kind} key removed`);
    } catch (err) { setStatus(err.message, true); }
  });
});

async function loadStats() {
  try {
    const { data } = await api('/api/stats');
    paintStats(data);
    $('#chipRequests').textContent = data.requests ?? '—';
    if (['unavailable', '—', ''].includes($('#creditRequests').textContent)) {
      $('#creditRequests').textContent = data.requests ?? '—';
    }
  } catch { /* stats are ambient */ }
}

// -------------------------------------------------------------------- credits

const CREDIT_CACHE = 'vd.credits.v2';
let creditFetchedAt = 0;
let creditInFlight = null;

function readCachedCredits() {
  try { return JSON.parse(localStorage.getItem(CREDIT_CACHE) || 'null'); } catch { return null; }
}

function collectNumbers(node, out, path) {
  if (Array.isArray(node)) {
    node.forEach((item, index) => collectNumbers(item, out, `${path}[${index}]`));
  } else if (node && typeof node === 'object') {
    for (const [key, value] of Object.entries(node)) {
      collectNumbers(value, out, path ? `${path}.${key}` : key);
    }
  } else if (typeof node === 'number') {
    out.push({ path, value: node });
  }
  return out;
}

function summariseUsage(usage) {
  const numbers = collectNumbers(usage, [], '');
  const spend = numbers.filter((n) => /amount|cost|spend|usd|vcu|credit|charge/i.test(n.path));
  let count = 0;
  const walk = (node) => {
    if (Array.isArray(node)) { count += node.length; node.forEach(walk); }
    else if (node && typeof node === 'object') Object.values(node).forEach(walk);
  };
  walk(usage);
  return { used: spend.reduce((total, n) => total + Math.abs(n.value), 0), count };
}

function money(value) {
  return value === null || value === undefined || Number.isNaN(value) ? '—' : fmtNumber(value);
}

function summariseLedger(entries) {
  // /billing/usage-history: one entry per charge, amount negative for spend.
  // SKUs look like "<model>-llm-output-mtoken" or "<model>-image-image-unit".
  const days = {};
  const totals = { diem: 0, usd: 0, requests: 0 };
  const models = {};
  for (const e of entries) {
    const day = String(e.timestamp || '').slice(0, 10);
    if (!day) continue;
    const spend = Math.abs(Number(e.amount) || 0);
    const cur = String(e.currency || '').toUpperCase();
    if (!days[day]) days[day] = { day, diem: 0, usd: 0, requests: 0 };
    if (cur === 'DIEM') { days[day].diem += spend; totals.diem += spend; }
    else if (cur === 'USD') { days[day].usd += spend; totals.usd += spend; }
    if (e.inferenceDetails) {
      days[day].requests += 1;
      totals.requests += 1;
      const m = String(e.sku || '')
        .replace(/-llm-(input|output)-mtoken$/, '')
        .replace(/-image-image-unit$/, '');
      if (m) models[m] = (models[m] || 0) + spend;
    }
  }
  const top = Object.entries(models).sort((a, b) => b[1] - a[1])[0];
  return {
    days: Object.values(days).sort((a, b) => a.day.localeCompare(b.day)),
    totals,
    top_model: top ? top[0] : null,
    top_model_spend: top ? top[1] : null,
  };
}

function paintWallet(wallet) {
  const tokens = (wallet && wallet.tokens) || {};
  const amount = (name) => money(tokens[name] ? tokens[name].amount : null);
  $('#chainVvv').textContent = amount('vvv');
  $('#chainSvvv').textContent = amount('svvv');
  $('#chainUnlocked').textContent = money(wallet && wallet.unlocked_svvv);
  $('#chainDiem').textContent = amount('diem');
  $('#chainDiemStaked').textContent = money(wallet && wallet.diem_staked);
  const mint = (wallet && wallet.mint) || null;
  $('#chainMint').textContent = mint ? money(mint.diem) : '—';
  $('#chainEth').textContent = money(wallet && wallet.eth);
  const mintNote = $('#chainMintNote');
  const bits = [];
  if (wallet && wallet.configured && !wallet.error) {
    if (mint && mint.diem !== null && mint.credit_per_day !== null) {
      bits.push(`Locking ${money(mint.from_svvv)} sVVV quotes ${money(mint.diem)} DIEM, `
        + `which is $${fmtNumber(mint.credit_per_day)} of credit per day once staked.`);
    }
    if (mint && typeof mint.diem_per_svvv === 'number' && mint.diem_per_svvv > 0) {
      bits.push(`Mint rate: 1 sVVV mints ${money(mint.diem_per_svvv)} DIEM`
        + (mint.svvv_per_diem ? ` (${fmtNumber(mint.svvv_per_diem)} sVVV per DIEM).` : '.'));
    }
    if (mint && mint.error) {
      bits.push("Venice's contract did not quote a rate for this amount, so the mint figure is unknown.");
    }
    if (wallet.locked_svvv) {
      bits.push(`${money(wallet.locked_svvv)} sVVV is locked backing DIEM that was already minted.`);
    }
    if (wallet.cooldown && wallet.cooldown.ends_at) {
      const when = new Date(wallet.cooldown.ends_at * 1000).toLocaleString();
      bits.push(`${money(wallet.cooldown.amount)} sVVV finishes unstaking ${when}.`);
    }
  }
  mintNote.textContent = bits.join(' ');
  const pro = $('#chainPro');
  const staked = tokens.svvv ? tokens.svvv.amount : null;
  if (wallet && wallet.configured && !wallet.error && staked !== null) {
    const target = wallet.vvv_for_pro ?? 100;
    pro.textContent = wallet.staked_meets_pro
      ? `sVVV is past the ${target} VVV mark, so Venice Pro is unlocked for this wallet.`
      : `${fmtNumber(Math.max(0, target - staked))} more VVV staked reaches the ${target} VVV Pro mark.`;
  } else {
    pro.textContent = '';
  }
  const field = $('#walletAddress');
  if (wallet && wallet.address && document.activeElement !== field) field.value = wallet.address;
  const note = $('#chainNote');
  if (!wallet || !wallet.configured) {
    note.textContent = (wallet && wallet.error) || 'Paste a Base address to read VVV and DIEM.';
  } else if (wallet.error) {
    note.textContent = `could not read the chain: ${wallet.error}`;
  } else {
    const via = wallet.source === 'public-base' ? 'a public Base node' : "Venice's Base RPC proxy";
    note.textContent = `Read ${wallet.address.slice(0, 6)}…${wallet.address.slice(-4)} via ${via}. `
      + 'Live at the latest block. This read does not sign anything.';
  }
}

function nextEpochText(iso) {
  let target = iso ? Date.parse(iso) : NaN;
  if (!Number.isFinite(target)) {
    const d = new Date();
    target = Date.UTC(d.getUTCFullYear(), d.getUTCMonth(), d.getUTCDate() + 1);
  }
  const ms = target - Date.now();
  if (ms <= 0) return 'soon';
  const h = Math.floor(ms / 3600000);
  const m = Math.floor((ms % 3600000) / 60000);
  return `${h}h ${m}m`;
}

function paintCredits(summary) {
  const chip = $('#creditChip');
  if (!summary) { chip.classList.add('hidden'); return; }
  chip.classList.remove('hidden');
  const billing = summary.billing || {};
  const wallet = summary.wallet || null;
  const tok = (wallet && wallet.tokens) || {};
  const onChain = (name) => money(tok[name] ? tok[name].amount : null);
  $('#chipDiem').textContent = money(billing.diem);
  $('#chipDaily').textContent = money(billing.daily_credit);
  $('#chipUsd').textContent = money(billing.usd);
  $('#chipVvv').textContent = onChain('vvv');
  $('#chipSvvv').textContent = onChain('svvv');
  if (summary.requests !== null) $('#chipRequests').textContent = summary.requests;
  $('#chipRefresh').title = summary.at
    ? `Updated ${new Date(summary.at).toLocaleTimeString()}`
    : 'Refresh credits';
  $('#creditDiem').textContent = money(billing.diem);
  $('#creditUsd').textContent = money(billing.usd);
  $('#creditBundled').textContent = money(billing.bundled);
  $('#creditEarned').textContent = money(billing.earned);
  $('#creditEpoch').textContent = money(billing.epoch_allocation);
  $('#creditCurrency').textContent = billing.currency || '—';

  // Per-key balances from /api_keys/rate_limits (works with any key).
  const lim = (summary.limits && !summary.limits.error && summary.limits.data) || null;
  const kb = (lim && lim.balances) || {};
  const numOf = (v) => (v === undefined || v === null ? null : Number(v));
  $('#keyDiem').textContent = money(numOf(kb.DIEM));
  $('#keyUsd').textContent = money(numOf(kb.USD));
  $('#keyBundled').textContent = money(numOf(kb.BUNDLED_CREDITS));

  // Epoch math: allocation is the staked amount; diem is what remains.
  const allocation = typeof billing.epoch_allocation === 'number' ? billing.epoch_allocation : null;
  const remaining = typeof billing.diem === 'number' ? billing.diem : null;
  if (allocation !== null && remaining !== null && allocation > 0) {
    const used = Math.max(0, allocation - remaining);
    $('#creditUsed').textContent = money(used);
    $('#creditUsedPct').textContent = `${Math.round((used / allocation) * 100)}%`;
  } else {
    $('#creditUsed').textContent = '—';
    $('#creditUsedPct').textContent = '—';
  }
  $('#creditCanConsume').textContent = billing.can_consume === undefined || billing.can_consume === null
    ? '—' : (billing.can_consume ? 'yes' : 'no');
  $('#creditNextEpoch').textContent = nextEpochText(lim && lim.nextEpochBegins);

  // Linkage verdict: on-chain staked DIEM vs the account's epoch allocation.
  const staked = wallet && typeof wallet.diem_staked === 'number' ? wallet.diem_staked : null;
  $('#creditStakedDiem').textContent = money(staked);
  const verdict = [];
  if (allocation !== null && allocation > 0 && staked !== null) {
    if (Math.abs(staked - allocation) <= 0.05) {
      verdict.push(`Linked: ${money(staked)} DIEM staked on Base matches this epoch's allocation.`);
    } else {
      verdict.push(`Mismatch: ${money(staked)} DIEM staked on Base vs ${money(allocation)} allocated `
        + 'this epoch. A per-key consumption limit can hide part of it, or the stake changed after the epoch began.');
    }
  } else if (allocation !== null && allocation > 0 && (staked === null || staked === 0)) {
    verdict.push('The account has a DIEM allocation but the saved address shows no staked DIEM. '
      + 'Check that the On-chain address is the wallet that staked.');
  } else if (staked !== null && staked > 0 && (allocation === null || allocation === 0)) {
    verdict.push(`${money(staked)} DIEM is staked on-chain but the account has no DIEM allocation. `
      + 'The wallet is likely not attached to the account: sign in at venice.ai with the same wallet.');
  }
  if (staked !== null && staked > 0 && staked < 0.1) {
    verdict.push('Below the 0.1 staked DIEM minimum: Venice spends no DIEM until at least 0.1 is staked.');
  }
  $('#creditVerdict').textContent = verdict.join(' ');

  // 7-day spend ledger from /billing/usage-history (admin key).
  const ledger = summary.ledger;
  const ledgerNode = $('#creditLedger');
  if (ledger && ledger.days.length) {
    const lines = ledger.days.map((d) =>
      `${d.day} · ${d.requests} req · ${fmtNumber(d.diem)} DIEM · ${fmtNumber(d.usd)} USD`);
    lines.push(`7-day totals: ${fmtNumber(ledger.totals.diem)} DIEM · ${fmtNumber(ledger.totals.usd)} USD`
      + ` · ${ledger.totals.requests} requests`
      + (ledger.top_model ? ` · top model: ${ledger.top_model}` : ''));
    ledgerNode.textContent = lines.join('\n');
  } else {
    ledgerNode.textContent = '';
  }

  paintWallet(wallet || { configured: false });
}

async function refreshCredits({ force = false, silent = false } = {}) {
  if (creditInFlight) return creditInFlight;
  const stale = Date.now() - creditFetchedAt > 60000;
  if (!force && !stale && creditFetchedAt) return null;
  if (!silent) $('#creditsOut').textContent = 'asking Venice…';
  creditInFlight = (async () => {
    try {
      const data = await api('/api/account/credits');
      const usage = data.usage && !data.usage.error ? summariseUsage(data.usage) : null;
      const ledger = data.usage && !data.usage.error && Array.isArray(data.usage.data)
        ? summariseLedger(data.usage.data) : null;
      let wallet = null;
      if (data.wallet) {
        try {
          wallet = await api('/api/account/wallet');
        } catch (err) {
          wallet = { configured: true, address: data.wallet, error: err.message };
        }
      }
      const summary = {
        billing: data.billing || {},
        requests: usage ? usage.count : null,
        wallet,
        limits: data.limits || null,
        ledger: ledger && ledger.totals.requests ? ledger : null,
        at: Date.now(),
      };
      creditFetchedAt = summary.at;
      try { localStorage.setItem(CREDIT_CACHE, JSON.stringify(summary)); } catch { /* private mode */ }
      paintCredits(summary);
      $('#creditsOut').textContent = JSON.stringify(data, null, 2);
    } catch (err) {
      if (/ADMIN key/i.test(err.message)) {
        $('#creditChip').classList.remove('hidden');
        $('#chipDiem').textContent = 'admin key';
        $('#creditCurrency').textContent = 'admin key needed';
      } else {
        $('#creditChip').classList.add('hidden');
        $('#creditCurrency').textContent = /role required/i.test(err.message) ? 'not permitted' : 'error';
      }
      if (!silent) $('#creditsOut').textContent = err.message;
    } finally {
      creditInFlight = null;
    }
    return null;
  })();
  return creditInFlight;
}

$('#loadCredits').addEventListener('click', async () => {
  await refreshCredits({ force: true });
  loadStats();
});
$('#chipRefresh').addEventListener('click', async () => {
  await refreshCredits({ force: true });
  loadStats();
});
$('#walletSave').addEventListener('click', async () => {
  const address = $('#walletAddress').value.trim();
  try {
    await api('/api/account/wallet', { method: 'POST', body: { address } });
    creditFetchedAt = 0;
    $('#chainNote').textContent = address ? 'reading the chain…' : 'address cleared';
    await refreshCredits({ force: true });
  } catch (err) {
    $('#chainNote').textContent = err.message;
  }
});
$('#walletRefresh').addEventListener('click', async () => {
  $('#chainNote').textContent = 'reading the chain…';
  creditFetchedAt = 0;
  await refreshCredits({ force: true });
});

// -------------------------------------------------------------- funding PoC

let injectedWallet = null;
let injectedAddress = '';

function setFundStatus(text, bad = false) {
  const node = $('#fundStatus');
  node.textContent = text || '';
  node.classList.toggle('bad', Boolean(bad));
}

async function connectInjectedWallet() {
  if (!window.ethereum) {
    throw new Error('No injected wallet found. Install MetaMask or another EIP-1193 wallet.');
  }
  injectedWallet = window.ethereum;
  const accounts = await injectedWallet.request({ method: 'eth_requestAccounts' });
  if (!accounts || !accounts[0]) throw new Error('The wallet did not return an account.');
  injectedAddress = accounts[0];
  const chainId = await injectedWallet.request({ method: 'eth_chainId' });
  if (Number(chainId) !== 8453) {
    try {
      await injectedWallet.request({
        method: 'wallet_switchEthereumChain', params: [{ chainId: '0x2105' }],
      });
    } catch (err) {
      if (err && err.code === 4902) {
        await injectedWallet.request({
          method: 'wallet_addEthereumChain',
          params: [{
            chainId: '0x2105', chainName: 'Base',
            nativeCurrency: { name: 'Ether', symbol: 'ETH', decimals: 18 },
            rpcUrls: ['https://mainnet.base.org'],
            blockExplorerUrls: ['https://basescan.org'],
          }],
        });
        await injectedWallet.request({
          method: 'wallet_switchEthereumChain', params: [{ chainId: '0x2105' }],
        });
      } else {
        throw err;
      }
    }
  }
  const saved = $('#walletAddress').value.trim();
  if (saved && saved.toLowerCase() !== injectedAddress.toLowerCase()) {
    throw new Error('The injected wallet does not match the saved Base address.');
  }
  $('#fundWallet').textContent = `Connected ${injectedAddress.slice(0, 6)}...${injectedAddress.slice(-4)} on Base.`;
  return injectedWallet;
}

function renderFundPlan(plan) {
  const out = $('#fundPlanOut');
  out.innerHTML = '';
  if (plan.quote && plan.action === 'mint_diem_target') {
    out.append(el('p', 'hint',
      `Inverse: ${plan.quote.svvv} sVVV mints ${plan.quote.contractQuote} DIEM. `
      + `The guard is the target itself, ${plan.quote.minDiem} DIEM, so a shorter answer reverts.`));
  } else if (plan.quote) {
    out.append(el('p', 'hint',
      `Quote: ${plan.quote.diem} DIEM. Minimum accepted: ${plan.quote.minDiem} DIEM `
      + `at ${plan.quote.slippageBps} bps slippage.`));
  }
  if (plan.receive) {
    out.append(el('p', 'hint',
      `You receive: ${plan.receive.amount} ${plan.receive.token}`
      + (plan.receive.note ? ` (${plan.receive.note})` : '')));
  }
  const list = el('ol', 'fund-steps');
  plan.transactions.forEach((tx) => {
    const item = el('li', 'fund-step');
    item.append(el('strong', '', tx.label), el('p', 'hint', tx.description));
    const details = el('details');
    details.append(el('summary', '', 'Calldata'), el('pre', 'mono', tx.data));
    item.append(details);
    const button = el('button', 'btn primary', 'Sign & submit');
    button.addEventListener('click', () => signAndSubmit(tx, button));
    item.append(button);
    list.append(item);
  });
  out.append(list);
}

async function waitForReceipt(txHash) {
  for (let attempt = 0; attempt < 30; attempt += 1) {
    const receipt = await api('/api/account/funding/receipt', {
      method: 'POST', body: { txHash },
    });
    if (receipt.status !== 'pending') return receipt;
    await new Promise((resolve) => setTimeout(resolve, 2000));
  }
  throw new Error('Timed out waiting for the receipt. Check the transaction in your wallet.');
}

async function signAndSubmit(tx, button) {
  let confirmed = false;
  button.disabled = true;
  try {
    const wallet = await connectInjectedWallet();
    if (tx.from.toLowerCase() !== injectedAddress.toLowerCase()) {
      throw new Error('The plan wallet does not match the injected wallet.');
    }
    setFundStatus(`Waiting for ${tx.label} in your wallet...`);
    const txHash = await wallet.request({
      method: 'eth_sendTransaction',
      params: [{ from: injectedAddress, to: tx.to, data: tx.data, value: '0x0' }],
    });
    setFundStatus(`Submitted ${txHash}. Waiting for confirmation...`);
    const receipt = await waitForReceipt(txHash);
    if (receipt.status !== 'confirmed') throw new Error(`Transaction failed: ${txHash}`);
    confirmed = true;
    button.textContent = 'Confirmed';
    setFundStatus(`${tx.label} confirmed: ${txHash}`);
    creditFetchedAt = 0;
    await refreshCredits({ force: true, silent: true });
  } catch (err) {
    setFundStatus(err.message || String(err), true);
  } finally {
    button.disabled = confirmed;
  }
}

function updateFundFields() {
  const action = $('#fundAction').value;
  const noAmount = action === 'finalize_unstake_svvv' || action === 'finalize_unstake_diem';
  $('#fundAmount').disabled = noAmount;
  // The exact-amount plan sets its own floor at the target, so a slippage band
  // would only widen it away from the number the owner asked for.
  $('#fundSlippage').disabled = action !== 'mint_diem';
}

$('#fundConnect').addEventListener('click', async () => {
  try {
    await connectInjectedWallet();
    setFundStatus('Wallet connected.');
  } catch (err) {
    setFundStatus(err.message || String(err), true);
  }
});
$('#fundAction').addEventListener('change', updateFundFields);
updateFundFields();

$('#fundPlan').addEventListener('click', async () => {
  const button = $('#fundPlan');
  button.disabled = true;
  $('#fundPlanOut').innerHTML = '';
  setFundStatus('Reading chain state and building the plan...');
  try {
    const plan = await api('/api/account/funding/plan', {
      method: 'POST',
      body: {
        action: $('#fundAction').value,
        amount: $('#fundAmount').value.trim(),
        slippageBps: Number($('#fundSlippage').value || 100),
      },
    });
    renderFundPlan(plan);
    const cost = plan.cost || {};
    const price = cost.pricedCalls
      ? ` This plan cost ${cost.credits} RPC credit(s) over ${cost.calls} call(s).`
      : (cost.calls ? ` This plan made ${cost.calls} RPC call(s) the node did not price.` : '');
    setFundStatus(`${plan.transactions.length} transaction(s) ready.${price} Review and sign each one in your wallet.`);
  } catch (err) {
    setFundStatus(err.message || String(err), true);
  } finally {
    button.disabled = false;
  }
});

function messageToHex(message) {
  const bytes = new TextEncoder().encode(message);
  return '0x' + Array.from(bytes, (byte) => byte.toString(16).padStart(2, '0')).join('');
}

$('#mintWeb3Key').addEventListener('click', async () => {
  const button = $('#mintWeb3Key');
  button.disabled = true;
  $('#web3KeyStatus').classList.remove('bad');
  try {
    const wallet = await connectInjectedWallet();
    const address = $('#walletAddress').value.trim() || injectedAddress;
    if (address.toLowerCase() !== injectedAddress.toLowerCase()) {
      throw new Error('The saved wallet and injected wallet do not match.');
    }
    const apiKeyType = $('#apiKeyType').value;
    $('#web3KeyStatus').textContent = 'Requesting a Venice key challenge...';
    const challenge = await api('/api/account/web3-key/challenge', {
      method: 'POST', body: { address, apiKeyType },
    });
    $('#web3KeyStatus').textContent = 'Sign the exact Venice message in your wallet...';
    const signature = await wallet.request({
      method: 'personal_sign', params: [messageToHex(challenge.message), injectedAddress],
    });
    $('#web3KeyStatus').textContent = 'Minting the key...';
    const mintBody = {
      address, token: challenge.token, signature, apiKeyType,
      description: 'Minted by Venice Deck PoC',
    };
    const cap = Number($('#web3KeyCap').value);
    if (Number.isFinite(cap) && cap > 0) mintBody.consumptionLimit = { diem: cap };
    const result = await api('/api/account/web3-key/mint', {
      method: 'POST',
      body: mintBody,
    });
    $('#web3KeyStatus').textContent = `${result.kind} key saved (${result.hint}).`;
    const me = await api('/api/me');
    paintKeyStatus(me.keys);
  } catch (err) {
    $('#web3KeyStatus').textContent = err.message || String(err);
    $('#web3KeyStatus').classList.add('bad');
  } finally {
    button.disabled = false;
  }
});

// ------------------------------------------------- Venice account sign-in
//
// Why this opens venice.ai instead of signing here: the Venice session cookie is
// set by Venice's own Auth.js flow, and its CSRF check needs Venice's cookie on
// the request. A localhost page is cross-origin to venice.ai, so its token
// fetches are CORS-blocked and its form posts cannot carry that cookie. Venice's
// own sign-in page, opened in this browser where the wallet extension lives,
// builds the correct SIWE message and sets the session cookie first-party.

$('#veniceOpenSignin').addEventListener('click', () => {
  window.open('https://venice.ai/sign-in', '_blank');
  $('#veniceWalletStatus').textContent =
    'Finish the wallet sign-in on venice.ai, then use Verify session to confirm your address.';
});

$('#veniceCopyAddress').addEventListener('click', async () => {
  const status = $('#veniceWalletStatus');
  status.classList.remove('bad');
  try {
    let address = $('#walletAddress').value.trim();
    if (!address) {
      await connectInjectedWallet();
      address = injectedAddress;
    }
    await navigator.clipboard.writeText(address);
    status.textContent = `Copied ${address.slice(0, 6)}...${address.slice(-4)}. `
      + 'Use it when venice.ai asks which wallet to connect.';
  } catch (err) {
    status.textContent = err.message || String(err);
    status.classList.add('bad');
  }
});

// ------------------------------------------------------------- x402 wallet rail
//
// Venice's spec SIGN-IN-WITH-X proof: base64 JSON of the signed message's fields
// plus the signature, type eip191 and the CAIP-2 chain id. Single-use and valid
// five minutes, so a fresh nonce is signed for every read. The page signs; the
// local server only relays the header to GET /x402/balance/{address}.

function randomNonce() {
  const bytes = new Uint8Array(8);
  crypto.getRandomValues(bytes);
  return Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
}

$('#x402Balance').addEventListener('click', async () => {
  const status = $('#x402Status');
  status.classList.remove('bad');
  status.textContent = 'Connect the wallet and sign a fresh sign-in message...';
  try {
    const wallet = await connectInjectedWallet();
    const address = $('#walletAddress').value.trim() || injectedAddress;
    if (address.toLowerCase() !== injectedAddress.toLowerCase()) {
      throw new Error('The saved wallet and injected wallet do not match.');
    }
    const uri = `https://api.venice.ai/api/v1/x402/balance/${address}`;
    const issuedAt = new Date().toISOString();
    const fields = {
      domain: 'api.venice.ai',
      address,
      statement: 'Sign in to Venice AI',
      uri,
      version: '1',
      nonce: randomNonce(),
      issuedAt,
      expirationTime: new Date(Date.now() + 5 * 60 * 1000).toISOString(),
    };
    const message = `${fields.domain} wants you to sign in with your Ethereum account:\n`
      + `${address}\n\n${fields.statement}\n\nURI: ${uri}\nVersion: 1\nChain ID: 8453\n`
      + `Nonce: ${fields.nonce}\nIssued At: ${issuedAt}\nExpiration Time: ${fields.expirationTime}`;
    status.textContent = 'Approve the signature in your wallet. No transaction will be sent.';
    const signature = await wallet.request({
      method: 'personal_sign', params: [messageToHex(message), injectedAddress],
    });
    const siwx = btoa(JSON.stringify({ ...fields, chainId: 'eip155:8453', type: 'eip191', signature }));
    status.textContent = 'Reading the prepaid balance...';
    const result = await api('/api/account/x402/balance', {
      method: 'POST', body: { address, siwx },
    });
    const bal = result.data || result;
    status.textContent = `Prepaid USDC balance: $${fmtNumber(bal.balanceUsd)}`
      + ` · can pay: ${bal.canConsume ? 'yes' : 'no'}`
      + (bal.minimumTopUpUsd !== undefined && bal.minimumTopUpUsd !== null
        ? ` · minimum top-up: $${fmtNumber(bal.minimumTopUpUsd)}` : '');
  } catch (err) {
    status.textContent = err.message || String(err);
    status.classList.add('bad');
  }
});

// ---------------------------------------------------------------- owner console

function fmtUptime(secs) {
  if (secs < 60) return `${secs}s`;
  if (secs < 3600) return `${Math.floor(secs / 60)}m ${secs % 60}s`;
  return `${Math.floor(secs / 3600)}h ${Math.floor((secs % 3600) / 60)}m`;
}

function fmtBytes(n) {
  if (n < 1024) return `${n} B`;
  if (n < 1048576) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / 1048576).toFixed(1)} MB`;
}

async function loadConsole() {
  if (state.role !== 'owner') return;
  try {
    const d = await api('/api/console');
    $('#consoleBuild').textContent = d.build;
    $('#consolePort').textContent = d.port;
    $('#consoleUptime').textContent = fmtUptime(d.uptime_s);
    $('#consolePython').textContent = d.python;
    $('#consoleVault').textContent = d.vault;
    $('#consoleStateSize').textContent = fmtBytes(d.state_bytes);
    $('#consoleThreads').textContent = d.counts.threads;
    $('#consoleMessages').textContent = d.counts.messages;
    $('#consoleTokens').textContent = d.counts.tokens;
    $('#consoleStats').textContent = d.counts.stats;
    $('#consoleAudit').textContent = d.counts.audit;
    $('#consoleWallet').textContent = d.wallet
      ? `${d.wallet.slice(0, 6)}...${d.wallet.slice(-4)}` : 'not set';
    const rpc = d.rpc || {};
    const calls = rpc.calls || 0;
    const unpriced = calls - (rpc.pricedCalls || 0);
    $('#consoleRpcCalls').textContent = calls
      ? `${calls}${unpriced > 0 ? ` (${unpriced} unpriced)` : ''}` : 'none yet';
    $('#consoleRpcCredits').textContent = (rpc.pricedCalls || 0)
      ? String(rpc.credits || 0) : 'not billed';
    $('#consoleLog').textContent = (d.log_tail || []).join('\n') || 'no log lines yet';
  } catch (err) {
    $('#consoleStatus').textContent = err.message || String(err);
  }
}

async function consoleAction(action) {
  const status = $('#consoleStatus');
  status.classList.remove('bad');
  status.textContent = 'working...';
  try {
    const result = await api('/api/console', { method: 'POST', body: { action } });
    status.textContent = result.note;
    if (action === 'export_state' && result.export) {
      const blob = new Blob([JSON.stringify(result.export, null, 2)], { type: 'application/json' });
      const link = document.createElement('a');
      link.href = URL.createObjectURL(blob);
      link.download = `venice-deck-state-${new Date().toISOString().slice(0, 10)}.json`;
      link.click();
      URL.revokeObjectURL(link.href);
    }
    await loadConsole();
  } catch (err) {
    status.textContent = err.message || String(err);
    status.classList.add('bad');
  }
}

$('#consoleRefresh').addEventListener('click', loadConsole);
$('#consoleProbe').addEventListener('click', () => consoleAction('probe_upstream'));
$('#consoleClearModels').addEventListener('click', () => consoleAction('clear_model_cache'));
$('#consolePruneStats').addEventListener('click', () => consoleAction('prune_stats'));
$('#consolePruneAudit').addEventListener('click', () => consoleAction('prune_audit'));
$('#consoleExport').addEventListener('click', () => consoleAction('export_state'));

async function consoleRestart() {
  const status = $('#consoleStatus');
  if (!window.confirm('Restart the local server now? Unsaved chats are already persisted.')) return;
  status.classList.remove('bad');
  status.textContent = 'restarting...';
  try {
    await api('/api/console', { method: 'POST', body: { action: 'restart' } });
  } catch { /* the server can vanish before the reply lands */ }
  let up = false;
  for (let i = 0; i < 30; i += 1) {
    await new Promise((resolve) => setTimeout(resolve, 1000));
    try {
      const res = await fetch('/health');
      if (res.ok) { up = true; break; }
    } catch { /* still down */ }
  }
  if (up) {
    location.reload();
  } else {
    status.textContent = 'The server did not come back. Reopen Venice Deck from ~/Applications.';
    status.classList.add('bad');
  }
}

$('#consoleRestart').addEventListener('click', consoleRestart);
$('#consoleRevokeTokens').addEventListener('click', async () => {
  if (window.confirm('Revoke every local token? Tools using them stop working immediately.')) {
    await consoleAction('revoke_all_tokens');
  }
});
$('#consoleDeleteThreads').addEventListener('click', async () => {
  if (window.confirm('Delete every saved chat? This cannot be undone.')) {
    await consoleAction('delete_all_threads');
  }
});

// ----------------------------------------------------------------------- audit

async function loadAudit() {
  if (state.role !== 'owner') return;
  try {
    const { data } = await api('/api/audit');
    const list = $('#auditList');
    list.innerHTML = '';
    if (!data.length) {
      list.innerHTML = '<li>nothing logged yet</li>';
      return;
    }
    for (const row of data.slice().reverse()) {
      const li = document.createElement('li');
      li.innerHTML = `<time>${new Date(row.ts * 1000).toLocaleTimeString()}</time>
        <b>${escapeHtml(row.action)}</b><span>${escapeHtml(row.detail || '')}</span>`;
      list.appendChild(li);
    }
  } catch (err) {
    $('#auditList').innerHTML = `<li class="bad">${escapeHtml(err.message)}</li>`;
  }
}

$('#resetSession').addEventListener('click', async () => {
  try {
    await api('/api/session/reset', { method: 'POST' });
    location.reload();
  } catch (err) { setStatus(err.message, true); }
});

boot();
