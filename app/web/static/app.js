/* BRICKMON front-end (vanilla JS, no build step) */
'use strict';
const $ = (s, el = document) => el.querySelector(s);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
const fmtT = ts => ts ? new Date(ts * 1000).toLocaleString() : '';
const fmtTime = ts => ts ? new Date(ts * 1000).toLocaleTimeString() : '';
const fmtDur = s => { s = Math.max(0, Math.round(s || 0)); const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), x = s % 60; return h ? `${h}h${String(m).padStart(2, '0')}` : m ? `${m}m${String(x).padStart(2, '0')}s` : `${x}s`; };
const clean = s => String(s ?? '').replace(/�+/g, '…');
let timers = [];
let STATUS = {};
const PIN = () => sessionStorage.getItem('pin') || '';
/* multi-machine: every machine API lives under /m/<id>/ */
let MACHINES = [];
let MID = new URLSearchParams(location.search).get('m') || localStorage.getItem('bm_machine') || '';
let BASE = MID ? '/m/' + encodeURIComponent(MID) : '';
const U = u => (/^\/(api|report)/.test(u) && !/^\/api\/(plant|machines|ai|whatsapp|share|i18n)\b/.test(u)) ? BASE + u : u;
const USER = () => sessionStorage.getItem('user') || '';

/* ------------------------------------------------------------------ language
   The page is written in English; every text that reaches the screen is translated with the dictionary from
   /api/i18n (app/i18n/<lang>.json, [ui] language in config.toml). Unknown texts stay as they are. */
const I18N = {on: false, exact: {}, tpl: [], words: {}, wrx: null, cache: new Map()};
const TR_SEPS = /( · | \| | – | — |; |\n|: )/, TR_STRONG = /( · | \| |; |\n|\u00a0+ ?)/, TR_WEAK = /( – | — |: |\. )/, TR_ALL = /( · | \| |; |\n|\u00a0+ ?| – | — |: |\. )/g;
const trSeps = x => new Set((x.match(TR_ALL) || []));
const reEsc = x => x.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
function i18nLoad(d) {
  if (!d || d.lang === 'en') return;
  I18N.exact = d.exact || {};
  I18N.tpl = Object.entries(d.templates || {}).map(([en, fr]) => [en.replace(/\{\}/g, '').length,
    new RegExp('^' + en.split('{}').map(reEsc).join('([\\s\\S]+?)') + '$'), fr, trSeps(en.replace(/\{\}/g, ''))]).sort((a, b) => b[0] - a[0]);
  I18N.words = {};
  for (const [k, v] of Object.entries(d.words || {})) I18N.words[k.toLowerCase()] = v;
  const ks = Object.keys(I18N.words).sort((a, b) => b.length - a.length);
  if (ks.length) I18N.wrx = new RegExp('(?<![\\w\\-])(' + ks.map(reEsc).join('|') + ')(?![\\w\\-])', 'gi');
  I18N.on = true;
  document.documentElement.lang = d.lang;
}
function trFill(fr, g) {
  if (/\{\d\}/.test(fr)) return fr.replace(/\{(\d)\}/g, (_, n) => g[n - 1] ?? '');
  let i = 0; return fr.replace(/\{\}/g, () => g[i++] ?? '');
}
function trOne(s, depth) {
  const ex = I18N.exact;
  if (Object.prototype.hasOwnProperty.call(ex, s)) return ex[s];
  const k = s.replace(/[.:!]+$/, '');
  if (k !== s && Object.prototype.hasOwnProperty.call(ex, k)) return ex[k] + s.slice(k.length);
  if (depth > 2 || s.length > 600) return null;
  for (const [n, rx, fr, hasSep] of I18N.tpl) {
    const m = rx.exec(s);
    if (m && trOk(m.slice(1), n, hasSep)) return trFill(fr, m.slice(1).map(x => tr(x, depth + 1)));
  }
  return null;
}
/* a template's {} may not swallow a whole sentence (no separator inside), a short template ('Fan {}') only takes a word */
const trOk = (g, n, seps) => g.every(x => [...trSeps(x)].every(z => seps.has(z)) && !(n < 10 && (x.trim().includes(' ') || x.length > 14)));
const trCase = (src, fr) => src === src.toUpperCase() && /[A-Z]/.test(src) ? fr.toUpperCase() : /^[A-Z]/.test(src) ? fr[0].toUpperCase() + fr.slice(1) : fr;
function trAlarmLike(s) {
  const L = s.replace(/[^A-Za-zÀ-ÿ]/g, '');
  return s.split(/\s+/).length <= 8 || (L.length && L.replace(/[^A-Z]/g, '').length / L.length > 0.6);
}
function trWords(s) {
  if (!I18N.wrx) return null;
  const o = s.replace(I18N.wrx, m => trCase(m, I18N.words[m.toLowerCase()]));
  return o !== s ? o : null;
}
function tr(s, depth = 0) {
  if (!I18N.on || typeof s !== 'string' || !/[A-Za-z]{2}/.test(s)) return s;
  const c = I18N.cache.get(s); if (c !== undefined) return c;
  const core = s.trim(), lead = s.slice(0, s.indexOf(core)), trail = s.slice(lead.length + core.length);
  let out = trOne(core, depth);
  if (out === null) {
    const m = TR_AFFIX.exec(core);
    if (m && m[2] && (m[1] || m[3])) { const inner = trOne(m[2], depth); if (inner !== null) out = m[1] + inner + m[3]; }
  }
  if (out === null) out = trFull(core, depth);
  const res = lead + (out ?? core) + trail;
  if (I18N.cache.size < 50000) I18N.cache.set(s, res);
  return res;
}
const TR_AFFIX = /^((?:[·•–\-]\s*|[A-Z]{1,2}\d{1,4}\s+)?)([\s\S]*?)([\s.:]*)$/;
function trFull(core, depth) {
  let out = trOne(core, depth);
  if (out === null && depth < 4) for (const rx of [TR_STRONG, TR_WEAK]) if (rx.test(core)) {
    out = core.split(rx).map((p, i) => i % 2 ? p : tr(p, depth + 1)).join(''); if (out === core) out = null; break;
  }
  if (out === null && trAlarmLike(core)) out = trWords(core);
  return out;
}
const TR_SKIP = new Set(['SCRIPT', 'STYLE', 'TEXTAREA', 'PRE', 'CODE', 'INPUT']);
function trNode(n) {
  if (!I18N.on || !n) return;
  if (n.nodeType === 3) { const p = n.parentNode; if (p && !TR_SKIP.has(p.nodeName) && !(p.closest && p.closest('.notr,.addr,.mono'))) { const t = tr(n.nodeValue); if (t !== n.nodeValue) n.nodeValue = t; } return; }
  if (n.nodeType !== 1 || TR_SKIP.has(n.nodeName) || n.classList.contains('notr') || n.classList.contains('addr')) return;
  for (const a of ['title', 'placeholder', 'aria-label', 'label']) if (n.hasAttribute(a)) { const v = n.getAttribute(a), t = tr(v); if (t !== v) n.setAttribute(a, t); }
  if (n.nodeName === 'INPUT' && /^(button|submit)$/i.test(n.type) && n.value) n.value = tr(n.value);
  for (const c of n.childNodes) trNode(c);
}
new MutationObserver(ms => { if (!I18N.on) return; for (const m of ms) {
  if (m.type === 'characterData') trNode(m.target);
  else if (m.type === 'attributes') trNode(m.target);
  else m.addedNodes.forEach(trNode);
} }).observe(document.documentElement, {childList: true, subtree: true, characterData: true, attributes: true, attributeFilter: ['title', 'placeholder']});
for (const f of ['alert', 'confirm', 'prompt']) { const o = window[f].bind(window); window[f] = (msg, ...r) => o(typeof msg === 'string' ? msg.split('\n').map(x => tr(x)).join('\n') : msg, ...r); }

async function api(url, opts = {}) {
  opts.headers = Object.assign({'X-Pin': PIN(), 'X-User': USER(), 'Content-Type': 'application/json'}, opts.headers || {});
  const r = await fetch(U(url), opts);
  const ct = r.headers.get('content-type') || '';
  const data = ct.includes('json') ? await r.json() : await r.text();
  if (!r.ok) throw new Error((data && data.error) || r.statusText);
  return data;
}
const post = (url, body) => api(url, {method: 'POST', body: JSON.stringify(body || {})});
function every(fn, ms) { fn(); timers.push(setInterval(fn, ms)); }
function clearTimers() { timers.forEach(clearInterval); timers = []; }
function addrLink(a, label) { return `<a class="addr" href="#/diagnose/${encodeURIComponent(a)}">${esc(label || a)}</a>`; }
function val(v) { return v === null || v === undefined ? '<span class="leaf"><span class="val vnull">?</span></span>' : `<span class="val v${v ? 1 : 0}">${v}</span>`; }
function openModal(html) { $('#modal-body').innerHTML = html; $('#modal').classList.remove('hidden'); }
function closeModal() { $('#modal').classList.add('hidden'); $('#modal-body').innerHTML = ''; }
window.closeModal = closeModal;

/* ------------------------------------------------------------------ header */
async function refreshStatus() {
  try {
    STATUS = await api('/api/status');
    $('#site').textContent = STATUS.site || '';
    const c = $('#conn');
    if (!STATUS.connected) { c.className = 'pill bad'; c.textContent = 'PLC OFFLINE'; }
    else if (STATUS.cpu === 'STOP') { c.className = 'pill bad'; c.textContent = 'CPU STOP'; }
    else { c.className = 'pill ok'; c.textContent = `PLC ${STATUS.cpu} · ${STATUS.poll_ms} ms`; }
    $('#clock').textContent = new Date().toLocaleTimeString();
    const b = [];
    if (STATUS.greek_lost > 0) b.push(`⚠ The STL export lost its Greek characters (${STATUS.greek_lost} chars shown as “…”). Logic and addresses are exact; re-export the source zipped and run tools/build_model.py to get readable names.`);
    if (!STATUS.connected && STATUS.plc_error) b.push('PLC communication: ' + esc(STATUS.plc_error));
    const rf = STATUS.refused;
    if (STATUS.connected && rf && rf.n) b.push(`⚠ Connected, but the CPU refuses ${rf.n} of ${rf.of} read areas (${esc(rf.areas.join(', '))}${rf.n > rf.areas.length ? ' …' : ''}) – ${rf.n === rf.of ? 'no data at all: wrong station behind the gateway, or wrong rack/slot' : 'these values stay empty'}. Last error: ${esc(STATUS.plc_error || '–')}`);
    $('#banner').innerHTML = b.join('<br>');
  } catch (e) { $('#conn').className = 'pill bad'; $('#conn').textContent = 'SERVER?'; }
}
$('#loginBtn').onclick = () => {
  openModal(`<h2>Sign in for actions</h2><p class="muted">Viewing needs no PIN. Acknowledge/notes: operator · PM &amp; reports: maintenance · write/force: engineer.</p>
  <div class="flex"><input id="lu" placeholder="Your name" value="${esc(USER())}"><input id="lp" type="password" placeholder="PIN"><button class="primary" id="lb">OK</button><button id="lo">Sign out</button></div><p id="lr" class="muted"></p>`);
  $('#lb').onclick = async () => {
    sessionStorage.setItem('user', $('#lu').value); sessionStorage.setItem('pin', $('#lp').value);
    const r = await api('/api/role'); $('#lr').textContent = r.role ? `Signed in as ${r.role}` : 'PIN not recognised';
    $('#loginBtn').textContent = r.role ? `👤 ${USER() || r.role}` : '🔒 PIN';
  };
  $('#lo').onclick = () => { sessionStorage.removeItem('pin'); $('#loginBtn').textContent = '🔒 PIN'; closeModal(); };
};

