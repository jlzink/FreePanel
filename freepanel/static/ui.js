'use strict';
// Small UI toolkit. All dynamic text goes through text nodes, never innerHTML.
const PORTAL = document.documentElement.dataset.portal;
let ME = null;

function h(tag, props, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v == null || v === false) continue;
    if (k.startsWith('on')) e.addEventListener(k.slice(2), v);
    else if (k === 'class') e.className = v;
    else if (['value', 'checked', 'disabled', 'selected', 'indeterminate'].includes(k)) e[k] = v;
    else e.setAttribute(k, v === true ? '' : v);
  }
  add(e, kids); return e;
}
function add(e, kids) { for (const k of [kids].flat(9)) if (k != null && k !== false) e.append(k.nodeType ? k : String(k)); return e; }
const NS = 'http://www.w3.org/2000/svg';
function svg(tag, props, ...kids) { const e = document.createElementNS(NS, tag); for (const k in props) e.setAttribute(k, props[k]); add(e, kids); return e; }

const ICONS = {
  folder: 'M3 6a2 2 0 0 1 2-2h4l2 3h8a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z', file: 'M6 2h8l5 5v15H6zM14 2v5h5', disk: 'M12 3a9 9 0 1 0 9 9h-9zM16 3.5A9 9 0 0 1 20.5 8H16z',
  upload: 'M12 16V4M7 9l5-5 5 5M4 20h16', lock: 'M5 11h14v10H5zM8 11V7a4 4 0 0 1 8 0v4', git: 'M6 3v12M18 9a3 3 0 1 0 0-6 3 3 0 0 0 0 6zM6 21a3 3 0 1 0 0-6 3 3 0 0 0 0 6zM18 9a9 9 0 0 1-9 9',
  archive: 'M3 4h18v5H3zM5 9v11h14V9M10 13h4', db: 'M4 6c0-4 16-4 16 0v12c0 4-16 4-16 0zM4 6c0 4 16 4 16 0M4 12c0 4 16 4 16 0', wand: 'M4 20 15 9M14 4v3M19 9h3M17.5 6.5l2-2M12 5.500l1 1M18 12l1 1',
  globe: 'M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18zM3 12h18M12 3c5 5 5 13 0 18M12 3c-5 5-5 13 0 18', arrow: 'M4 12h15M13 6l6 6-6 6', list: 'M8 6h13M8 12h13M8 18h13M3 6h.01M3 12h.01M3 18h.01',
  mail: 'M3 5h18v14H3zM3 6l9 7 9-7', forward: 'M3 6h11v12H3zM14 12h8M18 8l4 4-4 4', reply: 'M9 7 4 12l5 5M4 12h10a6 6 0 0 1 6 6', users: 'M9 11a4 4 0 1 0 0-8 4 4 0 0 0 0 8zM2 21v-1a7 7 0 0 1 14 0v1M16 3.500a4 4 0 0 1 0 7.500M19 14.500a7 7 0 0 1 3 5.500v1',
  filter: 'M3 4h18l-7 9v6l-4 2v-8z', check: 'M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18zM8 12l3 3 5-6', search: 'M11 4a7 7 0 1 0 0 14 7 7 0 0 0 0-14zM16 16l5 5', chart: 'M4 20V10M10 20V4M16 20v-7M21 20H3', alert: 'M12 3 2 20h20zM12 10v4M12 17h.01',
  key: 'M8 11a5 5 0 1 0 0 10 5 5 0 0 0 0-10zM11.500 12.500 21 3M17 7l3 3', shield: 'M12 3l8 3v6c0 5-4 8-8 9-4-1-8-4-8-9V6z', ban: 'M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18zM6 6l12 12', image: 'M3 4h18v16H3zM3 16l5-5 5 5 3-3 5 5M15 9h.01',
  code: 'M8 7l-5 5 5 5M16 7l5 5-5 5', box: 'M12 2l9 5v10l-9 5-9-5V7zM3 7l9 5 9-5M12 12v10', play: 'M4 4h16v16H4zM10 9l5 3-5 3z', term: 'M3 4h18v16H3zM7 9l3 3-3 3M13 15h4', clock: 'M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18zM12 7v5l3 2',
  page: 'M4 3h16v18H4zM8 8h8M8 12h8M8 16h4', user: 'M12 12a5 5 0 1 0 0-10 5 5 0 0 0 0 10zM3 22a9 9 0 0 1 18 0', phone: 'M7 2h10v20H7zM11 18h2', api: 'M7 8H4v8h3M17 8h3v8h-3M10 12h4', cog: 'M12 9a3 3 0 1 0 0 6 3 3 0 0 0 0-6zM12 2v3M12 19v3M2 12h3M19 12h3M5 5l2 2M17 17l2 2M19 5l-2 2M7 17l-2 2'
};
const icon = n => svg('svg', { viewBox: '0 0 24 24', class: 'ico', 'aria-hidden': 'true' }, svg('path', { d: ICONS[n] || ICONS.page }));

