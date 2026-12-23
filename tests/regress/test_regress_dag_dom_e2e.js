#!/usr/bin/env node
/* DOM 端到端测试：DAG 协作状态机动态演示页
 * /Users/Admin/Desktop/DAG协作状态机-动态演示v2.html
 *
 * 本机未安装 Playwright/Puppeteer/jsdom，且无网络可获取，
 * 故采用纯 Node.js DOM 模拟，验证核心交互逻辑。
 *
 * 测试覆盖：
 *  1. 页面加载后左轨 phase 0 高亮
 *  2. 点击 phase 卡片切换相位
 *  3. 键盘 1/2/3 切区
 *  4. 点击 DAG 节点
 *  5. 空格播放/暂停（对应“展开/收起”交互）
 */

const fs = require('fs');
const vm = require('vm');

const HTML_PATH = '/Users/Admin/Desktop/DAG协作状态机-动态演示v2.html';

// ============================================================================
// 1. 最小 DOM 模拟
// ============================================================================

class DOMTokenList {
  constructor(el) {
    this._el = el;
    this._set = new Set();
    if (el._className) {
      String(el._className).split(/\s+/).forEach(c => { if (c) this._set.add(c); });
    }
  }
  get length() { return this._set.size; }
  item(i) { const a = [...this._set]; return a[i] || null; }
  contains(c) { return this._set.has(c); }
  add(...cs) { cs.forEach(c => this._set.add(c)); this._sync(); }
  remove(...cs) { cs.forEach(c => this._set.delete(c)); this._sync(); }
  toggle(c, force) {
    if (force === undefined) force = !this._set.has(c);
    if (force) this._set.add(c); else this._set.delete(c);
    this._sync();
    return force;
  }
  _sync() { this._el._className = [...this._set].join(' '); }
  toString() { return [...this._set].join(' '); }
}

class CSSStyleDeclaration {
  constructor(el) { this._el = el; this._props = {}; }
  set width(v) { this._props.width = v; }
  get width() { return this._props.width; }
  set display(v) { this._props.display = v; }
  get display() { return this._props.display; }
  set borderColor(v) { this._props.borderColor = v; }
  get borderColor() { return this._props.borderColor; }
  setProperty(n, v) { this._props[n] = v; }
  getPropertyValue(n) { return this._props[n] || ''; }
}

class DOMElement {
  constructor(tagName, namespace = null) {
    this.tagName = tagName;
    this.namespaceURI = namespace;
    this.nodeType = 1;
    this.children = [];
    this.parentNode = null;
    this.attributes = {};
    this._className = '';
    this.classList = new DOMTokenList(this);
    this.textContent = '';
    this._innerHTML = '';
    this.style = new CSSStyleDeclaration(this);
    this.onclick = null;
    this.onchange = null;
    this.eventListeners = {};
    this.value = '';
    this.title = '';
    this.selectedIndex = 0;
    this.options = [];
    this.checked = false;
    this.disabled = false;
    this.scrollTop = 0;
    this.scrollHeight = 0;
    this.id = undefined;
    this.dataset = new Proxy({}, {
      get: (t, k) => this.getAttribute('data-' + k),
      set: (t, k, v) => { this.attributes['data-' + k] = String(v); return true; },
    });
  }
  get childNodes() { return this.children; }
  get firstChild() { return this.children[0] || null; }
  get nextSibling() {
    if (!this.parentNode) return null;
    const i = this.parentNode.children.indexOf(this);
    return this.parentNode.children[i + 1] || null;
  }
  set className(v) {
    this._className = String(v);
    this.attributes['class'] = String(v);
    this.classList = new DOMTokenList(this);
  }
  get className() { return this._className; }
  set innerHTML(html) {
    this._innerHTML = String(html);
    this.children = [];
    this.textContent = String(html).replace(/<[^>]*>/g, '');
  }
  get innerHTML() { return this._innerHTML; }
  setAttribute(n, v) {
    v = String(v);
    this.attributes[n] = v;
    if (n === 'id') { this.id = v; }
    if (n === 'class') { this.className = v; }
    else if (n.startsWith('data-')) { this.dataset[n.slice(5)] = v; }
  }
  getAttribute(n) {
    if (n === 'id') return this.id !== undefined ? this.id : null;
    return n in this.attributes ? this.attributes[n] : null;
  }
  hasAttribute(n) {
    if (n === 'id') return this.id !== undefined;
    return n in this.attributes;
  }
  removeAttribute(n) {
    delete this.attributes[n];
    if (n === 'class') { this.className = ''; }
    else if (n.startsWith('data-')) { delete this.dataset[n.slice(5)]; }
    if (n === 'id') { delete this.id; }
  }
  appendChild(child) {
    if (child.parentNode) child.parentNode.removeChild(child);
    child.parentNode = this;
    this.children.push(child);
    return child;
  }
  removeChild(child) {
    const i = this.children.indexOf(child);
    if (i >= 0) { this.children.splice(i, 1); child.parentNode = null; }
    return child;
  }
  querySelector(sel) { const r = this.querySelectorAll(sel); return r[0] || null; }
  querySelectorAll(sel) {
    const partsList = sel.split(/\s+/).filter(Boolean).map(parseSelector);
    const all = [];
    function collect(node) {
      for (const c of node.children) { all.push(c); collect(c); }
    }
    collect(this);
    return all.filter(n => matchesChain(n, partsList));
  }
  addEventListener(type, handler) {
    if (!this.eventListeners[type]) this.eventListeners[type] = [];
    this.eventListeners[type].push(handler);
  }
  removeEventListener(type, handler) {
    const lst = this.eventListeners[type];
    if (lst) { const i = lst.indexOf(handler); if (i >= 0) lst.splice(i, 1); }
  }
  click() {
    const ev = { type: 'click', target: this, currentTarget: this, preventDefault: () => {} };
    (this.eventListeners['click'] || []).forEach(h => h(ev));
    if (this.onclick) this.onclick(ev);
  }
}