/* ------------------------------------------------------------------ router */
const routes = {};
function route() {
  clearTimers();
  const h = location.hash.replace(/^#\/?/, '') || 'overview';
  const [page, ...rest] = h.split('/');
  document.querySelectorAll('#nav a').forEach(a => a.classList.toggle('active', a.getAttribute('href') === '#/' + page));
  const fn = routes[page] || routes.overview;
  $('#view').innerHTML = '<div class="empty">Loading…</div>';
  fn(rest.map(decodeURIComponent)).catch(e => { $('#view').innerHTML = `<div class="errbox">${esc(e.message)}</div>`; });
}
window.addEventListener('hashchange', route);

/* ------------------------------------------------------------------ overview */
let KV_T = 0, KV_P = '8';
async function keyValues(kv) {
  const box = $('#keyvals');
  if (!box || !(kv || []).length) return;
  if (!box.children.length) box.innerHTML = `<div class="card" style="margin-bottom:14px"><h2>Motor loads and currents
    <select id="kvp" class="small" style="margin-left:10px"><option value="8">8 h</option><option value="24">24 h</option><option value="72">3 days</option><option value="168">7 days</option><option value="720">30 days</option><option value="d">day…</option></select>
    <input type="date" id="kvd" class="small" style="display:none;margin-left:6px"></h2>
    <div class="grid g2">${kv.map((k, i) => `<div><div class="small"><b>${esc(k.label)}</b> <span class="mono notr muted">${esc(k.addr)}</span> · <b class="notr" id="kvv${i}">–</b></div>
    <div class="small muted">${esc(k.note || '')}</div><div id="kvc${i}"></div></div>`).join('')}</div></div>`;
  const sel = $('#kvp'), day = $('#kvd');
  if (sel && !sel.onchange) {
    sel.value = KV_P;
    sel.onchange = () => { KV_P = sel.value; day.style.display = KV_P === 'd' ? '' : 'none';
      if (KV_P === 'd' && !day.value) day.value = new Date(Date.now() - 86400000).toISOString().slice(0, 10);
      KV_T = 0; keyValues(kv); };
    day.onchange = () => { KV_T = 0; keyValues(kv); };
  }
  kv.forEach((k, i) => { const el = $(`#kvv${i}`); if (el) el.textContent = k.value != null ? (+k.value).toFixed(1) : 'no value read'; });
  if (Date.now() - KV_T < 60000) return;
  KV_T = Date.now();
  let t1 = Date.now() / 1000, t0 = t1 - (+KV_P || 8) * 3600;
  if (KV_P === 'd' && day && day.value) { t0 = new Date(day.value + 'T00:00').getTime() / 1000; t1 = Math.min(t0 + 86400, Date.now() / 1000); }
  const keys = kv.flatMap(k => [k.key, ...(k.refs || []).map(x => x.key)]);
  const r = await api(`/api/trend?tags=${keys.join(',')}&from=${t0}&to=${t1}`);
  const hold = p => p.length ? p.concat([[t1, p[p.length - 1][1]]]) : p;
  kv.forEach((k, i) => { const el = $(`#kvc${i}`); if (!el) return;
    const pts = (r[k.key] || []).slice();
    if (pts.length) pts.push([t1, KV_P !== 'd' && k.value != null ? +k.value : pts[pts.length - 1][1]]);   // stored on change: holds until the end
    if (!pts.length) { el.innerHTML = '<div class="empty small">No data recorded yet for this period.</div>'; return; }
    const refs = (k.refs || []).map((x, j) => ({name: x.label, pts: hold(r[x.key] || []), color: ['#e08a00', '#e08a00', '#b42318'][j % 3], dash: [5, 4]})).filter(x => x.pts.length);
    plotSeries(el, [{name: k.label, pts, color: ['#d93636', '#2457c5', '#19a974', '#e08a00'][i % 4]}, ...refs], Math.max(320, el.clientWidth || 420), 180); });
}
routes.overview = async () => {
  KV_T = 0;
  $('#view').innerHTML = `<h1>Overview <span class="muted small" id="shiftlbl"></span></h1>
  <div class="grid g4" id="kpis"></div>
  <div id="curpil"></div>
  <div id="keyvals"></div>
  <h3>Operating groups</h3><div class="grid g7" id="groups"></div>
  <div class="grid g2" style="margin-top:14px">
    <div class="card"><h2>Active alarms <a class="right small" href="#/alarms">all alarms →</a></h2><div id="act"></div></div>
    <div class="card"><h2 id="hourtitle">Production per hour (this shift)</h2><div id="hourly"></div>
      <h3>Robots</h3><div id="robots" class="grid g4"></div>
      <h3>Line</h3><div id="misc" class="small"></div></div>
  </div>`;
  every(async () => {
    const o = await api('/api/overview');
    $('#shiftlbl').textContent = `· ${o.shift.label}`;
    const P = o.production;
    const W = o.wagons_split;
    const TH = o.thirds || {};
    const kp = (o.counters || []).filter(c => !c.hidden && !c.compare).slice(0, 3).map(c => W && c.key === 'wagons' ? ['Kiln wagons (finished pillars ÷ 3)', W.text, `${W.pillars ? W.detail + ' · ' : ''}${W.pillars} pillars finished`]
      : TH[c.key] ? [c.label, TH[c.key].text, `${TH[c.key].parts} stacks unloaded this shift`]
      : [c.label, P[c.key] || 0, c.format ? `format: ${clean(c.format)}` : 'this shift']);
    kp.push(['Active alarms', o.alarms.length, `${o.alarms.filter(a => a.severity === 'critical').length} critical`]);
    $('#kpis').innerHTML = kp.map(k => `<div class="card kpi"><div class="l">${k[0]}</div><div class="v">${k[1]}</div><div class="s">${k[2]}</div></div>`).join('');
    $('#groups').innerHTML = o.groups.map(g => `<a href="#/diagnose/${encodeURIComponent(g.auto_run)}" title="Click: why is this group (not) in automatic?" style="text-decoration:none">
      <div class="tile st-${g.state}" title="${esc(g.area)}"><div class="t">G${g.n} · ${esc(g.area)}</div><div class="st">${g.state}</div>
      <div class="since">${g.since ? 'since ' + fmtDur(Date.now() / 1000 - g.since) : ''}</div></div></a>`).join('');
    $('#curpil').innerHTML = pillarNow(o.pillar);
    keyValues(o.key_values);
    $('#act').innerHTML = alarmTable(o.alarms.slice(0, 12), true);
    // hourly bars
    const hours = {}; o.hourly.forEach(r => { hours[r.h] = hours[r.h] || {}; hours[r.h][r.item] = r.n; });
    const n = Math.max(8, ...Object.keys(hours).map(Number).map(x => x + 1));
    const prim = o.primary && o.primary.length ? o.primary : ['pallets_l1', 'pallets_l2'];
    const cols = ['#2f6fdb', '#19a974', '#e08a00', '#8e44ad'];
    const lbl = Object.fromEntries((o.counters || []).map(c => [c.key, c.label]));
    $('#hourtitle').textContent = `${o.kpi_label || 'Production'} per hour (this shift)`;
    const mx = Math.max(1, ...Object.values(hours).map(h => prim.reduce((s, k) => s + (h[k] || 0), 0)));
    let bars = '<div class="hbar">', lab = '<div class="hbar-l">';
    for (let i = 0; i < n; i++) {
      const h = hours[i] || {}; const vs = prim.map(k => h[k] || 0);
      bars += `<div class="b" title="+${i}h: ${prim.map((k, j) => `${lbl[k] || k} ${vs[j]}`).join(' / ')}">${vs.map((v, j) => `<span style="height:${v / mx * 100}px;background:${cols[j % 4]}"></span>`).join('')}</div>`;
      lab += `<div>${vs.reduce((a, b) => a + b, 0) || ''}</div>`;
    }
    $('#hourly').innerHTML = bars + '</div>' + lab + '</div><div class="legend small">' + prim.map((k, j) => `<span><i style="background:${cols[j % 4]}"></i>${esc(lbl[k] || k)}</span>`).join('') + '</div>';
    $('#robots').innerHTML = o.robots.map(r => {
      if (!r.active) return `<div class="tile st-UNKNOWN" style="min-height:60px" title="not in the hardware configuration / FC not called"><div class="t">${esc(r.name)}</div><div class="st" style="font-size:13px">not in use</div></div>`;
      const st = r.fault ? 'FAULT' : (r.held || r.not_ready) ? 'MANUAL' : r.running ? 'RUN' : 'STOPPED';
      return `<div class="tile st-${st}" style="min-height:60px"><div class="t">${esc(r.name)}</div><div class="st" style="font-size:14px">${st}</div></div>`;
    }).join('');
    const en = o.energy || {};
    $('#robots').previousElementSibling.style.display = o.robots.length ? '' : 'none';
    $('#misc').innerHTML = (o.scan.last != null ? `PLC scan ${o.scan.last} ms (max ${o.scan.max ?? '–'})<br>` : '') +
      (o.plc_list || []).map(c => `${esc(c.label)}: <b>${c.value ?? '–'}</b>${c.text ? ' ' + esc(clean(c.text)) : ''}`).join(' · ') +
      (en['energy.kWh_meter'] !== undefined ? `<br>Energy meter ${en['energy.kWh_meter']} kWh${en['energy.P_kW_avg2min'] !== undefined ? ` · power ≈ ${en['energy.P_kW_avg2min']} kW (2-min average)` : ''} · counted by BrickMon ${o.energy_kwh_total} kWh` :
       en['energy.P_kW'] !== undefined ? `<br>Power ${en['energy.P_kW']} kW · U ${en['energy.U12']}/${en['energy.U23']}/${en['energy.U31']} V · energy total ${o.energy_kwh_total} kWh`
        : `<br><span class="muted">${o.energy_hidden ? 'Energy meter hidden: no pulses from the meter – check its wiring.' : o.has_energy ? 'Energy meter values not plausible / not available.' : 'No energy meter read by this PLC program.'}</span>`);
  }, 2000);
};

function alarmTable(rows, compact) {
  if (!rows.length) return '<div class="empty">No active alarms 👍</div>';
  return `<div class="tbl-wrap"><table><tr><th>Since</th><th>Alarm</th>${compact ? '' : '<th>Area</th><th>Signal</th>'}<th></th></tr>` + rows.map(a => `<tr>
    <td class="small">${fmtTime(a.start)}<br><span class="muted">${fmtDur(Date.now() / 1000 - a.start)}</span></td>
    <td><span class="sev sev-${a.severity}"></span>${esc(clean(a.text))}${a.hint ? `<div class="small muted">${esc(clean(a.hint))}</div>` : ''}</td>
    ${compact ? '' : `<td class="small">${esc(clean(a.area))}</td><td>${a.addr ? addrLink(a.addr) : ''}</td>`}
    <td>${a.addr ? `<button class="small" onclick="location.hash='#/diagnose/${encodeURIComponent(a.addr)}'">Why?</button>` : ''}</td></tr>`).join('') + '</table></div>';
}

/* ------------------------------------------------------------------ alarms */
routes.alarms = async () => {
  $('#view').innerHTML = `<h1>Alarms</h1><div class="tabs" id="atabs">
    <a data-t="active" class="active">Active</a><a data-t="hist">History</a><a data-t="top">Top alarms</a><a data-t="inc">Incidents (flight recorder)</a><a data-t="cat">Catalogue</a></div><div id="ab"></div>`;
  const tabs = {
    active: () => every(async () => {
      const rows = await api('/api/alarms/active');
      $('#ab').innerHTML = `<div class="toolbar"><button onclick="ackAll()">Acknowledge all</button><span class="muted small">Critical alarms trigger notifications and a flight-recorder capture with an automatic root-cause trace.</span></div>` + alarmTable(rows, false);
      window._activeIds = rows.map(r => r.id);
    }, 2000),
    hist: async () => {
      const now = new Date(); const from = new Date(now - 86400e3);
      $('#ab').innerHTML = `<div class="toolbar">From <input type="datetime-local" id="hf" value="${isoLocal(from)}"> to <input type="datetime-local" id="ht" value="${isoLocal(now)}">
        <input id="hq" placeholder="text / key / area"><select id="hs"><option value="">all</option><option>critical</option><option>warning</option><option>info</option></select>
        <button class="primary" id="hgo">Search</button><a id="hcsv" class="small" href="#">CSV</a></div><div id="hres"></div>`;
      const go = async () => {
        const qs = `from=${toTs($('#hf').value)}&to=${toTs($('#ht').value)}&q=${encodeURIComponent($('#hq').value)}&severity=${$('#hs').value}`;
        $('#hcsv').href = U('/api/alarms/history?format=csv&' + qs);
        const rows = await api('/api/alarms/history?' + qs);
        $('#hres').innerHTML = `<div class="muted small">${rows.length} alarms</div><div class="tbl-wrap"><table><tr><th>Start</th><th>Duration</th><th>Alarm</th><th>Area</th><th>Ack</th><th></th></tr>` + rows.map(r => `<tr>
          <td class="small">${fmtT(r.start)}</td><td class="small">${r.end ? fmtDur(r.end - r.start) : '<b>active</b>'}</td>
          <td><span class="sev sev-${r.severity}"></span>${esc(clean(r.text))}</td><td class="small">${esc(clean(r.area))}</td>
          <td class="small">${r.ack_by ? esc(r.ack_by) : ''}</td><td>${r.incident ? `<button class="small" onclick="showIncident(${r.incident})">Recorder</button>` : ''}</td></tr>`).join('') + '</table></div>';
      };
      $('#hgo').onclick = go; go();
    },
    top: async () => {
      const rows = await api('/api/alarms/stats');
      $('#ab').innerHTML = `<p class="muted">Last 7 days – the alarms that cost the most. Fix the top of this list first.</p><div class="tbl-wrap"><table><tr><th>Alarm</th><th>Area</th><th class="num">Count</th><th class="num">Total time</th></tr>` +
        rows.map(r => `<tr><td><span class="sev sev-${r.severity}"></span>${esc(clean(r.text))}</td><td class="small">${esc(clean(r.area))}</td><td class="num">${r.n}</td><td class="num">${fmtDur(r.dur)}</td></tr>`).join('') + '</table></div>';
    },
    inc: async () => {
      const rows = await api('/api/incidents');
      $('#ab').innerHTML = rows.length ? `<div class="tbl-wrap"><table><tr><th>Time</th><th>Alarm</th><th></th></tr>` + rows.map(r => `<tr><td>${fmtT(r.ts)}</td><td>${esc(clean(r.title))}</td><td><button class="small" onclick="showIncident(${r.id})">Open</button></td></tr>`).join('') + '</table></div>' : '<div class="empty">No incidents recorded yet.</div>';
    },
    cat: async () => {
      const rows = await api('/api/alarms/catalog');
      $('#ab').innerHTML = `<p class="muted">${rows.length} supervised conditions (PLC alarm words DB7.DBD80–DBD128, network, drives, robots, cylinders, encoders, power/safety, system, maintenance rules).</p>
        <input id="cq" placeholder="filter…" style="margin-bottom:8px"><div class="tbl-wrap" id="ct"></div>`;
      const draw = () => { const q = $('#cq').value.toLowerCase(); $('#ct').innerHTML = `<table><tr><th>Key</th><th>Text</th><th>Severity</th><th>Area</th><th>Signal</th></tr>` + rows.filter(r => !q || JSON.stringify(r).toLowerCase().includes(q)).map(r => `<tr><td class="mono small">${r.key}</td><td>${esc(clean(r.text))}${r.hint ? `<div class="small muted">${esc(clean(r.hint))}</div>` : ''}</td><td>${r.severity}</td><td class="small">${esc(clean(r.area))}</td><td>${r.addr ? addrLink(r.addr) : ''}</td></tr>`).join('') + '</table>'; };
      $('#cq').oninput = draw; draw();
    },
  };
  document.querySelectorAll('#atabs a').forEach(a => a.onclick = () => { clearTimers(); document.querySelectorAll('#atabs a').forEach(x => x.classList.remove('active')); a.classList.add('active'); tabs[a.dataset.t](); });
  tabs.active();
};
window.ackAll = async () => { try { await post('/api/alarms/ack', {ids: window._activeIds || []}); } catch (e) { alert(e.message); } };

window.showIncident = async (id) => {
  const d = await api('/api/incident/' + id);
  let h = `<h2>Flight recorder – ${esc(clean(d.title))}</h2><div class="muted small">${fmtT(d.ts)} · window ${fmtTime(d.window[0])} → ${fmtTime(d.window[1])}</div>`;
  if (d.first_out && d.first_out.length) h += `<h3>First-out (alarms within ±10 s, in order)</h3><ol>${d.first_out.map(f => `<li>${fmtTime(f.start)} ${esc(clean(f.text))}</li>`).join('')}</ol>`;
  if (d.trace && d.trace.root_causes && d.trace.root_causes.length) h += `<h3>Automatic root-cause trace at alarm time</h3>${rootCauses(d.trace.root_causes)}`;
  h += `<h3>Analog curves</h3><div id="incchart"></div>`;
  h += `<h3>Signal changes (${d.events.length})</h3><div class="tbl-wrap" style="max-height:340px"><table><tr><th>Time</th><th>Signal</th><th>Value</th><th>Description</th></tr>${d.events.slice().reverse().map(e => `<tr${e.ts >= d.ts ? '' : ' style="opacity:.75"'}><td class="small mono">${new Date(e.ts * 1000).toLocaleTimeString()}.${String(Math.floor(e.ts * 1000 % 1000)).padStart(3, '0')}</td><td>${addrLink(e.addr)}</td><td>${val(e.v)}</td><td class="small">${esc(clean(e.comment || e.name))}</td></tr>`).join('')}</table></div>`;
  openModal(h);
  const keys = Object.keys(d.series || {}).slice(0, 8);
  if (keys.length) plotSeries($('#incchart'), keys.map(k => ({name: k, pts: d.series[k]})), 860, 260, d.ts);
  else $('#incchart').innerHTML = '<div class="muted small">No analog value moved in this window.</div>';
};

window.showStop = async (id) => {
  const d = await api('/api/stops/' + id + '/explain');
  let h = `<h2>Why it stopped</h2><p>${esc(clean(d.text || ''))}</p>`;
  if (d.check && d.check.length) h += `<h3>Check first</h3><ol>${d.check.map(c => `<li>${esc(c)}</li>`).join('')}</ol>`;
  if (d.history) h += `<div class="muted small">Same cause in the last days: ${d.history.n}× · ${d.history.min} min</div>`;
  if (d.incident) h += `<p><button class="small" onclick="showIncident(${d.incident})">Open the flight recording</button></p>`;
  openModal(h);
};

function rootCauses(rc) {
  return `<ul class="chain">${rc.map(r => `<li>${addrLink(r.addr)} <span class="muted">${esc(clean(r.comment || r.name))}</span> is ${val(r.v)} – needs ${val(r.want)}<div class="small muted">${esc(r.origin || '')}${r.path && r.path.length ? ' · via ' + r.path.map(p => p).join(' → ') : ''}</div></li>`).join('')}</ul>`;
}
function isoLocal(d) { const z = new Date(d - d.getTimezoneOffset() * 60000); return z.toISOString().slice(0, 16); }
function toTs(v) { return new Date(v).getTime() / 1000; }

/* ------------------------------------------------------------------ charts */
function plotSeries(el, series, w, h, markTs) {
  el.innerHTML = '';
  // merge timestamps
  const tsSet = new Set(); series.forEach(s => s.pts.forEach(p => tsSet.add(p[0])));
  const xs = [...tsSet].sort((a, b) => a - b);
  const data = [xs];
  series.forEach(s => {
    const m = new Map(s.pts.map(p => [p[0], p[1]])); let last = null;
    data.push(xs.map(x => { if (m.has(x)) last = m.get(x); return last; }));
  });
  const colors = ['#2457c5', '#17a35b', '#d93636', '#e39b16', '#7b3fd1', '#0aa2b5', '#a0522d', '#555'];
  const opts = {width: w || el.clientWidth || 900, height: h || 300, series: [{}].concat(series.map((s, i) => ({label: s.name, stroke: s.color || colors[i % 8], width: 1.5, ...(s.dash ? {dash: s.dash} : {})}))),
    axes: [{}, {size: 60}], scales: {x: {time: true}}, cursor: {drag: {x: true, y: false}},
    hooks: markTs ? {draw: [u => { const x = u.valToPos(markTs, 'x', true); const c = u.ctx; c.save(); c.strokeStyle = '#d93636'; c.setLineDash([4, 4]); c.beginPath(); c.moveTo(x, u.bbox.top); c.lineTo(x, u.bbox.top + u.bbox.height); c.stroke(); c.restore(); }]} : {}};
  return new uPlot(opts, data, el);
}

/* ------------------------------------------------------------------ production */
routes.production = async () => {
  if (!STATUS.shift) await refreshStatus();
  const s = STATUS.shift || {start: Date.now() / 1000 - 8 * 3600, end: Date.now() / 1000};
  $('#view').innerHTML = `<h1>Production &amp; availability</h1>
  <div class="toolbar"><button data-r="shift" class="primary">Current shift</button><button data-r="prev">Previous shift</button><button data-r="today">Today</button><button data-r="yday">Yesterday</button><button data-r="7d">7 days</button>
  <span class="muted">or</span><input type="datetime-local" id="pf"> → <input type="datetime-local" id="pt"><button id="pgo">Show</button>
  <a id="prep" target="_blank" class="small">Printable report ↗</a><button id="psend" class="small">E-mail this shift report now</button></div>
  <div id="pbody"></div><div class="grid g2" style="margin-top:14px"><div class="card"><h2>Stored shift reports</h2><div id="replist"></div></div>
  <div class="card"><h2>Operator notes (go into the shift report)</h2><div class="flex"><input id="note" class="grow" placeholder="e.g. changed format to 1200x900 at 14:20, waiting for forklift…"><button id="nadd">Add</button></div><div id="notes" class="small" style="margin-top:8px"></div></div></div>`;
  const ranges = {
    shift: () => [s.start, Date.now() / 1000], prev: () => [s.start - (s.end - s.start), s.start],
    today: () => { const d = new Date(); d.setHours(0, 0, 0, 0); return [d / 1000, Date.now() / 1000]; },
    yday: () => { const d = new Date(); d.setHours(0, 0, 0, 0); return [d / 1000 - 86400, d / 1000]; }, '7d': () => [Date.now() / 1000 - 7 * 86400, Date.now() / 1000]};
  const load = async (t0, t1) => {
    $('#pf').value = isoLocal(new Date(t0 * 1000)); $('#pt').value = isoLocal(new Date(t1 * 1000));
    $('#prep').href = U(`/report?from=${t0}&to=${t1}`);
    const [r, ser] = await Promise.all([api(`/api/report?from=${t0}&to=${t1}`), api(`/api/production/series?from=${t0}&to=${t1}`)]);
    const P = r.production;
    const W = r.wagons_split;
    const TH = r.thirds || {};
    const kk = (r.counter_defs || []).slice(0, 3).map(c => W && c.key === 'wagons' ? ['Kiln wagons (finished pillars ÷ 3)', W.text, `${W.pillars ? W.detail + ' · ' : ''}${W.pillars} pillars finished`]
      : TH[c.key] ? [c.label, TH[c.key].text, `${TH[c.key].parts} stacks unloaded`] : [c.label, P[c.key] || 0, '']);
    kk.push(['Energy', r.energy_kwh != null ? r.energy_kwh + ' kWh' : '–', '']);
    let h = `<div class="grid g4">${kk.map(k => `<div class="card kpi"><div class="l">${k[0]}</div><div class="v">${k[1]}</div>${k[2] ? `<div class="s">${esc(k[2])}</div>` : ''}</div>`).join('')}</div>`;
    h += `<div class="card" style="margin-top:14px"><h2>Group timeline</h2><div class="legend">${['RUN', 'FAULT', 'MANUAL', 'STARTING', 'STOPPED'].map(s => `<span><i class="st-${s}"></i>${s}</span>`).join('')}</div>`;
    r.groups.forEach(g => {
      const segs = ser.states.filter(x => x.grp === g.n).map(x => { const a = Math.max(t0, x.start), b = Math.min(t1, x.end); if (b <= a) return ''; return `<div class="st-${x.state}" style="left:${(a - t0) / (t1 - t0) * 100}%;width:${(b - a) / (t1 - t0) * 100}%" title="${x.state} ${fmtTime(a)}–${fmtTime(b)}"></div>`; }).join('');
      h += `<div class="flex"><div style="width:260px" class="small">G${g.n} ${esc(g.area)}</div><div class="timeline grow">${segs}</div><div style="width:80px" class="num small"><b>${g.availability}%</b></div></div>`;
    });
    h += `<div class="flex small muted"><div style="width:260px"></div><div class="grow">${fmtT(t0)}</div><div>${fmtT(t1)}</div></div></div>`;
    h += `<div class="grid g2" style="margin-top:14px"><div class="card"><h2>Availability, MTBF, MTTR</h2><table><tr><th>Group</th><th class="num">Avail.</th><th class="num">Stops</th><th class="num">Stop time</th><th class="num">MTBF min</th><th class="num">MTTR min</th></tr>${r.groups.map(g => `<tr><td>G${g.n} ${esc(g.area)}</td><td class="num">${g.availability}%</td><td class="num">${g.stops}</td><td class="num">${fmtDur(g.stop_time)}</td><td class="num">${g.mtbf_min ?? '–'}</td><td class="num">${g.mttr_min ?? '–'}</td></tr>`).join('')}</table>
      <h3>Cycle times</h3><table><tr><th>Item</th><th class="num">Median s</th><th class="num">P90 s</th><th class="num">Best s</th></tr>${Object.entries(r.cycle).map(([k, v]) => `<tr><td>${k}</td><td class="num">${v.median}</td><td class="num">${v.p90}</td><td class="num">${v.best}</td></tr>`).join('')}</table>
      <h3>Per format</h3><table>${Object.entries(r.formats).map(([k, v]) => Object.entries(v).map(([f, n]) => `<tr><td>${k}</td><td>${esc(clean(f))}</td><td class="num">${n}</td></tr>`).join('')).join('')}</table></div>
      <div class="card"><h2>Downtime Pareto</h2>${pareto(r.pareto)}<h3>Stops</h3><div class="tbl-wrap" style="max-height:300px"><table><tr><th>Start</th><th>Group</th><th>Duration</th><th>Cause</th></tr>${r.stops.slice().reverse().map(x => `<tr style="cursor:pointer" title="Click for the explanation" onclick="showStop(${x.id})"><td class="small">${fmtT(x.start)}</td><td>G${x.grp}</td><td>${fmtDur(x.dur)}</td><td class="small">${esc(clean(x.cause))}</td></tr>`).join('')}</table></div></div></div>`;
    if (r.pieces) { const z = r.pieces; h += `<div class="card" style="margin-top:14px"><h2>Pieces lost</h2>
      <div class="grid g3"><div class="kpi"><div class="l">Pieces unloaded</div><div class="v">${z.in}</div><div class="s">${z.stacks} stacks × ${z.per_stack}</div></div>
      <div class="kpi"><div class="l">Pieces packed</div><div class="v">${z.out}</div><div class="s">${z.packs} packs × ${z.per_pack}</div></div>
      <div class="kpi"><div class="l">Pieces lost</div><div class="v" style="color:${z.lost > 0 ? 'var(--red, #d33)' : 'inherit'}">${z.lost}</div><div class="s">${z.lost_pct ?? '–'} % of the pieces unloaded</div></div></div>
      <div class="small muted" style="margin-top:8px">Lost = stacks emptied × ${z.per_stack} − packs made × ${z.per_pack} (one car = ${z.per_car} pieces). Pieces still on the line between unloading and packing at the start or end of the period make short periods inexact; use the day or week view.</div></div>`; }
    if ((r.checks || []).length) h += `<div class="card" style="margin-top:14px"><h2>Are the PLC counters right? (independent check)</h2>
      <div class="small muted">BrickMon counts these signals itself and compares them with the PLC production counters. A difference means the PLC missed or added counts (or a cycle was aborted).</div>
      <table><tr><th>Signal counted by BrickMon</th><th class="num">BrickMon</th><th class="num">PLC</th><th class="num">Difference</th><th></th></tr>${r.checks.map(c =>
        `<tr><td>${c.labels.map(esc).join('<br>')}</td><td class="num">${c.brickmon}</td><td class="num">${c.plc}</td><td class="num">${c.diff > 0 ? '+' : ''}${c.diff}</td><td>${c.ok ? '<span class="badge green">OK</span>' : '<span class="badge red">check</span>'}</td></tr>`).join('')}</table></div>`;
    $('#pbody').innerHTML = h + '<div id="pcycles"></div><div id="pillars"></div><div id="wsens"></div>';
    try { $('#pillars').innerHTML = await pillarCard(t0, t1); } catch (e) { $('#pillars').innerHTML = ''; }
    try { $('#wsens').innerHTML = await wagonSensorCard(); } catch (e) { $('#wsens').innerHTML = ''; }
    try { $('#pcycles').innerHTML = await cycleCards(t0, t1, r.cycle_charts || []); } catch (e) { $('#pcycles').innerHTML = ''; }
  };
  document.querySelectorAll('[data-r]').forEach(b => b.onclick = () => load(...ranges[b.dataset.r]()));
  $('#pgo').onclick = () => load(toTs($('#pf').value), toTs($('#pt').value));
  $('#psend').onclick = async () => { try { await post('/api/reports/send-now'); alert('Report generated and sent.'); } catch (e) { alert(e.message); } };
  $('#nadd').onclick = async () => { try { await post('/api/notes', {text: $('#note').value}); $('#note').value = ''; loadNotes(); } catch (e) { alert(e.message); } };
  const loadNotes = async () => { const n = await api('/api/notes'); $('#notes').innerHTML = n.slice(0, 15).map(x => `<div>${fmtT(x.ts)} <b>${esc(x.user)}</b>: ${esc(x.text)}</div>`).join('') || '<span class="muted">No notes.</span>'; };
  const reps = await api('/api/reports');
  $('#replist').innerHTML = reps.length ? `<div class="tbl-wrap" style="max-height:300px"><table>${reps.map(r => `<tr><td><a target="_blank" href="${BASE}/reports/${r.id}">${esc(r.label)}</a></td><td class="small muted">${esc((r.summary || '').split('\n')[1] || '')}</td></tr>`).join('')}</table></div>` : '<div class="empty small">Reports are created automatically at each shift change.</div>';
  loadNotes();
  load(...ranges.shift());
};
/* ------------------------------------------------------------------ pillars */
function wagonText(w) {
  if (!w || !w.slots) return '';
  const ord = n => ['1st', '2nd', '3rd', '4th', '5th', '6th'][n - 1] || n + 'th';
  const a = w.slots.filter(x => x.wagon === 0).map(x => ord(x.slot)), b = w.slots.filter(x => x.wagon > 0).map(x => ord(x.slot));
  const pl = xs => xs.length > 1 ? `pillars ${xs.slice(0, -1).join(', ')} and ${xs[xs.length - 1]}` : `the ${xs[0]} pillar`;
  return a.length && b.length ? `Filling ${pl(a)} of this wagon and ${pl(b)} of the next wagon` : a.length ? `Filling ${pl(a)} of ${w.per_wagon} on this wagon` : `Filling ${pl(b)} of the next wagon`;
}
function wagonSvg(w, L, T) {
  if (!w || !w.slots) return '';
  const pw = w.per_wagon, spill = w.slots.some(x => x.wagon > 0), nW = spill ? 2 : 1;
  const sw = 34, gap = 8, ww = pw * sw + (pw + 1) * gap, H = 92, frac = T ? Math.min(1, L / T) : 0;
  let g = '';
  for (let k = 0; k < nW; k++) {
    const x0 = k * (ww + 18);
    g += `<rect x="${x0}" y="66" width="${ww}" height="9" rx="2" fill="#5b6475"/><circle cx="${x0 + 14}" cy="82" r="6" fill="#5b6475"/><circle cx="${x0 + ww - 14}" cy="82" r="6" fill="#5b6475"/>`;
    for (let i = 1; i <= pw; i++) {
      const x = x0 + gap + (i - 1) * (sw + gap), filling = w.slots.some(z => z.wagon === k && z.slot === i);
      const done = k === 0 && i <= w.done_on_wagon && !filling;
      g += `<rect x="${x}" y="8" width="${sw}" height="56" rx="3" fill="${done ? '#b5835a' : '#fff'}" stroke="${filling ? '#17a35b' : '#c3c9d4'}" stroke-width="${filling ? 2.5 : 1}" stroke-dasharray="${done || filling ? '' : '3 2'}"/>`;
      if (filling) g += `<rect x="${x + 2}" y="${8 + 54 * (1 - frac) + 1}" width="${sw - 4}" height="${54 * frac}" rx="2" fill="#17a35b"/>`;
      g += `<text x="${x + sw / 2}" y="${filling ? 38 : 40}" text-anchor="middle" font-size="12" font-weight="600" fill="${done ? '#fff' : filling ? '#0b3d22' : '#8a94a6'}">${i}</text>`;
    }
    g += `<text x="${x0 + ww / 2}" y="${H + 10}" text-anchor="middle" font-size="10" fill="#6a7386">${k ? 'next wagon' : 'wagon in progress'}</text>`;
  }
  return `<svg width="${nW * ww + (nW - 1) * 18}" height="${H + 14}" viewBox="0 0 ${nW * ww + (nW - 1) * 18} ${H + 14}">${g}</svg>`;
}
window.setPushPos = async (n) => {
  if (!confirm(`Set: the last push was push ${n} of the car?`)) return;
  try { await post('/api/kiln/push-position', {last_push: n}); route(); } catch (e) { alert(e.message + (/PIN/.test(e.message) ? ' – sign in with the PIN button (top right).' : '')); }
};
window.setWagonPos = async (n) => {
  if (!confirm(`Set: the pillar being filled now is pillar ${n} of the wagon?`)) return;
  try { await post('/api/pillars/wagon-position', {slot: n}); route(); } catch (e) { alert(e.message + (/PIN/.test(e.message) ? ' – sign in with the PIN button (top right).' : '')); }
};
function pillarNow(p, compact) {
  if (!p) return '';
  const L = p.layers ?? 0, T = p.target || 0, un = esc(p.unit);
  if (compact) return `<div class="small" style="margin-top:8px">Current ${un}: <b>layer ${p.layers ?? '?'} / ${T || '?'}</b>${p.wagon ? ' · ' + esc(wagonText(p.wagon)) : ''}${p.building && p.elapsed_s != null ? ` · ${fmtDur(p.elapsed_s)}` : ''}${p.eta_s ? ` · done in ≈ ${fmtDur(p.eta_s)}` : ''}</div>`;
  const segs = Array.from({length: Math.max(T, L, 1)}, (_, i) => {
    const done = i < L, before = p.layers_before_shift != null && i < p.layers_before_shift;
    return `<div title="layer ${i + 1}${before ? ' (previous shift)' : ''}" style="flex:1;height:22px;border-radius:3px;background:${done ? (before ? '#a9cdf3' : (i >= T && T ? '#d93636' : '#17a35b')) : '#e2e6ee'}"></div>`;
  }).join('');
  const info = p.building ? [`started ${fmtTime(p.start)} (${fmtDur(p.elapsed_s)} ago)`,
    p.since_last_layer_s != null ? `last layer ${fmtDur(p.since_last_layer_s)} ago` : '',
    p.avg_layer_s ? `≈ ${fmtDur(p.avg_layer_s)} per layer` : '', p.eta_s ? `<b>done in ≈ ${fmtDur(p.eta_s)}</b>` : '',
    p.crossed ? `started in the previous shift with ${p.layers_before_shift} layers` : '', p.joined ? 'monitoring started during this pillar' : ''].filter(Boolean).join(' · ')
    : 'waiting for the first layer';
  return `<div class="card" style="margin-top:14px"><div class="flex" style="align-items:center;gap:18px">
    <div style="min-width:190px"><div class="muted small" style="text-transform:uppercase;letter-spacing:.4px">Current ${un}${p.per_unit > 1 ? ` (${p.per_unit} pillars)` : ''}</div>
    <div style="font-size:28px;font-weight:700">layer ${L} <span class="muted" style="font-size:18px">/ ${T || '?'}</span></div></div>
    <div class="grow"><div style="display:flex;gap:3px">${segs}</div><div class="small muted" style="margin-top:6px">${info}</div>
    ${p.wagon ? `<div style="margin-top:8px;font-weight:600">${esc(wagonText(p.wagon))}</div><div class="small muted">Position from ${esc(p.wagon.source)}${p.wagon.sync ? ` · set by ${esc(p.wagon.sync.user || '?')} at ${fmtT(p.wagon.sync.ts)}` : ''}${p.wagon.settable ? ` · wrong? ${p.per_unit > 1 ? 'the first pillar of the pair being filled is' : 'the pillar being filled is'} ${Array.from({length: p.wagon.per_wagon}, (_, i) => `<button class="small" onclick="setWagonPos(${i + 1})">${i + 1}</button>`).join(' ')}` : ''}</div>` : ''}</div>
    ${p.wagon ? `<div>${wagonSvg(p.wagon, L, T)}</div>` : ''}
    <div class="small">${addrLink(p.addr, 'diagnose ' + p.addr)}</div></div></div>`;
}

const PCAT = {
  full: ['#17a35b', 'Filled completely within the same shift'],
  carried_in: ['#3b8ee0', 'Half-filled at a shift change, finished in the next shift'],
  carried_out: ['#e39b16', 'Half-filled at the end of this period (continued later)'],
  open: ['#8a94a6', 'Being filled now'],
  near: ['#7a5af5', 'Pushed 1–2 layers short (8/10, 9/10) – counted as finished'],
  incomplete: ['#c2399b', 'Pushed with missing layers'],
  abandoned: ['#d93636', 'Left unfinished – a new one was started'],
};
const PBEFORE = '#a9cdf3';
const slotTxt = sl => sl ? sl.map(x => `${x.slot}${x.wagon ? ' (next wagon)' : ''}`).join(' + ') : '–';
const hhmm = ts => new Date(ts * 1000).toLocaleTimeString([], {hour: '2-digit', minute: '2-digit'});   // part of a carried pillar built before the shift / window started
function pillarChart(d, t0, t1) {
  const it = d.items;
  if (!it.length) return '<div class="empty">No pillars in this period.</div>';
  const W = 1100, H = 300, L = 46, R = 10, T = 18, B = 46, n = it.length;
  const mins = it.map(p => p.fill_s / 60), raw = Math.max(1, ...mins) * 1.1;
  const st = [0.5, 1, 2, 5, 10, 15, 30, 60, 120].find(v => raw / v <= 6) || 240, mx = Math.ceil(raw / st) * st;
  const step = (W - L - R) / n, bw = Math.max(2, Math.min(34, step * 0.72));
  const y = v => T + (H - T - B) * (1 - v / mx);
  const tick = []; for (let v = 0; v <= mx + 1e-9; v += st) tick.push(+v.toFixed(1));
  let g = tick.map(v => `<line x1="${L}" x2="${W - R}" y1="${y(v)}" y2="${y(v)}" stroke="#e2e6ee"/><text x="${L - 6}" y="${y(v) + 4}" text-anchor="end" font-size="11" fill="#6a7386">${v}</text>`).join('');
  g += `<text x="12" y="${T + (H - T - B) / 2}" transform="rotate(-90 12 ${T + (H - T - B) / 2})" text-anchor="middle" font-size="11" fill="#6a7386">minutes to fill</text>`;
  const every = Math.max(1, Math.ceil(n / 16));
  it.forEach((p, i) => {
    const x = L + step * i + (step - bw) / 2, col = PCAT[p.category][0];
    const tot = p.fill_s / 60, inw = Math.min(tot, p.fill_in_window_s / 60), before = Math.max(0, tot - inw);
    const tip = `${d.unit} ${i + 1}: ${PCAT[p.category][1]}\nstart ${fmtT(p.start)}\n${p.end ? 'end ' + fmtT(p.end) : 'still open'}\nfill time ${fmtDur(p.fill_s)}${before > 0.05 ? ` (${fmtDur(p.fill_in_window_s)} in this period)` : ''}\nlayers ${p.layers}/${p.target || '?'}${p.wagon_slots ? '\npillar ' + slotTxt(p.wagon_slots) + ' of the wagon' : ''}${p.crossed ? `\ncrossed a shift change with ${p.layers_before} layers done` : ''}${p.joined ? '\n(monitoring started during this pillar)' : ''}${p.note ? '\n' + p.note : ''}`;
    g += `<g><title>${esc(tip)}</title>`;
    if (before > 0.05) g += `<rect x="${x}" y="${y(tot)}" width="${bw}" height="${y(inw) - y(tot)}" fill="${PBEFORE}"/>`;
    g += `<rect x="${x}" y="${y(inw)}" width="${bw}" height="${Math.max(1, y(0) - y(inw))}" fill="${col}"/>`;
    if (p.cross_at) { const cy = y(Math.min(tot, (p.cross_at - p.start) / 60)); g += `<line x1="${x - 3}" x2="${x + bw + 3}" y1="${cy}" y2="${cy}" stroke="#14213d" stroke-width="1.5" stroke-dasharray="3 2"/>`; }
    if (p.target && p.layers < p.target || bw >= 18) g += `<text x="${x + bw / 2}" y="${y(tot) - 4}" text-anchor="middle" font-size="10" fill="${p.layers < (p.target || 0) ? '#d93636' : '#6a7386'}">${p.layers}/${p.target || '?'}</text>`;
    g += '</g>';
    if (i % every === 0) g += `<text x="${x + bw / 2}" y="${H - B + 14}" text-anchor="middle" font-size="10" fill="#6a7386">${hhmm(p.end || p.start)}</text>`;
  });
  g += `<line x1="${L}" x2="${W - R}" y1="${y(0)}" y2="${y(0)}" stroke="#6a7386"/><text x="${(W + L) / 2}" y="${H - 8}" text-anchor="middle" font-size="11" fill="#6a7386">each bar = one ${esc(d.unit)}, in order (label = time it was finished)</text>`;
  return `<svg viewBox="0 0 ${W} ${H}" width="100%" style="max-height:340px">${g}</svg>`;
}
const WSV = {candidate: ['green', 'Marks the car change'], 'not once per car': ['amber', 'Not once per car'],
  'not enough data': ['grey', 'Not enough data yet'], 'no change': ['grey', 'No change seen']};
async function wagonSensorCard() {
  const d = await api('/api/pillars/wagon-sensor');
  if (!d || d.enabled === false || !(d.signals || []).length) return '';
  const ed = (e, k) => { const x = e[k]; if (!x || !x.n) return '<span class="muted">–</span>';
    const pos = Object.entries(x.at_position || {}).sort((a, b) => b[1] - a[1]).map(([p, n]) => `pile ${p} ×${n}`).join(', ');
    return `<span>${x.n} edges${x.every_piles != null ? ` · every ${x.every_piles} piles (${x.match_pct} % match)` : ''}</span>${pos ? `<br><span class="muted small">position when it came: ${pos}</span>` : ''}`; };
  const auto = d.auto ? `Automatic position ON: sensor ${esc(d.auto.addr)} (${d.auto.edge === 'fall' ? 'falling edge' : 'rising edge'}) → pile ${d.auto.slot || 1}${d.auto.correct ? ' – PLC offset corrected' : ''}`
    : 'Automatic position OFF – recording only. When one sensor shows "Marks the car change", set it in config.toml ([machines.wagon_sensor] auto).';
  const hid = d.signals.filter(x => x.optional && !x.changes).length;
  d.signals = d.signals.filter(x => !(x.optional && !x.changes));
  return `<div class="card" style="margin-top:14px"><h2>Car sensor study <span class="muted small">last 2 days · ${d.pushes} pushes · ${d.piles} piles · car = ${d.per_wagon} piles</span></h2>
    <div class="small muted">BrickMon records these car sensors at every push and counts how many piles go by between two changes. The one whose edge comes every ${d.per_wagon} piles marks the car change.</div>
    <div class="small" style="margin:6px 0">${auto}</div>
    <table><tr><th>Sensor</th><th class="num">Now</th><th class="num">Changes</th><th>Rising edge (0 → 1)</th><th>Falling edge (1 → 0)</th><th>Verdict</th></tr>${d.signals.map(x =>
      `<tr><td>${x.virtual ? `<b>${esc(x.addr)}</b>` : `<span class="mono notr">${esc(x.addr)}</span>`} <span class="small">${esc(x.name || '')}</span></td><td class="num">${x.now == null ? '<span class="muted">–</span>' : `<span class="badge ${x.now ? 'green' : ''}">${x.now}</span>`}</td><td class="num">${x.changes}</td><td class="small">${ed(x.edges, 'rise')}</td><td class="small">${ed(x.edges, 'fall')}</td><td><span class="badge ${WSV[x.verdict][0]}">${WSV[x.verdict][1]}</span>${x.verdict === 'candidate' && !x.virtual ? ` <span class="small muted">(${x.best_edge === 'rise' ? 'rising' : 'falling'} edge)</span>` : ''}</td></tr>`).join('')}</table>${hid ? `<div class="small muted">${hid} other bits of the kiln movement link also watched: no change seen (shown here as soon as one changes).</div>` : ''}${strokeTable(d.strokes)}</div>`;
}
function strokeTable(st) {
  if (!st || !(st.recent || []).length) return '';
  const rows = st.recent.slice().reverse().map(x => `<tr${x.full ? '' : ' style="background:#fff6df"'}><td class="notr">${fmtT(x.ts)}</td><td>${x.full ? 'full' : '<b>partial</b>'}</td>
    <td class="num">${x.fwd_s ?? '–'}${x.full && st.median_fwd_s && x.fwd_s > 1.3 * st.median_fwd_s ? ' <span class="badge amber">long</span>' : ''}</td><td class="num">${x.cycle_s ?? '–'}</td>
    <td class="num">${x.piles}</td><td class="num">${x.pos != null ? x.pos + 1 : '–'}</td></tr>`).join('');
  return `<h3 style="margin-top:14px">Pusher strokes <span class="muted small">${st.full} full · ${st.partial} partial · usual forward time ${st.median_fwd_s ?? '–'} s</span></h3>
    <div class="small muted">One stroke = the pusher leaves the back end switch ${esc(st.back)} and comes back; full = it reached the front end switch ${esc(st.front)}. Look for something that comes back every 3 piles: a partial stroke, a longer forward time.</div>
    <div class="tbl-wrap" style="max-height:340px;overflow:auto"><table><tr><th>Time</th><th>Stroke</th><th class="num">Forward s</th><th class="num">Cycle s</th><th class="num">Piles counted</th><th class="num">Position after</th></tr>${rows}</table></div>`;
}
async function pillarCard(t0, t1) {
  const d = await api(`/api/pillars?from=${t0}&to=${t1}`);
  if (!d || d.enabled === false) return '';
  const c = d.counts || {};
  const sh = Object.entries(d.shifts || {}).sort((a, b) => a[0] - b[0]);
  const st = (x, w) => x ? `${w} a ${esc(d.unit)} at <b>${x.layers}/${x.target || '?'}</b> layers (started ${fmtT(x.since)})` : `${w} no ${esc(d.unit)} in progress`;
  const shiftLines = sh.map(([ts, v]) => `<div class="small">Shift from ${fmtT(+ts)}: ${'begin' in v ? st(v.begin, 'began with') : 'begin not recorded'}${v.begin_wagon ? ` · <b>wagon position at the start: ${v.begin_wagon.slots.join(' + ')} of ${v.begin_wagon.per_wagon}</b>` : ''}; ${'end' in v ? st(v.end, 'ended with') : '<span class="muted">not ended yet</span>'}</div>`).join('');
  const un = d.per_unit > 1 ? d.unit + 's' : 'pillars';
  // wagon position at the start of the (first) shift of the period: saved at the shift change, else from its first pillar
  const sw = sh.find(([ts, v]) => +ts >= t0 - 60 && +ts < t1 && v.begin_wagon);
  const fp = d.items.find(p => p.wagon_slots && p.wagon_slots.length && (p.end || p.start) >= t0);
  const startPos = sw ? `${sw[1].begin_wagon.slots.join(' + ')} <span class="muted small">of ${sw[1].begin_wagon.per_wagon}</span>`
    : fp ? `${fp.wagon_slots.map(w => w.slot).join(' + ')} <span class="muted small">of ${d.per_wagon || 3} (from the first pillar)</span>` : '–';
  const k = [['Position at the start of the shift', startPos], ['Pillars finished', d.pillars_complete], [`${un} filled in the same shift`, c.full || 0], [`Half-filled at shift change (finished / open)`, `${c.carried_in || 0} / ${(c.carried_out || 0) + (c.open || 0)}`],
    ['Pushed 1–2 layers short (counted)', c.near || 0], ['Incomplete / abandoned', `${c.incomplete || 0} / ${c.abandoned || 0}`], ['Median fill time', d.median_fill_s ? fmtDur(d.median_fill_s) : '–']];
  return `<div class="card" style="margin-top:14px"><h2>Pillars <span class="muted small">(${esc(d.unit)}${d.per_unit > 1 ? ` = ${d.per_unit} pillars` : ''} · layers ${esc(d.signals.layers)} / recipe ${esc(d.signals.target)})</span></h2>
    <div class="grid g4" style="grid-template-columns:repeat(7,minmax(0,1fr))">${k.map(x => `<div class="kpi"><div class="l">${x[0]}</div><div class="v" style="font-size:22px">${x[1]}</div></div>`).join('')}</div>
    <div class="legend" style="margin:10px 0">${Object.entries(PCAT).map(([kk, v]) => `<span><i style="background:${v[0]}"></i>${v[1]}</span>`).join('')}<span><i style="background:${PBEFORE}"></i>Time spent before this period</span><span><i style="background:none;border-top:2px dashed #14213d;height:0;border-radius:0"></i>Shift change</span></div>
    ${d.current && t1 > Date.now() / 1000 - 300 ? pillarNow(d.current) : ''}${pillarChart(d, t0, t1)}${shiftLines ? `<h3>Shift start / end</h3>${shiftLines}` : ''}
    <h3>List</h3><div class="tbl-wrap" style="max-height:260px"><table><tr><th>#</th><th>Start</th><th>End</th><th class="num">Fill time</th><th class="num">Layers</th><th>On wagon</th><th>Status</th><th>Note</th></tr>${d.items.map((p, i) => `<tr><td>${i + 1}</td><td class="small">${fmtT(p.start)}</td><td class="small">${p.end ? fmtT(p.end) : '–'}</td><td class="num">${fmtDur(p.fill_s)}</td><td class="num" style="${p.layers < (p.target || 0) ? 'color:var(--fault);font-weight:600' : ''}">${p.layers}/${p.target || '?'}</td><td class="small">${slotTxt(p.wagon_slots)}</td><td><i style="display:inline-block;width:10px;height:10px;border-radius:2px;background:${PCAT[p.category][0]}"></i> ${esc(PCAT[p.category][1])}</td><td class="small muted">${esc((p.crossed ? `crossed shift change at ${p.layers_before} layers. ` : '') + (p.joined ? 'monitoring started mid-pillar. ' : '') + (p.note || ''))}</td></tr>`).join('')}</table></div></div>`;
}
function pareto(rows) {
  if (!rows.length) return '<div class="empty">No stops.</div>';
  const mx = Math.max(...rows.map(r => r.dur));
  return rows.map(r => `<div class="small" style="margin:6px 0">${esc(clean(r.cause))} <span class="muted">(${r.n}× · ${fmtDur(r.dur)})</span><div class="bar"><div style="width:${r.dur / mx * 100}%;background:var(--fault)"></div></div></div>`).join('');
}

/* ------------------------------------------------------------------ insights (per machine, no AI) */
const ISEV = {warn: ['#e39b16', 'Check'], info: ['#3b8ee0', 'Info']};
window.moveConfirm = async (p, action) => {
  if (!confirm(action === 'ignore' ? `Ignore ${p.valve} → ${p.sensor}? It will not be proposed again.` : `Time ${p.valve} (${p.valve_name}) → ${p.sensor} (${p.sensor_name}) as a movement?`)) return;
  try { const r = await post('/api/movements/confirm', Object.assign({action}, p)); alert(r.restart_needed ? 'Saved. BrickMon starts timing it after the next restart.' : 'Ignored.'); route(); }
  catch (e) { alert(e.message + (/PIN/.test(e.message) ? ' – sign in with the engineer PIN (top right).' : '')); }
};
/* ------------------------------------------------------------------ kiln (Four1) */
const STAGE_CLS = {0: 'red', 1: 'amber', 2: 'green', 3: 'green', 4: 'green', 5: 'amber'};
function mmss(s) { if (s == null) return '–'; s = Math.max(0, Math.round(s)); return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`; }
function kilnProfileSvg(probes, w = 1100, h = 300, caption = null, unit = '°C') {
  const P = probes.filter(p => p.in_profile);
  if (!P.length) return '<div class="empty">No probes.</div>';
  const vals = P.flatMap(p => [p.pv, p.sp, p.hi, p.lo]).filter(v => v != null && v > -50 && v < 2000);
  const ymax = Math.max(100, ...vals) * 1.05, ymin = 0, L = 46, R = 46, T = 12, B = 96;
  const x = i => L + (w - L - R) * (P.length === 1 ? 0.5 : i / (P.length - 1));
  const y = v => T + (h - T - B) * (1 - (v - ymin) / (ymax - ymin));
  const line = (k, cls) => { let d = ''; P.forEach((p, i) => { const v = p[k]; if (v == null || p.state === 'error') return; d += (d ? 'L' : 'M') + x(i).toFixed(1) + ',' + y(v).toFixed(1); }); return `<path d="${d}" class="${cls}"/>`; };
  let band = '';
  P.forEach((p, i) => { if (p.hi && p.hi > (p.lo || 0)) band += `<rect x="${(x(i) - 6).toFixed(1)}" y="${y(p.hi).toFixed(1)}" width="12" height="${Math.max(1, y(p.lo || 0) - y(p.hi)).toFixed(1)}" class="kband"/>`; });
  const grid = [0, 0.25, 0.5, 0.75, 1].map(f => { const v = Math.round(ymin + f * (ymax - ymin)); return `<line x1="${L}" x2="${w - R}" y1="${y(v)}" y2="${y(v)}" class="kgrid"/><text x="${L - 6}" y="${y(v) + 4}" text-anchor="end" class="kax">${v}</text>`; }).join('');
  const pts = P.map((p, i) => p.pv == null ? '' : `<circle cx="${x(i)}" cy="${y(p.state === 'error' ? ymin : p.pv)}" r="4.5" class="kpt ${p.state}"><title>${esc(p.label)}: ${p.state === 'error' ? 'READING ERROR' : p.pv + ' ' + unit} · setpoint ${p.sp ?? '–'} · limits ${p.lo ?? '–'}–${p.hi ?? '–'}</title></circle>`).join('');
  const lab = P.map((p, i) => `<text transform="translate(${x(i) + 4},${h - B + 10}) rotate(55)" class="kax">${esc(p.key)}</text>`).join('');
  return `<svg viewBox="0 0 ${w} ${h}" class="kprof">${grid}${band}${line('sp', 'ksp')}${line('pv', 'kpv')}${pts}${lab}</svg>
    <div class="small muted">${caption ?? 'Along the kiln from the flue (left) to the exit (right). Line = actual °C, dashed = setpoint, grey bar = PLC alarm limits; red dot = outside the limits, black = reading error.'}</div>`;
}
routes.kiln = async () => {
  $('#view').innerHTML = `<div class="grid g4" id="kkpi"></div>
    <div class="grid g2" style="margin-top:14px"><div class="card" id="kpos"></div><div class="card" id="kdoor"></div></div>
    <div class="card" style="margin-top:14px"><h2>Temperature profile</h2><div id="kprof"></div></div>
    <div class="card" style="margin-top:14px"><h2>Burners</h2><div class="tbl-wrap" id="kbur"></div></div>
    <div class="grid g2" style="margin-top:14px"><div class="card"><h2>Fans</h2><div class="tbl-wrap" style="max-height:520px" id="kfan"></div></div>
    <div class="card"><h2>Dampers</h2><div id="kdmp"></div><h2 style="margin-top:14px">Pressures</h2><div id="kpre"></div><h2 style="margin-top:14px">Other probes</h2><div id="kaux"></div></div></div>`;
  const sensorRows = L => `<table><tr><th>Probe</th><th class="num">Actual</th><th class="num">Setpoint</th><th class="num">Limits</th><th>State</th><th class="num">Errors</th></tr>${L.map(p => `<tr><td>${esc(p.label)}</td><td class="num">${p.pv ?? '–'}</td><td class="num">${p.sp ?? '–'}</td><td class="num small">${p.lo ?? ''}–${p.hi ?? ''}</td><td><span class="badge ${p.state === 'ok' ? 'green' : p.state === 'error' ? 'red' : p.state === 'no data' ? '' : 'amber'}">${p.state}</span></td><td class="num">${p.errors_total || ''}</td></tr>`).join('')}</table>`;
  const draw = async () => {
    const [k, s] = await Promise.all([api('/api/kiln'), api('/api/kiln/summary')]);
    if (!k.ok) { $('#kkpi').innerHTML = '<div class="empty">No data from the kiln PLC yet.</div>'; return; }
    const P = k.pusher, rec = P.recent || [];
    $('#kkpi').innerHTML = `
      <div class="card kpi"><div class="muted small">NEXT PUSH IN</div><div class="big">${mmss(P.time_left_s)}</div><div class="small">${P.auto ? '<span class="badge green">AUTO</span>' : '<span class="badge amber">MANUAL</span>'} ${P.no_push_alarm ? '<span class="badge red">NO PUSH ALARM</span>' : ''} ${P.pushing ? '<span class="badge">pushing</span>' : ''}</div></div>
      <div class="card kpi"><div class="muted small">TARGET</div><div class="big">${P.wagons_day ?? '–'} <span class="small">cars/day</span></div><div class="small">push every ${mmss(P.interval_s)} · ${P.pushes_per_wagon} pushes per car</div></div>
      <div class="card kpi"><div class="muted small">LAST PUSHES (interval)</div><div>${rec.slice(-6).reverse().map(r => `<span class="badge ${r.late ? 'red' : 'green'}" title="${fmtT(r.ts)} · target ${mmss(r.target_s)}">${mmss(r.interval_s)}</span>`).join(' ') || '<span class="muted">none yet</span>'}</div><div class="small muted">since last push ${mmss(P.since_push_s)}</div></div>
      <div class="card kpi"><div class="muted small">THIS SHIFT</div><div class="big">${s.wagons} <span class="small">cars in</span> · ${s.wagons_out ?? 0} <span class="small">out</span></div><div class="small">gas ${s.gas_m3} m³${s.gas_m3_per_wagon != null ? ` · <b>${s.gas_m3_per_wagon} m³/car</b>` : ''} · late pushes ${s.late_pushes}</div></div>`;
    const pos = P.position || {};
    $('#kpos').innerHTML = `<h2>Push position on the car</h2>
      <div style="display:flex;gap:8px;align-items:center;margin:6px 0">${Array.from({length: pos.per_car || 3}, (_, i) => `<div style="flex:1;text-align:center;padding:10px 0;border-radius:6px;font-weight:600;background:${i < (pos.last_push || 0) ? '#17a35b' : '#e2e6ee'};color:${i < (pos.last_push || 0) ? '#fff' : 'inherit'}">push ${i + 1}</div>`).join('')}</div>
      <div>Last push was <b>push ${pos.last_push ?? '?'} of ${pos.per_car ?? 3}</b>${pos.last_push === pos.per_car ? ' – that car is in; the next push starts a new car' : ` – next push: <b>${(pos.last_push || 0) + 1}</b>`}${pos.plc_last_push != null && pos.plc_last_push !== pos.last_push ? ` <span class="badge amber" title="FB300 MOD_VAG_PHOR">PLC count says push ${pos.plc_last_push}</span>` : ''}</div>
      <div class="small muted" style="margin-top:8px">Wrong? Set the push number of the last push (operator PIN): ${Array.from({length: pos.per_car || 3}, (_, i) => `<button class="btn" onclick="setPushPos(${i + 1})">${i + 1}</button>`).join(' ')} – a car is counted at its ${pos.per_car || 3}rd push.</div>`;
    const D = k.doors || [], SD = s.doors || [];
    $('#kdoor').innerHTML = `<h2>Kiln doors – this shift</h2>${D.length ? `<table><tr><th>Door</th><th>Now</th><th class="num">Opened (auto / manual)</th><th class="num">Closed (auto / manual)</th></tr>${D.map(d => { const x = SD.find(y => y.key === d.key) || {}; const oa = x.open_auto ?? 0, om = x.open_manual ?? 0, ca = x.close_auto ?? 0, cm = x.close_manual ?? 0; return `<tr><td>${esc(d.label)}</td><td>${d.closed == null ? '<span class="badge">no signal</span>' : d.closed ? '<span class="badge green">closed</span>' : '<span class="badge amber">open</span>'}</td><td class="num"><b>${oa + om}</b> <span class="small muted">(${oa} / ${om})</span></td><td class="num"><b>${ca + cm}</b> <span class="small muted">(${ca} / ${cm})</span></td></tr>`; }).join('')}</table>
      <div class="small muted"><b>Now</b>: the door's "closed" limit switch (iPH1…4_CE, from the old S7-300 via DB4): on = closed, off = open (or not fully closed). Counts since the start of this shift; the shift report keeps each shift. <b>Auto</b> = the pusher is in automatic and a push sequence is running (order, push, or up to 3 min after it); otherwise <b>manual</b>.</div>` : '<div class="empty">No door signals in this program.</div>'}`;
    $('#kprof').innerHTML = kilnProfileSvg(k.probes);
    $('#kbur').innerHTML = `<table><tr><th>Burner</th><th>Stage</th><th>Gas</th><th class="num">Temp / SP</th><th class="num">Fan Hz</th><th>Alarms</th><th class="num">Pulses</th><th class="num">Gas h</th><th>Time per stage (since start)</th></tr>${k.burners.map(b => `<tr>
      <td>${esc(b.label)}</td><td>${b.stage != null ? `<span class="badge ${STAGE_CLS[b.stage] || ''}">${b.stage} ${esc(b.stage_text || '')}</span>` : (b.gas ? '<span class="badge green">ON</span>' : '<span class="badge">off</span>')}</td>
      <td>${b.gas ? '🔥' : ''}${b.pulse ? ' ⚡' : ''}${b.max_flame ? ' <span class="badge amber">max</span>' : ''}</td>
      <td class="num">${b.temp ?? '–'} / ${b.sp ?? '–'}</td><td class="num">${b.fan_hz ?? '–'}</td>
      <td>${b.alarms.map(a => `<span class="badge red">${esc(a)}</span>`).join(' ')}</td><td class="num">${b.pulses_total || ''}</td><td class="num">${b.gas_on_h || ''}</td>
      <td class="small">${Object.keys(b.stage_pct || {}).length ? Object.entries(b.stage_pct).filter(([, v]) => v).map(([i, v]) => `S${i} ${v}%`).join(' · ') : ''}</td></tr>`).join('')}</table>
      <div class="small muted">Stage (FB2 CONTROL_ICV): 0 below ignition temperature – no gas · 1 continuous · 2–4 pulsing · 5 stopped, too hot. A burner that stays in 1 cannot reach its setpoint; one that stays in 5 is overheated by its neighbours.</div>`;
    $('#kfan').innerHTML = `<table><tr><th>Fan</th><th>State</th><th class="num">Hz / set</th><th class="num">Current</th><th class="num">Run h</th><th class="num">Starts</th></tr>${k.fans.map(f => `<tr${f.controller ? ' class="muted"' : ''}><td>${esc(f.title)}</td>
      <td>${f.fault ? '<span class="badge red">FAULT</span>' : f.overload ? '<span class="badge red">overload</span>' : f.running ? '<span class="badge green">RUN</span>' : '<span class="badge">stopped</span>'}${f.local ? ' <span class="badge amber">local</span>' : ''}</td>
      <td class="num">${f.speed_hz ?? '–'} / ${f.sp_hz ?? '–'}</td><td class="num">${f.current ?? ''}</td><td class="num">${f.run_h || ''}</td><td class="num">${f.starts || ''}</td></tr>`).join('')}</table>`;
    $('#kdmp').innerHTML = `<table><tr><th>Damper</th><th class="num">Position %</th><th class="num">Set %</th><th>State</th></tr>${k.dampers.map(d => `<tr><td>${esc(d.label)}</td><td class="num">${d.pos ?? '–'}</td><td class="num">${d.sp ?? '–'}</td><td>${d.alarms.map(a => `<span class="badge red">${esc(a)}</span>`).join(' ') || (d.auto ? '<span class="badge green">auto</span>' : '<span class="badge">manual</span>')}</td></tr>`).join('')}</table>`;
    $('#kpre').innerHTML = sensorRows(k.pressures);
    $('#kaux').innerHTML = sensorRows(k.probes.filter(p => !p.in_profile));
  };
  await draw();
  timers.push(setInterval(draw, 5000));
};

/* ------------------------------------------------------------------ dryers B1/B2/B3 */
routes.dryer = async () => {
  $('#view').innerHTML = `<div class="grid g4" id="dkpi"></div>
    <div class="grid g2" style="margin-top:14px"><div class="card"><h2>Temperatures</h2><div id="dtemp"></div></div>
    <div class="card"><h2>Humidity</h2><div id="dhum"></div></div></div>
    <div class="card" style="margin-top:14px"><h2>Burners (air veins)</h2><div class="tbl-wrap" id="dvein"></div></div>
    <div class="card" style="margin-top:14px"><h2>Burner temperature and setpoint
      <select id="dvp" class="small" style="margin-left:10px"><option value="8">8 h</option><option value="24" selected>24 h</option><option value="72">3 days</option><option value="168">7 days</option></select></h2>
      <div class="small muted">Per burner: measured temperature (solid) and setpoint (dashed). Recorded since this version was installed.</div>
      <div class="grid g2" id="dvtrend" style="margin-top:8px"></div></div>
    <div class="grid g2" style="margin-top:14px"><div class="card"><h2>Fans</h2><div class="tbl-wrap" id="dfan"></div></div>
    <div class="card"><h2>Probes</h2><div class="tbl-wrap" id="dprobe"></div></div></div>`;
  const badge = st => `<span class="badge ${st === 'ok' ? 'green' : st === 'error' ? 'red' : st === 'no data' ? '' : st === 'not read by PLC' ? '' : 'amber'}">${esc(st)}</span>`;
  const draw = async () => {
    const [d, s] = await Promise.all([api('/api/dryer'), api('/api/dryer/summary')]);
    if (!d.ok) { $('#dkpi').innerHTML = '<div class="empty">No data from the dryer PLC yet.</div>'; return; }
    const firing = d.veins.filter(v => v.firing).length, alarms = d.veins.flatMap(v => v.alarms);
    const T = d.temps.filter(p => p.in_profile), H = d.hums;
    const avg = L => { const v = L.filter(p => p.state === 'ok' || p.state === 'high' || p.state === 'low').map(p => p.pv); return v.length ? Math.round(v.reduce((a, b) => a + b, 0) / v.length) : '–'; };
    $('#dkpi').innerHTML = `
      <div class="card kpi"><div class="muted small">DRYER B${d.n}</div><div class="big">${d.running ? '<span class="badge green">RUNNING</span>' : '<span class="badge amber">STOPPED</span>'}</div><div class="small muted">run permission = all fans running (FC${d.n}03)</div></div>
      <div class="card kpi"><div class="muted small">BURNERS FIRING</div><div class="big">${firing} / ${d.veins.length}</div><div class="small">${alarms.map(a => `<span class="badge red">${esc(a)}</span>`).join(' ') || '<span class="muted">no burner alarm</span>'}</div></div>
      <div class="card kpi"><div class="muted small">AVERAGE</div><div class="big">${avg(T)} <span class="small">°C</span> · ${avg(H)} <span class="small">%RH</span></div><div class="small muted">probes 1–4</div></div>
      <div class="card kpi"><div class="muted small">THIS SHIFT</div><div class="big">${s.gas_m3} <span class="small">m³ gas</span></div><div class="small">running ${fmtDur(s.run_min * 60)}${s.gas_m3_per_h != null ? ` · <b>${s.gas_m3_per_h} m³/h</b>` : ''}</div></div>`;
    $('#dtemp').innerHTML = kilnProfileSvg(T, 560, 240, 'Probes 1 → 4 along the dryer. Line = actual °C, dashed = setpoint, grey bar = PLC alarm limits; red dot = outside the limits, black = reading error.');
    $('#dhum').innerHTML = kilnProfileSvg(H.map(p => Object.assign({}, p, {in_profile: true})), 560, 240, 'Humidity probes 1 → 4 (%RH).', '%');
    $('#dvein').innerHTML = `<table><tr><th>Air vein</th><th>State</th><th class="num">Gas servo % / set</th><th class="num">Control °C / SP</th><th class="num">Duct °C / SP / alarm</th><th>Alarms</th><th class="num">Firing h</th><th class="num">Lock-outs</th></tr>${d.veins.map(v => `<tr>
      <td>${esc(v.label)}</td><td>${v.firing ? '<span class="badge green">🔥 FIRING</span>' : v.allowed ? '<span class="badge">allowed, off</span>' : '<span class="badge amber">not allowed</span>'}${v.ready ? '' : ' <span class="badge red">not ready</span>'}${v.duct_mode ? ' <span class="badge">on duct temp.</span>' : ''}</td>
      <td class="num">${v.pos ?? '–'} / ${v.sp ?? '–'}</td><td class="num">${v.ctrl_pv ?? '–'} / ${v.ctrl_sp ?? '–'}</td><td class="num">${v.duct_pv ?? '–'} / ${v.duct_sp ?? '–'} / ${v.duct_alarm ?? '–'}</td>
      <td>${v.alarms.map(a => `<span class="badge red">${esc(a)}</span>`).join(' ')}</td><td class="num">${v.fire_h || ''}</td><td class="num">${v.blocks || ''}</td></tr>`).join('')}</table>
      <div class="small muted">FB900 "VA": a vein fires when it is ready, the fans run and the temperature is under setpoint + stop margin; while the dryer is more than 0.5 °C under setpoint it regulates on the duct temperature. The gas servo is driven by open/close pulses towards the PID output.</div>`;
    $('#dfan').innerHTML = `<table><tr><th>Fan</th><th>State</th><th class="num">Hz / set</th><th class="num">Run h</th><th class="num">Starts</th></tr>${d.fans.map(f => `<tr${f.controller ? ' class="muted"' : ''}><td>${esc(f.title)}${f.input_only ? ' <span class="small muted" title="Its data block has optimized access – only the run confirmation input can be read">(input)</span>' : ''}</td>
      <td>${f.fault ? '<span class="badge red">FAULT</span>' : f.overload ? '<span class="badge red">overload</span>' : f.running ? '<span class="badge green">RUN</span>' : '<span class="badge">stopped</span>'}${f.local ? ' <span class="badge amber">local</span>' : ''}</td>
      <td class="num">${f.speed_hz ?? '–'} / ${f.sp_hz ?? '–'}</td><td class="num">${f.run_h || ''}</td><td class="num">${f.starts || ''}</td></tr>`).join('')}</table>`;
    const L = [...d.temps, ...d.hums, ...d.pressures, ...d.common];
    $('#dprobe').innerHTML = `<table><tr><th>Probe</th><th class="num">Actual</th><th class="num">Setpoint</th><th class="num">Limits</th><th>State</th><th class="num">Raw</th><th class="num">Errors</th></tr>${L.map(p => `<tr><td>${esc(p.label)}${p.note ? ` <span class="small muted" title="${esc(p.note)}">ⓘ</span>` : ''}</td><td class="num">${p.pv ?? '–'} <span class="small muted">${esc(p.unit || '')}</span></td><td class="num">${p.sp ?? '–'}</td><td class="num small">${p.lo ?? ''}–${p.hi ?? ''}</td><td>${badge(p.state)}</td><td class="num small">${p.raw ?? ''}</td><td class="num">${p.errors_total || ''}</td></tr>`).join('')}</table>`;
  };
  const drawTrends = async () => {
    const d = await api('/api/dryer');
    if (!d.ok) return;
    const hrs = +($('#dvp')?.value || 24), t1 = Date.now() / 1000, t0 = t1 - hrs * 3600;
    const box = $('#dvtrend');
    if (!box) return;
    const groups = d.chart_groups || d.veins.map((_, i) => [i]);
    if (!box.children.length) box.innerHTML = groups.map((g, gi) => { const v = d.veins[g[0]];
      const more = g.slice(1).map(i => d.veins[i]).filter(Boolean);
      return `<div><div class="small"><b>${g.length > 1 ? `Burners ${g.map(i => i + 1).join(' + ')}` : `Burner ${g[0] + 1}`}</b></div>
      <div class="small muted"><span>Setpoint</span> <span class="mono notr">${esc(v.ctrl_sp_addr || '')}</span> <b class="notr" id="dvsp_${v.key}"></b>
      · <span>Measured</span> <span class="mono notr">${esc(v.ctrl_pv_addr || '')}</span> <b class="notr" id="dvpv_${v.key}"></b></div>
      ${more.length ? `<div class="small muted"><span>Same measured value and setpoint as</span> <span class="notr">${more.map(m => `${esc(m.ctrl_sp_addr || '')} / ${esc(m.ctrl_pv_addr || '')}`).join(', ')}</span></div>` : ''}
      <div id="dvt_${v.key}"></div></div>`; }).join('');
    for (const g of groups) {
      const v = d.veins[g[0]];
      if (!v) continue;
      const sp = $(`#dvsp_${v.key}`), pv = $(`#dvpv_${v.key}`);
      if (sp) sp.textContent = v.ctrl_sp != null ? `${v.ctrl_sp} °C` : '–';
      if (pv) pv.textContent = v.ctrl_pv != null ? `${v.ctrl_pv} °C` : '–';
      const tags = ['ctrl', 'ctrl_sp'].map(x => `${v.key}.${x}`);
      const r = await api(`/api/trend?tags=${tags.join(',')}&from=${t0}&to=${t1}`);
      const el = $(`#dvt_${v.key}`);
      if (!el) return;
      const ser = [
        {name: 'Measured °C', pts: r[tags[0]] || [], color: '#d93636'}, {name: 'Setpoint °C', pts: r[tags[1]] || [], color: '#2457c5', dash: [6, 4]}];
      if (!ser.some(x => x.pts.length)) { el.innerHTML = '<div class="empty small">No data recorded yet for this period.</div>'; continue; }
      plotSeries(el, ser, Math.max(320, el.clientWidth || 420), 230);
    }
  };
  await draw();
  await drawTrends();
  $('#dvp').onchange = () => { $('#dvtrend').innerHTML = ''; drawTrends(); };
  timers.push(setInterval(draw, 5000));
  timers.push(setInterval(drawTrends, 60000));
};

