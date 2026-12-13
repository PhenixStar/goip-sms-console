// Core of the console page: login, tabs, status, inbox and sending.
// Every value from the device or from an SMS is put on the page with textContent, never as HTML.
'use strict';

const $ = (sel, root = document) => root.querySelector(sel);
const el = (tag, props = {}, ...children) => {
  const node = Object.assign(document.createElement(tag), props);
  for (const child of children) node.append(child);
  return node;
};
const when = (ts) => new Date(ts * 1000).toLocaleString();
let lastStatus = null;

async function api(path, body) {
  const options = body === undefined ? {} : {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'goip-console' },
    body: JSON.stringify(body),
  };
  const response = await fetch(path, options);
  const data = await response.json().catch(() => ({ error: 'bad reply from the console' }));
  if (response.status === 401) { showLogin(); throw new Error('login required'); }
  if (!response.ok) throw new Error(data.error || `error ${response.status}`);
  return data;
}

function showLogin() { $('#app').classList.add('hidden'); $('#login').classList.remove('hidden'); }
function showApp() { $('#login').classList.add('hidden'); $('#app').classList.remove('hidden'); }

$('#login-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  $('#login-error').textContent = '';
  try {
    await api('/api/login', { password: $('#login-password').value });
    $('#login-password').value = '';
    start();
  } catch (err) { $('#login-error').textContent = err.message; }
});

// ---- tabs ------------------------------------------------------------------------------------
const tabLoaders = {};
$('#tabs').addEventListener('click', (event) => {
  const tab = event.target.dataset.tab;
  if (!tab) return;
  $('#banner').textContent = '';  // an error belongs to the tab it happened on
  for (const button of $('#tabs').children) button.classList.toggle('active', button === event.target);
  event.target.scrollIntoView({ block: 'nearest', inline: 'nearest' });  // on a phone the tab row scrolls sideways
  for (const section of document.querySelectorAll('.tab')) section.classList.toggle('hidden', section.id !== `tab-${tab}`);
  if (tabLoaders[tab]) tabLoaders[tab]().catch(showError);
});
function showError(err) { $('#banner').textContent = err.message === 'login required' ? '' : err.message; }

// ---- status ----------------------------------------------------------------------------------
const hasService = (line) => Boolean(line.gsm_cur_oper);

async function loadStatus() {
  const data = await api('/api/status');
  lastStatus = data;
  const status = data.status || {};
  const lines = status.lines || [];
  $('#hdr-version').textContent = status.version || '';
  $('#ai-model').textContent = data.model;
  const silent = data.down_for_s;
  $('#device-banner').textContent = !data.error ? '' : silent
    ? `The device has not answered for ${silent < 120 ? silent + ' s' : Math.round(silent / 60) + ' min'} (a restart takes about two minutes). The list below is the last known state. Detail: ${data.error}`
    : `Device not reachable: ${data.error}`;
  // A message that arrived while another tab is open marks the Inbox tab; with the inbox open it just appears.
  if (data.inbox_latest_id > Number(localStorage.getItem('goip-inbox-seen') || 0)) {
    // With a search typed in, a reload could hide the new message, so the mark is shown instead.
    if (inboxOpen() && !inboxFiltered()) loadInbox().catch(showError); else markNew(true);
  }
  const up = status.uptime_s == null ? '?' : `${Math.floor(status.uptime_s / 3600)} h ${Math.floor(status.uptime_s % 3600 / 60)} min`;
  const tiles = [
    ['Lines in service', `${lines.filter(hasService).length} of ${lines.length}`],
    ['Device clock', status.device_time || '?'], ['Running for', up],
    ['Last checked', `${Math.round(data.age_s)} s ago`],
    ['Instant push', data.push.enabled ? `${Object.keys(data.push.clients).length} line(s) connected` : 'off'],
  ];
  $('#summary').replaceChildren(...tiles.map(([label, value]) => el('div', {}, el('span', { className: 'muted', textContent: label }), el('b', { textContent: value }))));
  const onlyActive = $('#only-active').checked;
  const pushLines = new Set(Object.keys(data.push.clients).map((id) => (id.match(/(\d+)$/) || [])[1]));
  const rows = lines.filter((line) => !onlyActive || hasService(line)).map((line) => el('tr', {},
    el('td', { textContent: line.line }), el('td', { textContent: line.gsm_sim || '' }),
    el('td', { textContent: line.gsm_status || '' }), el('td', { textContent: line.gsm_cur_oper || '—' }),
    el('td', { textContent: line.gsm_signal || '' }), el('td', { textContent: line.line_state || '' }),
    el('td', { textContent: line.smsc || '' }),
    el('td', { textContent: pushLines.has(String(line.line)) ? 'connected' : '' })));
  $('#lines tbody').replaceChildren(...rows);
  fillLineSelects(lines);
}
$('#only-active').addEventListener('change', () => loadStatus().catch(showError));
$('#refresh').addEventListener('click', async () => { await api('/api/refresh', {}).catch(showError); loadStatus().catch(showError); });

