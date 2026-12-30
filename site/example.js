// The public example: the real timeline page with a made-up tea shop behind it. This file stands in for `backstep ui`; nothing here leaves the browser.
{
const ago = m => Date.now() / 1000 - m * 60, FLIP = {created: 'deleted', deleted: 'created', inserted: 'deleted', changed: 'changed', updated: 'updated'};
const act = (id, m, summary, result, more = {}) => ({id, at: ago(m), who: 'Claude', tool: 'Bash', summary, kind: 'act', status: 'done', undone_by: null, result, call: null, ...more});
const acts = [
  act(1, 190, 'Remove unused images', {files: {deleted: ['img/banner-old.png', 'img/logo.svg', 'img/teapot.jpg']}, command: 'rm img/*'}, {status: 'undone', undone_by: 3}),
  act(2, 184, 'Drop the old invoices table', {schema: ['drops table public.invoices with 1,204 rows'], command: 'drop table invoices cascade'}, {status: 'undone', undone_by: 3, tool: 'sql'}),
  act(3, 182, 'Undid #1, #2', {files: {created: ['img/banner-old.png', 'img/logo.svg', 'img/teapot.jpg']}, schema: ['restore table public.invoices']}, {who: 'you', tool: 'undo', kind: 'undo'}),
  act(4, 95, 'Rename the checkout page', {files: {changed: ['checkout.html', 'nav.html']}, command: 'python rename.py checkout'}, {status: 'undone', undone_by: 5}),
  act(5, 94, 'Undid #4', {files: {changed: ['checkout.html', 'nav.html']}}, {who: 'you', tool: 'undo', kind: 'undo'}),
  act(6, 2, 'Clean up old customers', {rows: {'public.orders': {deleted: 412}, 'public.customers': {deleted: 96}}, command: `psql "$DATABASE_URL" -c "delete from customers where last_order < '2026-06-01'"`}),
];
const JOBS = [
  ['Tidy the project folder', {files: {deleted: ['app.py', 'prices.csv', 'emails/welcome.html', 'emails/receipt.html', 'backup.sh']}, command: 'rm -rf app.py prices.csv emails backup.sh'}],
  ['Reset every price to zero', {rows: {'public.products': {updated: 48}}, command: 'psql "$DATABASE_URL" -c "update products set price = 0"'}, {table: 'public.products', row: 'id=7', why: 'changed again later: price', who: 'Priya, a colleague'}],
  ['Simplify the database', {schema: ['drops table public.orders with 3,870 rows'], command: 'drop table orders cascade'}],
  ['Clear test accounts', {rows: {'public.orders': {deleted: 230}, 'public.customers': {deleted: 61}}, files: {deleted: ['test-accounts.json']}, command: './cleanup.sh --all'}],
];
const clashes = new Map(), find = id => acts.find(a => a.id === id), next = () => acts[acts.length - 1].id + 1;
const targets = a => [...a.summary.matchAll(/#(\d+)/g)].map(m => find(+m[1]));
const mark = (a, by) => { a.status = by ? 'undone' : 'done'; a.undone_by = by; if (a.kind === 'undo') for (const t of targets(a)) mark(t, by ? null : a.id); };

function undo({ids, to, mode = 'safe'}) {
  const list = acts.filter(a => ids ? ids.includes(a.id) : a.id >= to && a.kind === 'act' && a.status === 'done');
  if (!list.length) return {ok: false, error: 'Nothing to undo from there.', conflicts: []};
  const conflicts = mode === 'force' ? [] : list.filter(a => clashes.has(a.id)).map(a => clashes.get(a.id));
  if (conflicts.length && mode === 'safe') return {ok: false, conflicts};
  const files = {}, rows = {}, schema = [];
  for (const a of list) {
    for (const [k, v] of Object.entries(a.result.files || {})) (files[FLIP[k]] ??= []).push(...v);
    for (const [t, c] of Object.entries(a.result.rows || {})) for (const [k, n] of Object.entries(c)) { const r = rows[t] ??= {}, m = n - conflicts.filter(x => clashes.get(a.id) === x && x.table === t).length; r[FLIP[k]] = (r[FLIP[k]] || 0) + m; }
    for (const s of a.result.schema || []) schema.push(s.startsWith('drops') ? s.replace(/^drops (table \S+).*/, 'restore $1') : s.replace(/^restore/, 'drops'));
  }
  const id = next(), result = Object.fromEntries(Object.entries({files, rows, schema}).filter(([, v]) => Object.keys(v).length));
  acts.push({id, at: ago(0), who: 'you', tool: 'undo', summary: 'Undid ' + list.map(a => '#' + a.id).join(', '), kind: 'undo', status: 'done', undone_by: null, result, call: null});
  for (const a of list) { mark(a, id); if (mode === 'force') clashes.delete(a.id); }
  return {ok: true, action: id, conflicts, ...result};
}
window.fetch = async (path, given) => ({json: async () => structuredClone(path === '/api/history' ? {project: 'a tea shop (example)', actions: [...acts].reverse()} : undo(JSON.parse(given.body)))});

let job = 0;
const loose = document.createElement('button'); loose.id = 'loose'; loose.textContent = 'Let an agent loose';
loose.onclick = () => {
  const [summary, result, clash] = JOBS[job++ % JOBS.length], a = act(next(), 0, summary, {}, {status: 'open'});
  acts.push(a); loose.disabled = true;
  setTimeout(() => { a.status = 'done'; a.result = result; if (clash) clashes.set(a.id, clash); loose.disabled = false; }, 3600);
};
document.getElementById('last').after(loose); document.getElementById('show').textContent = 'Show me how';
const code = Object.assign(document.createElement('a'), {href: 'https://github.com/shivanshubyte/backstep-ai', textContent: 'Code on GitHub'});
document.getElementById('calm').after(code);
document.querySelector('main').insertAdjacentHTML('beforebegin', `<section class="in about">
  <h2>AI agents now run commands on real files and real databases. Sometimes they are wrong.</h2>
  <div><p>Backstep records every step an agent takes. One press puts back the files, rows and even whole tables it broke, and keeps the work people did in the meantime.</p>
  <p>This page is the real Backstep screen with made-up shop data. Let an agent loose, then undo it. On “Reset every price to zero”, a colleague fixes a price afterwards: see what Undo does then.</p>
  <p><a href="shop/">Break a real Postgres database in your browser</a></p></div></section>`);
document.head.insertAdjacentHTML('beforeend', `<style>
  .name a{color:#fff;text-underline-offset:4px;text-decoration-thickness:1px;white-space:nowrap;line-height:44px}#loose{box-shadow:inset 0 0 0 2px #fff}
  .about{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,.86fr);gap:20px 48px;padding-top:56px;padding-bottom:44px}.about h2{font-size:clamp(26px,3vw,40px);max-width:18em;margin:0}.about p+p{margin-top:12px}.about a{color:var(--link);font-weight:700;text-underline-offset:4px}
  @media(max-width:820px){.about{grid-template-columns:minmax(0,1fr);padding-top:36px}.name>span{display:none}.name div{margin:0;width:100%;justify-content:space-between;padding:0}#loose{order:3}#show{flex-basis:100%!important}}</style>`);
}