async function api(call, args = {}) {
  let r, j;
  try { r = await fetch('/api/' + call, { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-FreePanel': '1' }, body: JSON.stringify(args) }); j = await r.json(); }
  catch { throw new Error('The panel could not be reached. Check your connection'); }
  if (j.error) { if (j.code === 401 && ME && call !== 'login') { ME = null; showLogin('You have been signed out.'); } throw new Error(j.error); }
  return j.result;
}
function toast(msg, bad) { const t = h('div', { class: 'toast' + (bad ? ' bad' : '') }, msg); const z = document.getElementById('toasts'); z.append(t); if (z.showPopover) { if (z.matches(':popover-open')) z.hidePopover(); z.showPopover(); } /* above open dialogs */ setTimeout(() => t.remove(), bad ? 9000 : 3500); }
// Run an action from a button: disables it, reports errors, then refreshes the page
async function act(btn, fn, done, refresh = true) {
  if (btn) btn.disabled = true;
  try { const r = await fn(); if (done) toast(done); if (r && r.job) await jobDialog(r.job); if (refresh) route(); return r; }
  catch (e) { toast(e.message, true); } finally { if (btn) btn.disabled = false; }
}
const bytes = n => { n = Number(n) || 0; const u = ['B', 'KB', 'MB', 'GB', 'TB']; let i = 0; while (n >= 1024 && i < 4) { n /= 1024; i++; } return (i && n < 100 ? n.toFixed(1) : Math.round(n)) + ' ' + u[i]; };
const when = t => t ? new Date(t * 1000).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' }) : 'Never';
const dur = s => s > 172800 ? Math.floor(s / 86400) + ' days' : s > 7200 ? Math.floor(s / 3600) + ' hours' : s > 120 ? Math.floor(s / 60) + ' minutes' : s + ' seconds';
const tag = (t, c) => h('span', { class: 'tag ' + (c || '') }, t);
const btn = (t, fn, c) => h('button', { type: 'button', class: c, onclick: e => fn(e.currentTarget) }, t);
const link = (t, fn, bad) => btn(t, fn, 'link' + (bad ? ' bad' : ''));
const card = (title, ...k) => h('section', { class: 'card' }, title && h('h2', {}, title), ...k);
const note = (t, c) => h('div', { class: 'note ' + (c || '') }, t);
function copy(t) { navigator.clipboard.writeText(t).then(() => toast('Copied'), () => toast('Copying is blocked by the browser', true)); }

function table(title, cols, rows, empty, extra) {
  const c = h('section', { class: 'card flush' }, title && h('h2', {}, title), extra && h('div', { class: 'pad' }, extra));
  if (!rows.length) { c.append(h('div', { class: 'empty', style: title || extra ? 'margin-top:1rem' : 'border:0' }, empty || 'Nothing here yet.')); return c; }
  c.append(h('div', { class: 'tw', style: title || extra ? 'margin-top:.7rem' : '' }, h('table', {}, h('thead', {}, h('tr', {}, cols.map(x => h('th', { class: x[2] }, x[0])))),
    h('tbody', {}, rows.map(r => h('tr', {}, cols.map(x => h('td', { class: x[2] }, x[1](r)))))))));
  return c;
}

// fields: [name, label, type, {value, options, help, ...}]
function fields(list, vals = {}) {
  return list.filter(Boolean).map(([n, label, type = 'text', o = {}]) => {
    if (type === 'note') return note(label, o.cls);
    const v = vals[n] ?? o.value;
    if (type === 'check') return h('label', { class: 'c' }, h('input', { type: 'checkbox', name: n, checked: !!v }), label, o.help && h('small', { class: 'mute', style: 'display:block;margin-left:1.5rem' }, o.help));
    let i;
    if (type === 'select') i = h('select', { name: n }, o.options.map(x => Array.isArray(x) ? h('option', { value: x[0], selected: x[0] == v }, x[1]) : h('option', { value: x, selected: x == v }, x)));
    else if (type === 'area') i = h('textarea', { name: n, class: o.mono ? 'mono' : '', placeholder: o.ph, rows: o.rows }, v || '');
    else if (type === 'newpass') {
      const p = h('input', { name: n, type: 'password', autocomplete: 'new-password', required: !o.optional, minlength: 10 });
      i = h('div', { class: 'row' }, p, btn('Generate', () => { const b = crypto.getRandomValues(new Uint8Array(18)); p.value = Array.from(b, x => 'abcdefghjkmnpqrstuvwxyzABCDEFGHJKMNPQRSTUVWXYZ23456789'[x % 55]).join(''); p.type = 'text'; p.select(); }), btn('Show', () => p.type = p.type === 'text' ? 'password' : 'text'));
      return h('div', {}, h('label', { class: 'f' }, h('span', {}, label), i, h('small', {}, o.help || 'At least 10 characters.')));
    }
    else i = h('input', { name: n, type, value: v ?? '', placeholder: o.ph, required: o.req ?? (type !== 'number' && !o.optional), min: o.min, max: o.max, step: o.step, autocomplete: o.ac || 'off', autocapitalize: 'none', spellcheck: 'false' });
    return h('label', { class: 'f' }, h('span', {}, label), i, o.help && h('small', {}, o.help));
  });
}
function values(form, list) {
  const o = {};
  for (const f of list.filter(Boolean)) { const [n, , t] = f; if (t === 'note') continue; const e = form.elements[n]; o[n] = t === 'check' ? e.checked : t === 'number' ? Number(e.value) : e.value; }
  return o;
}
function dialog(title, list, submit, opts = {}) {
  const d = h('dialog', { class: opts.wide ? 'wide' : '' }), err = h('div');
  const go = h('button', { class: opts.bad ? 'bad' : 'pri', type: 'submit' }, opts.ok || 'Save');
  const form = h('form', { method: 'dialog', onsubmit: async e => {
    e.preventDefault(); go.disabled = true; err.replaceChildren();
    try { const r = await submit(values(form, list), form); d.close(); if (opts.done) toast(opts.done); if (r && r.job) await jobDialog(r.job); if (opts.then) opts.then(r); else if (!opts.stay) route(); }
    catch (x) { err.replaceChildren(note(x.message, 'bad')); err.scrollIntoView({ block: 'nearest' }); } finally { go.disabled = false; }
  } }, h('h2', {}, title), opts.intro && h('p', { class: 'mute' }, opts.intro), fields(list, opts.values), opts.extra, err, h('div', { class: 'foot' }, btn('Cancel', () => d.close()), go));
  d.append(form); d.addEventListener('close', () => d.remove()); document.body.append(d); d.showModal(); return d;
}
function show(title, ...kids) { const d = h('dialog', { class: 'wide' }, h('div', { class: 'dlg' }, h('h2', {}, title), kids, h('div', { class: 'foot' }, btn('Close', () => d.close())))); d.addEventListener('close', () => d.remove()); document.body.append(d); d.showModal(); return d; }
const confirmDo = (title, text, ok, fn, done) => dialog(title, [], fn, { intro: text, ok, bad: true, done });

function jobDialog(id) {
  return new Promise(res => {
    const pre = h('pre', { class: 'log', tabindex: 0 }), st = h('p', {}, tag('Running', 'warn')), ttl = h('h2', {}, 'Working…');
    const d = h('dialog', { class: 'wide' }, h('div', { class: 'dlg' }, ttl, st, pre, h('p', { class: 'mute small' }, 'You can close this; the task keeps running and stays listed under Tasks.'), h('div', { class: 'foot' }, btn('Close', () => d.close()))));
    let open = true; d.addEventListener('close', () => { open = false; d.remove(); res(); }); document.body.append(d); d.showModal();
    (async function poll() {
      while (open) {
        try { const j = await api('me.jobs', { id }); ttl.textContent = j.title; const end = pre.scrollTop + pre.clientHeight > pre.scrollHeight - 30; pre.textContent = j.log || 'Starting…'; if (end) pre.scrollTop = pre.scrollHeight;
          if (j.status !== 'running') { st.replaceChildren(j.status === 'done' ? tag('Finished', 'ok') : tag('Failed', 'bad')); return; } }
        catch (e) { st.replaceChildren(tag(e.message, 'bad')); if (!ME) return; }
        await new Promise(r => setTimeout(r, 1000));
      }
    })();
  });
}
function bars(rows, fmt) {   // rows: [label, value]
  if (!rows.length) return h('p', { class: 'mute' }, 'No traffic recorded yet.');
  const W = 760, H = 170, max = Math.max(...rows.map(r => r[1]), 1), w = Math.min(46, (W - 70) / rows.length);
  return svg('svg', { viewBox: `0 0 ${W} ${H + 24}`, class: 'chart', role: 'img', 'aria-label': 'Daily traffic' }, [0, .5, 1].map(f => [svg('line', { x1: 64, x2: W, y1: H - f * (H - 14), y2: H - f * (H - 14) }), svg('text', { x: 58, y: H - f * (H - 14) + 4, 'text-anchor': 'end' }, fmt(max * f))]),
    rows.map(([l, v], i) => svg('rect', { x: 68 + i * w, width: Math.max(1, w - 3), y: H - v / max * (H - 14), height: v / max * (H - 14), rx: 2 }, svg('title', {}, l + ': ' + fmt(v)))),
    [0, rows.length - 1].filter((x, i, a) => a.indexOf(x) === i).map(i => svg('text', { x: 68 + i * w, y: H + 17, 'text-anchor': i && rows.length > 6 ? 'end' : 'start' }, rows[i][0])));
}
function tabs(items) {   // [[label, fn -> node|promise]]
  const body = h('div'), bar = h('div', { class: 'tabs', role: 'tablist' });
  const pick = async i => { sessionStorage[location.hash.split('?')[0] + ':tab'] = i; [...bar.children].forEach((b, j) => { b.className = i === j ? 'on' : ''; b.setAttribute('aria-selected', i === j); }); body.replaceChildren(h('p', { class: 'mute' }, 'Loading…')); try { const n = await items[i][1](); body.replaceChildren(...[n].flat(9).filter(Boolean)); } catch (e) { body.replaceChildren(note(e.message, 'bad')); } };
  items.forEach((t, i) => bar.append(h('button', { type: 'button', role: 'tab', onclick: () => pick(i) }, t[0]))); pick(Math.min(items.length - 1, Number(sessionStorage[location.hash.split('?')[0] + ':tab'] || 0))); return [bar, body];
}
async function terminal(box, open) {
  const T = window.Terminal || await new Promise((ok, no) => document.head.append(h('script', { src: '/xterm.js', onload: () => ok(window.Terminal), onerror: () => no(new Error('The terminal component could not be loaded')) })));
  const { id } = await open(), t = new T({ fontSize: 14, cursorBlink: true, theme: { background: '#101a1c' }, scrollback: 5000 }), el = h('div', { id: 'term' }); box.replaceChildren(el); t.open(el);
  const fit = () => { const d = t._core._renderService.dimensions.css.cell; if (!d.width) return; const c = Math.max(20, Math.floor((el.clientWidth - 34) / d.width)), r = Math.max(5, Math.floor((el.clientHeight - 20) / d.height)); if (c !== t.cols || r !== t.rows) { t.resize(c, r); } api('term.resize', { id, rows: r, cols: c }).catch(() => {}); };
  fit(); let ro = new ResizeObserver(fit); ro.observe(el); t.focus();
  let q = '', busy = false; const flush = async () => { if (busy) return; busy = true; while (q) { const d = q; q = ''; try { await api('term.write', { id, data: d }); } catch { break; } } busy = false; }; t.onData(d => { q += d; flush(); });
  (async () => { let pos = 0; while (el.isConnected) { try { const r = await api('term.read', { id, pos }); pos = r.pos; if (r.data) t.write(Uint8Array.from(atob(r.data), c => c.charCodeAt(0))); if (r.closed) { t.write('\r\n[session ended]\r\n'); break; } } catch { break; } } ro.disconnect(); api('term.close', { id }).catch(() => {}); })();
}
