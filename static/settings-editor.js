// Settings editor, assistant and history tabs. Uses $, el, api, when, tabLoaders, showError from app.js.
'use strict';

let cfgGroup = null;          // group currently shown
const pending = new Map();    // "form|field" -> new value, not yet sent to the device

function keyOf(form, name) { return `${form}|${name}`; }

function fieldControl(form, field) {
  let control;
  if (field.kind === 'select' || field.kind === 'radio') {
    control = el('select', {}, ...field.options.map(([value, label]) => el('option', { value, textContent: label })));
    control.value = field.value;
  } else if (field.kind === 'checkbox') {
    control = el('input', { type: 'checkbox', checked: Boolean(field.value) });
  } else if (field.kind === 'textarea') {
    control = el('textarea', { rows: 2, value: field.value });
  } else {
    control = el('input', { type: field.secret ? 'password' : 'text', value: field.secret ? '' : field.value,
      placeholder: field.secret ? (field.value ? 'saved — type to replace' : 'not set') : '', autocomplete: 'off' });
  }
  control.dataset.search = `${field.label} ${field.name}`.toLowerCase();
  control.title = field.name;
  const original = field.kind === 'checkbox' ? Boolean(field.value) : (field.secret ? '' : field.value);
  control.addEventListener('change', () => {
    const now = field.kind === 'checkbox' ? control.checked : control.value;
    const key = keyOf(form, field.name);
    if (now === original) pending.delete(key);
    else pending.set(key, field.kind === 'checkbox' ? (control.checked ? field.checked_value : '') : control.value);
    control.classList.toggle('changed', pending.has(key));
    updatePendingButtons();
  });
  return control;
}

function updatePendingButtons() {
  $('#cfg-count').textContent = pending.size;
  $('#cfg-review').disabled = $('#cfg-discard').disabled = pending.size === 0;
}

async function loadGroup(group) {
  cfgGroup = group;
  pending.clear();
  updatePendingButtons();
  $('#cfg-body').replaceChildren(el('p', { className: 'muted', textContent: 'Reading settings from the device…' }));
  const data = await api(`/api/config/${group}`);
  const parts = [];
  for (const form of data.forms) {
    if (data.forms.length > 1) parts.push(el('h2', { textContent: form.form_id.replace(/_form$/, '').replace(/_/g, ' ') }));
    const visible = form.general.filter((f) => f.kind !== 'hidden');
    if (visible.length) {
      parts.push(el('div', { className: 'card field-grid' }, ...visible.map((f) => el('label', {},
        f.label || f.name, el('span', { className: 'field-name', textContent: ` ${f.name}` }), fieldControl(form.form_id, f)))));
    }
    for (const table of form.tables) {
      const columns = Object.entries(table.columns).filter(([suffix]) => table.rows.some((r) => r.cells[suffix] && r.cells[suffix].kind !== 'hidden'));
      const head = el('tr', {}, el('th', { textContent: table.prefix === 'line' ? 'Line' : table.prefix }),
        ...columns.map(([suffix, label]) => el('th', { textContent: label, title: suffix })));
      const body = table.rows.map((row) => el('tr', {}, el('td', { textContent: row.index }),
        ...columns.map(([suffix]) => el('td', {}, row.cells[suffix] ? fieldControl(form.form_id, row.cells[suffix]) : ''))));
      parts.push(el('div', { className: 'scroll' }, el('table', {}, el('thead', {}, head), el('tbody', {}, ...body))));
    }
  }
  $('#cfg-body').replaceChildren(...parts);
  filterSettings();
}

function filterSettings() {
  const needle = $('#cfg-filter').value.toLowerCase();
  for (const label of document.querySelectorAll('#cfg-body .field-grid label')) {
    const control = label.querySelector('[data-search]');
    label.classList.toggle('hidden', Boolean(needle) && !control.dataset.search.includes(needle));
  }
}
$('#cfg-filter').addEventListener('input', filterSettings);
$('#cfg-group').addEventListener('change', (event) => loadGroup(event.target.value).catch(showError));
$('#cfg-discard').addEventListener('click', () => loadGroup(cfgGroup).catch(showError));

// ---- review and confirm ----------------------------------------------------------------------
function confirmDialog(title, rows, note) {
  $('#confirm-title').textContent = title;
  const risky = rows.some((r) => r.risky) ? ' WARNING: a network or web-access setting is in this list. A wrong value can make the device unreachable, and then only its reset button brings it back.' : '';
  $('#confirm-note').textContent = (note || '') + risky;
  $('#confirm-table tbody').replaceChildren(...rows.map((r) => el('tr', {},
    el('td', {}, r.label || r.name, el('div', { className: 'field-name', textContent: r.name })),
    el('td', { textContent: r.before }), el('td', { textContent: r.after }))));
  const dialog = $('#confirm');
  dialog.showModal();
  return new Promise((resolve) => {
    $('#confirm-ok').onclick = () => { dialog.close(); resolve(true); };
    $('#confirm-cancel').onclick = () => { dialog.close(); resolve(false); };
    dialog.oncancel = () => resolve(false);
  });
}

function reportResults(results) {
  const bad = results.filter((r) => !r.ok);
  if (!bad.length) { window.alert('Saved and verified on the device.'); return; }
  window.alert(bad.map((r) => `${r.group}: not saved: ${(r.not_saved || []).join(', ') || 'none'}; changed unexpectedly: ${(r.unexpected || []).join(', ') || 'none'}. The old values are in History.`).join('\n'));
}