/* COSMEC: one bar per count of a PLC production counter (a kiln-car stack unloaded, a pack-gripper cycle) = time since the
   previous count; colour = position in the car (stack 1, 2, 3), very long bars (stops, breaks) are cut at 3 × the median */
async function cycleCards(t0, t1, keys) {
  let out = '';
  for (const key of keys) {
    const d = await api(`/api/production/cycles?key=${key}&from=${t0}&to=${t1}`);
    const it = d.items.filter(x => x.cycle_s);
    if (!it.length) { out += `<div class="card" style="margin-top:14px"><h2>${esc(d.label)}</h2><div class="empty">No counts in this period</div></div>`; continue; }
    const med = d.median_s || 0, cap = med ? med * 3 : Math.max(...it.map(x => x.cycle_s));
    const W = Math.max(600, it.length * 14), H = 200, bw = Math.max(4, Math.min(28, W / it.length - 3));
    const col = p => ({1: '#2457c5', 2: '#1b9e77', 3: '#e08a00'}[p] || '#6b7385');
    const bars = it.map((x, i) => { const v = Math.min(x.cycle_s, cap), h = v / cap * (H - 30), xx = i * (W / it.length) + 2;
      return `<rect x="${xx}" y="${H - 20 - h}" width="${bw}" height="${h}" fill="${col(x.pos)}" ${x.cycle_s > cap ? 'opacity="0.45"' : ''}><title>${fmtT(x.ts)} – ${fmtDur(x.cycle_s)}${x.pos ? ` – stack ${x.pos}/${d.per}` : ''}${x.cycle_s > cap ? ' (includes a stop)' : ''}</title></rect>` +
        (i % Math.ceil(it.length / 12) === 0 ? `<text x="${xx}" y="${H - 5}" font-size="10" fill="#6b7385">${new Date(x.ts * 1000).toTimeString().slice(0, 5)}</text>` : ''); }).join('');
    const my = H - 20 - med / cap * (H - 30);
    out += `<div class="card" style="margin-top:14px"><h2>${esc(d.label)}</h2>
      <div class="small muted">Each bar = time since the previous count (median <b>${fmtDur(med)}</b>, ${it.length} counts)${d.per ? ' · colour = stack 1, 2, 3 of the car' : ''} · faded bars include a stop and are cut</div>
      ${d.per ? `<div class="legend"><span><i style="background:#2457c5"></i>stack 1</span><span><i style="background:#1b9e77"></i>stack 2</span><span><i style="background:#e08a00"></i>stack 3 (car finished)</span></div>` : ''}
      <div style="overflow-x:auto"><svg width="${W}" height="${H}">${bars}<line x1="0" x2="${W}" y1="${my}" y2="${my}" stroke="#d93636" stroke-dasharray="5,4"/></svg></div></div>`;
  }
  return out;
}