function fillLineSelects(lines) {
  for (const id of ['#sms-line', '#ussd-line']) {
    const select = $(id);
    const previous = select.value;
    // Lines with a working SIM come first; there is deliberately no "all lines" choice.
    const sorted = [...lines].sort((a, b) => hasService(b) - hasService(a) || a.line - b.line);
    select.replaceChildren(...sorted.map((line) => el('option', { value: line.line,
      textContent: hasService(line) ? `Line ${line.line} — ${line.gsm_cur_oper}, signal ${line.gsm_signal}` : `Line ${line.line} (no service)` })));
    if (previous) select.value = previous;
  }
}

// ---- inbox -----------------------------------------------------------------------------------
// "Seen" is remembered in this browser only: the newest message id shown the last time the inbox was open.
let inboxCache = [];
const PAGE_TITLE = document.title;
// The mark on the Inbox tab is repeated in the browser tab's title, so it shows while another program is in front.
function markNew(on) {
  $('#inbox-badge').classList.toggle('hidden', !on);
  document.title = on ? `(new SMS) ${PAGE_TITLE}` : PAGE_TITLE;
}
const inboxFiltered = () => $('#inbox-filter').value.trim() !== '' || $('#inbox-line').value !== '';
// Search and paging run on the console, not in the page: the stored inbox can be far larger than one page.
function inboxQuery(before) {
  const params = new URLSearchParams({ limit: 200 });
  const q = $('#inbox-filter').value.trim(), line = $('#inbox-line').value;
  if (q) params.set('q', q);
  if (line) params.set('line', line);
  if (before) params.set('before', before);
  return `/api/inbox?${params}`;
}
let seenBefore = Number(localStorage.getItem('goip-inbox-seen') || 0);
const inboxOpen = () => !$('#app').classList.contains('hidden') && !$('#tab-inbox').classList.contains('hidden');
const isNumber = (text) => /^\+?[0-9]{3,20}$/.test(text);

async function loadInbox() {
  const data = await api(inboxQuery());
  inboxCache = data.messages;
  const select = $('#inbox-line'), previous = select.value;
  select.replaceChildren(el('option', { value: '', textContent: 'All lines' }), ...data.lines.map((n) => el('option', { value: n, textContent: `Line ${n}` })));
  select.value = previous;
  renderInbox(data.more);
  if (inboxFiltered()) return;  // a search result says nothing about what has been seen
  const newest = inboxCache.reduce((max, m) => Math.max(max, m.id), 0);
  if (newest > Number(localStorage.getItem('goip-inbox-seen') || 0)) localStorage.setItem('goip-inbox-seen', newest);
  markNew(false);
}
async function loadOlder() {
  const data = await api(inboxQuery(inboxCache[inboxCache.length - 1].id));
  inboxCache = inboxCache.concat(data.messages);
  renderInbox(data.more);
}
function replyTo(message) {
  $('#tabs [data-tab=send]').click();
  if (message.line != null) $('#sms-line').value = message.line;
  $('#sms-number').value = message.sender;
  $('#sms-text').focus();
}
function renderInbox(more) {
  const rows = inboxCache.map((m) => el('tr', { className: m.id > seenBefore ? 'fresh' : '' },
    el('td', { textContent: when(m.first_seen) }), el('td', { textContent: m.line == null ? '' : `${m.line}${m.card ? ' ' + m.card : ''}` }),
    el('td', { textContent: m.sender }), el('td', { className: 'msg', textContent: m.text }),
    el('td', { className: 'muted', textContent: m.source }),
    el('td', {}, ...(isNumber(m.sender) ? [el('button', { className: 'small', textContent: 'Reply', onclick: () => replyTo(m) })] : []))));
  $('#inbox tbody').replaceChildren(...(rows.length ? rows : [el('tr', {}, el('td', { colSpan: 6, className: 'muted', textContent: inboxFiltered() ? 'No stored message matches.' : 'No messages yet.' }))]));
  $('#inbox-older').classList.toggle('hidden', !more);
  $('#inbox-shown').textContent = rows.length ? `${rows.length} shown${more ? ', older ones not loaded yet' : ''}` : '';
}
let filterTimer = 0;
$('#inbox-filter').addEventListener('input', () => {  // wait for a pause in typing before asking the console
  clearTimeout(filterTimer);
  filterTimer = setTimeout(() => loadInbox().catch(showError), 300);
});
$('#inbox-line').addEventListener('change', () => loadInbox().catch(showError));
$('#inbox-older').addEventListener('click', () => loadOlder().catch(showError));
tabLoaders.inbox = async () => { seenBefore = Number(localStorage.getItem('goip-inbox-seen') || 0); await loadInbox(); };