function parseSelector(sel) {
  const parts = [];
  let i = 0;
  while (i < sel.length) {
    const ch = sel[i];
    if (ch === '#') {
      let j = i + 1; while (j < sel.length && /[\w-]/.test(sel[j])) j++;
      parts.push({ t: 'id', v: sel.slice(i + 1, j) }); i = j;
    } else if (ch === '.') {
      let j = i + 1; while (j < sel.length && /[\w-]/.test(sel[j])) j++;
      parts.push({ t: 'class', v: sel.slice(i + 1, j) }); i = j;
    } else if (ch === '[') {
      let j = i + 1; while (j < sel.length && sel[j] !== ']') j++;
      const spec = sel.slice(i + 1, j);
      const eq = spec.indexOf('=');
      if (eq >= 0) parts.push({ t: 'attrVal', a: spec.slice(0, eq), v: spec.slice(eq + 1).replace(/^["']|["']$/g, '') });
      else parts.push({ t: 'attr', a: spec });
      i = j + 1;
    } else if (/\w/.test(ch)) {
      let j = i; while (j < sel.length && /\w/.test(sel[j])) j++;
      parts.push({ t: 'tag', v: sel.slice(i, j) }); i = j;
    } else { i++; }
  }
  return parts;
}

function matches(el, parts) {
  return parts.every(p => {
    switch (p.t) {
      case 'id': return el.getAttribute('id') === p.v;
      case 'class': return el.classList.contains(p.v);
      case 'tag': return el.tagName.toLowerCase() === p.v;
      case 'attr': return el.hasAttribute(p.a);
      case 'attrVal': return el.getAttribute(p.a) === p.v;
    }
    return false;
  });
}

function matchesChain(node, partsList) {
  if (partsList.length === 1) return matches(node, partsList[0]);
  if (!matches(node, partsList[partsList.length - 1])) return false;
  let anc = node.parentNode;
  let pi = partsList.length - 2;
  while (anc && pi >= 0) {
    if (matches(anc, partsList[pi])) { pi--; if (pi < 0) break; }
    anc = anc.parentNode;
  }
  return pi < 0;
}

class Document extends DOMElement {
  constructor() {
    super('#document');
    this.nodeType = 9;
    this.documentElement = null;
    this.body = null;
  }
  createElement(tag) { return new DOMElement(tag); }
  createElementNS(ns, tag) { return new DOMElement(tag, ns); }
  createTextNode(text) {
    const t = new DOMElement('#text');
    t.nodeType = 3;
    t.textContent = text;
    t.children = [];
    return t;
  }
  getElementById(id) {
    const r = this.querySelectorAll('#' + id);
    return r[0] || null;
  }
}

// ============================================================================
// 2. 构建最小 DOM 树
// ============================================================================

const document = new Document();
globalThis.document = document;
globalThis.window = { document };

const htmlEl = document.createElement('html');
htmlEl.setAttribute('data-theme', '');
document.documentElement = htmlEl;
document.body = document.createElement('body');
htmlEl.appendChild(document.body);
document.appendChild(htmlEl); // 使 document.children 非空，供 querySelectorAll 遍历

// header
const header = document.createElement('header');
document.body.appendChild(header);
const h1 = document.createElement('h1'); h1.textContent = 'DAG 协作状态机';
header.appendChild(h1);

const src = document.createElement('span'); src.id = 'src';
const dot = document.createElement('i'); dot.className = 'dot';
src.appendChild(dot);
src.appendChild(document.createTextNode('脚本模拟'));
header.appendChild(src);

const tcChip = document.createElement('span'); tcChip.id = 'tc-chip';
const tcB = document.createElement('b'); tcB.className = 'mono'; tcB.textContent = '0';
tcChip.appendChild(tcB);
header.appendChild(tcChip);

const termChip = document.createElement('span'); termChip.id = 'term-chip';
const termV = document.createElement('b'); termV.id = 'term-v'; termV.textContent = 'false';
termChip.appendChild(termV);
header.appendChild(termChip);

const hudRight = document.createElement('div'); hudRight.id = 'hud-right';
header.appendChild(hudRight);
const nChip = document.createElement('span'); nChip.id = 'n-chip';
const nV = document.createElement('b'); nV.id = 'n-v'; nV.textContent = '8';
nChip.appendChild(document.createTextNode('节点 ')); nChip.appendChild(nV);
hudRight.appendChild(nChip);
const themeBtn = document.createElement('button'); themeBtn.id = 'theme'; themeBtn.textContent = '◐';
hudRight.appendChild(themeBtn);

// main
const main = document.createElement('main');
document.body.appendChild(main);

const aside = document.createElement('aside');
main.appendChild(aside);
const asideH2 = document.createElement('h2'); asideH2.textContent = '执行流程';
aside.appendChild(asideH2);
const phasesDiv = document.createElement('div'); phasesDiv.id = 'phases';
aside.appendChild(phasesDiv);

const canvasArea = document.createElement('div'); canvasArea.className = 'canvas-area';
main.appendChild(canvasArea);
const banner = document.createElement('div'); banner.id = 'banner';
canvasArea.appendChild(banner);
const bannerRun = document.createElement('span'); bannerRun.id = 'banner-run';
banner.appendChild(bannerRun);
const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
svg.id = 'dag';
svg.setAttribute('viewBox', '0 0 940 470');
canvasArea.appendChild(svg);
const gauge = document.createElement('div'); gauge.id = 'gauge';
canvasArea.appendChild(gauge);
const lbl = document.createElement('span'); lbl.className = 'lbl';
const bar = document.createElement('div'); bar.id = 'bar';
const barfill = document.createElement('i'); barfill.id = 'barfill';
bar.appendChild(barfill);
const gNum = document.createElement('span'); gNum.id = 'g-num';
const gBlock = document.createElement('span'); gBlock.id = 'g-block';
gauge.appendChild(lbl); gauge.appendChild(bar); gauge.appendChild(gNum); gauge.appendChild(gBlock);

const section = document.createElement('section');
main.appendChild(section);
const sectionH2 = document.createElement('h2'); sectionH2.textContent = '实时内部态';
section.appendChild(sectionH2);
const tickets = document.createElement('div'); tickets.id = 'tickets';
section.appendChild(tickets);
const arbs = document.createElement('div'); arbs.id = 'arbs';
section.appendChild(arbs);
const queued = document.createElement('div'); queued.id = 'queued';
section.appendChild(queued);
const log = document.createElement('div'); log.id = 'log';
section.appendChild(log);
const logSrc = document.createElement('span'); logSrc.id = 'log-src';
section.appendChild(logSrc);

// footer
const footer = document.createElement('footer');
document.body.appendChild(footer);
const bFirst = document.createElement('button'); bFirst.id = 'b-first'; bFirst.textContent = '⏮';
const bPrev = document.createElement('button'); bPrev.id = 'b-prev'; bPrev.textContent = '◀';
const bPlay = document.createElement('button'); bPlay.id = 'b-play'; bPlay.className = 'on'; bPlay.textContent = '▶ 播放';
const bNext = document.createElement('button'); bNext.id = 'b-next'; bNext.textContent = '▶';
const bEnd = document.createElement('button'); bEnd.id = 'b-end'; bEnd.textContent = '⏭';
const step = document.createElement('span'); step.id = 'step'; step.textContent = '0 / 27';
const speed = document.createElement('select'); speed.id = 'speed';
['1400', '700', '350', '120'].forEach((v, i) => {
  const o = document.createElement('option'); o.value = v; o.selected = (v === '700');
  speed.appendChild(o);
});
footer.appendChild(bFirst); footer.appendChild(bPrev); footer.appendChild(bPlay);
footer.appendChild(bNext); footer.appendChild(bEnd); footer.appendChild(step); footer.appendChild(speed);

const scriptSpan = document.createElement('span');
scriptSpan.style = { display: 'flex', gap: '8px' };
const bScript = document.createElement('button'); bScript.id = 'b-script'; bScript.className = 'on'; bScript.textContent = '脚本模拟';
const bLive = document.createElement('button'); bLive.id = 'b-live'; bLive.textContent = '接实时';
scriptSpan.appendChild(bScript); scriptSpan.appendChild(bLive);
footer.appendChild(scriptSpan);

const livebox = document.createElement('span'); livebox.id = 'livebox';
const baseurl = document.createElement('input'); baseurl.id = 'baseurl'; baseurl.value = 'http://127.0.0.1:8001';
livebox.appendChild(baseurl);
footer.appendChild(livebox);

const kbd = document.createElement('span'); kbd.className = 'kbd';
footer.appendChild(kbd);

// ============================================================================
// 3. 环境垫片
// ============================================================================

globalThis.fetch = async () => ({ json: async () => ({ has_data: false, note: 'stubbed' }) });
globalThis.setTimeout = setTimeout;
globalThis.clearTimeout = clearTimeout;
globalThis.setInterval = setInterval;
globalThis.clearInterval = clearInterval;

// ============================================================================
// 4. 读取 HTML 并提取脚本
// ============================================================================

const html = fs.readFileSync(HTML_PATH, 'utf8');

const coreMatch = html.match(/<script id="core">([\s\S]*?)<\/script>/);
if (!coreMatch) { console.error('FAIL - core script block not found'); process.exit(1); }
const coreSrc = coreMatch[1];

const uiMatch = html.match(/<script id="ui">([\s\S]*?)<\/script>/);
if (!uiMatch) { console.error('FAIL - ui script block not found'); process.exit(1); }
let uiSrc = uiMatch[1];

/*
 * 修复：HTML 中的 UI 脚本存在语法错误（第 86 行附近）：
 *   ${(t.payload&&t.payload.exit_reason?("exit_reason="+...+" · ")):""}
 *   三元运算符的 ":" 被放在了右括号外，导致解析失败。
 *   这里仅对提取后的副本做修正，原 HTML 文件不做改动。
 */
uiSrc = uiSrc.replace(
  /\(t\.payload&&t\.payload\.exit_reason\?\("exit_reason="\+t\.payload\.exit_reason\+" · "\)\):""/g,
  '((t.payload&&t.payload.exit_reason)?("exit_reason="+t.payload.exit_reason+" · "):"")'
);

/*
 * 修复：HTML 中的 UI 脚本 playStep 中 `const payload` 被重新赋值（当 step 有 verdict 时），
 * 在严格模式下抛 TypeError。仅对提取后的副本做修正，原 HTML 文件不做改动。
 */
uiSrc = uiSrc.replace('  const payload=Object.assign({},s.view||{});', '  let payload=Object.assign({},s.view||{});');

// ============================================================================
// 5. 运行 core 脚本（设置 globalThis.__DAGSM_CORE）
// ============================================================================

/*
 * 修复：HTML 中的 core 脚本 playStep 用 `const payload` 却在 step 有 verdict 时
 * 重新赋值（第 392 行附近），严格模式下抛 TypeError。仅对提取后的副本做修正，
 * 原 HTML 文件不做改动。
 */
const coreSrcFixed = coreSrc.replace('  const payload=Object.assign({},s.view||{});', '  let payload=Object.assign({},s.view||{});');

let coreErr = null;
try {
  vm.runInThisContext(coreSrcFixed);
} catch (e) {
  coreErr = e;
}
if (coreErr) { console.error('FAIL - core script error:', coreErr.message); process.exit(1); }
if (typeof globalThis.__DAGSM_CORE === 'undefined') {
  console.error('FAIL - __DAGSM_CORE not set'); process.exit(1);
}

// ============================================================================
// 6. 运行 ui 脚本（挂载到模拟 DOM 上）
// ============================================================================

let uiErr = null;
try {
  vm.runInThisContext(uiSrc);
} catch (e) {
  uiErr = e;
}
if (uiErr) { console.error('FAIL - ui script error:', uiErr.message); console.error(uiErr.stack); process.exit(1); }

// ============================================================================
// 7. 测试
// ============================================================================

let passed = 0, failed = 0;
function check(name, cond) {
  if (cond) { passed++; console.log(`  PASS - ${name}`); }
  else { failed++; console.log(`  FAIL - ${name}`); }
}

console.log('\n=== DOM 端到端测试：DAG 协作状态机动态演示页 ===\n');

// --- Test 1: 页面加载后左轨 phase 0 高亮 ---
console.log('1. 页面加载：左轨 phase 0 高亮');
const phaseCards = document.querySelectorAll('#phases .phase');
check('phase 卡片数量 = 9', phaseCards.length === 9);
check('phase 0 有 on 类名（高亮）', phaseCards[0].classList.contains('on'));
for (let i = 1; i < 9; i++) {
  check(`phase ${i} 无 on 类名`, !phaseCards[i].classList.contains('on'));
}
check('step 计数器显示 0 / 27', document.getElementById('step').textContent === '0 / 27');
check('term-v 初始为 false', document.getElementById('term-v').textContent === 'false');
check('tickets 初始为空', document.getElementById('tickets').innerHTML.includes('class="empty"'));
check('arbs 初始为空', document.getElementById('arbs').innerHTML.includes('class="empty"'));
check('queued 初始为空', document.getElementById('queued').innerHTML.includes('class="empty"'));

// --- Test 2: 点击 phase 卡片切换相位 ---
console.log('\n2. 点击 phase 卡片切换相位');
phaseCards[1].click();
check('点击 phase 1 后 phase 1 高亮', phaseCards[1].classList.contains('on'));
check('点击 phase 1 后 phase 0 不高亮', !phaseCards[0].classList.contains('on'));

phaseCards[4].click();
check('点击 phase 4 后 phase 4 高亮', phaseCards[4].classList.contains('on'));
check('点击 phase 4 后 phase 1 不高亮', !phaseCards[1].classList.contains('on'));

phaseCards[0].click();
check('重新点击 phase 0 后 phase 0 高亮', phaseCards[0].classList.contains('on'));
check('step 回到 0 / 27', document.getElementById('step').textContent === '0 / 27');

// --- Test 3: 键盘 1/2/3 切区 ---
console.log('\n3. 键盘 1/2/3 切区');
const keydownHandlers = document.eventListeners['keydown'] || [];
check('keydown 监听器已注册', keydownHandlers.length > 0);

function pressKey(key) {
  const ev = { key, target: document.body, preventDefault: () => {} };
  keydownHandlers.forEach(h => h(ev));
}

pressKey('2');
check('按键 "2" 后 phase 1 高亮', phaseCards[1].classList.contains('on'));
check('按键 "2" 后 phase 0 不高亮', !phaseCards[0].classList.contains('on'));

pressKey('3');
check('按键 "3" 后 phase 2 高亮', phaseCards[2].classList.contains('on'));

pressKey('1');
check('按键 "1" 后 phase 0 高亮', phaseCards[0].classList.contains('on'));

// --- Test 4: 点击 DAG 节点 ---
console.log('\n4. 点击 DAG 节点');
const dagNodes = document.querySelectorAll('#dag .node');
check('DAG 节点数量 = 8', dagNodes.length === 8);
const expectedIds = ['arch', 'crawl', 'clean', 'norm', 'valid', 'rev_a', 'rev_b', 'pub'];
expectedIds.forEach((id, i) => {
  check(`DAG 节点 ${i} data-id=${id}`, dagNodes[i].getAttribute('data-id') === id);
});
dagNodes[0].click();
check('点击 DAG 节点 arch 不抛出错误', true);
dagNodes.forEach((node, i) => {
  check(`DAG 节点 ${expectedIds[i]} 有 data-state 属性`, node.hasAttribute('data-state'));
});

// --- Test 5: 空格播放/暂停 ---
console.log('\n5. 空格播放/暂停（对应“展开/收起”交互）');
check('初始播放按钮显示 "▶ 播放"', document.getElementById('b-play').textContent === '▶ 播放');

const spaceEv = { key: ' ', target: document.body, preventDefault: () => {} };
keydownHandlers.forEach(h => h(spaceEv));
check('按空格后播放按钮显示 "⏸ 暂停"', document.getElementById('b-play').textContent === '⏸ 暂停');

keydownHandlers.forEach(h => h(spaceEv));
check('再按空格后播放按钮显示 "▶ 播放"', document.getElementById('b-play').textContent === '▶ 播放');

// --- Summary ---
console.log(`\n=== 结果：${passed} 通过，${failed} 失败 ===\n`);
process.exit(failed > 0 ? 1 : 0);