routes.insights = async () => {
  $('#view').innerHTML = `<h1>Insights <span class="muted small">what the logged data says about this machine</span></h1>
  <div class="toolbar"><span>Period</span><select id="idays"><option>7</option><option selected>14</option><option>30</option><option>60</option></select><span>days</span>
  <label class="small"><input type="checkbox" id="iall"> show "never used" even with little data</label><button id="igo" class="primary">Analyse</button>
  <a href="#/ai" class="small">Ask the AI assistant about it →</a></div><div id="ibody"><div class="empty">Analysing…</div></div>`;
  const load = async (refresh) => {
    $('#ibody').innerHTML = '<div class="empty">Analysing…</div>';
    const d = await api(`/api/insights?days=${$('#idays').value}${$('#iall').checked ? '&min_days=0' : ''}${refresh ? '&refresh=1' : ''}`);
    const P = d.period;
    let h = `<div class="card small">Data monitored: <b>${P.monitored_days} days</b> of the ${P.days}-day period · ${d.stops} stops analysed · generated ${fmtT(d.generated)}${P.enough_data ? '' : `<div class="warnbox" style="margin-top:8px">Less than ${P.min_days} days of data: items such as "never switched on" are only shown after ${P.min_days} days of monitoring (tick the box above to see them anyway).</div>`}</div>`;
    h += `<div class="grid g4" style="margin-top:14px">${d.sections.map(s => `<div class="card kpi"><div class="l">${esc(s.title)}</div><div class="v">${s.items.length}</div><div class="s">${s.items.filter(i => i.sev === 'warn').length} to check</div></div>`).join('')}</div>`;
    d.sections.forEach(s => {
      h += `<div class="card" style="margin-top:14px"><h2>${esc(s.title)} <span class="muted small">(${s.items.length})</span></h2>`;
      h += s.items.length ? `<div class="tbl-wrap" style="max-height:520px"><table>${s.items.sort((a, b) => (a.sev === 'warn' ? 0 : 1) - (b.sev === 'warn' ? 0 : 1)).map(i => `<tr><td style="width:60px"><span class="pill" style="background:${ISEV[i.sev][0]};color:#fff">${ISEV[i.sev][1]}</span></td>
        <td><b>${esc(clean(i.title))}</b>${i.addr ? ' <span class="small">' + addrLink(i.addr, 'diagnose ' + i.addr) + '</span>' : ''}<div class="small muted">${esc(clean(i.detail || ''))}</div><div class="small">${esc(i.action || '')}</div>${i.pair ? `<div style="margin-top:4px"><button class="small primary" onclick='moveConfirm(${esc(JSON.stringify(i.pair))}, "confirm")'>Confirm movement</button> <button class="small" onclick='moveConfirm(${esc(JSON.stringify(i.pair))}, "ignore")'>Ignore</button></div>` : ''}</td></tr>`).join('')}</table></div>` : '<div class="empty small">Nothing found.</div>';
      h += '</div>';
    });
    $('#ibody').innerHTML = h;
  };
  $('#igo').onclick = () => load(true);
  try { await load(false); } catch (e) { $('#ibody').innerHTML = `<div class="warnbox">${esc(e.message)}</div>`; }
};

