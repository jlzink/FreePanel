'use strict';
const app = document.getElementById('app');
let PAGES = PORTAL === 'admin' ? ADMIN : USER, seq = 0;

function showLogin(msg) {
  const form = h('form', { onsubmit: async e => {
    e.preventDefault(); const f = e.target.elements, b = f.go; b.disabled = true; err.replaceChildren();
    try { const r = await api('login', { username: f.u.value, password: f.p.value, code: f.c ? f.c.value : null });
      if (r.need_code) { if (!f.c) { code.append(h('label', { class: 'f' }, h('span', {}, 'Code from your authenticator app'), h('input', { name: 'c', inputmode: 'numeric', autocomplete: 'one-time-code', required: true }))); } f.c.focus(); } else await boot(); }
    catch (x) { err.replaceChildren(note(x.message, 'bad')); } finally { b.disabled = false; }
  } }), code = h('div'), err = h('div');
  form.append(h('div', { class: 'card' }, h('img', { src: '/logo.svg', alt: '' }), h('h1', { style: 'margin-top:.6rem' }, PORTAL === 'admin' ? 'Server Manager' : 'Control panel'), h('p', { class: 'mute' }, location.hostname), msg && note(msg),
    h('label', { class: 'f' }, h('span', {}, 'Username'), h('input', { name: 'u', autocomplete: 'username', autocapitalize: 'none', required: true, autofocus: true })), h('label', { class: 'f' }, h('span', {}, 'Password'), h('input', { name: 'p', type: 'password', autocomplete: 'current-password', required: true })), code, err,
    h('button', { class: 'pri', name: 'go', style: 'width:100%;justify-content:center;margin-top:.6rem' }, 'Sign in'), h('p', { class: 'small', style: 'margin-top:1rem' }, h('a', { href: `https://${location.hostname}:${PORTAL === 'admin' ? 2083 : 2087}/` }, PORTAL === 'admin' ? 'Go to the hosting account panel' : 'Go to the Server Manager'))));
  app.replaceChildren(h('main', { class: 'login' }, form));
}
const signOut = async () => { try { await api('logout'); } catch {} ME = null; showLogin('You are signed out.'); };
function frame() {
  const adm = PORTAL === 'admin', find = h('input', { type: 'search', placeholder: adm ? 'Find an account or tool' : 'Find a tool', 'aria-label': 'Find', oninput: e => search(e.target.value), onkeydown: e => { if (e.key === 'Enter') { const a = document.querySelector('#page a.tile:not([hidden])'); if (a) a.click(); } } });
  const side = adm && h('nav', { class: 'side', id: 'side' }, ADMIN_NAV.map(([t, items]) => { const v = items.filter(i => PAGES[i] && (!PAGES[i].admin || ME.role === 'admin')); return v.length && [h('h3', {}, t), v.map(i => h('a', { href: '#' + i }, PAGES[i].title))]; }));
  const page = h('main', { class: 'wrap', id: 'page' });
  app.replaceChildren(h('header', { class: 'top' }, adm && h('button', { class: 'menu', 'aria-label': 'Menu', onclick: () => side.classList.toggle('open') }, '☰'), h('a', { class: 'brand', href: '#home' }, h('img', { src: '/logo.svg', alt: '' }), ME.brand + (adm ? ' Server Manager' : '')), h('span', { class: 'sp' }), find, h('a', { class: 'who', href: '#security', style: 'color:#fff' }, ME.username), btn('Sign out', signOut)),
    ME.actor === ME.username ? '' : h('div', { class: 'acting' }, `You (${ME.actor}) are signed in to ${ME.username}'s account. Sign out to end this session.`), adm ? h('div', { class: 'layout' }, side, page) : page);
}
function search(s) {
  s = s.trim().toLowerCase(); const cur = (location.hash.slice(1) || 'home').split('?')[0];
  if (PORTAL === 'admin') { window.FIND = s; if (cur !== 'accounts') { if (s) location.hash = 'accounts'; } else if (window.filterAccounts) window.filterAccounts(); return; }
  if (cur !== 'home') { if (s) { location.hash = 'home'; setTimeout(() => search(s), 150); } return; }
  document.querySelectorAll('#page .group').forEach(g => { let n = 0; g.querySelectorAll('.tile').forEach(t => { const m = t.textContent.toLowerCase().includes(s) || (t.dataset.k || '').includes(s); t.hidden = !m; t.style.display = m ? '' : 'none'; n += m; }); g.style.display = n ? '' : 'none'; });
}
async function route() {
  if (!ME) return; const me = ++seq, [name, qs] = (location.hash.slice(1) || 'home').split('?'), p = PAGES[name]?.view ? PAGES[name] : PAGES.home, page = document.getElementById('page'); if (!page) return;
  document.querySelectorAll('nav.side a').forEach(a => a.classList.toggle('on', a.hash === '#' + name)); document.getElementById('side')?.classList.remove('open'); document.title = p.title + ' · ' + ME.brand;
  if (page.dataset.at !== location.hash) { page.replaceChildren(h('p', { class: 'mute' }, 'Loading…')); page.dataset.at = location.hash; window.scrollTo(0, 0); }
  const box = [], actions = h('div', { class: 'row', style: 'flex:none' }); actions.append = (...k) => add({ append: x => Element.prototype.append.call(actions, x) }, k);
  try { const r = await p.view(Object.fromEntries(new URLSearchParams(qs || '')), actions); if (me !== seq) return; box.push(r); } catch (e) { if (me !== seq || !ME) return; box.push(note(e.message, 'bad')); }
  page.replaceChildren(); if (p !== PAGES.home || PORTAL === 'admin') page.append(h('div', { class: 'head' }, h('div', {}, PORTAL !== 'admin' && h('a', { class: 'crumb', href: '#home' }, '← All tools'), h('h1', {}, p.title)), h('span', { class: 'sp' }), actions));
  if (p.intro) page.append(h('p', { class: 'mute', style: 'max-width:46rem;margin-top:-.4rem' }, p.intro)); add(page, box);
}
async function boot() { try { ME = await api('me.info'); } catch { ME = null; return showLogin(); } frame(); route(); }
window.addEventListener('hashchange', route);
(async () => {
  const m = location.hash.match(/^#ticket=([\w-]+)$/);
  if (m) { history.replaceState(null, '', '/'); try { await api('ticket', { ticket: m[1] }); } catch (e) { return showLogin(e.message); } }
  boot();
})();