// ---- sending ---------------------------------------------------------------------------------
// How many SMS the network bills for a text. Plain (GSM 7-bit) text fits 160 characters in one SMS and
// 153 in each part of a longer one; any other character switches the whole text to 70 and 67.
const GSM_BASIC = '@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞÆæßÉ !"#¤%&\'()*+,-./0123456789:;<=>?¡ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§¿abcdefghijklmnopqrstuvwxyzäöñüà';
const GSM_DOUBLE = '^{}\\[~]|€';  // these take two places
function smsParts(text) {
  let units = 0, plain = true;
  for (const ch of text) {
    if (GSM_BASIC.includes(ch)) units += 1;
    else if (GSM_DOUBLE.includes(ch)) units += 2;
    else { plain = false; break; }
  }
  if (!plain) units = text.length;  // UTF-16 units, which is what the 70-character limit counts
  const [single, part] = plain ? [160, 153] : [70, 67];
  return { plain, units, parts: units <= single ? (units ? 1 : 0) : Math.ceil(units / part) };
}
function showSmsCount() {
  const text = $('#sms-text').value, p = smsParts(text);
  $('#sms-count').textContent = `${text.length} characters, ${p.parts} SMS${p.plain ? '' : ' (special characters: 70 per SMS)'}`;
}
$('#sms-text').addEventListener('input', showSmsCount);

async function followSend(id, line, target) {
  // The device reports the result a few seconds after it accepts the request.
  try {
    for (let i = 0; i < 10; i++) {
      await new Promise((resolve) => setTimeout(resolve, 2000));
      const s = await api(`/api/send-status?id=${id}&line=${line}`);
      target.textContent = s.pending ? 'Handed to the device, waiting for its result…' : `Device says: ${s.status || 'working'}${s.error ? ' — ' + s.error : ''}`;
      if (!s.pending && s.status && s.status !== 'STARTED' && s.status !== 'SENDING') { loadOutbox().catch(showError); return; }
    }
    target.textContent = 'Handed to the device. It gave no final result within 20 seconds; check Sent items before sending again.';
  } catch (err) {
    target.textContent = `Handed to the device, but its result could not be read (${err.message}). Check Sent items before sending again.`;
  }
  loadOutbox().catch(showError);
}
$('#sms-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  const line = Number($('#sms-line').value), number = $('#sms-number').value.trim(), text = $('#sms-text').value;
  const parts = smsParts(text).parts, preview = text.length > 300 ? text.slice(0, 300) + '…' : text;
  if (!window.confirm(`Send from line ${line} to ${number}?\n\n${preview}\n\n${text.length} characters, billed as ${parts} SMS.`)) return;
  const out = $('#sms-result'), button = event.target.querySelector('button');
  out.textContent = 'Sending…';
  button.disabled = true;  // a second click must not send the same text twice
  try {
    const r = await api('/api/send-sms', { line, number, text });
    $('#sms-text').value = '';
    showSmsCount();
    followSend(r.id, line, out);
  } catch (err) { out.textContent = err.message; }
  finally { button.disabled = false; }
});
$('#ussd-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  const line = Number($('#ussd-line').value), code = $('#ussd-code').value.trim();
  const out = $('#ussd-result');
  out.textContent = 'Sending…';
  try { const r = await api('/api/send-ussd', { line, code }); followSend(r.id, line, out); }
  catch (err) { out.textContent = err.message; }
});
async function loadOutbox() {
  const items = (await api('/api/outbox')).items;
  $('#outbox tbody').replaceChildren(...items.map((i) => el('tr', {},
    el('td', { textContent: when(i.ts) }), el('td', { textContent: i.kind.toUpperCase() }), el('td', { textContent: i.line }),
    el('td', { textContent: i.number }), el('td', { className: 'msg', textContent: i.text }),
    el('td', { textContent: `${i.status || ''}${i.error ? ' — ' + i.error : ''}` }))));
}
tabLoaders.send = loadOutbox;
tabLoaders.status = loadStatus;

// ---- narrow screens --------------------------------------------------------------------------
// On a phone the stylesheet shows each row of a "cards" table as a card, and a cell then needs its column
// name in front of it. The names are copied from the table's headings whenever its rows are replaced.
for (const table of document.querySelectorAll('table.cards')) {
  const names = [...table.tHead.rows[0].cells].map((th) => th.textContent);
  const body = table.tBodies[0];
  new MutationObserver(() => {
    for (const row of body.rows) {
      if (row.cells.length !== names.length) continue;  // a one-cell "nothing here" row has no columns
      [...row.cells].forEach((cell, i) => cell.setAttribute('data-label', names[i]));
    }
  }).observe(body, { childList: true });
}

// ---- start -----------------------------------------------------------------------------------
async function start() {
  try { await loadStatus(); showApp(); } catch (err) { if (err.message !== 'login required') { showApp(); showError(err); } }
}
$('#logout').addEventListener('click', async () => { await api('/api/logout', {}).catch(() => {}); showLogin(); });
// The status call also carries the newest message id, so it runs on every tab while the page is visible.
setInterval(() => { if (!$('#app').classList.contains('hidden') && !document.hidden) loadStatus().catch(showError); }, 15000);
// A phone suspends the page in the background; coming back to it should show the present state at once.
document.addEventListener('visibilitychange', () => {
  if (!document.hidden && !$('#app').classList.contains('hidden')) loadStatus().catch(showError);
});
start();