/* ------------------------------------------------------------------ AI assistant (plant level) */
let AISESSION = sessionStorage.getItem('ai_session') || (Math.random().toString(36).slice(2) + Date.now().toString(36));
sessionStorage.setItem('ai_session', AISESSION);
routes.ai = async () => {
  const st = await api('/api/ai/status');
  const setup = !st.enabled ? `<div class="warnbox">The AI assistant is not switched on. In <b>app\\config.toml</b>, section <b>[ai]</b>: set <code>enabled = true</code> and <code>api_key = "sk-ant-…"</code> (key from console.anthropic.com), then restart BrickMon. ${st.package === false ? 'Also install the package: <code>pip install anthropic</code>.' : ''} The <a href="#/insights">Insights</a> page works without it.</div>` : '';
  $('#view').innerHTML = `<h1>AI assistant <span class="muted small">all machines · ${esc(st.model || '')}</span></h1>${setup}
  <div class="grid g2" style="grid-template-columns:minmax(0,1.6fr) minmax(0,1fr)">
    <div class="card"><h2>Ask</h2><div id="chat" class="chat"></div>
      <div class="flex" style="margin-top:8px"><textarea id="q" class="grow" rows="2" placeholder="e.g. Why did B3 stop so often on night shift yesterday?  ·  Which I/O on B2 is never used?  ·  What should maintenance check this week?"></textarea><button id="send" class="primary">Ask</button></div>
      <div class="small muted" style="margin-top:6px">Examples: <a href="#" class="ex">Compare B2 and B3 pillar fill times this week</a> · <a href="#" class="ex">Which signals change just before the stops on B3?</a> · <a href="#" class="ex">List the unused inputs and outputs of B2 déchargeur</a> · <a href="#" class="ex">Where did we lose the most time yesterday?</a> · <button class="small" id="newc">New conversation</button></div></div>
    <div class="card"><h2>Weekly plant analysis</h2><div class="small muted">Written automatically every ${esc((st.weekly || {}).day || '')} at ${esc((st.weekly || {}).time || '')}${(st.weekly || {}).send ? ' and sent like the shift reports' : ''}.</div>
      <div class="flex" style="margin:8px 0"><button id="rnow">Write one now</button><span id="rmsg" class="small muted"></span></div><div id="rlist"></div>
      <h3>Usage (30 days)</h3><div class="small">${st.usage ? `${st.usage.questions} questions · ${st.usage.reports} reports · ${(st.usage.tokens_in / 1000).toFixed(0)}k tokens in / ${(st.usage.tokens_out / 1000).toFixed(0)}k out` : '–'}</div>
      <div class="small muted" style="margin-top:8px">The assistant only reads data (insights, production, alarms, stops, pillars, signal history, PLC program). It cannot write to a PLC. Check its suggestions before acting – especially before removing anything.</div></div></div>`;
  const chat = $('#chat');
  const hist = JSON.parse(sessionStorage.getItem('ai_hist') || '[]');
  const draw = () => {
    chat.innerHTML = hist.map(m => m.role === 'user' ? `<div class="msg me">${esc(m.text)}</div>` : `<div class="msg bot">${m.html}${m.tools && m.tools.length ? `<div class="small muted">looked at: ${m.tools.map(t => esc(t.tool.replace('_', ' ') + (t.input.machine ? ' ' + t.input.machine : '') + (t.input.address ? ' ' + t.input.address : ''))).join(' · ')}</div>` : ''}</div>`).join('') || '<div class="empty small">Ask a question about any machine.</div>';
    chat.scrollTop = chat.scrollHeight;
  };
  draw();
  const ask = async () => {
    const q = $('#q').value.trim(); if (!q) return;
    hist.push({role: 'user', text: q}); $('#q').value = ''; draw();
    chat.insertAdjacentHTML('beforeend', '<div class="msg bot" id="thinking"><span class="muted">Looking at the data…</span></div>'); chat.scrollTop = chat.scrollHeight;
    $('#send').disabled = true;
    try {
      const r = await post('/api/ai/chat', {session: AISESSION, message: q});
      hist.push({role: 'bot', html: r.html, tools: r.tools});
    } catch (e) { hist.push({role: 'bot', html: `<span style="color:var(--fault)">${esc(e.message)}</span>`}); }
    sessionStorage.setItem('ai_hist', JSON.stringify(hist.slice(-40)));
    $('#send').disabled = false; draw();
  };
  $('#send').onclick = ask;
  $('#q').onkeydown = e => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); ask(); } };
  document.querySelectorAll('.ex').forEach(a => a.onclick = e => { e.preventDefault(); $('#q').value = a.textContent; ask(); });
  $('#newc').onclick = () => { AISESSION = Math.random().toString(36).slice(2) + Date.now().toString(36); sessionStorage.setItem('ai_session', AISESSION); hist.length = 0; sessionStorage.removeItem('ai_hist'); draw(); };
  const loadReps = async () => { const r = await api('/api/ai/reports'); $('#rlist').innerHTML = r.length ? `<table>${r.map(x => `<tr><td><a target="_blank" href="/ai/reports/${x.id}">${esc(x.title)}</a></td><td class="small muted">${fmtT(x.ts)}</td></tr>`).join('')}</table>` : '<div class="empty small">No report yet.</div>'; };
  $('#rnow').onclick = async () => {
    $('#rmsg').textContent = 'Writing – this takes one to three minutes…'; $('#rnow').disabled = true;
    try { await post('/api/ai/report-now', {}); $('#rmsg').textContent = 'Done.'; loadReps(); } catch (e) { $('#rmsg').textContent = e.message; }
    $('#rnow').disabled = false;
  };
  loadReps();
};