$('#cfg-review').addEventListener('click', async () => {
  try {
    const byForm = {};
    for (const [key, value] of pending) { const [form, name] = key.split('|'); (byForm[form] ||= {})[name] = value; }
    for (const [form, changes] of Object.entries(byForm)) {
      const { diff } = await api('/api/config/preview', { group: cfgGroup, form, changes });
      if (!diff.length) continue;
      if (!await confirmDialog(`Review changes — ${cfgGroup}`, diff, 'The whole form is saved, checked afterwards, and a copy of the old values is kept.')) return;
      reportResults((await api('/api/config/apply', { group: cfgGroup, form, changes, confirm: true })).results);
    }
    await loadGroup(cfgGroup);
  } catch (err) { window.alert(err.message); }
});

tabLoaders.settings = async () => {
  if ($('#cfg-group').options.length) return;
  const { groups } = await api('/api/config/groups');
  $('#cfg-group').replaceChildren(...groups.map((g) => el('option', { value: g.group, textContent: g.title })));
  await loadGroup(groups[0].group);
};

// ---- assistant -------------------------------------------------------------------------------
$('#ai-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  const box = $('#ai-reply');
  box.replaceChildren(el('p', { className: 'muted', textContent: 'Thinking… the local model can take up to a minute.' }));
  try {
    const reply = await api('/api/ai/ask', { question: $('#ai-question').value });
    const parts = [el('p', { className: 'msg', textContent: reply.answer || '(no explanation given)' })];
    if (reply.changes.length) {
      const columns = ['Group', 'Setting', 'Now', 'Proposed', 'Why'];
      const table = el('table', { className: 'cards' }, el('thead', {}, el('tr', {}, ...columns.map((t) => el('th', { textContent: t })))),
        el('tbody', {}, ...reply.changes.map((c) => el('tr', {}, el('td', { textContent: c.group }),
          el('td', {}, c.label || c.field, el('div', { className: 'field-name', textContent: c.field })),
          el('td', { textContent: c.before }), el('td', { textContent: c.value }), el('td', { className: 'msg', textContent: c.reason })))));
      // This table is built after the page's other card tables were set up, so its cells get their column names here.
      for (const row of table.tBodies[0].rows) [...row.cells].forEach((cell, i) => cell.setAttribute('data-label', columns[i]));
      parts.push(table);
      const apply = el('button', { textContent: 'Apply these changes' });
      const reject = el('button', { className: 'small', textContent: 'Dismiss' });
      apply.onclick = async () => {
        const rows = reply.changes.map((c) => ({ name: c.field, label: c.label, before: c.before, after: c.value, risky: c.risky }));
        if (!await confirmDialog('Apply the proposed changes?', rows, 'Proposed by the local model. Check each line before applying.')) return;
        try { reportResults((await api(`/api/proposals/${reply.id}/apply`, { confirm: true })).results); apply.disabled = true; }
        catch (err) { window.alert(err.message); }
      };
      reject.onclick = async () => { await api(`/api/proposals/${reply.id}/reject`, {}).catch(() => {}); box.replaceChildren(); };
      parts.push(el('div', { className: 'toolbar' }, apply, reject));
    } else {
      parts.push(el('p', { className: 'muted', textContent: 'No setting change was proposed.' }));
    }
    if (reply.dropped.length) parts.push(el('p', { className: 'muted', textContent: `${reply.dropped.length} suggestion(s) were discarded because they did not match a real setting.` }));
    box.replaceChildren(el('div', { className: 'card' }, ...parts));
  } catch (err) { box.replaceChildren(el('p', { className: 'error', textContent: err.message })); }
});

// ---- history ---------------------------------------------------------------------------------
tabLoaders.history = async () => {
  const [snaps, audit, raw] = await Promise.all([api('/api/snapshots'), api('/api/audit'), api('/api/push-raw')]);
  $('#snapshots tbody').replaceChildren(...snaps.snapshots.map((s) => {
    const button = el('button', { className: 'small', textContent: 'Restore…' });
    button.onclick = async () => {
      try {
        const preview = await api('/api/config/restore-preview', { snapshot_id: s.id });
        if (!preview.diff.length) { window.alert('The device already has these values.'); return; }
        if (!await confirmDialog(`Restore ${preview.group} to this copy?`, preview.diff)) return;
        reportResults((await api('/api/config/restore', { snapshot_id: s.id, confirm: true })).results);
      } catch (err) { window.alert(err.message); }
    };
    return el('tr', {}, el('td', { textContent: when(s.ts) }), el('td', { textContent: s.grp }), el('td', { textContent: s.reason }), el('td', {}, button));
  }));
  $('#audit tbody').replaceChildren(...audit.audit.map((a) => el('tr', {}, el('td', { textContent: when(a.ts) }), el('td', { textContent: a.action }), el('td', { className: 'msg muted', textContent: a.detail }))));
  $('#pushraw tbody').replaceChildren(...raw.datagrams.map((d) => el('tr', {}, el('td', { textContent: when(d.ts) }), el('td', { textContent: d.addr }), el('td', { className: 'msg muted', textContent: d.data }))));
};
