'use strict';

const $ = id => document.getElementById(id);
const fmt = n => n.toLocaleString('zh-CN');
const states = {done: '已完成', running: '进行中', pending: '待领取', error: '异常'};
let rows = [], filter = '', selected = null, loading = false;

function element(tag, cls, value) {
  const node = document.createElement(tag);
  node.className = cls;
  if (value !== undefined) node.textContent = value;
  return node;
}

function showBlock(btn) {
  const info = $('info');
  if (!btn) {
    info.hidden = true;
    return;
  }
  info.textContent = btn.getAttribute('aria-label');
  info.hidden = false;
  const width = info.offsetWidth / 2;
  const center = btn.offsetLeft + btn.offsetWidth / 2;
  const edge = info.offsetParent.clientWidth - width - 6;
  info.style.left = Math.max(width + 6, Math.min(edge, center)) + 'px';
  info.style.top = btn.offsetTop + 'px';
}

function selectBlock(btn) {
  selected?.classList.remove('selected');
  selected = btn;
  btn?.classList.add('selected');
  showBlock(btn);
}

function applyFilter() {
  for (const btn of $('filters').children) {
    btn.setAttribute('aria-pressed', String(btn.dataset.state === filter));
  }
  for (const btn of $('blocks').children) {
    btn.classList.toggle('faded', !!filter && !btn.classList.contains(filter));
  }
}

for (const [key, label] of Object.entries({'': '全部', ...states})) {
  const btn = element('button', key);
  btn.dataset.state = key;
  if (key) btn.append(element('i', 'dot'));
  btn.append(label, element('b', 'value'));
  btn.onclick = () => {
    filter = filter === key ? '' : key;
    selectBlock(null);
    applyFilter();
  };
  $('filters').append(btn);
}

function drawBlocks(blocks) {
  const area = $('blocks');
  const active = document.activeElement;
  const restore = area.contains(active) ? active.dataset.batch : null;
  const pinned = selected?.dataset.batch;
  selectBlock(null);
  const cells = document.createDocumentFragment();
  for (const {batch, state} of blocks) {
    const btn = element('button', state);
    btn.setAttribute('aria-label', '第 ' + batch + ' 块 · ' + states[state]);
    btn.dataset.batch = batch;
    btn.tabIndex = (restore ? batch === restore : !cells.childElementCount) ? 0 : -1;
    btn.onpointerenter = () => showBlock(btn);
    btn.onpointerleave = () => showBlock(selected);
    btn.onfocus = () => {
      const old = area.querySelector('[tabindex="0"]');
      if (old) old.tabIndex = -1;
      btn.tabIndex = 0;
      showBlock(btn);
    };
    btn.onblur = () => showBlock(selected);
    btn.onclick = () => selectBlock(btn === selected ? null : btn);
    cells.append(btn);
  }
  area.replaceChildren(cells);
  if (pinned) selectBlock([...area.children].find(b => b.dataset.batch === pinned) || null);
  if (restore) area.querySelector('[tabindex="0"]')?.focus({preventScroll: true});
}

$('blocks').onkeydown = event => {
  const cells = $('blocks').children;
  const columns = getComputedStyle($('blocks')).gridTemplateColumns.split(' ').length;
  const step = {ArrowRight: 1, ArrowLeft: -1, ArrowDown: columns, ArrowUp: -columns}[event.key];
  if (!step) return;
  event.preventDefault();
  cells[Array.prototype.indexOf.call(cells, event.target) + step]?.focus();
};
document.addEventListener('keydown', event => {
  if (event.key === 'Escape') selectBlock(null);
});
document.addEventListener('pointerdown', event => {
  if (!$('blocks').contains(event.target)) selectBlock(null);
});
window.addEventListener('resize', () => showBlock(selected));

function paintDevices() {
  // Count each device once, across all workspaces in the same progress snapshot.
  const running = new Map();
  for (const row of rows) {
    for (const {device, agents} of row.devices) {
      if (agents > 0) running.set(device, (running.get(device) || 0) + agents);
    }
  }
  const devices = [...running].sort(([a, x], [b, y]) =>
    y - x || a.localeCompare(b, 'zh-CN', {numeric: true}));
  $('online').textContent = fmt(devices.length);
  $('agents').textContent = fmt(devices.reduce((sum, [, n]) => sum + n, 0));
  $('idle').hidden = devices.length !== 0;
  $('devices').hidden = devices.length === 0;
  $('devices').replaceChildren(...devices.map(([device, agents]) => {
    const line = element('div', 'device');
    line.setAttribute('role', 'listitem');
    const count = element('span', 'count');
    count.append(element('b', '', fmt(agents)), ' 个 Agent');
    line.append($('device-icon').content.cloneNode(true), element('span', 'code', device), count);
    return line;
  }));
}

function paint() {
  const w = rows.find(row => row.name === $('workspace').value);
  if (!w) return;
  const count = {done: 0, running: 0, pending: 0, error: 0};
  for (const block of w.blocks) count[block.state]++;
  const total = w.blocks.length;
  $('content').hidden = false;
  $('pct').textContent = (total ? 100 * count.done / total : 0).toFixed(2) + '%';
  $('completed').textContent = '已完成 ' + fmt(count.done) + ' / ' + fmt(total) + ' 块';
  $('bar').replaceChildren();
  $('bar').setAttribute('aria-label', '已完成 ' + fmt(count.done) + ' 块，共 ' + fmt(total) + ' 块');
  for (const [key, n] of Object.entries(count)) {
    if (!n) continue;
    const segment = element('i', key);
    segment.style.flexGrow = n;
    $('bar').append(segment);
  }
  for (const btn of $('filters').children) {
    btn.lastChild.textContent = fmt(count[btn.dataset.state] ?? total);
  }
  drawBlocks(w.blocks);
  applyFilter();
}

async function refresh() {
  if (loading) return;
  loading = true;
  $('refresh').classList.add('busy');
  try {
    const res = await fetch('/api/progress?blocks_only=true', {
      cache: 'no-store', signal: AbortSignal.timeout(8000)
    });
    if (!res.ok) throw Error();
    const data = await res.json();
    if (!data.workspaces.length) throw Error();
    const previous = $('workspace').value;
    const names = items => JSON.stringify(items.map(r => r.name));
    const sameNames = names(rows) === names(data.workspaces);
    const changed = JSON.stringify(rows) !== JSON.stringify(data.workspaces);
    rows = data.workspaces;
    if (!sameNames) {
      $('workspace').replaceChildren(...rows.map(w => new Option(w.name, w.name)));
      if (rows.some(w => w.name === previous)) $('workspace').value = previous;
      else {filter = ''; selectBlock(null);}
      $('workspace').disabled = false;
    }
    if (changed || !$('error').hidden) {
      paintDevices();
      paint();
    }
    $('updated').textContent = new Date().toLocaleTimeString('zh-CN', {hour12: false}) + ' 更新';
    $('error').hidden = true;
  } catch {
    $('error').hidden = false;
    $('error').textContent = '进度读取失败，正在重连';
  } finally {
    loading = false;
    $('refresh').classList.remove('busy');
  }
}

$('workspace').onchange = () => {filter = ''; selectBlock(null); paint();};
$('refresh').onclick = refresh;
refresh();
setInterval(refresh, 15000);