/* ------------------------------------------------------------------ maintenance */
routes.maintenance = async () => {
  $('#view').innerHTML = `<h1>Maintenance</h1><div id="hcard"></div><div class="tabs" id="mt"><a data-t="pm" class="active">PM due</a><a data-t="cyl">Cylinders</a><a data-t="drv">Drives</a><a data-t="rob">Robots</a><a data-t="out">Outputs (contactors/valves)</a><a data-t="in">Inputs (sensors)</a></div><div id="mb"></div>`;
  api('/api/health').then(h => {
    if (!h || !h.ok) return;
    const fans = Object.entries(h.fans).filter(([, f]) => f.avg_hz != null || f.normal_hz != null || f.warnings.length || f.pid_more_min);
    $('#hcard').innerHTML = `<div class="card" style="margin-bottom:14px"><h2>Equipment health <span class="small muted">early signs of wear – ${h.probes_watched} probes, ${fans.length} fans, ${h.actuators.length} servos / dampers watched</span></h2>
      ${h.active.length ? `<table>${h.active.map(a => `<tr><td><span class="badge amber">check</span></td><td>${esc(a.text)}</td></tr>`).join('')}</table>` : '<div class="small" style="color:var(--ok,#27ae60)">Nothing abnormal right now.</div>'}
      ${fans.length ? `<h3>Fans – speed now vs usual</h3><div class="tbl-wrap"><table><tr><th>Fan</th><th class="num">30-min avg Hz</th><th class="num">Usual Hz</th><th class="num">Asking more (min)</th><th>Drive warnings</th></tr>${fans.map(([t, f]) => `<tr><td>${esc(t)} <span class="small muted">${esc(f.title)}</span></td><td class="num">${f.avg_hz ?? '–'}</td><td class="num">${f.normal_hz ?? '<span class="small muted">learning</span>'}</td><td class="num">${f.pid_more_min || ''}</td><td>${f.warnings.map(b => `<span class="badge red">${b === 14 ? 'current limit' : b === 15 ? 'thermal' : 'warning'}</span>`).join(' ')}</td></tr>`).join('')}</table></div>` : ''}
      ${h.period.actuators.some(a => a.travel_pct || a.moves) ? `<h3>Servos and dampers this shift</h3><table><tr><th>Actuator</th><th class="num">Travel %</th><th class="num">Moves</th><th class="num">Motor min</th></tr>${h.period.actuators.map(a => `<tr><td>${esc(a.label)}</td><td class="num">${a.travel_pct}</td><td class="num">${a.moves}</td><td class="num">${a.motor_min}</td></tr>`).join('')}</table>` : ''}
      ${h.period.efficiency && h.period.efficiency.value ? `<h3>Gas efficiency this shift</h3><div>${h.period.efficiency.value} ${esc(h.period.efficiency.unit)}${h.period.efficiency.normal ? ` · usual ${h.period.efficiency.normal} · <span class="badge ${h.period.efficiency.high ? 'red' : 'green'}">${h.period.efficiency.pct > 0 ? '+' : ''}${h.period.efficiency.pct} %</span>` : ' <span class="small muted">(usual value: learning)</span>'}</div>` : ''}
      ${h.burners && h.burners.length ? `<h3>Burners</h3><table><tr><th>Burner</th><th class="num">Ignitions this shift</th><th class="num">Lock-outs this shift</th><th class="num">Lock-outs last 8 h</th><th class="num">Ignitions total</th></tr>${h.burners.map(b => { const p = (h.period.burners || []).find(x => x.key === b.key) || {}; return `<tr><td>${esc(b.label)}</td><td class="num">${p.ignitions ?? ''}</td><td class="num">${p.lockouts || ''}</td><td class="num">${b.lockouts_8h ? `<span class="badge ${b.lockouts_8h >= h.thresholds.lockouts_8h ? 'red' : 'amber'}">${b.lockouts_8h}</span>` : ''}</td><td class="num">${b.ignitions_total || ''}</td></tr>`; }).join('')}</table>` : ''}
      ${h.pusher ? `<h3>Kiln pusher – push time</h3><div>last pushes: ${h.pusher.last_s.map(x => `<span class="badge">${x} s</span>`).join(' ') || '<span class="muted">none yet</span>'} · usual ${h.pusher.normal_s != null ? h.pusher.normal_s + ' s' : '<span class="small muted">learning</span>'}</div>` : ''}
      ${h.period.jumpy_probes.length ? `<h3>Probes with jumps this shift</h3><table>${h.period.jumpy_probes.map(p => `<tr><td>${esc(p.label)}</td><td class="num">${p.jumps}</td></tr>`).join('')}</table>` : ''}
      <div class="small muted" style="margin-top:6px">The usual fan speed is learned from the last 7 days (needs 24 h of running). Thresholds: config.toml [health].</div></div>`;
  }).catch(() => {});
  let M = await api('/api/maintenance');
  const tabs = {
    pm: () => { $('#mb').innerHTML = `<p class="muted">Counters run continuously from the PLC signals. Intervals are in config.toml → [[maintenance.pm]]. “Done” resets the interval for that item.</p>` + (M.pm.length ? `<table><tr><th>Task</th><th>Item</th><th class="num">Used</th><th class="num">Interval</th><th class="num">%</th><th></th></tr>${M.pm.map(p => `<tr><td>${esc(p.task)}</td><td class="mono small">${esc(p.counter)}</td><td class="num">${p.used} ${p.unit}</td><td class="num">${p.every} ${p.unit}</td><td class="num"><span class="badge ${p.due ? 'red' : 'amber'}">${p.pct}%</span></td><td><button class="small" onclick="pmDone('${esc(p.counter)}')">Done</button></td></tr>`).join('')}</table>` : '<div class="empty">Nothing due yet.</div>'); },
    cyl: () => { $('#mb').innerHTML = `<p class="muted">${M.cylinders.length} movements ${M.cyl_plc ? 'supervised by the PLC (FC77 “FeedBack Reed switch”, DB77)' : M.cylinders.some(c => c.timeout_src) ? `timed by BrickMon (valve output → end sensor). PLC time-out: ${M.cylinders.filter(c => c.timeout_src && !c.plc_off).length} active, ${M.cylinders.filter(c => c.plc_off).length} switched off in the PLC; the rest have none` : 'supervised by BrickMon (valve output paired with its reed switch – the PLC program has no feedback timeout)'}. Travel time = valve command → reed switch. A rising travel time means air leak, dirty valve, worn seals, low pressure or a badly placed reed switch – fix it <b>before</b> the PLC timeout stops the line.</p>
      <div class="tbl-wrap"><table><tr><th>#</th><th>Cylinder</th><th>Bench</th><th>Valve UP / feedback</th><th class="num">UP recent s</th><th class="num">UP baseline</th><th class="num">DN recent s</th><th class="num">DN baseline</th><th class="num">${M.cyl_plc ? 'PLC timeout s' : 'Timeout s'}</th><th class="num">Cycles</th><th></th></tr>
      ${M.cylinders.map(c => { const pct = d => c.timeout_s && d.recent ? Math.round(d.recent / c.timeout_s * 100) : null; const cell = d => `<td class="num">${d.recent != null ? `<span class="badge ${d.slow ? 'red' : pct(d) > 60 ? 'amber' : 'green'}">${d.recent.toFixed(2)}</span>` : '–'}</td><td class="num muted">${d.baseline != null ? d.baseline.toFixed(2) : '–'}</td>`;
        return `<tr><td>${c.idx}</td><td>${esc(clean(c.name))}</td><td>${c.bench}</td><td class="small">${c.q_up ? addrLink(c.q_up) : ''} / ${c.i_up ? addrLink(c.i_up) : ''}</td>${cell(c.up)}${cell(c.dn)}<td class="num" title="${esc(c.conflict || c.timeout_src || '')}">${c.timeout_s ?? ''}${c.confirmed === false ? ' <span class="badge amber">check names</span>' : c.plc_off ? ' <span class="badge amber">PLC off</span>' : c.src === 'learned' ? ' <span class="badge">learned</span>' : c.timeout_src ? ' <span class="badge green">PLC</span>' : ''}</td><td class="num">${c.cycles_up + c.cycles_dn}</td><td><button class="small" onclick="cylHist(${c.idx},'${esc(clean(c.name))}')">History</button></td></tr>`; }).join('')}</table></div>`; },
    drv: () => { $('#mb').innerHTML = `<p class="muted">Danfoss drives on PROFIBUS (PPO type 6). Live values from the drive status word and actual values (PIW). ${M.has_current ? "Current is shown raw × scale in config (verify the drive's PCD mapping)." : 'These drives report no motor current to the PLC: current columns hidden.'}</p>
      <div class="tbl-wrap"><table><tr><th>Drive</th><th>Name</th><th>DP</th><th>State</th><th class="num">Speed %/Hz</th>${M.has_current ? '<th class="num">Current</th><th class="num">Avg I</th><th class="num">Max I</th>' : ''}<th class="num">Run h</th><th class="num">Starts</th><th class="num">Faults</th><th></th></tr>
      ${M.drives.map(d => `<tr${d.disabled ? ' style="opacity:.5"' : ''}><td><b>${esc(d.tag)}</b></td><td class="small">${esc(clean(d.name))}${d.disabled ? ' <span class="badge">not called (disabled in PLC)</span>' : ''}</td><td>${d.dp ?? ''}</td>
        <td>${d.fault ? '<span class="badge red">FAULT</span>' : d.running ? '<span class="badge green">RUN</span>' : d.ready ? '<span class="badge">ready</span>' : '<span class="badge amber">not ready</span>'}${d.warning ? ' <span class="badge amber">warn</span>' : ''}${d.overtemp ? ' <span class="badge red">temp</span>' : ''}${d.currlim ? ' <span class="badge amber">I-lim</span>' : ''}</td>
        <td class="num">${d.speed_hz ?? '–'}</td>${M.has_current ? `<td class="num">${d.current ?? '–'}</td><td class="num">${d.avg_i ?? '–'}</td><td class="num">${d.max_i ?? '–'}</td>` : ''}<td class="num">${d.run_h}</td><td class="num">${d.starts}</td><td class="num">${d.faults}</td>
        <td><button class="small" onclick="location.hash='#/trends/${encodeURIComponent(d.tag + '.current')},${encodeURIComponent(d.tag + '.speed_hz')}'">Trend</button></td></tr>`).join('')}</table></div>`; },
    rob: () => { $('#mb').innerHTML = `<table><tr><th>Robot</th><th class="num">Program running h</th><th class="num">Cycles</th><th class="num">Faults</th><th class="num">Fault h</th></tr>${M.robots.map(r => `<tr><td>${esc(r.name)}</td><td class="num">${r.run_h}</td><td class="num">${r.cycles}</td><td class="num">${r.faults}</td><td class="num">${r.fault_h}</td></tr>`).join('')}</table>`; },
    out: () => { $('#mb').innerHTML = `<p class="muted">Electrical life of contactors, solenoid valves, brakes and lamps: switching operations and ON hours counted from every output bit.</p><input id="oq" placeholder="filter"><div class="tbl-wrap" id="ot" style="margin-top:8px"></div>`;
      const d = () => { const q = $('#oq').value.toLowerCase(); $('#ot').innerHTML = `<table><tr><th>Output</th><th>Description</th><th class="num">Operations</th><th class="num">ON hours</th></tr>${M.outputs.filter(o => !q || JSON.stringify(o).toLowerCase().includes(q)).map(o => `<tr><td>${addrLink(o.addr)}</td><td class="small">${esc(clean(o.comment || o.name))}</td><td class="num">${o.ops}</td><td class="num">${o.on_h}</td></tr>`).join('')}</table>`; }; $('#oq').oninput = d; d(); },
    in: () => { $('#mb').innerHTML = `<p class="muted">Sensor actuations. A sensor that normally switches but has not for a long time while the line runs is probably faulty – the shift report lists them automatically.</p><input id="iq" placeholder="filter"><div class="tbl-wrap" id="it" style="margin-top:8px"></div>`;
      const d = () => { const q = $('#iq').value.toLowerCase(); $('#it').innerHTML = `<table><tr><th>Input</th><th>Description</th><th class="num">Actuations</th><th>Last change</th></tr>${M.inputs.filter(o => !q || JSON.stringify(o).toLowerCase().includes(q)).map(o => `<tr><td>${addrLink(o.addr)}</td><td class="small">${esc(clean(o.comment || o.name))}</td><td class="num">${o.ops}</td><td class="small">${o.last ? fmtT(o.last) : '–'}</td></tr>`).join('')}</table>`; }; $('#iq').oninput = d; d(); },
  };
  let cur = 'pm';
  document.querySelectorAll('#mt a').forEach(a => a.onclick = () => { document.querySelectorAll('#mt a').forEach(x => x.classList.remove('active')); a.classList.add('active'); cur = a.dataset.t; tabs[cur](); });
  tabs.pm();
  timers.push(setInterval(async () => { if (cur === 'drv' || cur === 'cyl') { M = await api('/api/maintenance'); tabs[cur](); } }, 5000));
};
window.pmDone = async (k) => { if (!confirm('Mark maintenance done for ' + k + '?')) return; try { await post('/api/pm/done', {counter: k}); route(); } catch (e) { alert(e.message); } };
window.cylHist = async (i, name) => {
  const rows = await api(`/api/cylinder/${i}`);
  openModal(`<h2>Cylinder ${i} – ${esc(name)}: travel time (7 days)</h2><div id="cylc"></div><p class="muted small">${rows.length} movements measured.</p>`);
  const up = rows.filter(r => r.dir === 'UP').map(r => [r.ts, r.travel]), dn = rows.filter(r => r.dir === 'DN').map(r => [r.ts, r.travel]);
  if (rows.length) plotSeries($('#cylc'), [{name: 'UP s', pts: up}, {name: 'DOWN s', pts: dn}], 1000, 320); else $('#cylc').innerHTML = '<div class="empty">No data yet.</div>';
};

/* ------------------------------------------------------------------ trends */
routes.trends = async (args) => {
  const tags = await api('/api/trend/tags');
  const pre = (args[0] || '').split(',').filter(Boolean);
  $('#view').innerHTML = `<h1>Trends</h1><div class="toolbar"><input id="tsel" list="tlist" placeholder="analog tag or bit address (I31.6, M101.2…)" style="width:320px"><datalist id="tlist">${tags.map(t => `<option value="${esc(t)}">`).join('')}</datalist>
  <button id="tadd">Add</button><select id="trange"><option value="900">15 min</option><option value="3600" selected>1 h</option><option value="28800">8 h</option><option value="86400">24 h</option><option value="604800">7 days</option></select>
  <button class="primary" id="tgo">Plot</button><label class="small"><input type="checkbox" id="tlive" checked> live</label></div><div id="tchips" class="toolbar"></div><div class="card"><div id="tchart"></div></div>`;
  let sel = pre.length ? pre : tags.filter(t => t.endsWith('.current')).slice(0, 3);
  const chips = () => { $('#tchips').innerHTML = sel.map((t, i) => `<span class="badge">${esc(t)} <a href="#" onclick="return rmTag(${i})">✕</a></span>`).join(''); };
  window.rmTag = i => { sel.splice(i, 1); chips(); draw(); return false; };
  const draw = async () => {
    if (!sel.length) { $('#tchart').innerHTML = '<div class="empty">Add tags to plot.</div>'; return; }
    const t1 = Date.now() / 1000, t0 = t1 - Number($('#trange').value);
    const d = await api(`/api/trend?tags=${sel.map(encodeURIComponent).join(',')}&from=${t0}&to=${t1}`);
    plotSeries($('#tchart'), sel.map(t => ({name: t, pts: d[t] || []})), $('#tchart').clientWidth || 1200, 420);
  };
  $('#tadd').onclick = () => { const v = $('#tsel').value.trim(); if (v && !sel.includes(v)) sel.push(v); $('#tsel').value = ''; chips(); draw(); };
  $('#tgo').onclick = draw; chips(); draw();
  timers.push(setInterval(() => { if ($('#tlive')?.checked) draw(); }, 5000));
};

/* ------------------------------------------------------------------ events */
routes.events = async () => {
  const now = new Date();
  $('#view').innerHTML = `<h1>Event log <span class="muted small">every change of every input, output, memory bit and alarm bit</span></h1>
  <div class="toolbar">From <input type="datetime-local" id="ef" value="${isoLocal(new Date(now - 600e3))}"> to <input type="datetime-local" id="et" value="${isoLocal(now)}">
  <input id="ea" placeholder="addresses e.g. I31.6,Q30.1"><input id="eq" placeholder="text in symbol/comment"><button class="primary" id="ego">Search</button><a id="ecsv" class="small" href="#">CSV</a></div><div id="eres"></div>`;
  const go = async () => {
    const qs = `from=${toTs($('#ef').value)}&to=${toTs($('#et').value)}&addr=${encodeURIComponent($('#ea').value)}&q=${encodeURIComponent($('#eq').value)}&limit=3000`;
    $('#ecsv').href = U('/api/events?format=csv&' + qs);
    const rows = await api('/api/events?' + qs);
    $('#eres').innerHTML = `<div class="muted small">${rows.length} changes (newest first)</div><div class="tbl-wrap" style="max-height:640px"><table><tr><th>Time</th><th>Signal</th><th>Value</th><th>Symbol</th><th>Comment</th></tr>${rows.map(e => `<tr><td class="mono small">${new Date(e.ts * 1000).toLocaleString()}.${String(Math.floor(e.ts * 1000 % 1000)).padStart(3, '0')}</td><td>${addrLink(e.addr)}</td><td>${val(e.v)}</td><td class="small">${esc(clean(e.name))}</td><td class="small muted">${esc(clean(e.comment))}</td></tr>`).join('')}</table></div>`;
  };
  $('#ego').onclick = go; go();
};

/* ------------------------------------------------------------------ diagnose */
routes.diagnose = async (args) => {
  const target = args[0] || '';
  $('#view').innerHTML = `<h1>Diagnose <span class="muted small">find why a signal is ON/OFF without STEP 7</span></h1>
  <div class="toolbar"><input id="dq" style="width:420px" placeholder="address (Q30.1, M101.2, T32, DB7.DBX81.0) or text (sensor, valve, robot…)" value="${esc(target)}"><button class="primary" id="dgo">Search</button>
  <button id="dstuck">Where is the machine stuck?</button></div><div id="dres"></div><div id="dpanel"></div>`;
  const search = async () => {
    const q = $('#dq').value.trim(); if (!q) return;
    const res = await api('/api/search?q=' + encodeURIComponent(q));
    if (res.length === 1 || (res[0] && res[0].addr.toUpperCase() === q.toUpperCase().replace(/\s/g, ''))) { location.hash = '#/diagnose/' + encodeURIComponent(res[0].addr); return; }
    $('#dres').innerHTML = `<div class="tbl-wrap" style="max-height:360px"><table>${res.map(r => `<tr><td>${addrLink(r.addr)}</td><td>${esc(clean(r.name))}</td><td class="small muted">${esc(clean(r.comment))}</td></tr>`).join('')}</table></div>`;
  };
  $('#dgo').onclick = search; $('#dq').onkeydown = e => { if (e.key === 'Enter') search(); };
  $('#dstuck').onclick = () => stuckFinder();
  if (target) diagPanel(target);
};

