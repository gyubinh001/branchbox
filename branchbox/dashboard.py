DASHBOARD_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>Branchbox</title>
<style>
  :root { color-scheme: dark; }
  * { box-sizing: border-box; }
  body { margin: 0; font: 14px/1.45 ui-monospace, SFMono-Regular, Menlo, monospace;
         background: #0b0d12; color: #e6e6ea; }
  header { padding: 14px 22px; border-bottom: 1px solid #1e2330; display: flex; gap: 16px; align-items: baseline; }
  header h1 { font-size: 18px; margin: 0; letter-spacing: .5px; }
  header .sub { color: #7d86a0; font-size: 12px; }
  main { padding: 18px 22px; display: grid; gap: 16px; grid-template-columns: repeat(auto-fill, minmax(560px, 1fr)); }
  .box { border: 1px solid #1e2330; border-radius: 10px; background: #10131b; padding: 14px 16px; }
  .box h2 { margin: 0 0 4px; font-size: 15px; }
  .box .meta { color: #7d86a0; font-size: 12px; margin-bottom: 10px; }
  .pill { display: inline-block; padding: 1px 8px; border-radius: 999px; font-size: 11px; margin-left: 6px; }
  .running { background: #123a24; color: #6ee7a0; }
  .asleep { background: #2a2a44; color: #a5b4fc; }
  .gone, .error { background: #3a1a1a; color: #fca5a5; }
  .timeline { display: flex; flex-wrap: wrap; gap: 6px; margin: 8px 0 10px; }
  .pt { font-size: 11px; border: 1px solid #2a3145; border-radius: 6px; padding: 2px 7px; background: #141926; }
  .pt.snapshot { border-color: #3b5bdb; }
  .pt.checkpoint { border-color: #4d4d5c; }
  .pt.branch { border-color: #b45309; }
  .pt.base { border-color: #2f6f4f; }
  .row { display: flex; gap: 6px; margin: 8px 0; flex-wrap: wrap; }
  input[type=text] { flex: 1; min-width: 240px; background: #0b0d12; color: #e6e6ea; border: 1px solid #2a3145;
                     border-radius: 6px; padding: 6px 8px; font: inherit; }
  button { background: #1c2233; color: #e6e6ea; border: 1px solid #2a3145; border-radius: 6px; padding: 5px 10px;
           font: inherit; cursor: pointer; }
  button:hover { background: #25304a; }
  button.primary { background: #2b4bd0; border-color: #3b5bdb; }
  pre { background: #07090d; border: 1px solid #1e2330; border-radius: 6px; padding: 8px; font-size: 12px;
        max-height: 220px; overflow: auto; white-space: pre-wrap; margin: 6px 0 0; }
  .ev { color: #7d86a0; font-size: 11px; }
  .small { font-size: 11px; color: #7d86a0; }
  label.inline { display: flex; gap: 6px; align-items: center; font-size: 12px; color: #9aa3bd; }
</style>
</head>
<body>
<header>
  <h1>branchbox</h1>
  <span class="sub">branchable, transactional sandboxes on virtax</span>
  <span class="sub" id="status">…</span>
</header>
<main id="boxes"></main>
<script>
const $ = (s, el=document) => el.querySelector(s);
const esc = (s) => String(s).replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
let outputs = {};

async function api(method, path, body) {
  const r = await fetch(path, {method, headers: {'Content-Type': 'application/json'},
                               body: body === undefined ? undefined : JSON.stringify(body)});
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.error || r.statusText);
  return j;
}

async function act(box, op, body) {
  try {
    const j = await api('POST', `/v1/boxes/${box}/` + op, body || {});
    outputs[box] = (outputs[box] || '') + JSON.stringify(j, null, 1) + '\n';
  } catch (e) {
    outputs[box] = (outputs[box] || '') + 'ERROR: ' + e.message + '\n';
  }
  refresh();
}

async function runCmd(box) {
  const input = document.getElementById('cmd-' + box);
  const cmd = input.value.trim();
  if (!cmd) return;
  const tv = document.getElementById('txn-' + box);
  try {
    const j = await api('POST', `/v1/boxes/${box}/run`, {cmd: ['sh', '-lc', cmd], txn: tv.checked});
    let out = `$ ${cmd}\nexit=${j.exit_code} rolled_back=${j.rolled_back} ` +
              `capture=${j.timings.capture_ms ?? '-'}ms exec=${j.timings.exec_ms}ms ` +
              `rollback=${j.timings.rollback_ms ?? '-'}ms total=${j.timings.total_ms}ms\n` + (j.output || '');
    outputs[box] = out + '\n';
  } catch (e) { outputs[box] = 'ERROR: ' + e.message; }
  refresh();
}

async function newBox() {
  const name = $('#newname').value.trim() || undefined;
  try { await api('POST', '/v1/boxes', {name}); } catch (e) { alert(e.message); }
  $('#newname').value = '';
  refresh();
}

function render(box) {
  const el = document.createElement('section');
  el.className = 'box';
  const pts = (box.points || []).map(p => `<span class="pt ${p.kind}" title="${esc(p.id)}">${esc(p.kind)}${p.label ? ':' + esc(p.label) : ''}</span>`).join('');
  const last = (box.events || []).slice(-4).reverse().map(e => `<div class="ev">${esc(e.op)} ${e.exit_code !== undefined ? 'exit=' + e.exit_code + (e.rolled_back ? ' → rolled back' : '') : ''}${e.timings ? ' ' + JSON.stringify(e.timings).slice(0, 140) : ''}</div>`).join('');
  el.innerHTML = `
    <h2>${esc(box.name)} <span class="small">${esc(box.id)}</span><span class="pill ${esc(box.state)}">${esc(box.state)}</span></h2>
    <div class="meta">machine ${esc(box.machine || '-')} ${box.phase ? '· ' + esc(box.phase) : ''}</div>
    <div class="timeline">${pts}</div>
    <div class="row">
      <input id="cmd-${box.id}" type="text" placeholder="echo hello > /tmp/x.txt   (runs in this box)"/>
      <label class="inline"><input id="txn-${box.id}" type="checkbox" checked/> txn</label>
      <button class="primary" onclick="runCmd('${box.id}')">Run</button>
    </div>
    <div class="row">
      <button onclick="act('${box.id}','snapshot',{label:'ui'})">Snapshot</button>
      <button onclick="act('${box.id}','fork',{name:'${esc(box.name)}-branch'})">Fork</button>
      <button onclick="act('${box.id}','rewind',{})">Rewind</button>
      <button onclick="act('${box.id}','sleep',{})">Sleep</button>
      <button onclick="act('${box.id}','wake',{})">Wake</button>
      <button onclick="act('${box.id}','destroy',{})">Destroy</button>
    </div>
    ${last}
    <pre id="out-${box.id}">${esc(outputs[box.id] || '')}</pre>`;
  return el;
}

async function refresh() {
  try {
    const j = await api('GET', '/v1/boxes');
    $('#status').textContent = `${j.boxes.length} box(es) · template ${j.template ? j.template.point : 'none'}`;
    const main = $('#boxes');
    main.innerHTML = '';
    for (const b of j.boxes) main.appendChild(render(b));
  } catch (e) { $('#status').textContent = 'error: ' + e.message; }
}

refresh();
setInterval(refresh, 3000);
</script>
</body></html>
"""