async function diagPanel(addr) {
  $('#dres').innerHTML = '';
  $('#dpanel').innerHTML = `<div class="card"><div class="flex"><h2 class="grow" id="dtitle">${esc(addr)}</h2><label class="small">want <select id="dwant"><option value="">auto</option><option value="1">ON (1)</option><option value="0">OFF (0)</option></select></label>
    <button id="dtrace" class="primary">Trace root cause</button><button onclick="location.hash='#/trends/${encodeURIComponent(addr)}'">Trend</button><button onclick="addWatch('${esc(addr)}')">+ Watch</button></div>
    <div id="dmeta" class="small"></div><div class="tabs" id="dtabs"><a data-t="why" class="active">Why (live logic)</a><a data-t="trace">Root cause</a><a data-t="xref">Cross reference</a><a data-t="hist">History</a></div><div id="dbody"></div></div>`;
  let tab = 'why';
  const show = async () => {
    const want = $('#dwant').value;
    if (tab === 'why') {
      const w = await api(`/api/why?addr=${encodeURIComponent(addr)}${want ? '&want=' + want : ''}`);
      $('#dtitle').innerHTML = `${esc(w.addr)} <span class="muted">${esc(clean(w.name))}</span> ${typeof w.value === 'number' && (w.value === 0 || w.value === 1) ? val(w.value) : `<span class="badge">${w.value ?? '?'}</span>`}`;
      $('#dmeta').innerHTML = `${esc(clean(w.comment))}${w.hw ? `<div>📍 ${esc(clean(w.hw))}</div>` : ''}${w.timer_type ? `<div>⏱ ${w.timer_type} timer, preset ${esc(w.preset || '?')}, remaining ${w.timer_ms ?? '?'} ms</div>` : ''}`;
      if (!w.writers.length) { $('#dbody').innerHTML = `<div class="warnbox">No logic writes this signal. ${esc(w.note || '')}</div>${w.read_by.length ? `<p>It is used in ${w.read_by.length} places – see Cross reference.</p>` : ''}`; return; }
      const deadNote = w.dead_writers && w.dead_writers.length ? `<div class="small muted">Also written in blocks that are never called (not executed, ignored): ${w.dead_writers.map(d => `<a href="#" onclick="return showCode('${d.block}',${d.net})">${d.block} NW${d.net}</a>`).join(', ')}</div>` : '';
      $('#dbody').innerHTML = deadNote + `<p class="muted small">Current value ${w.value ?? '?'}; showing what is needed for it to become <b>${w.want ?? '?'}</b>. Red = condition that blocks it. Click any address to go one level deeper.</p>` + w.writers.map(x => writerHtml(x, w.want)).join('');
    } else if (tab === 'trace') {
      $('#dbody').innerHTML = '<div class="empty">Tracing…</div>';
      const t = await api(`/api/trace?addr=${encodeURIComponent(addr)}${want ? '&want=' + want : ''}`);
      let h = `<p>To make <b>${esc(t.addr)}</b> = ${t.want} (now ${t.value ?? '?'}), the logic chain is blocked by:</p>`;
      h += t.root_causes.length ? `<h3>Root causes (end of the chain)</h3>${rootCauses(t.root_causes)}` : '<div class="okbox">Nothing blocks it – the condition is fulfilled (or depends only on unknown/pulse signals).</div>';
      if (t.chain.length) h += `<h3>Chain</h3><ol class="chain small">${t.chain.map(c => `<li>${addrLink(c.addr)} ${esc(clean(c.name || ''))} – ${c.kind === 'R' ? 'RESET is active' : c.kind + ' blocked'} in <a href="#" onclick="return showCode('${c.block}',${c.net})">${c.block} NW${c.net}</a>${c.blockers ? ': ' + c.blockers.map(b => b.addr ? `${addrLink(b.addr)}=${b.v ?? '?'}` : esc(b.desc)).join(', ') : ''}</li>`).join('')}</ol>`;
      $('#dbody').innerHTML = h;
    } else if (tab === 'xref') {
      const t = await api(`/api/tag?addr=${encodeURIComponent(addr)}`);
      const lst = arr => arr.length ? `<table>${arr.map(r => `<tr><td><a href="#" onclick="return showCode('${r.block}',${r.net})">${r.block} NW${r.net}</a></td><td class="small">${esc(clean(r.title))}</td><td class="small muted">line ${r.line}</td></tr>`).join('')}</table>` : '<div class="muted">none</div>';
      $('#dbody').innerHTML = `<div class="grid g2"><div><h3>Written in</h3>${lst(t.written_by)}</div><div><h3>Read in</h3>${lst(t.read_by)}</div></div>`;
    } else if (tab === 'hist') {
      const ev = await api(`/api/events?addr=${encodeURIComponent(addr)}&from=${Date.now() / 1000 - 86400}`);
      $('#dbody').innerHTML = ev.length ? `<div class="tbl-wrap"><table>${ev.map(e => `<tr><td class="small mono">${fmtT(e.ts)}</td><td>${val(e.v)}</td></tr>`).join('')}</table></div>` : '<div class="empty">No change in the last 24 h.</div>';
    }
  };
  document.querySelectorAll('#dtabs a').forEach(a => a.onclick = () => { document.querySelectorAll('#dtabs a').forEach(x => x.classList.remove('active')); a.classList.add('active'); tab = a.dataset.t; show(); });
  $('#dtrace').onclick = () => { document.querySelectorAll('#dtabs a').forEach(x => x.classList.toggle('active', x.dataset.t === 'trace')); tab = 'trace'; show(); };
  $('#dwant').onchange = show;
  every(() => { if (tab === 'why' && $('#modal').classList.contains('hidden')) show(); }, 3000);
}

function writerHtml(x, want) {
  const kindTxt = {'=': 'assigned (=)', 'S': 'SET (S)', 'R': 'RESET (R)', 'CALL_OUT': `output “${esc(x.param)}” of block call ${esc(clean(x.callee))}`, 'T': 'value transfer (T)', 'SE': 'on-delay timer', 'SA': 'off-delay timer', 'SV': 'pulse timer', 'SI': 'pulse timer', 'SS': 'retentive on-delay timer'}[x.kind] || x.kind;
  let h = `<div class="writer"><h4>${kindTxt} · <a href="#" onclick="return showCode('${x.block}',${x.net})">${x.block} ${esc(clean(x.block_name))} NW${x.net}</a> <span class="muted small">${esc(clean(x.title))}</span></h4>`;
  if (x.guard) h += `<div class="small">Only executed when: <span class="badge ${x.guard_v === 0 ? 'red' : 'green'}">${x.guard_v === 0 ? 'jump active – NOT executed now' : 'executed'}</span></div>${tree(x.guard, 1)}`;
  if (x.preset) h += `<div class="small">Preset ${esc(x.preset)}</div>`;
  const wantFor = k => (k === 'S' || k === 'R') ? 1 : want;
  if (x.tree) h += `<div class="small muted">Condition (${x.kind === 'R' ? 'resets when TRUE' : x.kind === 'S' ? 'sets when TRUE' : 'result'} = ${x.v ?? '?'})</div>${tree(x.tree, wantFor(x.kind))}${blockers(x.blockers)}`;
  if (x.subs) x.subs.forEach(s => { h += `<div class="small muted">Inside the block: ${s.kind} with result ${s.v ?? '?'}</div>${tree(s.tree, wantFor(s.kind))}${blockers(s.blockers)}`; });
  if (x.src) h += `<div class="small">value from: <span class="mono">${esc(x.src)}</span></div>`;
  return h + '</div>';
}
function blockers(b) {
  if (!b || !b.length) return '';
  return `<div class="small" style="margin-top:6px"><b>Blocking:</b><ul class="blockers">${b.map(x => x.addr ? `<li>${addrLink(x.addr)} = ${val(x.v)} needs ${val(x.want)} <span class="muted">${esc(clean(x.comment || x.name))}</span> <span class="small muted">· ${esc(x.origin || '')}</span></li>` : `<li>${esc(x.desc)}${x.cmp ? ` (now ${x.lv ?? '?'} vs ${x.rv ?? '?'})` : ''}</li>`).join('')}</ul></div>`;
}
function tree(n, want) {
  if (!n) return '';
  const ok = want === undefined || want === null || n.v === want;
  if (n.t === 'bit' || n.t === 'val') {
    const tm = n.timer_type ? ` <span class="small muted">⏱${n.timer_type} ${esc(n.preset || '')} rem ${n.timer_ms ?? '?'}ms</span>` : '';
    return `<div class="lt"><span class="leaf${ok ? '' : ' block'}">${val(n.v)} ${addrLink(n.addr)} <span class="cm" title="${esc(clean(n.comment))}">${esc(clean(n.name))}${n.comment ? ' · ' + esc(clean(n.comment)) : ''}</span>${tm}</span></div>`;
  }
  if (n.t === 'not') return `<div class="lt"><span class="op ${ok ? 'ok' : 'bad'}">NOT</span><div class="node">${tree(n.c[0], want == null ? null : 1 - want)}</div></div>`;
  if (n.t === 'and' || n.t === 'or' || n.t === 'xor') {
    const lab = n.t === 'and' ? 'ALL of' : n.t === 'or' ? 'ANY of' : 'XOR';
    return `<div class="lt"><span class="op ${ok ? 'ok' : 'bad'}">${lab} ${val(n.v)}</span><div class="node">${n.c.map(c => tree(c, n.t === 'xor' ? null : want)).join('')}</div></div>`;
  }
  if (n.t === 'cmp') return `<div class="lt"><span class="leaf${ok ? '' : ' block'}">${val(n.v)} <span class="mono">${esc(n.l)} ${esc(n.op)} ${esc(n.r)}</span> <span class="muted small">(${n.lv ?? '?'} vs ${n.rv ?? '?'})</span></span></div>`;
  if (n.t === 'edge') return `<div class="lt"><span class="op">EDGE ${n.dir === 'P' ? 'rising' : 'falling'} (one-scan pulse)</span><div class="node">${tree(n.c[0], want)}</div></div>`;
  if (n.t === 'const') return `<div class="lt"><span class="leaf${ok ? '' : ' block'}">${val(n.v)} constant</span></div>`;
  return `<div class="lt"><span class="leaf">${val(null)} <span class="muted small">${esc(n.txt || n.t)} (not observable)</span></span></div>`;
}
window.showCode = async (block, net) => {
  const c = await api(`/api/code?block=${encodeURIComponent(block)}&net=${net}`);
  const vm = {}; c.values.forEach(v => vm[v.addr] = v);
  const lines = c.lines.map((l, i) => `<span class="ln">${c.first_line + i}</span>${esc(clean(l))}`).join('\n');
  openModal(`<h2>${esc(c.block)} ${esc(clean(c.block_name))} – network ${c.net}</h2><div class="muted">${esc(clean(c.title))}</div><div class="code">${lines}</div>
  <h3>Live operand values</h3><table>${c.values.map(v => `<tr><td>${addrLink(v.addr)}</td><td>${typeof v.v === 'number' && v.v <= 1 && v.v >= 0 ? val(v.v) : esc(v.v ?? '?')}</td><td class="small">${esc(clean(v.name))}</td><td class="small muted">${esc(clean(v.comment))}</td></tr>`).join('')}</table>`);
  return false;
};
async function stuckFinder() {
  $('#dpanel').innerHTML = '<div class="empty">Looking for sequence steps that have been active for a long time…</div>';
  const rows = await api('/api/stuck?min_s=20');
  $('#dpanel').innerHTML = `<div class="card"><h2>Where is the machine waiting?</h2><p class="muted small">Sequence memories (bits that the program SETs and RESETs) currently ON, oldest first, with what their RESET (= next step) is waiting for.</p>
  ${rows.length ? rows.map(r => `<div class="writer"><h4>${addrLink(r.addr)} ${esc(clean(r.name))} <span class="muted small">active ${fmtDur(Date.now() / 1000 - r.since)} · ${r.blocks.join(', ')}</span></h4><div class="small muted">${esc(clean(r.comment))}</div>
  ${r.waiting_for.map(w => `<div class="small">Next step in <a href="#" onclick="return showCode('${w.block}',${w.net})">${w.block} NW${w.net}</a> waits for: ${w.blockers.map(b => b.addr ? `${addrLink(b.addr)}=${b.v ?? '?'}→${b.want} <span class="muted">${esc(clean(b.comment || b.name))}</span>` : esc(b.desc)).join(' · ') || '<i>nothing visible</i>'}</div>`).join('')}</div>`).join('') : '<div class="empty">No long-active sequence steps.</div>'}</div>`;
}

/* ------------------------------------------------------------------ watch & force */
let WATCH = JSON.parse(localStorage.getItem('watch') || '["M101.2","Q20.0","DB8.DBD6"]');
window.addWatch = a => { if (!WATCH.includes(a)) WATCH.push(a); localStorage.setItem('watch', JSON.stringify(WATCH)); location.hash = '#/watch'; };
routes.watch = async () => {
  $('#view').innerHTML = `<h1>Watch &amp; Force</h1>
  <div class="warnbox">⚠ Writing and forcing act on a running machine with robots. Make sure the area is safe, people are clear and you know the consequence. Every action is logged with your name. Engineer PIN required.</div>
  <div class="grid g2"><div class="card"><h2>Watch table</h2><div class="toolbar"><input id="wa" placeholder="address e.g. MW216, DB8.DBD6, I31.6"><button id="wadd">Add</button></div><div id="wt"></div></div>
  <div class="card"><h2>Force inputs / outputs</h2><div id="fstat" class="small"></div><div class="toolbar"><input id="fa" placeholder="I31.6 or Q30.1"><select id="fv"><option value="1">TRUE</option><option value="0">FALSE</option></select><input id="fm" type="number" value="5" style="width:70px"> min<button class="danger" id="fgo">Force</button><button id="frel">Release ALL</button></div><div id="flist"></div>
  <h3>Held memories (cyclic write)</h3><div id="hlist" class="small"></div><h3>CPU force table (forces set with STEP 7)</h3><div id="cpuf" class="small"></div></div></div>
  <div class="card" style="margin-top:14px"><h2>Audit log</h2><div id="audit" class="tbl-wrap" style="max-height:300px"></div></div>`;
  const draw = async () => {
    if (!WATCH.length) { $('#wt').innerHTML = '<div class="empty">Empty</div>'; return; }
    const rows = await api('/api/watch?addrs=' + WATCH.map(encodeURIComponent).join(','));
    $('#wt').innerHTML = `<table><tr><th>Address</th><th>Value</th><th>Description</th><th>Modify</th><th></th></tr>${rows.map((r, i) => `<tr><td>${addrLink(r.addr)}</td><td>${r.error ? r.error : (typeof r.v === 'number' && (r.v === 0 || r.v === 1) && /\.\d$/.test(r.addr) ? val(r.v) : `<b>${r.v ?? '?'}</b>`)}${r.held ? ' <span class="badge amber">held</span>' : ''}${r.forced ? ' <span class="badge red">forced</span>' : ''}</td><td class="small">${esc(clean(r.comment || r.name))}</td>
      <td><input id="wv${i}" style="width:80px"> <button class="small" onclick="wWrite('${r.addr}',${i},'once')">Write</button> <button class="small" onclick="wWrite('${r.addr}',${i},'hold')">Hold 5 min</button>${r.held ? ` <button class="small" onclick="wWrite('${r.addr}',${i},'release')">Release</button>` : ''}</td><td><a href="#" onclick="return wDel(${i})">✕</a></td></tr>`).join('')}</table>`;
  };
  const fdraw = async () => {
    const f = await api('/api/force');
    $('#fstat').innerHTML = f.installed ? `<div class="okbox">Force block DB900/FC900/FC901 detected in the PLC. Forcing active in PLC: ${f.active_in_plc ? '<b>YES</b>' : 'no'}. Forces are released automatically when they expire or if this server stops (PLC watchdog).</div>`
      : `<div class="warnbox">The force block is not installed. Real forcing of I/Q is not possible over S7 communication alone on an S7-300 (the CPU overwrites the process images every scan). Install <b>plc_addon/BRICKMON_FORCE.AWL</b> (see the guide), or use STEP 7 force. Memory bits and DB values can still be written in the watch table. <button class="small" onclick="api('/api/force?detect=1').then(()=>route())">Check again</button></div>`;
    $('#flist').innerHTML = f.forces.length ? `<table>${f.forces.map(x => `<tr><td>${addrLink(x.addr)}</td><td>${val(x.value)}</td><td>${fmtDur(x.remaining_s)} left</td><td class="small">${esc(x.user)}</td><td><button class="small" onclick="fRel('${x.addr}')">Release</button></td></tr>`).join('')}</table>` : '<div class="muted small">No active forces.</div>';
    const cf = f.cpu_force_table || []; $('#cpuf').innerHTML = cf.length ? `<div class="errbox">${cf.length} forces active in the CPU: ${esc(JSON.stringify(cf))}</div>` : 'none';
    const hl = await api('/api/holds'); $('#hlist').innerHTML = hl.length ? hl.map(x => `${x.addr} = ${x.value} (${fmtDur(x.remaining_s)} left, ${esc(x.user)})`).join('<br>') : 'none';
    const au = await api('/api/audit'); $('#audit').innerHTML = `<table>${au.map(a => `<tr><td class="small">${fmtT(a.ts)}</td><td>${esc(a.user)}</td><td>${esc(a.action)}</td><td>${esc(a.addr)}</td><td>${esc(a.value)}</td><td class="small muted">${esc(a.note)}</td></tr>`).join('')}</table>`;
  };
  window.wDel = i => { WATCH.splice(i, 1); localStorage.setItem('watch', JSON.stringify(WATCH)); draw(); return false; };
  window.wWrite = async (a, i, mode) => { const v = $('#wv' + i)?.value; if (mode !== 'release' && v === '') return alert('Enter a value'); if (mode !== 'release' && !confirm(`${mode === 'hold' ? 'HOLD' : 'WRITE'} ${a} := ${v} on the running PLC?`)) return; try { const r = await post('/api/write', {addr: a, value: v || 0, mode, minutes: 5}); if (r.warning) alert(r.warning); draw(); fdraw(); } catch (e) { alert(e.message); } };
  window.fRel = async a => { try { await post('/api/force', {addr: a, release: true}); fdraw(); } catch (e) { alert(e.message); } };
  $('#wadd').onclick = () => { const v = $('#wa').value.trim(); if (v) { WATCH.push(v); localStorage.setItem('watch', JSON.stringify(WATCH)); $('#wa').value = ''; draw(); } };
  $('#fgo').onclick = async () => { const a = $('#fa').value.trim(); if (!confirm(`FORCE ${a} = ${$('#fv').value} for ${$('#fm').value} min on the running machine?`)) return; try { await post('/api/force', {addr: a, value: Number($('#fv').value), minutes: Number($('#fm').value)}); fdraw(); } catch (e) { alert(e.message); } };
  $('#frel').onclick = async () => { try { await post('/api/force', {addr: '*', release: true}); fdraw(); } catch (e) { alert(e.message); } };
  every(draw, 1000); every(fdraw, 4000);
};

/* ------------------------------------------------------------------ network */
routes.network = async () => {
  $('#view').innerHTML = `<h1>Network &amp; PLC</h1><div class="grid g2"><div class="card"><h2>PROFIBUS DP <span class="muted small" id="baud"></span></h2><div id="dp" class="grid g4"></div></div>
  <div class="card"><h2>CPU</h2><div id="cpu"></div><h3>PROFINET devices</h3><div id="pn"></div><h3>Slaves named in the symbol table but not in the hardware config</h3><div id="symonly" class="small"></div><div id="mpi" class="small"></div>
  <h3>CPU diagnostic buffer</h3><button id="diag">Read diagnostic buffer</button><div id="diagr" class="small"></div></div></div>`;
  every(async () => {
    const n = await api('/api/network');
    $('#baud').textContent = n.baud || '';
    $('#dp').innerHTML = n.profibus.map(s => { const st = s.missing ? 'FAULT' : s.error ? 'MANUAL' : s.missing === null ? 'UNKNOWN' : 'RUN';
      return `<div class="tile st-${st}" style="min-height:64px"><div class="t">DP ${s.dp} · ${esc(clean(s.name))}</div><div class="since">${s.missing ? 'MISSING' : s.error ? 'diagnostic error' : 'ok'} · ${esc(s.order_no)}</div></div>`; }).join('');
    $('#cpu').innerHTML = `State <b>${n.cpu}</b> · scan ${n.scan.last ?? '–'} ms (min ${n.scan.min ?? '–'} / max ${n.scan.max ?? '–'})<br>${Object.entries(n.ob_faults).map(([k, v]) => `${k}: ${val(v)}`).join(' &nbsp; ')}`;
    $('#pn').innerHTML = (n.cpu_ip ? `<div class="small">IO controller (CPU) <span class="mono">${esc(n.cpu_ip)}</span></div>` : '') +
      `<table>${n.profinet.map(d => `<tr><td>${d.lost === undefined ? '' : `<span class="sev sev-${d.lost ? 'critical' : 'info'}"></span>${d.lost ? 'NO SIGNAL' : 'ok'}`}</td><td>${esc(d.name)}</td><td class="mono">${esc(d.ip || '')}</td><td class="small mono">${esc(d.io || '')}</td><td class="small muted">${esc(d.order_no || '')}</td></tr>`).join('')}</table>`;
    $('#symonly').innerHTML = n.symbol_only.map(s => `DP ${s.dp}: ${esc(clean(s.symbol_comment))}`).join('<br>') || 'none';
    $('#mpi').innerHTML = (n.mpi || []).length ? '<h3>MPI partner PLCs</h3>' + n.mpi.map(p => `${esc(p.name)}: receive ${addrLink(p.rx)} · send ${addrLink(p.tx)} · life bit ${addrLink(p.life)}${p.watchdog ? ' · watchdog ' + addrLink(p.watchdog) : ''}`).join('<br>') : '';
  }, 3000);
  $('#diag').onclick = async () => { const d = await api('/api/plc/diag'); $('#diagr').innerHTML = `<pre style="white-space:pre-wrap">${esc(JSON.stringify(d.diag_buffer, null, 1)).slice(0, 8000)}</pre>`; };
};

/* ------------------------------------------------------------------ system */
routes.system = async () => {
  const [m, c, n] = await Promise.all([api('/api/model'), api('/api/config'), api('/api/notify/log')]);
  api('/api/diag/dbsize').then(d => { const el = $('#dbsize'); if (!el) return;
    const tb = Object.entries(d.tables_mb || {}).map(([k, v]) => `${esc(k)} ${v} MB`).join(' · ');
    el.innerHTML = `<div><b class="notr">${d.mb} MB</b> on disk (${d.free_mb} MB free inside, given back little by little) · <span class="notr">${tb}</span></div>
      <div style="margin-top:4px"><span>Bit changes written in the last 24 h</span>: <b class="notr">${(d.events_per_day || 0).toLocaleString()}</b> · <span>kept</span> <span class="notr">${d.events_days}</span> <span>days</span>${(d.event_skip || []).length ? ` · <span>left out</span>: <span class="mono notr">${esc(d.event_skip.join(', '))}</span>` : ''}</div>
      ${(d.top || []).length ? `<table style="margin-top:6px"><tr><th>Signal</th><th>Name</th><th class="num">Changes / 24 h</th><th class="num">% of all</th></tr>${d.top.map(r =>
        `<tr><td class="mono notr">${esc(r.addr)}</td><td class="notr">${esc(r.name || '')}</td><td class="num">${r.per_day.toLocaleString()}</td><td class="num">${r.pct}</td></tr>`).join('')}</table>
      <div class="small muted" style="margin-top:4px">To keep a chatty signal out of the event log (it stays in the flight recorder), add it to <span class="mono notr">[machines.logging] event_skip</span> in config.toml, e.g. <span class="mono notr">event_skip = ["M500-M599", "I3.0"]</span>.</div>` : ''}`; }).catch(() => {});
  api('/api/diag/slow').then(L => { const el = $('#slowreq'); if (!el) return;
    el.innerHTML = L.length ? `<table><tr><th>Time</th><th class="num">Seconds</th><th class="num">kB</th><th>Request</th></tr>${L.slice(0, 40).map(r =>
      `<tr><td>${fmtT(r.ts)}</td><td class="num">${r.s}</td><td class="num">${r.kb}</td><td class="mono">${esc(r.path)}</td></tr>`).join('')}</table>` : 'None – every request answered in less than 1 s.'; }).catch(() => {});
  api('/api/notify/pending').then(p => { const el = $('#obpend'); if (!el) return;
    const t = p.telegram || {}; const chats = (t.chat_ids || []).map(String);
    let h = p.pending ? `<span class="badge amber">${p.pending} waiting to be sent</span> since ${fmtT(p.oldest)} – they go out by themselves when the connection works.` : 'Outbox empty – everything sent.';
    if (p.last_error) h += `<div class="warnbox" style="margin-top:6px">Last error (${esc(p.last_error.channel)}, ${p.last_error.tries} tries): <b>${esc(p.last_error.error)}</b></div>`;
    h += `<div>Telegram: ${t.token_set ? `bot ${esc(t.bot_id)}` : '<b>no bot token</b>'} → chat ${chats.length ? esc(chats.join(', ')) : '<b>no chat id</b>'}${chats.includes(t.bot_id) ? ' <b class="bad">– this is the bot itself, put YOUR chat id</b>' : ''}${p.enabled === false ? ' · <b>notifications disabled ([notify] enabled = false)</b>' : ''}</div>`;
    el.innerHTML = h; }).catch(() => {});
  $('#view').innerHTML = `<h1>System</h1><div class="grid g2"><div class="card"><h2>Connection</h2><div id="sys"></div><button id="ntest">Send test notification</button></div>
  <div class="card"><h2>Program model</h2><p>Built from <b>${esc(m.source.awl)}</b> (${m.source.awl_lines} lines), <b>${esc(m.source.sdf)}</b>, ${m.source.cfg ? `<b>${esc(m.source.cfg)}</b>` : '<span class="bad">no hardware configuration</span>'}.</p>
  <p>${m.counts.alarms} PLC alarms with conditions · ${m.counts.drives} drives · ${m.counts.cylinders} supervised cylinders · ${m.counts.timers} timers · ${m.counts.io} named I/O · ${m.blocks.length} logic blocks.</p>
  <p>Shifts: ${esc(m.shifts.source)}</p>${m.source.greek_lost ? `<div class="warnbox">${m.source.greek_lost} characters were lost in the export (Greek text). ${Object.keys(m.ambiguous).length} symbol names became identical; these are resolved to their first address. Re-export zipped and rebuild the model to fix.</div>` : ''}
  <p class="small muted">${esc(m.scan_time.note || '')}<br>${esc(m.energy ? m.energy.note : 'No energy meter in this program.')}</p></div></div>
  <div class="card" style="margin-top:14px"><h2>Program analysis findings – ${esc(m.machine.name || '')}</h2><p class="small muted">${esc(m.machine.description || '')}</p>
  <table>${(m.findings || []).map(f => `<tr><td><span class="sev sev-${f.sev === 'info' ? 'info' : f.sev}"></span>${esc(f.sev)}</td><td><b>${esc(clean(f.title))}</b><div class="small">${esc(clean(f.detail))}</div></td></tr>`).join('') || '<tr><td>none</td></tr>'}</table></div>
  ${(m.changes || []).length ? `<div class="card" style="margin-top:14px"><h2>Program changes since the previous version</h2>
  ${m.changes.map(c => `<details><summary><b>${esc(c.what)}</b> (${c.items.length})</summary><ul class="small">${c.items.map(x => `<li>${esc(clean(x))}</li>`).join('')}</ul></details>`).join('')}</div>` : ''}
  <div class="card" style="margin-top:14px"><h2>Slow pages (more than 1 s, all machines, since BrickMon started)</h2><div id="slowreq" class="small muted">…</div></div>
  <div class="card" style="margin-top:14px"><h2>Database size (this machine)</h2><div id="dbsize" class="small muted">…</div></div>
  <div class="card" style="margin-top:14px"><h2>Telegram messages</h2><div id="tgset" class="small muted">…</div></div>
  <div class="card" style="margin-top:14px"><h2>Database and diagnostic export</h2><div id="dbsize" class="small muted">…</div><div id="dbtop"></div>
    <div class="flex" style="margin-top:8px;gap:8px;align-items:center">Last <input id="dgdays" type="number" min="1" max="31" value="3" style="width:60px"> days
    <a class="btn" id="dglink" href="#">Download diagnostic export (.zip)</a></div>
    <div class="small muted" style="margin-top:6px">A small file with only the production signals (pillars, pushes, wagons, counters, shift snapshots) – send this instead of the whole database.</div></div>
  <div class="card" style="margin-top:14px" id="wacard"></div>
  <div class="grid g2" style="margin-top:14px"><div class="card"><h2>Notifications sent</h2><div id="obpend" class="small muted"></div><div class="tbl-wrap" style="max-height:300px"><table>${n.map(x => `<tr><td class="small">${fmtT(x.ts)}</td><td>${esc(x.kind)}</td><td>${esc(clean(x.title))}</td><td class="small">${esc((x.channels || []).join(','))}</td></tr>`).join('')}</table></div></div>
  <div class="card"><h2>Configuration (read-only, edit config.toml)</h2><pre class="small" style="max-height:360px;overflow:auto">${esc(JSON.stringify(c, null, 2))}</pre></div></div>`;
  const dg = () => { $('#dglink').href = `${BASE}/api/diag/export?days=${encodeURIComponent($('#dgdays').value || 3)}`; };
  $('#dgdays').oninput = dg; dg();
  const tgDraw = j => {
    $('#tgset').innerHTML = `<table>${j.categories.map(c => `<tr><td><label style="cursor:pointer"><input type="checkbox" data-tg="${c.key}" ${c.enabled ? 'checked' : ''}> ${esc(c.label)}</label></td><td class="small muted">${c.enabled === c.default ? '' : 'changed'}</td></tr>`).join('')}</table>
      <div class="small muted" style="margin-top:6px">Applies to every machine. Changing it needs the maintenance PIN and is written to the audit log. E-mail is not affected.</div>`;
    $('#tgset').querySelectorAll('input[data-tg]').forEach(cb => cb.onchange = async () => {
      try { tgDraw(await post('/api/notify/telegram-settings', {[cb.dataset.tg]: cb.checked})); }
      catch (e) { cb.checked = !cb.checked; alert(e.message + (/PIN/.test(e.message) ? ' – sign in with the PIN button (top right).' : '')); }
    });
  };
  api('/api/notify/telegram-settings').then(tgDraw).catch(() => {});
  api('/api/db/top?hours=24').then(t => {
    const row = r => `<tr><td>${esc(r.addr)}</td><td class="small">${esc(r.name || '')}</td><td class="num">${r.rows.toLocaleString()}</td><td class="num">${r.per_min}</td></tr>`;
    $('#dbtop').innerHTML = `<details style="margin-top:8px"><summary class="small">Which signals fill it (last 24 h)</summary><div class="grid g2"><div><b class="small">Bit changes</b><table><tr><th>Signal</th><th></th><th class="num">Rows</th><th class="num">/min</th></tr>${t.events.map(row).join('')}</table></div><div><b class="small">Analog trend</b><table><tr><th>Value</th><th></th><th class="num">Rows</th><th class="num">/min</th></tr>${t.trend.map(row).join('')}</table></div></div><div class="small muted">A bit changing more than 30 times a minute is a flashing lamp or a clock pulse: it is no longer written (logging.noisy_toggles_per_min). compact_db.bat also removes the ones already stored.</div></details>`;
  }).catch(() => {});
  api('/api/db/size').then(d => {
    const t = d.tables || {};
    $('#dbsize').innerHTML = `This machine's database: <b>${d.mb} MB</b>${d.free_mb ? ` (${d.free_mb} MB free inside, given back to the disk bit by bit)` : ''} · bit changes ${(t.events || 0).toLocaleString()} rows · trend ${(t.trend || 0).toLocaleString()} rows${d.auto_vacuum === 2 ? '' : ' · <b>old file format: run compact_db.bat once with BrickMon stopped to shrink it</b>'}`;
  }).catch(() => {});
  $('#ntest').onclick = async () => { try { await post('/api/notify/test'); alert('Sent (check the log).'); } catch (e) { alert(e.message); } };
  const waLoad = async () => {
    const w = await api('/api/whatsapp/status');
    if (w.locked) { $('#wacard').innerHTML = `<h2>WhatsApp (all machines)</h2><div class="small muted">${w.enabled ? 'Switched on.' : 'Not configured.'} Sign in with the maintenance PIN to see recipients and the message log.</div>`; return; }
    if (!w.switched_on) { $('#wacard').innerHTML = `<h2>WhatsApp (all machines)</h2><div class="small muted">Not configured – see the <b>[whatsapp]</b> section of config.toml (Kapso API key, phone number ID, recipients).</div>`; return; }
    $('#wacard').innerHTML = `<h2>WhatsApp (all machines) <span class="pill ${w.enabled ? 'ok' : 'bad'}">${w.enabled ? 'ON' : 'incomplete config'}</span></h2>
      ${w.last_send_error ? `<div class="warnbox">Last send error: ${esc(w.last_send_error)}</div>` : ''}${w.last_poll_error ? `<div class="warnbox">Reading incoming messages failed: ${esc(w.last_poll_error)}</div>` : ''}
      <table><tr><th>Person</th><th>Receives</th><th>Machines</th><th>Free 24 h window</th><th></th></tr>${w.recipients.map(r => `<tr><td>${esc(r.name)} <span class="small muted">${esc(r.phone)}</span></td><td class="small">${esc(r.alerts.join(', '))}</td><td class="small">${esc(r.machines.join(', '))}</td>
      <td class="small">${r.window_open ? `🟢 open until ${fmtT(r.window_until)}` : '⚪ closed – template (paid) until they write'}${r.muted_until ? ` · 🔕 muted until ${fmtTime(r.muted_until)}` : ''}</td><td></td></tr>`).join('')}</table>
      <div class="flex" style="margin-top:8px"><button id="watest">Send test message to everyone</button><span class="small muted">Templates: alert <b>${esc(w.templates.alert.name || '–')}</b>, report <b>${esc(w.templates.report.name || '–')}</b></span></div>
      <h3>Last messages</h3><div class="tbl-wrap" style="max-height:260px"><table>${w.recent.map(x => `<tr><td class="small">${fmtT(x.ts)}</td><td>${x.direction === 'in' ? '⬅' : '➡'} ${esc(x.name || '')}</td><td class="small">${esc(x.kind)} · ${esc(x.mode)}</td><td class="small">${esc(x.text)}</td><td class="small ${x.status === 'error' ? 'bad' : ''}">${esc(x.status)}${x.error ? ': ' + esc(x.error) : ''}</td></tr>`).join('') || '<tr><td class="muted">none yet</td></tr>'}</table></div>`;
    $('#watest').onclick = async () => { try { const r = await post('/api/whatsapp/test'); alert(`Queued for ${r.queued} person(s).`); waLoad(); } catch (e) { alert(e.message); } };
  };
  waLoad().catch(() => {});
  every(() => { $('#sys').innerHTML = `<table>${[['PLC', STATUS.plc_ip], ['Connected', STATUS.connected], ['CPU', STATUS.cpu], ['Poll cycle', STATUS.poll_ms + ' ms'], ['Cycles', STATUS.cycles], ['Read requests', STATUS.stats?.reads], ['Errors', STATUS.stats?.errors], ['Reconnects', STATUS.stats?.reconnects], ['Last error', STATUS.plc_error || '–'], ['Areas refused by the CPU', STATUS.refused ? `${STATUS.refused.n} / ${STATUS.refused.of}${STATUS.refused.n ? ': ' + STATUS.refused.areas.join(', ') : ''}` : '–'], ['Read plan (bytes)', JSON.stringify(STATUS.read_plan)], ['Force block', STATUS.force_installed ? 'installed' : 'not installed'], ['Energy meter', STATUS.energy_valid ? 'valid' : 'not plausible']].map(r => `<tr><td>${r[0]}</td><td class="small">${esc(r[1])}</td></tr>`).join('')}</table>`; }, 2000);
};

/* ------------------------------------------------------------------ plant (all machines) */
window.shareProd = async (which) => {
  const d = await api(`/api/share/production?which=${which}`);
  openModal(`<h2>Production – ${esc(d.label)}</h2><p class="small muted">Check the text, then open WhatsApp and choose your production group (on a PC this opens WhatsApp Desktop or WhatsApp Web).</p>
    <textarea id="sharetxt" rows="16" style="width:100%;font-family:inherit">${esc(d.text)}</textarea>
    <div class="flex" style="margin-top:8px"><a class="primary" id="sharego" target="_blank" style="background:#25d366;color:#fff;padding:7px 14px;border-radius:6px;text-decoration:none;font-weight:600" href="${esc(d.url)}">Open WhatsApp</a>
    <button id="sharecp">Copy text</button><button onclick="closeModal()">Close</button></div>`);
  const upd = () => { $('#sharego').href = 'https://wa.me/?text=' + encodeURIComponent($('#sharetxt').value); };
  $('#sharetxt').oninput = upd;
  $('#sharecp').onclick = async () => { try { await navigator.clipboard.writeText($('#sharetxt').value); $('#sharecp').textContent = 'Copied ✓'; } catch (e) { $('#sharetxt').select(); document.execCommand('copy'); $('#sharecp').textContent = 'Copied ✓'; } };
};
routes.plant = async () => {
  $('#view').innerHTML = `<h1>Plant overview <span class="muted small">all machines</span></h1>
  <div class="toolbar"><span class="small muted">Production group on WhatsApp:</span><button onclick="shareProd('previous')">📤 Share last shift</button><button onclick="shareProd('current')">📤 Share this shift so far</button></div>
  <div id="plant" class="grid g2"></div>`;
  every(async () => {
    const p = await api('/api/plant');
    const gs = [...new Set(p.map(x => x.group || x.id))];
    $('#plant').innerHTML = gs.map(g => { const xs = p.filter(x => (x.group || x.id) === g);
      return `<div style="grid-column:1/-1"><h2 style="margin:10px 0 0">${esc(g)}${xs.length > 1 ? ` <span class="muted small">${xs.length} PLCs</span>` : ''}</h2></div>` + xs.map(x => `<div class="card"><h2><a href="?m=${encodeURIComponent(x.id)}#/overview">${esc(x.name)}</a>
      <span class="right pill ${!x.connected ? 'bad' : x.cpu === 'STOP' ? 'bad' : 'ok'}">${!x.connected ? 'OFFLINE' : 'CPU ' + esc(x.cpu)}</span></h2>
      <div class="small muted">${esc(x.description || '')}</div>
      <div class="grid g4" style="margin-top:8px">${x.kpis.map(k => `<div class="card kpi"><div class="l">${esc(k.label)}</div><div class="v">${k.value}</div>${k.sub ? `<div class="s">${esc(k.sub)}</div>` : ''}</div>`).join('')}
        <div class="card kpi"><div class="l">Active alarms</div><div class="v">${x.alarms}</div><div class="s">${x.critical} critical</div></div></div>
      <div class="grid g4" style="margin-top:8px">${x.groups.map(g => `<div class="tile st-${g.state}" style="min-height:56px"><div class="t">G${g.n} · ${esc(g.area)}</div><div class="st" style="font-size:14px">${g.state}</div></div>`).join('')}</div>
      ${pillarNow(x.pillar, true)}
      ${x.top ? `<div class="small" style="margin-top:8px"><span class="sev sev-${x.top.severity}"></span>${esc(clean(x.top.text))} <span class="muted">· ${fmtDur(Date.now() / 1000 - x.top.start)}</span></div>` : ''}</div>`).join(''); }).join('');
  }, 3000);
};

/* ------------------------------------------------------------------ boot */
async function boot() {
  try { i18nLoad(await api('/api/i18n')); trNode(document.body); document.title = tr(document.title); } catch (e) { /* stays English */ }
  try { MACHINES = await api('/api/machines'); } catch (e) { MACHINES = []; }
  if (MACHINES.length) {
    if (!MACHINES.find(m => m.id === MID)) MID = MACHINES[0].id;
    BASE = '/m/' + encodeURIComponent(MID);
    localStorage.setItem('bm_machine', MID);
    const sel = $('#machine');
    const groups = [...new Set(MACHINES.map(m => m.group || m.id))];
    sel.innerHTML = groups.map(g => {
      const ms = MACHINES.filter(m => (m.group || m.id) === g);
      const opts = ms.map(m => `<option value="${esc(m.id)}" ${m.id === MID ? 'selected' : ''}>${esc(m.name)}</option>`).join('');
      return ms.length > 1 ? `<optgroup label="${esc(g)}">${opts}</optgroup>` : opts;
    }).join('');
    sel.classList.toggle('hidden', MACHINES.length < 2);
    $('#navplant').classList.toggle('hidden', MACHINES.length < 2);
    sel.onchange = () => { localStorage.setItem('bm_machine', sel.value); location.search = '?m=' + encodeURIComponent(sel.value); };
    document.title = `BRICKMON – ${MACHINES.find(m => m.id === MID).name}`;
    const isKiln = (MACHINES.find(m => m.id === MID) || {}).type === 'kiln';
    $('#navkiln').classList.toggle('hidden', !isKiln);
    if (isKiln && !location.hash) location.hash = '#/kiln';
    const isDryer = (MACHINES.find(m => m.id === MID) || {}).type === 'dryer';
    $('#navdryer').classList.toggle('hidden', !isDryer);
    if (isDryer && !location.hash) location.hash = '#/dryer';
  }
  refreshStatus(); setInterval(refreshStatus, 3000);
  if (PIN()) api('/api/role').then(r => { if (r.role) $('#loginBtn').textContent = `👤 ${USER() || r.role}`; });
  route();
}
boot();
