'use strict';
/* grapl web UI. The browser edits the graph document; the server resolves names,
 * lints, diffs and generates, and returns an analysis that drives the drawing. */

const S = {
  doc: null, analysis: null, errors: [], path: null, baseline: '', outputDir: '', workspace: null,
  sel: null, undo: [], redo: [], view: { x: 40, y: 50, k: 1 }, tab: 'issues',
  showSvc: true, showPkg: true, filter: '', lastDiff: null, lastConform: null, lastPlan: null,
  planFile: null, auto: {}, dir: 'TB', focus: false,
  fanout: 0, collapsed: new Set(), hiddenHubs: 0, groupBy: 'none', expanded: new Set(), bundle: false,
};
const SECTIONS = ['publishers', 'subscriptions', 'service_servers', 'service_clients', 'action_servers', 'action_clients'];
const SECTION_LABEL = {
  publishers: 'Publishers', subscriptions: 'Subscriptions', service_servers: 'Service servers',
  service_clients: 'Service clients', action_servers: 'Action servers', action_clients: 'Action clients',
};
const TYPE_KIND = { publishers: 'msg', subscriptions: 'msg', service_servers: 'srv', service_clients: 'srv', action_servers: 'action', action_clients: 'action' };
const PARAM_TYPES = ['bool', 'int', 'double', 'string', 'bool_array', 'byte_array', 'int_array', 'double_array', 'string_array'];
const QOS_PRESETS = {
  'default (10, reliable)': { history: 'KEEP_LAST', depth: 10, reliability: 'RELIABLE', durability: 'VOLATILE' },
  'sensor data (5, best effort)': { history: 'KEEP_LAST', depth: 5, reliability: 'BEST_EFFORT', durability: 'VOLATILE' },
  'latched (1, transient local)': { history: 'KEEP_LAST', depth: 1, reliability: 'RELIABLE', durability: 'TRANSIENT_LOCAL' },
  'system default': { history: 'SYSTEM_DEFAULT', reliability: 'SYSTEM_DEFAULT' },
};
const BASES = { node: 'nodl://rclcpp/node', lifecycle_node: 'nodl://rclcpp_lifecycle/lifecycle_node' };
const CONTAINER_EXECUTABLES = ['component_container', 'component_container_mt', 'component_container_isolated'];
const SVGNS = 'http://www.w3.org/2000/svg';

// ---------------------------------------------------------------------------
// helpers
// ---------------------------------------------------------------------------

const $ = (s, r = document) => r.querySelector(s);
const clone = (o) => JSON.parse(JSON.stringify(o));

function h(tag, attrs, ...kids) {
  const svg = tag.startsWith('svg:');
  const el = svg ? document.createElementNS(SVGNS, tag.slice(4)) : document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === undefined || v === null || v === false) continue;
    if (k.startsWith('on')) el.addEventListener(k.slice(2), v);
    else if (k === 'class') el.setAttribute('class', v);
    else if (k === 'style' && typeof v === 'object') Object.assign(el.style, v);
    else if (!svg && (k === 'value' || k === 'checked' || k === 'selected')) el[k] = v;
    else el.setAttribute(k, v === true ? '' : v);
  }
  for (const kid of kids.flat(Infinity)) {
    if (kid === undefined || kid === null || kid === false) continue;
    el.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return el;
}

function fill(el, ...kids) {
  el.replaceChildren(...kids.flat(Infinity).filter((k) => k !== null && k !== undefined && k !== false));
}

async function api(method, path, body) {
  const r = await fetch('/api/' + path, {
    method, headers: { 'Content-Type': 'application/json' }, body: body === undefined ? undefined : JSON.stringify(body),
  });
  const j = await r.json();
  if (!r.ok) throw new Error(j.error || r.statusText);
  return j;
}

function status(msg, kind = '') {
  const el = $('#status');
  el.textContent = msg;
  el.className = kind;
  el.title = msg;
}

async function guarded(label, fn) {
  status(label + '…');
  try {
    const r = await fn();
    status(label + ' done', 'ok');
    return r;
  } catch (e) {
    status(label + ' failed: ' + e.message, 'err');
    alert(label + ' failed:\n' + e.message);
    return null;
  }
}

function hue(str) {
  let x = 0;
  for (const c of str) x = (x * 31 + c.charCodeAt(0)) >>> 0;
  return x % 360;
}
const pkgColor = (pkg, l = 45) => `hsl(${hue(pkg)}, 55%, ${l}%)`;

function splitFqn(fqn) {
  const i = fqn.lastIndexOf('/');
  return [i <= 0 ? '/' : fqn.slice(0, i), fqn.slice(i + 1)];
}

function resolveName(name, fqn) {
  const [ns] = splitFqn(fqn);
  let r;
  if (name.startsWith('/')) r = name;
  else if (name === '~') r = fqn;
  else if (name.startsWith('~/')) r = `${fqn}/${name.slice(2)}`;
  else r = ns === '/' ? `/${name}` : `${ns}/${name}`;
  return r.replace(/\/+$/, '') || '/';
}

function relativise(name, fqn) {
  const [ns] = splitFqn(fqn);
  if (name.startsWith(fqn + '/')) return '~/' + name.slice(fqn.length + 1);
  const prefix = ns === '/' ? '/' : ns + '/';
  return name.startsWith(prefix) ? name.slice(prefix.length) : name;
}

const isIdent = (s) => /^[A-Za-z_][A-Za-z0-9_]*$/.test(s);
const isFqn = (s) => /^\/([A-Za-z_][A-Za-z0-9_]*)(\/[A-Za-z_][A-Za-z0-9_]*)*$/.test(s);
const isRosName = (s) => /^[A-Za-z]$|^[/~A-Za-z][A-Za-z0-9_/]*[A-Za-z0-9_]$/.test(s);

function qosSummary(q) {
  if (!q) return 'qos: default';
  const parts = [q.history === 'KEEP_LAST' ? `depth ${q.depth}` : (q.history || '').toLowerCase()];
  parts.push((q.reliability || '').toLowerCase().replace('_', ' '));
  if (q.durability && q.durability !== 'VOLATILE') parts.push(q.durability.toLowerCase().replace('_', ' '));
  if (q.deadline_ns) parts.push(`deadline ${q.deadline_ns / 1e6}ms`);
  return parts.join(' · ');
}

// ---------------------------------------------------------------------------
// document access
// ---------------------------------------------------------------------------

function defOf(doc, ref) {
  const [p, n] = ref.split('/');
  return doc.packages?.[p]?.nodes?.[n];
}
function allDefs(doc) {
  const out = [];
  for (const [p, pkg] of Object.entries(doc.packages || {})) for (const n of Object.keys(pkg.nodes || {})) out.push(`${p}/${n}`);
  return out.sort();
}
function instancesOf(doc, ref) {
  return Object.keys(doc.instances || {}).filter((f) => doc.instances[f].node === ref);
}
function ensureShape(doc) {
  for (const k of ['packages', 'instances', 'containers', 'topics']) doc[k] = doc[k] || {};
  doc.layout = doc.layout || {};
  for (const p of Object.values(doc.packages)) p.nodes = p.nodes || {};
  return doc;
}

// ---------------------------------------------------------------------------
// state changes
// ---------------------------------------------------------------------------

function commit(fn) {
  S.undo.push(JSON.stringify(S.doc));
  if (S.undo.length > 300) S.undo.shift();
  S.redo = [];
  fn(S.doc);
  ensureShape(S.doc);
  changed();
}

let pushTimer = null;
function changed() {
  renderAll();
  clearTimeout(pushTimer);
  pushTimer = setTimeout(pushDoc, 200);
}

async function pushDoc() {
  try {
    const r = await api('PUT', 'doc', { doc: S.doc });
    S.errors = r.errors;
    if (r.analysis) S.analysis = r.analysis;
    renderAll();
  } catch (e) {
    status('sync failed: ' + e.message, 'err');
  }
}

function undo() {
  if (!S.undo.length) return;
  S.redo.push(JSON.stringify(S.doc));
  S.doc = JSON.parse(S.undo.pop());
  changed();
}
function redo() {
  if (!S.redo.length) return;
  S.undo.push(JSON.stringify(S.doc));
  S.doc = JSON.parse(S.redo.pop());
  changed();
}

function applyState(st) {
  S.doc = ensureShape(st.doc);
  S.analysis = st.analysis;
  S.errors = st.errors || [];
  S.path = st.path;
  S.baseline = st.baseline || '';
  S.outputDir = st.output_dir;
  S.workspace = st.workspace;
  S.undo = [];
  S.redo = [];
  S.sel = null;
  const hubs = Object.keys(st.analysis?.services || {}).length + Object.keys(st.analysis?.actions || {}).length;
  S.showSvc = hubs <= 100;
  $('#opt-services').checked = S.showSvc;
  const large = Object.keys(S.doc.instances).length > 60;
  S.fanout = large ? 12 : 0;
  $('#opt-fanout').value = S.fanout;
  collapseDepth(large ? 1 : 0);
  const packages = Object.keys(S.doc.packages).length;
  setGroupBy(packages > 1 ? 'package' : large ? 'container' : 'none');
  S.bundle = S.groupBy === 'package';
  $('#opt-bundle').checked = S.bundle;
  S.focus = large;
  $('#opt-focus').checked = S.focus;
  renderAll();
  setTimeout(fit, 0);
}

function select(kind, id) {
  const refit = S.focus;
  S.sel = kind ? { kind, id } : null;
  if (refit) setTimeout(fit, 0);
  history.replaceState(null, '', kind && kind !== 'graph' ? `#${kind}:${id}` : location.pathname);
  renderAll();
}

// ---------------------------------------------------------------------------
// graph model + layout
// ---------------------------------------------------------------------------

// --- node grouping (S.groupBy): each group is one block until expanded ---------------------

function nodeGroupKey(fqn) {
  const inst = S.doc.instances[fqn];
  if (!inst) return null;
  if (S.groupBy === 'package') return 'package:' + inst.node.split('/')[0];
  if (S.groupBy === 'container') {
    return inst.container && S.doc.containers[inst.container] ? 'container:' + inst.container : null;
  }
  if (S.groupBy === 'namespace') {
    const [ns] = splitFqn(fqn);
    return ns === '/' ? null : 'ns:/' + ns.split('/')[1];
  }
  return null;
}

// Nodes belonging to a package / container / namespace, whatever the current grouping.
function membersOf(kind, id) {
  return Object.keys(S.doc.instances).filter((f) => {
    const inst = S.doc.instances[f];
    if (kind === 'package') return inst.node.split('/')[0] === id;
    if (kind === 'container') return inst.container === id;
    if (kind === 'ns') return splitFqn(f)[0] === id || splitFqn(f)[0].startsWith(id + '/');
    return false;
  }).sort();
}

function setGroupBy(mode) {
  S.groupBy = mode;
  S.expanded = new Set();
  $('#opt-group').value = mode;
}

function toggleGroup(key) {
  if (S.expanded.has(key)) S.expanded.delete(key); else S.expanded.add(key);
  renderAll();
}

// Expand / collapse button for a group, when the current grouping makes it a block.
function groupToggle(key) {
  const members = Object.keys(S.doc.instances).filter((f) => nodeGroupKey(f) === key);
  if (!members.length) return null;
  return S.expanded.has(key)
    ? btn('Collapse into block', () => toggleGroup(key))
    : btn(`Expand (${members.length} nodes)`, () => toggleGroup(key), 'primary');
}

// --- topic grouping by namespace (S.collapsed) -------------------------------------------

// Outermost collapsed namespace prefix containing ``name``'s namespace, or null.
function collapsedPrefix(name) {
  const [ns] = splitFqn(name);
  let best = null;
  for (const p of S.collapsed) {
    if ((ns === p || ns.startsWith(p + '/')) && (!best || p.length < best.length)) best = p;
  }
  return best;
}

// Namespace prefixes ('/a', '/a/b', ...) of topics, services and actions, with counts.
function namespaces() {
  const counts = {};
  const A = S.analysis || {};
  const names = [...Object.keys(A.topics || {}), ...Object.keys(A.services || {}), ...Object.keys(A.actions || {})];
  for (const name of names) {
    const [ns] = splitFqn(name);
    if (ns === '/') continue;
    const parts = ns.split('/').filter(Boolean);
    for (let i = 1; i <= parts.length; i++) {
      const p = '/' + parts.slice(0, i).join('/');
      counts[p] = (counts[p] || 0) + 1;
    }
  }
  return counts;
}

function collapseDepth(depth) {
  S.collapsed = new Set(depth ? Object.keys(namespaces()).filter((p) => p.split('/').length - 1 === depth) : []);
  $('#opt-topicns').value = String(depth);
}

function toggleCollapsed(prefix) {
  if (S.collapsed.has(prefix)) S.collapsed.delete(prefix); else S.collapsed.add(prefix);
  $('#opt-topicns').value = 'custom';
  renderAll();
}

function graphModel() {
  const A = S.analysis || { instances: {}, topics: {}, services: {}, actions: {} };
  const doc = S.doc;
  const items = new Map();
  const sel = S.sel ? `${S.sel.kind}:${S.sel.id}` : null;
  const nodeId = {}; // fqn -> drawn item id (node, namespace group or container group)
  const hubId = {}; // topic/service/action name -> drawn item id
  const groups = {};
  for (const fqn of Object.keys(doc.instances).sort()) {
    const inst = doc.instances[fqn];
    const pkg = inst.node.split('/')[0];
    const ai = A.instances[fqn] || {};
    const bad = !!ai.error || !defOf(doc, inst.node);
    let gid = nodeGroupKey(fqn);
    if (gid && S.expanded.has(gid)) gid = null;
    if (gid) {
      nodeId[fqn] = gid;
      const grp = groups[gid] = groups[gid] || { members: [], pkgs: new Set(), bad: false };
      grp.members.push(fqn);
      grp.pkgs.add(pkg);
      grp.bad = grp.bad || bad;
      continue;
    }
    const [ns, short] = splitFqn(fqn);
    const label = short;
    const sub = `${ns === '/' ? '' : ns + ' · '}${inst.node}`;
    const w = Math.max(150, Math.max(label.length * 7.6, sub.length * 6.0) + 30);
    nodeId[fqn] = 'node:' + fqn;
    items.set('node:' + fqn, {
      id: 'node:' + fqn, kind: 'node', fqn, label, sub, pkg, w, h: 42, bad,
      lifecycle: ai.base === 'lifecycle_node', container: inst.container,
      external: !!doc.packages[pkg]?.external,
    });
  }
  for (const [gid, grp] of Object.entries(groups)) {
    const kind = gid.slice(0, gid.indexOf(':'));
    const name = gid.slice(kind.length + 1);
    const label = kind === 'container' ? '⧉ ' + name : kind === 'ns' ? name + '/*' : name;
    items.set(gid, {
      id: gid, kind, name, label, members: grp.members, bad: grp.bad,
      pkg: kind === 'package' ? name : grp.pkgs.size === 1 ? [...grp.pkgs][0] : null,
      external: kind === 'package' && !!doc.packages[name]?.external,
      w: 170, h: 50,
    });
  }
  S.hiddenHubs = 0;
  const hubGroups = {};
  const addHub = (kind, name, entry, refs, bad) => {
    const id = `${kind}:${name}`;
    const ends = new Set(refs.map((r) => nodeId[r.node]));
    const internal = refs.length > 0 && ends.size === 1 && !String([...ends][0]).startsWith('node:');
    const fanout = S.fanout > 0 && refs.length > S.fanout;
    if ((internal || fanout) && id !== sel) {
      S.hiddenHubs++;
      return null;
    }
    const prefix = collapsedPrefix(name);
    if (prefix && id !== sel) {
      const gid = 'tgroup:' + prefix;
      const g = hubGroups[gid] = hubGroups[gid] || { prefix, names: [], bad: false };
      g.names.push(`${kind}:${name}`);
      g.bad = g.bad || bad;
      hubId[name] = gid;
      return gid;
    }
    items.set(id, { id, kind, name, label: name, w: Math.max(80, name.length * 7 + 26), h: 26, bad, types: entry.types });
    hubId[name] = id;
    return id;
  };
  const edgeMap = new Map();
  const addEdge = (from, to, kind, bad, topic) => {
    if (!from || !to || from === to) return;
    const key = `${from}|${to}|${kind}`;
    const e = edgeMap.get(key) || edgeMap.set(key, { from, to, kind, bad: false, topics: new Set() }).get(key);
    e.bad = e.bad || bad;
    if (topic) e.topics.add(topic);
  };
  // Bundling: a topic/service whose both sides are present becomes direct block -> block arrows.
  const bundled = (kind, name, refs, sources, sinks, flowKind, isBad) => {
    if (!S.bundle || !sources.length || !sinks.length || `${kind}:${name}` === sel) return false;
    if (S.fanout > 0 && refs.length > S.fanout) { S.hiddenHubs++; return true; }
    for (const a of sources) for (const b of sinks) addEdge(nodeId[a.node], nodeId[b.node], flowKind, isBad(a, b), name);
    hubId[name] = null;
    return true;
  };
  for (const [name, t] of Object.entries(A.topics || {})) {
    const badPairs = t.incompatible || [];
    const isBad = (a, b) => badPairs.some((x) => x.publisher === a.node && x.subscription === b.node);
    if (bundled('topic', name, [...t.publishers, ...t.subscriptions], t.publishers, t.subscriptions, 'flow', isBad)) continue;
    const id = addHub('topic', name, t, [...t.publishers, ...t.subscriptions], t.types.length > 1 || badPairs.length > 0);
    if (!id) continue;
    for (const p of t.publishers) addEdge(nodeId[p.node], id, 'pub', badPairs.some((b) => b.publisher === p.node));
    for (const s of t.subscriptions) addEdge(id, nodeId[s.node], 'sub', badPairs.some((b) => b.subscription === s.node));
  }
  if (S.showSvc) {
    for (const kind of ['service', 'action']) {
      for (const [name, s] of Object.entries(A[kind + 's'] || {})) {
        if (bundled(kind, name, [...s.clients, ...s.servers], s.clients, s.servers, 'call', () => false)) continue;
        const id = addHub(kind, name, s, [...s.clients, ...s.servers], s.types.length > 1 || s.servers.length > 1 || (s.clients.length && !s.servers.length));
        if (!id) continue;
        for (const c of s.clients) addEdge(nodeId[c.node], id, 'call', false);
        for (const v of s.servers) addEdge(id, nodeId[v.node], 'serve', false);
      }
    }
  }
  for (const [gid, g] of Object.entries(hubGroups)) {
    const label = g.prefix + '/*';
    const sub = `${g.names.length} topics/services`;
    items.set(gid, { id: gid, kind: 'tgroup', name: g.prefix, label, sub, names: g.names, bad: g.bad, w: Math.max(110, label.length * 7.4 + 30), h: 34 });
  }
  const edges = [...edgeMap.values()].filter((e) => items.has(e.from) && items.has(e.to));
  for (const e of edges) e.count = Math.max(1, e.topics.size);
  // Block labels: node count and how many topics/services enter and leave the block.
  for (const it of items.values()) {
    if (!['package', 'container', 'ns'].includes(it.kind)) continue;
    const ins = new Set();
    const outs = new Set();
    for (const e of edges) {
      if (e.to === it.id) (e.topics.size ? [...e.topics] : [e.from]).forEach((t) => ins.add(t));
      if (e.from === it.id) (e.topics.size ? [...e.topics] : [e.to]).forEach((t) => outs.add(t));
    }
    it.sub = `${it.members.length} nodes · ${ins.size} in · ${outs.size} out${it.external ? ' · external' : ''}`;
    it.w = Math.max(170, Math.max(it.label.length * 8, it.sub.length * 6.0) + 34);
  }
  return { items, edges, nodeId, hubId };
}

function autoLayout(items, edges) {
  const ids = [...items.keys()];
  const out = new Map(ids.map((i) => [i, []]));
  const inc = new Map(ids.map((i) => [i, []]));
  // Requests run against the data flow, so service/action calls do not order the layers.
  for (const e of edges) {
    if (e.kind === 'call' || e.kind === 'serve') continue;
    out.get(e.from).push(e.to);
    inc.get(e.to).push(e.from);
  }
  // Break cycles with a DFS; back edges are ignored for layering.
  const mark = new Map();
  const back = new Set();
  const dfs = (v) => {
    mark.set(v, 1);
    for (const w of out.get(v)) {
      if (mark.get(w) === 1) back.add(v + '>' + w);
      else if (!mark.get(w)) dfs(w);
    }
    mark.set(v, 2);
  };
  const roots = ids.filter((i) => !inc.get(i).length).concat(ids);
  for (const v of roots) if (!mark.get(v)) dfs(v);
  const layer = new Map();
  const visit = (v, seen = new Set()) => {
    if (layer.has(v)) return layer.get(v);
    seen.add(v);
    let l = ['node', 'ns', 'container', 'package'].includes(items.get(v).kind) ? 0 : 1;
    for (const u of inc.get(v)) if (!back.has(u + '>' + v) && !seen.has(u)) l = Math.max(l, visit(u, seen) + 1);
    layer.set(v, l);
    return l;
  };
  ids.forEach((v) => visit(v));
  // Service/action hubs sit just below their server.
  for (const e of edges) if (e.kind === 'serve' && items.has(e.from)) layer.set(e.from, Math.max(1, (layer.get(e.to) || 0) + 1));
  const layers = [];
  for (const v of ids) (layers[layer.get(v)] = layers[layer.get(v)] || []).push(v);
  for (let i = 0; i < layers.length; i++) layers[i] = layers[i] || [];
  layers.forEach((l) => l.sort((a, b) => (items.get(a).pkg || '').localeCompare(items.get(b).pkg || '') || a.localeCompare(b)));
  const index = new Map();
  const reindex = () => layers.forEach((l) => l.forEach((v, i) => index.set(v, i)));
  reindex();
  for (let sweep = 0; sweep < 8; sweep++) {
    const down = sweep % 2 === 0;
    const order = down ? layers : [...layers].reverse();
    for (const l of order) {
      const bary = new Map();
      for (const v of l) {
        const nb = down ? inc.get(v) : out.get(v);
        bary.set(v, nb.length ? nb.reduce((s, u) => s + index.get(u), 0) / nb.length : index.get(v));
      }
      l.sort((a, b) => bary.get(a) - bary.get(b));
      reindex();
    }
  }
  const pos = {};
  // Long layers wrap onto several rows (TB) / columns (LR) so wide graphs stay readable.
  const MAX_ROW = 1800; // px of item width per row (TB) / per column height budget (LR)
  const chunks = [];
  layers.forEach((l, li) => {
    let row = [];
    let width = 0;
    let first = true;
    for (const v of l) {
      const w = S.dir === 'LR' ? 64 : items.get(v).w + 30;
      if (row.length && width + w > MAX_ROW) {
        chunks.push({ li, row, first });
        row = [];
        width = 0;
        first = false;
      }
      row.push(v);
      width += w;
    }
    if (row.length || first) chunks.push({ li, row, first });
  });
  if (S.dir === 'LR') {
    let x = 0;
    const maxRows = Math.max(1, ...chunks.map((c) => c.row.length));
    for (const c of chunks) {
      if (c.first && x > 0) x += 40;
      const width = Math.max(80, ...c.row.map((v) => items.get(v).w));
      const offset = ((maxRows - c.row.length) * 64) / 2;
      c.row.forEach((v, i) => { pos[v] = { x: x + width / 2, y: offset + i * 64 }; });
      x += width + 70;
    }
  } else {
    const widths = chunks.map((c) => c.row.reduce((acc, v) => acc + items.get(v).w + 30, -30));
    const maxW = Math.max(0, ...widths);
    let y = 0;
    chunks.forEach((c, ci) => {
      if (c.first && ci > 0) y += 40;
      let x = (maxW - widths[ci]) / 2;
      for (const v of c.row) {
        const w = items.get(v).w;
        pos[v] = { x: x + w / 2, y };
        x += w + 30;
      }
      y += 70;
    });
  }
  return pos;
}

function positions(model) {
  S.auto = autoLayout(model.items, model.edges);
  const pos = {};
  for (const id of model.items.keys()) pos[id] = (!S.focus && S.doc.layout?.[id]) || S.auto[id];
  return pos;
}

// ---------------------------------------------------------------------------
// drawing
// ---------------------------------------------------------------------------

let MODEL = null;
let POS = {};

// With focus on, keep only the selection and what is within two hops of it.
function focusFilter(model) {
  let rel = S.focus && relatedTo(S.sel, model);
  if (S.focus && !rel && ['package', 'container', 'ns'].includes(S.sel?.kind)) {
    // A package/container/namespace that is not drawn as a block: focus on its members.
    const members = [...new Set(membersOf(S.sel.kind, S.sel.id).map((f) => model.nodeId[f]))].filter((i) => model.items.has(i));
    if (members.length) rel = { id: members[0], seeds: members };
  }
  if (!rel) return model;
  const adj = new Map();
  for (const e of model.edges) {
    (adj.get(e.from) || adj.set(e.from, []).get(e.from)).push(e.to);
    (adj.get(e.to) || adj.set(e.to, []).get(e.to)).push(e.from);
  }
  const keep = new Set(rel.seeds || [rel.id]);
  let frontier = [...keep];
  for (let hop = 0; hop < 2; hop++) {
    const next = [];
    for (const v of frontier) {
      // A group bundles unrelated topics/nodes: show it, but don't fan out through it.
      if (!(rel.seeds || [rel.id]).includes(v) && ['tgroup', 'ns', 'container'].includes(model.items.get(v)?.kind)) continue;
      for (const w of adj.get(v) || []) if (!keep.has(w)) { keep.add(w); next.push(w); }
    }
    frontier = next;
  }
  const items = new Map([...model.items].filter(([id]) => keep.has(id)));
  return { ...model, items, edges: model.edges.filter((e) => keep.has(e.from) && keep.has(e.to)), focused: rel.id };
}

function relatedTo(sel, model) {
  if (!sel) return null;
  let id = ['node', 'ns', 'container', 'package', 'tgroup', 'topic', 'service', 'action'].includes(sel.kind) ? `${sel.kind}:${sel.id}` : null;
  if (sel.kind === 'node' && model.nodeId[sel.id]) id = model.nodeId[sel.id];
  if (['topic', 'service', 'action'].includes(sel.kind) && model.hubId[sel.id]) id = model.hubId[sel.id];
  if (!id || !model.items.has(id)) return null;
  if (!id) return null;
  const rel = new Set([id]);
  for (const e of model.edges) {
    if (e.from === id) rel.add(e.to);
    if (e.to === id) rel.add(e.from);
  }
  return { id, rel };
}

function drawGraph() {
  const vp = $('#viewport');
  vp.replaceChildren();
  MODEL = focusFilter(graphModel());
  POS = positions(MODEL);
  const related = relatedTo(S.sel, MODEL);
  const boxes = h('svg:g');
  const edgeLayer = h('svg:g');
  const itemLayer = h('svg:g');
  vp.append(boxes, edgeLayer, itemLayer);

  const bbox = (ids, pad) => {
    const r = ids.map((id) => {
      const it = MODEL.items.get(id);
      const p = POS[id];
      return [p.x - it.w / 2, p.y - it.h / 2, p.x + it.w / 2, p.y + it.h / 2];
    });
    if (!r.length) return null;
    return [Math.min(...r.map((b) => b[0])) - pad, Math.min(...r.map((b) => b[1])) - pad - 14,
      Math.max(...r.map((b) => b[2])) + pad, Math.max(...r.map((b) => b[3])) + pad];
  };
  if (S.showPkg) {
    const byPkg = {};
    for (const it of MODEL.items.values()) if (['node', 'ns', 'container'].includes(it.kind) && it.pkg) (byPkg[it.pkg] = byPkg[it.pkg] || []).push(it.id);
    for (const [pkg, ids] of Object.entries(byPkg)) {
      const b = bbox(ids, 16);
      boxes.append(
        h('svg:rect', { class: 'box pkg', x: b[0], y: b[1] - 8, width: b[2] - b[0], height: b[3] - b[1] + 8, rx: 8, stroke: pkgColor(pkg) }),
        h('svg:text', { class: 'box-label', x: b[0] + 6, y: b[1] + 4, fill: pkgColor(pkg, 35) }, pkg + (S.doc.packages[pkg]?.external ? ' (external)' : '')),
      );
    }
  }
  for (const cname of Object.keys(S.doc.containers)) {
    if (MODEL.items.has('container:' + cname)) continue; // collapsed: drawn as an item
    const ids = [...new Set(Object.keys(S.doc.instances).filter((f) => S.doc.instances[f].container === cname).map((f) => MODEL.nodeId[f]))].filter((i) => MODEL.items.has(i));
    const b = bbox(ids, 7);
    if (!b) continue;
    boxes.append(
      h('svg:rect', { class: 'box container', x: b[0], y: b[1], width: b[2] - b[0], height: b[3] - b[1], rx: 6 }),
      h('svg:text', { class: 'box-label', x: b[0] + 5, y: b[1] + 11, fill: '#4a5873', 'data-id': 'container:' + cname, style: { cursor: 'pointer' } }, '⧉ ' + cname),
    );
  }
  for (const e of MODEL.edges) {
    const a = MODEL.items.get(e.from), b = MODEL.items.get(e.to);
    const pa = POS[e.from], pb = POS[e.to];
    let d;
    let x1, y1, x2, y2;
    if (S.dir === 'LR') {
      x1 = pa.x + a.w / 2; y1 = pa.y; x2 = pb.x - b.w / 2; y2 = pb.y;
      if (x2 < x1 + 10) {
        // Back edge: leave and enter on the bottom and curve underneath.
        x1 = pa.x; y1 = pa.y + a.h / 2; x2 = pb.x; y2 = pb.y + b.h / 2;
        const bulge = 50 + Math.abs(x1 - x2) * 0.15;
        const yc = Math.max(y1, y2) + bulge;
        d = `M${x1},${y1} C${x1},${yc} ${x2},${yc} ${x2},${y2}`;
        y1 = y2 = yc - bulge * 0.25;
      } else {
        const dx = Math.max(40, Math.abs(x2 - x1) / 2);
        d = `M${x1},${y1} C${x1 + dx},${y1} ${x2 - dx},${y2} ${x2},${y2}`;
      }
    } else {
      x1 = pa.x; y1 = pa.y + a.h / 2; x2 = pb.x; y2 = pb.y - b.h / 2;
      if (y2 < y1 + 10) {
        // Back edge: leave and enter on the right-hand side and curve around.
        x1 = pa.x + a.w / 2; y1 = pa.y; x2 = pb.x + b.w / 2; y2 = pb.y;
        const bulge = 60 + Math.abs(y1 - y2) * 0.15;
        const xc = Math.max(x1, x2) + bulge;
        d = `M${x1},${y1} C${xc},${y1} ${xc},${y2} ${x2},${y2}`;
        x1 = x2 = xc - bulge * 0.25;
      } else {
        const dy = Math.max(30, Math.abs(y2 - y1) / 2);
        d = `M${x1},${y1} C${x1},${y1 + dy} ${x2},${y2 - dy} ${x2},${y2}`;
      }
    }
    const hl = related && (e.from === related.id || e.to === related.id);
    const cls = ['edge', e.kind, e.bad && 'bad', hl && 'hl', related && !hl && 'dim'].filter(Boolean).join(' ');
    const width = e.count > 1 ? `${(1.4 + 1.3 * Math.log2(e.count)).toFixed(1)}px` : undefined;
    const topics = [...(e.topics || [])].sort();
    edgeLayer.append(h('svg:path', {
      class: cls, d, style: width ? { strokeWidth: width } : undefined,
      'marker-end': e.bad ? 'url(#arrow-bad)' : 'url(#arrow)',
    }, topics.length ? h('svg:title', {}, topics.join('\n')) : null));
    if (topics.length > 1 || (topics.length === 1 && (a.kind !== 'node' || b.kind !== 'node'))) {
      const label = topics.length === 1 ? topics[0] : `${topics.length} ${e.kind === 'call' ? 'services' : 'topics'}`;
      edgeLayer.append(h('svg:text', { class: 'edge-label', x: (x1 + x2) / 2, y: (y1 + y2) / 2, 'text-anchor': 'middle' },
        label, h('svg:title', {}, topics.join('\n'))));
    }
  }
  for (const it of MODEL.items.values()) {
    const p = POS[it.id];
    const selected = S.sel && `${S.sel.kind}:${S.sel.id}` === it.id;
    const dim = related && !related.rel.has(it.id);
    const g = h('svg:g', {
      class: ['item', it.kind, it.bad && 'bad', selected && 'sel', dim && 'dim'].filter(Boolean).join(' '),
      'data-id': it.id, transform: `translate(${p.x - it.w / 2},${p.y - it.h / 2})`,
    });
    if (it.kind === 'tgroup') {
      g.append(
        h('svg:rect', { class: 'body', width: it.w, height: it.h, rx: 17 }),
        h('svg:text', { x: it.w / 2, y: 15, 'text-anchor': 'middle', 'font-weight': 600 }, it.label),
        h('svg:text', { class: 'sub', x: it.w / 2, y: 28, 'text-anchor': 'middle' }, it.sub),
      );
    } else if (it.kind === 'ns' || it.kind === 'container' || it.kind === 'package') {
      g.append(
        h('svg:rect', { class: 'body', x: 4, y: 4, width: it.w, height: it.h, rx: 8, opacity: 0.5 }),
        h('svg:rect', { class: 'body', width: it.w, height: it.h, rx: 8 }),
        h('svg:text', { x: 12, y: 19, 'font-weight': 700 }, it.label),
        h('svg:text', { class: 'sub', x: 12, y: 35 }, it.sub),
        h('svg:text', { class: 'badge', x: it.w - 8, y: 14, 'text-anchor': 'end' }, it.external ? 'EXT ⊕' : '⊕'),
        h('svg:title', {}, `${it.kind} ${it.name}: double-click to open`),
      );
      if (it.pkg) g.append(h('svg:rect', { width: 6, height: it.h, rx: 2, fill: pkgColor(it.pkg) }));
    } else if (it.kind === 'node') {
      g.append(
        h('svg:rect', { class: 'body', width: it.w, height: it.h, rx: 6 }),
        h('svg:rect', { width: 5, height: it.h, rx: 2, fill: pkgColor(it.pkg) }),
        h('svg:text', { x: 12, y: 17, 'font-weight': 600 }, it.label),
        h('svg:text', { class: 'sub', x: 12, y: 32 }, it.sub),
      );
      const badges = [it.lifecycle && 'LC', it.container && '⧉', it.external && 'EXT'].filter(Boolean).join(' ');
      if (badges) g.append(h('svg:text', { class: 'badge', x: it.w - 6, y: 12, 'text-anchor': 'end' }, badges));
    } else {
      const prefix = it.kind === 'topic' ? '' : it.kind === 'service' ? 'srv ' : 'act ';
      g.append(
        h('svg:rect', { class: 'body', width: it.w, height: it.h, rx: it.kind === 'topic' ? 13 : 4 }),
        h('svg:text', { x: it.w / 2, y: 17, 'text-anchor': 'middle' }, prefix + it.label),
      );
      g.append(h('svg:title', {}, `${it.name}\n${(it.types || []).join(', ')}`));
    }
    itemLayer.append(g);
  }
  if (MODEL.focused) {
    const what = ['package', 'container', 'ns'].includes(S.sel?.kind) ? `${S.sel.kind} ${S.sel.id}` : MODEL.focused;
    $('#hint').textContent = `focus: ${MODEL.items.size} items within two hops of ${what} (untick focus for the whole graph)`;
    applyView();
    return;
  }
  const blocks = [...MODEL.items.values()].filter((i) => ['package', 'container', 'ns'].includes(i.kind));
  const inBlocks = blocks.reduce((n, i) => n + i.members.length, 0);
  const grouped = [...MODEL.items.values()].filter((i) => i.kind === 'tgroup').reduce((n, i) => n + i.names.length, 0);
  $('#hint').textContent = HINT + (inBlocks || S.hiddenHubs || grouped
    ? `  —  ${inBlocks} nodes in ${blocks.length} blocks, ${grouped} topics/services grouped, ${S.hiddenHubs} hidden (fan-out or internal)` : '');
  applyView();
}

const HINT = 'drag: move · shift-drag between nodes, blocks and topics: wire ports (remaps) · shift-drag to empty: new topic · double-click: new node / open block · hover an arrow: its topics · wheel: zoom';

function applyView() {
  $('#viewport').setAttribute('transform', `translate(${S.view.x},${S.view.y}) scale(${S.view.k})`);
}

function fit() {
  if (!MODEL || !MODEL.items.size) return;
  const svg = $('#canvas').getBoundingClientRect();
  let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
  for (const it of MODEL.items.values()) {
    const p = POS[it.id];
    x0 = Math.min(x0, p.x - it.w / 2); x1 = Math.max(x1, p.x + it.w / 2);
    y0 = Math.min(y0, p.y - it.h / 2 - 30); y1 = Math.max(y1, p.y + it.h / 2 + 10);
  }
  const k = Math.min(1.4, Math.max(0.2, Math.min((svg.width - 60) / (x1 - x0 || 1), (svg.height - 60) / (y1 - y0 || 1))));
  S.view = { k, x: (svg.width - (x1 - x0) * k) / 2 - x0 * k, y: (svg.height - (y1 - y0) * k) / 2 - y0 * k };
  applyView();
}

// ---------------------------------------------------------------------------
// canvas interaction
// ---------------------------------------------------------------------------

function toWorld(ev) {
  const r = $('#canvas').getBoundingClientRect();
  return { x: (ev.clientX - r.left - S.view.x) / S.view.k, y: (ev.clientY - r.top - S.view.y) / S.view.k };
}

function itemAt(ev) {
  const el = document.elementFromPoint(ev.clientX, ev.clientY);
  const g = el && el.closest('[data-id]');
  return g ? g.getAttribute('data-id') : null;
}

function setupCanvas() {
  const svg = $('#canvas');
  let drag = null;
  svg.addEventListener('mousedown', (ev) => {
    if (ev.button !== 0) return;
    const id = itemAt(ev);
    const w = toWorld(ev);
    if (id && id.startsWith('container:') && !MODEL.items.has(id)) { drag = { mode: 'click', id }; return; }
    if (id && ev.shiftKey) {
      const line = h('svg:path', { class: 'linkline' });
      $('#viewport').append(line);
      drag = { mode: 'link', id, line, start: POS[id] };
    } else if (id) {
      drag = { mode: 'move', id, start: w, orig: { ...POS[id] }, moved: false };
    } else {
      drag = { mode: 'pan', sx: ev.clientX, sy: ev.clientY, view: { ...S.view }, moved: false };
      svg.classList.add('panning');
    }
  });
  window.addEventListener('mousemove', (ev) => {
    if (!drag) return;
    const w = toWorld(ev);
    if (drag.mode === 'move') {
      const dx = w.x - drag.start.x, dy = w.y - drag.start.y;
      if (Math.abs(dx) + Math.abs(dy) > 3) drag.moved = true;
      if (!drag.moved) return;
      POS[drag.id] = { x: drag.orig.x + dx, y: drag.orig.y + dy };
      S.doc.layout[drag.id] = POS[drag.id];
      drawGraph();
    } else if (drag.mode === 'pan') {
      S.view.x = drag.view.x + ev.clientX - drag.sx;
      S.view.y = drag.view.y + ev.clientY - drag.sy;
      drag.moved = true;
      applyView();
    } else if (drag.mode === 'link') {
      drag.line.setAttribute('d', `M${drag.start.x},${drag.start.y} L${w.x},${w.y}`);
    }
  });
  window.addEventListener('mouseup', (ev) => {
    if (!drag) return;
    const d = drag;
    drag = null;
    svg.classList.remove('panning');
    if (d.mode === 'click') { const [kind, ...rest] = d.id.split(':'); select(kind, rest.join(':')); }
    if (d.mode === 'move') {
      if (d.moved) {
        const final = { ...S.doc.layout[d.id] };
        S.doc.layout[d.id] = d.orig;
        commit((doc) => { doc.layout[d.id] = { x: Math.round(final.x), y: Math.round(final.y) }; });
      } else {
        const [kind, ...rest] = d.id.split(':');
        select(kind, rest.join(':'));
      }
    } else if (d.mode === 'pan' && !d.moved) {
      select(null);
    } else if (d.mode === 'link') {
      d.line.remove();
      linkAction(d.id, itemAt(ev), toWorld(ev));
    }
  });
  svg.addEventListener('wheel', (ev) => {
    ev.preventDefault();
    const r = svg.getBoundingClientRect();
    const mx = ev.clientX - r.left, my = ev.clientY - r.top;
    const k = Math.min(3, Math.max(0.15, S.view.k * Math.exp(-ev.deltaY * 0.0015)));
    S.view.x = mx - ((mx - S.view.x) * k) / S.view.k;
    S.view.y = my - ((my - S.view.y) * k) / S.view.k;
    S.view.k = k;
    applyView();
  }, { passive: false });
  svg.addEventListener('dblclick', (ev) => {
    const id = itemAt(ev);
    if (!id) addNodeDialog(toWorld(ev));
    else if (id.startsWith('tgroup:')) { toggleCollapsed(id.slice(7)); select(null); }
    else if (/^(package|container|ns):/.test(id) && MODEL.items.has(id)) { toggleGroup(id); select(null); }
  });
}

function defaultTypeFor(id) {
  const it = MODEL.items.get(id);
  return it && it.types && it.types[0];
}

function addEndpoint(doc, fqn, section, name, type, qos) {
  const inst = doc.instances[fqn];
  const def = defOf(doc, inst.node);
  const iface = def.interface;
  const declared = relativise(name, fqn);
  iface[section] = iface[section] || [];
  if (iface[section].some((e) => e.name === declared)) return false;
  const ep = { name: declared, type };
  if (section === 'publishers' || section === 'subscriptions') ep.qos = clone(qos || QOS_PRESETS['default (10, reliable)']);
  iface[section].push(ep);
  return true;
}

function confirmShared(fqn) {
  const ref = S.doc.instances[fqn].node;
  const n = instancesOf(S.doc, ref).length;
  return n <= 1 || confirm(`${ref} is used by ${n} instances; the new endpoint is added to the shared definition. Continue?`);
}

// ---------------------------------------------------------------------------
// port wiring: connect existing endpoints by remapping instances (definitions untouched)
// ---------------------------------------------------------------------------

const PORT_LABEL = {
  publishers: 'out', subscriptions: 'in', service_servers: 'server', service_clients: 'client',
  action_servers: 'action server', action_clients: 'action client',
};

function endpointsOf(fqn, section) {
  return S.analysis?.instances?.[fqn]?.endpoints?.[section] || [];
}

// Node instances behind a drawn item: a node, or every member of a block.
function nodesOfItem(id) {
  if (!id) return null;
  if (id.startsWith('node:')) return [id.slice(5)];
  const it = MODEL?.items.get(id);
  return it && it.members ? it.members : null;
}

// Point ``declared`` (an endpoint name of instance ``fqn``) at the resolved name ``target``.
function wire(doc, fqn, declared, target) {
  const inst = doc.instances[fqn];
  const own = resolveName(declared, fqn);
  const remaps = { ...(inst.remappings || {}) };
  for (const k of Object.keys(remaps)) if (resolveName(k, fqn) === own) delete remaps[k];
  if (target !== own) remaps[declared] = relativise(target, fqn);
  if (Object.keys(remaps).length) inst.remappings = remaps; else delete inst.remappings;
}

const shortName = (fqn) => splitFqn(fqn)[1];
const tail = (name) => name.split('/').pop();

// Whether the consumer endpoint's current name has a producer (publisher / server) in the graph.
function hasProducer(ep, section) {
  const A = S.analysis || {};
  if (section === 'subscriptions') return !!A.topics?.[ep.name]?.publishers?.length;
  if (section === 'service_clients') return !!A.services?.[ep.name]?.servers?.length;
  return !!A.actions?.[ep.name]?.servers?.length;
}

// Producer/consumer pairs from nodes A to nodes B: A's outputs into B's inputs, and A's
// clients onto B's servers. ``cons`` is the side remapped by default.
function nodePairs(from, to) {
  const pairs = [];
  const flows = [
    ['publishers', 'subscriptions', false],
    ['service_servers', 'service_clients', true],
    ['action_servers', 'action_clients', true],
  ];
  for (const a of from) {
    for (const b of to) {
      if (a === b) continue;
      for (const [prodSec, consSec, requests] of flows) {
        // Topics flow A -> B; requests flow from A's clients to B's servers.
        const [pf, cf] = requests ? [b, a] : [a, b];
        for (const prod of endpointsOf(pf, prodSec)) {
          for (const cons of endpointsOf(cf, consSec)) {
            if (prod.type !== cons.type) continue;
            pairs.push({
              prod: { fqn: pf, ep: prod, section: prodSec }, cons: { fqn: cf, ep: cons, section: consSec },
              connected: prod.name === cons.name, similar: tail(prod.declared) === tail(cons.declared),
              dangling: !hasProducer(cons, consSec),
            });
          }
        }
      }
    }
  }
  // Unwired inputs first (an input with no producer is almost always the one meant), then similar names.
  return pairs.sort((x, y) => x.connected - y.connected || y.dangling - x.dangling || y.similar - x.similar
    || x.cons.ep.declared.localeCompare(y.cons.ep.declared));
}

// Endpoints of ``nodes`` that could join the topic/service/action ``name``.
function hubOptions(nodes, kind, name, inputsFirst) {
  const entry = S.analysis?.[kind + 's']?.[name];
  if (!entry) return [];
  const sections = {
    topic: inputsFirst ? ['subscriptions', 'publishers'] : ['publishers', 'subscriptions'],
    service: ['service_clients', 'service_servers'],
    action: ['action_clients', 'action_servers'],
  }[kind];
  const out = [];
  for (const section of sections) {
    for (const fqn of nodes) {
      for (const ep of endpointsOf(fqn, section)) {
        if (entry.types.length && !entry.types.includes(ep.type)) continue;
        const dangling = ['subscriptions', 'service_clients', 'action_clients'].includes(section) && !hasProducer(ep, section);
        out.push({ fqn, ep, section, target: name, connected: ep.name === name, dangling });
      }
    }
  }
  return out.sort((x, y) => x.connected - y.connected || y.dangling - x.dangling);
}

function wireDialog(title, options, fallback) {
  const isPair = !!options[0].prod;
  let choice = Math.max(0, options.findIndex((o) => !o.connected));
  let side = 'consumer';
  const describe = (fqn, ep, section) => [h('b', {}, shortName(fqn)), ` ${PORT_LABEL[section]} `, h('span', { class: 'mono' }, ep.declared)];
  const rows = options.slice(0, 200).map((o, i) => h('label', {
    class: 'wire-option', title: isPair ? `${o.prod.ep.name} → ${o.cons.ep.name}` : `${o.ep.name} → ${o.target}`,
  },
  h('input', { type: 'radio', name: 'wire', checked: i === choice, disabled: o.connected, onchange: () => { choice = i; } }), ' ',
  isPair ? [...describe(o.prod.fqn, o.prod.ep, o.prod.section), '  →  ', ...describe(o.cons.fqn, o.cons.ep, o.cons.section)]
    : [...describe(o.fqn, o.ep, o.section), '  ⇒  ', h('span', { class: 'mono' }, o.target)],
  h('span', { class: 'muted' }, `  ${(isPair ? o.prod.ep : o.ep).type}`),
  o.connected ? h('span', { class: 'pill' }, 'already wired') : null));
  const body = h('div', {},
    h('p', { class: 'muted' }, 'Wiring adds a remapping to the node instance; node definitions are not changed.'),
    h('div', { class: 'wire-list' }, rows),
    options.length > 200 ? h('p', { class: 'muted' }, `… ${options.length - 200} more not shown`) : null,
    isPair ? row('remap', sel([['consumer', 'the input / client side (recommended)'], ['producer', 'the output / server side']], side, (v) => { side = v; })) : null);
  const apply = () => {
    const o = options[choice];
    if (!o || o.connected) return false;
    let fqn, declared, target;
    if (!isPair) [fqn, declared, target] = [o.fqn, o.ep.declared, o.target];
    else if (side === 'consumer') [fqn, declared, target] = [o.cons.fqn, o.cons.ep.declared, o.prod.ep.name];
    else [fqn, declared, target] = [o.prod.fqn, o.prod.ep.declared, o.cons.ep.name];
    commit((doc) => wire(doc, fqn, declared, target));
    status(`wired ${fqn}: ${declared} → ${target}`, 'ok');
    return true;
  };
  const buttons = [['Wire', apply, 'primary']];
  if (fallback) buttons.push(['Add new endpoints instead…', () => { setTimeout(fallback, 0); return true; }]);
  modal(title, body, buttons);
}

function itemLabel(id) {
  const it = MODEL?.items.get(id);
  return it ? (it.kind === 'node' ? it.fqn : it.label) : id;
}

function linkAction(fromId, toId, at) {
  if (!fromId || fromId === toId) return;
  const legacy = () => legacyLinkAction(fromId, toId, at);
  const fromNodes = nodesOfItem(fromId);
  const toNodes = nodesOfItem(toId);
  const hubKind = (id) => (id && /^(topic|service|action):/.test(id) ? id.slice(0, id.indexOf(':')) : null);
  const isBlock = (id) => !!id && /^(package|container|ns):/.test(id);
  const blockInvolved = isBlock(fromId) || isBlock(toId);
  if (fromNodes && toNodes) {
    let pairs = nodePairs(fromNodes, toNodes);
    let title = `Wire ${itemLabel(fromId)} → ${itemLabel(toId)}`;
    if (!pairs.length) {
      pairs = nodePairs(toNodes, fromNodes);
      title = `Wire ${itemLabel(toId)} → ${itemLabel(fromId)} (no ports match the other way)`;
    }
    if (pairs.length) return wireDialog(title, pairs, blockInvolved ? null : legacy);
    if (blockInvolved) return status('no compatible ports between these blocks', 'err');
    return legacy();
  }
  const fromHub = hubKind(fromId);
  const toHub = hubKind(toId);
  if (fromNodes && toHub) {
    const name = toId.slice(toHub.length + 1);
    const opts = hubOptions(fromNodes, toHub, name, false);
    if (opts.length) return wireDialog(`Wire ${itemLabel(fromId)} to ${name}`, opts, blockInvolved ? null : legacy);
  } else if (fromHub && toNodes) {
    const name = fromId.slice(fromHub.length + 1);
    const opts = hubOptions(toNodes, fromHub, name, true);
    if (opts.length) return wireDialog(`Wire ${name} to ${itemLabel(toId)}`, opts, blockInvolved ? null : legacy);
  }
  if (blockInvolved) return status('no compatible ports to wire', 'err');
  legacy();
}

// Create new endpoints in the node definitions (used when there is no existing port to wire).
function legacyLinkAction(fromId, toId, at) {
  if (!fromId || fromId === toId) return;
  const [fk, ...fr] = fromId.split(':');
  const from = fr.join(':');
  const [tk, ...tr] = toId ? toId.split(':') : [null];
  const to = tr.join(':');
  if (fk === 'node' && (tk === 'topic' || tk === 'service' || tk === 'action')) {
    const section = { topic: 'publishers', service: 'service_clients', action: 'action_clients' }[tk];
    const type = defaultTypeFor(toId) || prompt(`Type for ${to}?`, tk === 'topic' ? 'std_msgs/msg/String' : '');
    if (!type || !confirmShared(from)) return;
    commit((doc) => addEndpoint(doc, from, section, to, type));
  } else if ((fk === 'topic' || fk === 'service' || fk === 'action') && tk === 'node') {
    const section = { topic: 'subscriptions', service: 'service_servers', action: 'action_servers' }[fk];
    const type = defaultTypeFor(fromId) || prompt(`Type for ${from}?`);
    if (!type || !confirmShared(to)) return;
    commit((doc) => addEndpoint(doc, to, section, from, type));
  } else if (fk === 'node' && (tk === 'node' || !tk)) {
    const [ns, short] = splitFqn(from);
    const name = prompt('New topic name (absolute)', `${ns === '/' ? '' : ns}/${short}_out`);
    if (!name) return;
    if (!isRosName(name)) return alert('invalid topic name');
    const type = prompt('Message type', 'std_msgs/msg/String');
    if (!type || !confirmShared(from) || (tk === 'node' && !confirmShared(to))) return;
    commit((doc) => {
      addEndpoint(doc, from, 'publishers', name, type);
      if (tk === 'node') addEndpoint(doc, to, 'subscriptions', name, type);
      if (!tk) doc.layout['topic:' + name] = { x: Math.round(at.x), y: Math.round(at.y) };
    });
  }
}

// ---------------------------------------------------------------------------
// sidebar tree
// ---------------------------------------------------------------------------

function drawTree() {
  const doc = S.doc;
  const A = S.analysis || { topics: {}, services: {}, actions: {} };
  const f = S.filter.toLowerCase();
  const match = (s) => !f || s.toLowerCase().includes(f);
  const isSel = (k, id) => S.sel && S.sel.kind === k && S.sel.id === id;
  const leaf = (kind, id, label, extra, sub) => h('div', {
    class: `leaf${sub ? ' sub' : ''}${isSel(kind, id) ? ' sel' : ''}`, title: id, onclick: () => select(kind, id),
  }, label, extra);
  const section = (title, kids, n) => h('details', { open: true }, h('summary', {}, `${title} (${n ?? kids.length})`), kids);
  const pk = [];
  for (const p of Object.keys(doc.packages).sort()) {
    const pkg = doc.packages[p];
    const defs = Object.keys(pkg.nodes).sort().filter((n) => match(`${p}/${n}`));
    if (!match(p) && !defs.length) continue;
    pk.push(leaf('package', p, [h('span', { class: 'swatch', style: { background: pkgColor(p) } }), p], pkg.external && h('span', { class: 'tag' }, 'ext')));
    for (const n of defs) {
      const used = instancesOf(doc, `${p}/${n}`).length;
      pk.push(leaf('definition', `${p}/${n}`, n, h('span', { class: 'tag' }, `×${used}`), true));
    }
  }
  const nodes = Object.keys(doc.instances).sort().filter(match).map((fqn) => leaf('node', fqn, fqn));
  const conts = Object.keys(doc.containers).sort().filter(match).map((c) => leaf('container', c, c));
  const nsCounts = namespaces();
  const nss = Object.keys(nsCounts).sort().filter(match).map((p) => h('div', {
    class: `leaf${p.split('/').length > 2 ? ' sub' : ''}`, title: 'click to group / ungroup these topics', onclick: () => toggleCollapsed(p),
  }, (S.collapsed.has(p) ? '▸ ' : '▾ ') + p, h('span', { class: 'tag' }, `${nsCounts[p]}`)));
  const topics = Object.keys(A.topics || {}).sort().filter(match).map((t) => leaf('topic', t, t));
  const svcs = [
    ...Object.keys(A.services || {}).sort().filter(match).map((s) => leaf('service', s, s, h('span', { class: 'tag' }, 'srv'))),
    ...Object.keys(A.actions || {}).sort().filter(match).map((s) => leaf('action', s, s, h('span', { class: 'tag' }, 'act'))),
  ];
  $('#tree').replaceChildren(
    leaf('graph', '', h('b', {}, doc.name)),
    section('Packages', pk, Object.keys(doc.packages).length), section('Topic namespaces', nss), section('Nodes', nodes), section('Containers', conts),
    section('Topics', topics), section('Services & actions', svcs),
  );
}

// ---------------------------------------------------------------------------
// inspector widgets
// ---------------------------------------------------------------------------

function row(label, ...el) { return h('div', { class: 'row' }, h('span', {}, label), h('div', {}, ...el)); }
function text(value, onchange, attrs = {}) {
  return h('input', { value: value ?? '', ...attrs, onchange: (e) => onchange(e.target.value.trim()) });
}
function sel(options, value, onchange) {
  return h('select', { onchange: (e) => onchange(e.target.value) },
    options.map((o) => {
      const [v, l] = Array.isArray(o) ? o : [o, o];
      return h('option', { value: v, selected: v === value }, l);
    }));
}
function check(value, onchange, label) {
  return h('label', {}, h('input', { type: 'checkbox', checked: !!value, onchange: (e) => onchange(e.target.checked) }), ' ', label || '');
}
function btn(label, onclick, cls = '') { return h('button', { class: cls, onclick }, label); }
function linkTo(kind, id, label) { return h('span', { class: 'link', onclick: () => select(kind, id) }, label || id); }

function qosEditor(qos, onchange) {
  const q = { ...(qos || {}) };
  const set = (k, v) => {
    if (v === '' || v === null || Number.isNaN(v)) delete q[k]; else q[k] = v;
    if (q.history !== 'KEEP_LAST') delete q.depth; else if (!q.depth) q.depth = 10;
    onchange(q);
  };
  const enumSel = (k, opts) => h('label', {}, k, sel([['', '—'], ...opts], q[k] || '', (v) => set(k, v)));
  const num = (k, label) => h('label', {}, label, h('input', { type: 'number', min: 0, value: q[k] ?? '', onchange: (e) => set(k, e.target.value === '' ? '' : parseInt(e.target.value, 10)) }));
  return h('div', { class: 'qos' },
    h('label', {}, 'preset', sel([['', '…'], ...Object.keys(QOS_PRESETS)], '', (v) => v && onchange(clone(QOS_PRESETS[v])))),
    h('label', {}, 'history', sel(['KEEP_LAST', 'KEEP_ALL', 'SYSTEM_DEFAULT'], q.history || 'KEEP_LAST', (v) => set('history', v))),
    q.history === 'KEEP_LAST' || !q.history ? num('depth', 'depth') : h('span'),
    h('label', {}, 'reliability', sel(['RELIABLE', 'BEST_EFFORT', 'SYSTEM_DEFAULT', 'BEST_AVAILABLE'], q.reliability || 'RELIABLE', (v) => set('reliability', v))),
    h('details', {}, h('summary', { class: 'muted' }, 'durability, deadline, liveliness…'),
      h('div', { class: 'qos' },
        enumSel('durability', ['VOLATILE', 'TRANSIENT_LOCAL', 'SYSTEM_DEFAULT', 'BEST_AVAILABLE']),
        enumSel('liveliness', ['AUTOMATIC', 'MANUAL_BY_TOPIC', 'SYSTEM_DEFAULT', 'BEST_AVAILABLE']),
        num('deadline_ns', 'deadline ns'), num('lifespan_ns', 'lifespan ns'),
        num('liveliness_lease_duration_ns', 'lease ns'))));
}

function parseParamValue(type, raw) {
  if (raw === '') return undefined;
  if (type === 'bool') return raw === 'true';
  if (type === 'int') return parseInt(raw, 10);
  if (type === 'double') { const f = parseFloat(raw); return Number.isFinite(f) ? f : raw; }
  if (type === 'string' || type.startsWith('string_fixed')) return raw;
  try { return JSON.parse(raw); } catch { return raw.split(',').map((s) => s.trim()); }
}
function showValue(v) { return v === undefined ? '' : typeof v === 'string' ? v : JSON.stringify(v); }
function parseLoose(raw) { try { return JSON.parse(raw); } catch { return raw; } }

// ---------------------------------------------------------------------------
// inspector panels
// ---------------------------------------------------------------------------

function drawInspector() {
  const el = $('#inspector');
  const s = S.sel;
  let panel;
  try {
    if (!s || s.kind === 'graph') panel = graphPanel();
    else if (s.kind === 'node' && S.doc.instances[s.id]) panel = instancePanel(s.id);
    else if (s.kind === 'definition' && defOf(S.doc, s.id)) panel = definitionPanel(s.id);
    else if (s.kind === 'package' && S.doc.packages[s.id]) panel = packagePanel(s.id);
    else if (s.kind === 'container' && S.doc.containers[s.id]) panel = containerPanel(s.id);
    else if (s.kind === 'topic') panel = topicPanel(s.id);
    else if (s.kind === 'ns') panel = namespacePanel(s.id);
    else if (s.kind === 'tgroup') panel = topicGroupPanel(s.id);
    else if (s.kind === 'service' || s.kind === 'action') panel = hubPanel(s.kind, s.id);
    else panel = graphPanel();
  } catch (e) {
    panel = h('div', {}, h('p', { class: 'muted' }, 'Inspector error: ' + e.message));
    console.error(e);
  }
  const scroll = el.scrollTop;
  el.replaceChildren(panel);
  el.scrollTop = scroll;
}

function graphPanel() {
  const d = S.doc;
  const A = S.analysis || { topics: {}, issues: [] };
  return h('div', {},
    h('div', { class: 'kind' }, 'graph'), h('h2', {}, d.name),
    row('name', text(d.name, (v) => isIdent(v) ? commit((doc) => { doc.name = v; }) : alert('must be an identifier'))),
    row('description', h('textarea', { rows: 3, onchange: (e) => commit((doc) => { doc.description = e.target.value; }) }, d.description || '')),
    row('bringup pkg', text(d.bringup_package || '', (v) => commit((doc) => { if (v) doc.bringup_package = v; else delete doc.bringup_package; }), { placeholder: `${d.name}_bringup` })),
    h('h3', {}, 'Summary'),
    h('ul', { class: 'list' },
      h('li', {}, `${Object.keys(d.packages).length} packages, ${allDefs(d).length} node definitions`),
      h('li', {}, `${Object.keys(d.instances).length} node instances, ${Object.keys(d.containers).length} containers`),
      h('li', {}, `${Object.keys(A.topics || {}).length} topics, ${Object.keys(A.services || {}).length} services, ${Object.keys(A.actions || {}).length} actions`),
      h('li', {}, `${(A.issues || []).filter((i) => i.severity === 'error').length + S.errors.length} errors, ${(A.issues || []).filter((i) => i.severity === 'warning').length} warnings`)),
    h('div', { class: 'actions' },
      btn('+ Package', addPackageDialog), btn('+ Node', () => addNodeDialog()), btn('+ Container', addContainerDialog), btn('+ Topic', addTopicDialog)),
    h('p', { class: 'muted' }, 'Packages hold node definitions (NoDL interfaces). Nodes are running instances of a definition with a name, remappings, parameters and an optional container. Topics, services and actions are derived from the instances\' resolved endpoint names.'),
  );
}

function packagePanel(p) {
  const pkg = S.doc.packages[p];
  const defs = Object.keys(pkg.nodes).sort();
  return h('div', {},
    h('div', { class: 'kind' }, 'package'), h('h2', {}, p),
    h('div', { class: 'actions' }, groupToggle('package:' + p)),
    row('name', text(p, (v) => renamePackage(p, v))),
    row('description', text(pkg.description, (v) => commit((doc) => { doc.packages[p].description = v; }))),
    row('maintainer', text(pkg.maintainer, (v) => commit((doc) => { doc.packages[p].maintainer = v; }), { placeholder: 'Name <email>' })),
    row('external', check(pkg.external, (v) => commit((doc) => { doc.packages[p].external = v; }), 'exists elsewhere; never generated')),
    h('h3', {}, 'Node definitions', btn('+', () => addNodeDialog(null, p), 'small')),
    h('ul', { class: 'list' }, defs.map((n) => h('li', {}, linkTo('definition', `${p}/${n}`, n), h('span', { class: 'pill' }, `${instancesOf(S.doc, `${p}/${n}`).length} instances`)))),
    h('div', { class: 'actions' }, btn('Delete package', () => deletePackage(p), 'danger')),
  );
}

function definitionPanel(ref) {
  const [p, n] = ref.split('/');
  const def = defOf(S.doc, ref);
  const iface = def.interface;
  const ext = !!S.doc.packages[p].external;
  const base = (iface.include || []).some((i) => i.ref === BASES.lifecycle_node) ? 'lifecycle_node' : (iface.include || []).some((i) => i.ref === BASES.node) ? 'node' : 'none';
  const users = instancesOf(S.doc, ref);
  const mut = (fn) => commit((doc) => fn(defOf(doc, ref).interface, defOf(doc, ref)));
  const sections = SECTIONS.map((sec) => {
    const eps = iface[sec] || [];
    const topicLike = sec === 'publishers' || sec === 'subscriptions';
    return h('div', {},
      h('h3', {}, SECTION_LABEL[sec], h('span', { class: 'muted' }, eps.length || ''),
        btn('+', () => mut((f) => {
          f[sec] = f[sec] || [];
          const ep = { name: `new_${TYPE_KIND[sec]}_${f[sec].length + 1}`, type: topicLike ? 'std_msgs/msg/String' : sec.startsWith('service') ? 'std_srvs/srv/Trigger' : 'example_interfaces/action/Fibonacci' };
          if (topicLike) ep.qos = clone(QOS_PRESETS['default (10, reliable)']);
          f[sec].push(ep);
        }), 'small')),
      eps.map((ep, i) => h('div', { class: 'ep' },
        h('div', { class: 'line' },
          text(ep.name, (v) => isRosName(v) ? mut((f) => { f[sec][i].name = v; }) : alert('invalid ROS name'), { title: 'name (relative, ~/private or /absolute)' }),
          text(ep.type, (v) => mut((f) => { f[sec][i].type = v; }), { list: 'types', title: 'interface type' }),
          sec.startsWith('service') ? check(!!ep.qos, (v) => mut((f) => { if (v) f[sec][i].qos = clone(QOS_PRESETS['default (10, reliable)']); else delete f[sec][i].qos; }), 'qos') : h('span'),
          btn('✕', () => mut((f) => { f[sec].splice(i, 1); if (!f[sec].length) delete f[sec]; }), 'small danger')),
        ep.qos ? qosEditor(ep.qos, (q) => mut((f) => { f[sec][i].qos = q; })) : null,
        h('div', { class: 'meta' }, text(ep.description || '', (v) => mut((f) => { if (v) f[sec][i].description = v; else delete f[sec][i].description; }), { placeholder: 'description' })))));
  });
  const params = Object.entries(iface.parameters || {});
  return h('div', {},
    h('div', { class: 'kind' }, 'node definition'), h('h2', {}, ref),
    row('package', linkTo('package', p)),
    row('name', text(n, (v) => renameDefinition(ref, v))),
    row('description', text(def.description, (v) => commit((doc) => { defOf(doc, ref).description = v; }))),
    row('base class', sel([['node', 'rclcpp::Node'], ['lifecycle_node', 'rclcpp_lifecycle::LifecycleNode'], ['none', '(none)']], base, (v) => mut((f) => {
      f.include = (f.include || []).filter((i) => !Object.values(BASES).includes(i.ref));
      if (v !== 'none') f.include.unshift({ ref: BASES[v] });
      if (!f.include.length) delete f.include;
    }))),
    ext ? row('executable', text(def.executable, (v) => commit((doc) => { if (v) defOf(doc, ref).executable = v; else delete defOf(doc, ref).executable; }), { placeholder: 'for the launch file' })) : null,
    ext ? row('plugin', text(def.plugin, (v) => commit((doc) => { if (v) defOf(doc, ref).plugin = v; else delete defOf(doc, ref).plugin; }), { placeholder: 'pkg::Class (components)' })) : null,
    row('instances', users.length ? users.map((f) => h('div', {}, linkTo('node', f))) : h('span', { class: 'muted' }, 'none'), btn('+ instance', () => addInstanceOf(ref), 'small')),
    sections,
    h('h3', {}, 'Parameters', btn('+', () => mut((f) => {
      f.parameters = f.parameters || {};
      let k = 'new_param', i = 1;
      while (f.parameters[k]) k = `new_param_${i++}`;
      f.parameters[k] = { type: 'double', default_value: 0.0 };
    }), 'small')),
    params.map(([name, prm]) => h('div', { class: 'ep' },
      h('div', { class: 'line param' },
        text(name, (v) => mut((f) => {
          if (!v || f.parameters[v]) return;
          f.parameters = Object.fromEntries(Object.entries(f.parameters).map(([k, x]) => [k === name ? v : k, x]));
        })),
        sel(PARAM_TYPES.includes(prm.type) ? PARAM_TYPES : [...PARAM_TYPES, prm.type], prm.type, (v) => mut((f) => { f.parameters[name].type = v; delete f.parameters[name].default_value; })),
        text(showValue(prm.default_value), (v) => mut((f) => {
          const val = parseParamValue(prm.type, v);
          if (val === undefined) delete f.parameters[name].default_value; else f.parameters[name].default_value = val;
        }), { placeholder: 'default (empty = required)' }),
        btn('✕', () => mut((f) => { delete f.parameters[name]; if (!Object.keys(f.parameters).length) delete f.parameters; }), 'small danger')),
      h('div', { class: 'meta' },
        text(prm.description || '', (v) => mut((f) => { f.parameters[name].description = v; }), { placeholder: 'description' }),
        check(prm.read_only, (v) => mut((f) => { f.parameters[name].read_only = v; }), 'read only')))),
    h('div', { class: 'actions' },
      btn('Edit NoDL YAML…', () => editYamlDialog(`NoDL interface of ${ref}`, iface, (data) => commit((doc) => { defOf(doc, ref).interface = data; }))),
      btn('Delete definition', () => deleteDefinition(ref), 'danger')),
  );
}

function instancePanel(fqn) {
  const inst = S.doc.instances[fqn];
  const ai = S.analysis?.instances?.[fqn];
  const mut = (fn) => commit((doc) => fn(doc.instances[fqn]));
  const kv = (field, placeholderK, placeholderV, parseV, showV) => {
    const m = inst[field] || {};
    return h('div', {},
      Object.entries(m).map(([k, v]) => h('div', { class: 'kv' },
        text(k, (nk) => mut((x) => { if (!nk) return; x[field] = Object.fromEntries(Object.entries(x[field]).map(([a, b]) => [a === k ? nk : a, b])); })),
        text(showV(v), (nv) => mut((x) => { x[field][k] = parseV(nv); })),
        btn('✕', () => mut((x) => { delete x[field][k]; if (!Object.keys(x[field]).length) delete x[field]; }), 'small danger'))),
      btn('+', () => mut((x) => { x[field] = x[field] || {}; let k = placeholderK, i = 1; while (k in x[field]) k = placeholderK + i++; x[field][k] = parseV(placeholderV); }), 'small'));
  };
  const resolved = ai && !ai.error ? SECTIONS.filter((s) => ai.endpoints[s].length).map((s) => h('div', {},
    h('div', { class: 'muted' }, SECTION_LABEL[s]),
    h('ul', { class: 'list mono' }, ai.endpoints[s].map((ep) => h('li', {},
      linkTo(s.startsWith('service') ? 'service' : s.startsWith('action') ? 'action' : 'topic', ep.name),
      ep.declared !== ep.name ? h('span', { class: 'muted' }, `  ← ${ep.declared}`) : null,
      h('div', { class: 'muted' }, ep.type + (ep.qos ? '  ·  ' + qosSummary(ep.qos) : ''))))))) : h('p', { class: 'muted' }, ai?.error || 'not analysed');
  return h('div', {},
    h('div', { class: 'kind' }, 'node instance'), h('h2', {}, fqn),
    row('name', text(fqn, (v) => renameInstance(fqn, v))),
    row('definition', sel(allDefs(S.doc), inst.node, (v) => mut((x) => { x.node = v; })), ' ', linkTo('definition', inst.node, 'edit')),
    row('container', sel([['', '(standalone)'], ...Object.keys(S.doc.containers)], inst.container || '', (v) => mut((x) => { if (v) x.container = v; else delete x.container; }))),
    h('h3', {}, 'Remappings'), kv('remappings', 'from', 'to', (v) => v, (v) => v),
    h('h3', {}, 'Parameter values'), kv('parameters', 'param', '0', parseLoose, showValue),
    h('h3', {}, 'Resolved interface'), resolved,
    h('div', { class: 'actions' },
      btn('Duplicate', () => duplicateInstance(fqn)),
      nodeGroupKey(fqn) && S.expanded.has(nodeGroupKey(fqn))
        ? btn('Collapse into block', () => { const key = nodeGroupKey(fqn); toggleGroup(key); selectRef(key); }) : null,
      btn('Delete node', () => { commit((doc) => { delete doc.instances[fqn]; delete doc.layout['node:' + fqn]; }); select(null); }, 'danger')),
  );
}

function namespacePanel(prefix) {
  const members = membersOf('ns', prefix);
  return h('div', {},
    h('div', { class: 'kind' }, 'namespace'), h('h2', {}, prefix + '/*'),
    h('div', { class: 'actions' }, groupToggle('ns:' + prefix)),
    h('h3', {}, `Nodes (${members.length})`),
    h('ul', { class: 'list' }, members.map((f) => h('li', {}, linkTo('node', f)))),
  );
}

function topicGroupPanel(prefix) {
  const names = (MODEL?.items.get('tgroup:' + prefix)?.names || []).slice().sort();
  return h('div', {},
    h('div', { class: 'kind' }, 'collapsed namespace (topics / services)'), h('h2', {}, prefix + '/*'),
    h('div', { class: 'actions' }, btn('Expand', () => { toggleCollapsed(prefix); select(null); }, 'primary')),
    h('h3', {}, `Members (${names.length})`),
    h('ul', { class: 'list' }, names.map((ref) => {
      const i = ref.indexOf(':');
      return h('li', {}, linkTo(ref.slice(0, i), ref.slice(i + 1)), h('span', { class: 'pill' }, ref.slice(0, i)));
    })),
  );
}

function containerPanel(c) {
  const cont = S.doc.containers[c];
  const members = Object.keys(S.doc.instances).filter((f) => S.doc.instances[f].container === c);
  return h('div', {},
    h('div', { class: 'kind' }, 'component container'), h('h2', {}, c),
    h('div', { class: 'actions' }, groupToggle('container:' + c)),
    row('name', text(c, (v) => renameContainer(c, v))),
    row('package', text(cont.package || 'rclcpp_components', (v) => commit((doc) => { doc.containers[c].package = v; }))),
    row('executable', sel([...new Set([...CONTAINER_EXECUTABLES, cont.executable || 'component_container'])], cont.executable || 'component_container', (v) => commit((doc) => { doc.containers[c].executable = v; }))),
    h('h3', {}, 'Components'),
    Object.keys(S.doc.instances).sort().map((f) => h('div', {}, check(members.includes(f), (v) => commit((doc) => {
      if (v) doc.instances[f].container = c; else delete doc.instances[f].container;
    }), f))),
    h('div', { class: 'actions' }, btn('Delete container', () => {
      commit((doc) => { delete doc.containers[c]; for (const i of Object.values(doc.instances)) if (i.container === c) delete i.container; });
      select(null);
    }, 'danger')),
  );
}

function topicPanel(name) {
  const t = S.analysis?.topics?.[name];
  const decl = S.doc.topics[name] || {};
  const setDecl = (k, v) => commit((doc) => {
    const d = doc.topics[name] || {};
    if (v) d[k] = v; else delete d[k];
    if (Object.keys(d).length) doc.topics[name] = d; else delete doc.topics[name];
  });
  const unwire = (fqn) => {
    const rules = Object.entries(S.doc.instances[fqn]?.remappings || {}).filter(([, v]) => resolveName(v, fqn) === name);
    return rules.length ? btn('unwire', () => commit((doc) => {
      const r = doc.instances[fqn].remappings;
      for (const [k] of rules) delete r[k];
      if (!Object.keys(r).length) delete doc.instances[fqn].remappings;
    }), 'small') : null;
  };
  const refs = (list) => (list || []).map((r) => h('li', {}, linkTo('node', r.node), ' ', unwire(r.node), h('div', { class: 'muted' }, qosSummary(r.qos))));
  return h('div', {},
    h('div', { class: 'kind' }, 'topic'), h('h2', {}, name),
    row('types', (t?.types || []).join(', ') || h('span', { class: 'muted' }, '—'), t && t.types.length > 1 ? h('span', { class: 'pill err' }, 'mismatch') : null),
    row('declared type', text(decl.type, (v) => setDecl('type', v), { list: 'types', placeholder: 'optional, enforced by lint' })),
    row('description', text(decl.description, (v) => setDecl('description', v))),
    h('h3', {}, 'Publishers'), h('ul', { class: 'list' }, refs(t?.publishers)),
    h('h3', {}, 'Subscriptions'), h('ul', { class: 'list' }, refs(t?.subscriptions)),
    t?.incompatible?.length ? [h('h3', {}, 'QoS incompatibilities'), h('ul', { class: 'list' }, t.incompatible.map((x) => h('li', { style: { color: 'var(--err)' } }, `${x.publisher} → ${x.subscription}: ${x.reason}`)))] : null,
    h('div', { class: 'actions' }, btn('Remove topic (all its endpoints)', () => deleteTopic(name), 'danger')),
  );
}

function hubPanel(kind, name) {
  const s = S.analysis?.[kind + 's']?.[name];
  const list = (l) => h('ul', { class: 'list' }, (l || []).map((r) => h('li', {}, linkTo('node', r.node))));
  return h('div', {},
    h('div', { class: 'kind' }, kind), h('h2', {}, name),
    row('types', (s?.types || []).join(', ')),
    h('h3', {}, 'Servers'), list(s?.servers),
    h('h3', {}, 'Clients'), list(s?.clients),
  );
}

// ---------------------------------------------------------------------------
// structural edits
// ---------------------------------------------------------------------------

function moveLayout(doc, oldId, newId) {
  if (doc.layout[oldId]) { doc.layout[newId] = doc.layout[oldId]; delete doc.layout[oldId]; }
}
function renameInstance(old, nu) {
  if (old === nu) return;
  if (!isFqn(nu)) return alert('must be a fully-qualified name, e.g. /ns/name');
  if (S.doc.instances[nu] || S.doc.containers[nu]) return alert('name already used');
  commit((doc) => {
    doc.instances = Object.fromEntries(Object.entries(doc.instances).map(([k, v]) => [k === old ? nu : k, v]));
    moveLayout(doc, 'node:' + old, 'node:' + nu);
  });
  select('node', nu);
}
function renameContainer(old, nu) {
  if (old === nu) return;
  if (!isFqn(nu)) return alert('must be a fully-qualified name');
  if (S.doc.containers[nu] || S.doc.instances[nu]) return alert('name already used');
  commit((doc) => {
    doc.containers = Object.fromEntries(Object.entries(doc.containers).map(([k, v]) => [k === old ? nu : k, v]));
    for (const i of Object.values(doc.instances)) if (i.container === old) i.container = nu;
  });
  select('container', nu);
}
function renamePackage(old, nu) {
  if (old === nu) return;
  if (!isIdent(nu)) return alert('must be an identifier');
  if (S.doc.packages[nu]) return alert('package exists');
  commit((doc) => {
    doc.packages = Object.fromEntries(Object.entries(doc.packages).map(([k, v]) => [k === old ? nu : k, v]));
    for (const i of Object.values(doc.instances)) if (i.node.startsWith(old + '/')) i.node = nu + i.node.slice(old.length);
  });
  select('package', nu);
}
function renameDefinition(ref, nu) {
  const [p, n] = ref.split('/');
  if (n === nu) return;
  if (!isIdent(nu)) return alert('must be an identifier');
  if (S.doc.packages[p].nodes[nu]) return alert('definition exists');
  commit((doc) => {
    const nodes = doc.packages[p].nodes;
    doc.packages[p].nodes = Object.fromEntries(Object.entries(nodes).map(([k, v]) => [k === n ? nu : k, v]));
    for (const i of Object.values(doc.instances)) if (i.node === ref) i.node = `${p}/${nu}`;
  });
  select('definition', `${p}/${nu}`);
}
function deletePackage(p) {
  const users = Object.keys(S.doc.instances).filter((f) => S.doc.instances[f].node.startsWith(p + '/'));
  if (!confirm(`Delete package ${p}${users.length ? ` and its ${users.length} instance(s)` : ''}?`)) return;
  commit((doc) => { delete doc.packages[p]; for (const f of users) delete doc.instances[f]; });
  select(null);
}
function deleteDefinition(ref) {
  const users = instancesOf(S.doc, ref);
  if (!confirm(`Delete ${ref}${users.length ? ` and its ${users.length} instance(s)` : ''}?`)) return;
  const [p, n] = ref.split('/');
  commit((doc) => { delete doc.packages[p].nodes[n]; for (const f of users) delete doc.instances[f]; });
  select(null);
}
function deleteTopic(name) {
  const A = S.analysis;
  const touched = [];
  for (const [fqn, ai] of Object.entries(A?.instances || {})) {
    for (const sec of ['publishers', 'subscriptions']) {
      for (const ep of ai.endpoints[sec]) if (ep.name === name) touched.push([fqn, sec, ep.declared]);
    }
  }
  const defs = [...new Set(touched.map(([f]) => S.doc.instances[f].node))];
  if (!confirm(`Remove ${name}: edits ${defs.length} definition(s) (${defs.join(', ')}). Shared definitions change for every instance.`)) return;
  commit((doc) => {
    for (const [fqn, sec, declared] of touched) {
      const f = defOf(doc, doc.instances[fqn].node).interface;
      f[sec] = (f[sec] || []).filter((e) => e.name !== declared);
      if (!f[sec].length) delete f[sec];
    }
    delete doc.topics[name];
    delete doc.layout['topic:' + name];
  });
  select(null);
}
function duplicateInstance(fqn) {
  let nu = fqn + '_copy', i = 2;
  while (S.doc.instances[nu]) nu = `${fqn}_copy${i++}`;
  commit((doc) => { doc.instances[nu] = clone(doc.instances[fqn]); });
  select('node', nu);
}
function addInstanceOf(ref) {
  const n = ref.split('/')[1];
  let fqn = '/' + n, i = 2;
  while (S.doc.instances[fqn]) fqn = `/${n}_${i++}`;
  const name = prompt('Instance name (fully qualified)', fqn);
  if (!name) return;
  if (!isFqn(name) || S.doc.instances[name]) return alert('invalid or duplicate name');
  commit((doc) => { doc.instances[name] = { node: ref }; });
  select('node', name);
}

// ---------------------------------------------------------------------------
// dialogs
// ---------------------------------------------------------------------------

function modal(title, body, buttons) {
  const m = $('#modal');
  const close = () => { m.hidden = true; };
  m.querySelector('.modal-box').replaceChildren(
    h('h2', {}, title), body,
    h('div', { class: 'actions', style: { justifyContent: 'flex-end', marginTop: '12px' } },
      buttons.map(([label, fn, cls]) => btn(label, async () => { if ((await fn()) !== false) close(); }, cls)),
      btn('Cancel', close)));
  m.hidden = false;
  return close;
}

function addPackageDialog() {
  const name = prompt('Package name');
  if (!name) return;
  if (!isIdent(name) || S.doc.packages[name]) return alert('invalid or existing package name');
  commit((doc) => { doc.packages[name] = { description: '', nodes: {} }; });
  select('package', name);
}

function addNodeDialog(at, pkgHint) {
  const defs = allDefs(S.doc);
  const pkgs = Object.keys(S.doc.packages).sort();
  const f = {
    mode: defs.length && !pkgHint ? 'existing' : 'new', ref: defs[0], pkg: pkgHint || pkgs.find((p) => !S.doc.packages[p].external) || '',
    newPkg: '', name: 'my_node', base: 'node', fqn: '', container: '',
  };
  const body = h('div', {},
    row('definition', sel([['existing', 'existing definition'], ['new', 'new definition']], f.mode, (v) => { f.mode = v; })),
    row('existing', sel(defs.length ? defs : [['', '(none)']], f.ref, (v) => { f.ref = v; })),
    row('package (new def)', sel([['', '— new package —'], ...pkgs], f.pkg, (v) => { f.pkg = v; }), text('', (v) => { f.newPkg = v; }, { placeholder: 'new package name' })),
    row('node name', text(f.name, (v) => { f.name = v; })),
    row('base', sel([['node', 'rclcpp::Node'], ['lifecycle_node', 'rclcpp_lifecycle::LifecycleNode']], f.base, (v) => { f.base = v; })),
    row('instance name', text('', (v) => { f.fqn = v; }, { placeholder: '/namespace/name (default /<node name>)' })),
    row('container', sel([['', '(standalone)'], ...Object.keys(S.doc.containers)], '', (v) => { f.container = v; })),
  );
  modal('Add node', body, [['Add', () => {
    let ref = f.ref;
    const pkg = f.newPkg || f.pkg;
    if (f.mode === 'new') {
      if (!isIdent(pkg) || !isIdent(f.name)) { alert('package and node name must be identifiers'); return false; }
      if (S.doc.packages[pkg]?.nodes?.[f.name]) { alert('definition exists'); return false; }
      ref = `${pkg}/${f.name}`;
    } else if (!ref) { alert('no definition selected'); return false; }
    const fqn = f.fqn || '/' + ref.split('/')[1];
    if (!isFqn(fqn) || S.doc.instances[fqn] || S.doc.containers[fqn]) { alert('invalid or duplicate instance name'); return false; }
    commit((doc) => {
      if (f.mode === 'new') {
        doc.packages[pkg] = doc.packages[pkg] || { description: '', nodes: {} };
        doc.packages[pkg].nodes = doc.packages[pkg].nodes || {};
        doc.packages[pkg].nodes[f.name] = { description: '', interface: { nodl_version: 2, include: [{ ref: BASES[f.base] }] } };
      }
      doc.instances[fqn] = { node: ref };
      if (f.container) doc.instances[fqn].container = f.container;
      if (at) doc.layout['node:' + fqn] = { x: Math.round(at.x), y: Math.round(at.y) };
    });
    select('node', fqn);
    return true;
  }, 'primary']]);
}

function addContainerDialog() {
  const name = prompt('Container name (fully qualified)', '/component_container');
  if (!name) return;
  if (!isFqn(name) || S.doc.containers[name] || S.doc.instances[name]) return alert('invalid or duplicate name');
  commit((doc) => { doc.containers[name] = { executable: 'component_container_mt' }; });
  select('container', name);
}

function addTopicDialog() {
  const name = prompt('Topic name (absolute)', '/my_topic');
  if (!name) return;
  if (!isFqn(name)) return alert('must be absolute, e.g. /ns/topic');
  const type = prompt('Message type', 'std_msgs/msg/String');
  commit((doc) => { doc.topics[name] = type ? { type } : {}; });
  select('topic', name);
}

async function editYamlDialog(title, data, apply) {
  const { text: yamlText } = await api('POST', 'dump-yaml', { data });
  const ta = h('textarea', { rows: 26, style: { width: '700px' } }, yamlText);
  modal(title, ta, [['Apply', async () => {
    try {
      const r = await api('POST', 'parse-yaml', { text: ta.value });
      apply(r.data);
      return true;
    } catch (e) { alert(e.message); return false; }
  }, 'primary']]);
}

function observeDialog() {
  const f = { timeout: 5, discovery_wait: 2, match_index: true, use_reference: false, no_params: false };
  const body = h('div', {},
    h('p', { class: 'muted' }, 'Observes every node with nodl_observe (in parallel), finds component containers, and describes the graph. With index matching, nodes that conform to a NoDL document installed in the ament index (e.g. packages generated by this tool) are attached to that definition, with remappings inferred.'),
    row('timeout (s)', h('input', { type: 'number', value: f.timeout, onchange: (e) => { f.timeout = parseFloat(e.target.value); } })),
    row('discovery wait (s)', h('input', { type: 'number', value: f.discovery_wait, onchange: (e) => { f.discovery_wait = parseFloat(e.target.value); } })),
    row('', check(f.match_index, (v) => { f.match_index = v; }, 'match against NoDL documents in the ament index')),
    row('', check(f.use_reference, (v) => { f.use_reference = v; }, 'reuse definitions from the current graph where they conform')),
    row('', check(f.no_params, (v) => { f.no_params = v; }, 'skip parameters')),
  );
  const run = (target) => async () => {
    const r = await guarded('Observing live graph', () => api('POST', 'observe', { ...f, target }));
    if (!r) return false;
    const fails = Object.keys(r.report.failures || {});
    if (target === 'working') applyState(r.state);
    else S.baseline = r.state.baseline;
    status(`observed ${Object.keys(r.graph.instances).length} nodes, ${Object.keys(r.report.matched || {}).length} matched` + (fails.length ? `, ${fails.length} failed` : ''), fails.length ? 'err' : 'ok');
    renderAll();
    return true;
  };
  modal('Observe live graph', body, [['Open as working graph', run('working'), 'primary'], ['Use as diff baseline', run('baseline')]]);
}

function baselineDialog() {
  let path = '';
  const body = h('div', {},
    h('p', {}, 'Current baseline: ', h('b', {}, S.baseline || '(none)')),
    h('p', { class: 'muted' }, 'The Diff tab shows the changes from the baseline to the working graph.'),
    row('file', text('', (v) => { path = v; }, { placeholder: 'graph or capture file on the server' })),
  );
  const set = (source) => async () => {
    const r = await guarded('Setting baseline', () => api('POST', 'baseline', { source: source === 'file' ? path : source }));
    if (r) { S.baseline = r.baseline; renderAll(); }
    return !!r;
  };
  modal('Diff baseline', body, [['Snapshot current', set('current'), 'primary'], ['From file', set('file')], ['Live graph', set('live')], ['Clear', set('none')]]);
}

// ---------------------------------------------------------------------------
// bottom tabs
// ---------------------------------------------------------------------------

function selectRef(ref) {
  const i = ref.indexOf(':');
  select(ref.slice(0, i), ref.slice(i + 1));
}

function diffView(diffs, opts = {}) {
  if (!diffs.length) return h('div', { class: 'banner ok' }, opts.okText || 'no differences');
  const symbol = { added: '+', extra: '+', removed: '-', missing: '-', changed: '~', unverifiable: '?' };
  const cls = { '+': 'add', '-': 'del', '~': 'chg' };
  const groups = {};
  for (const d of diffs) ((groups[d.scope] = groups[d.scope] || {})[d.name] = groups[d.scope][d.name] || []).push(d);
  const out = [];
  for (const scope of ['package', 'definition', 'node', 'container', 'topic', 'service', 'action']) {
    if (!groups[scope]) continue;
    out.push(h('div', { class: 'diffline hdr' }, scope + 's'));
    for (const [name, items] of Object.entries(groups[scope])) {
      const kindForSel = scope === 'node' || scope === 'container' || scope === 'topic' || scope === 'service' || scope === 'action' || scope === 'definition' || scope === 'package' ? scope : null;
      const nameEl = h('span', { class: 'link', onclick: () => kindForSel && select(kindForSel, name) }, name);
      if (items.length === 1 && !items[0].section && ['added', 'removed', 'missing', 'extra'].includes(items[0].kind)) {
        const s = symbol[items[0].kind];
        out.push(h('div', { class: `diffline ${cls[s] || ''}` }, `  ${s} `, nameEl, items[0].detail ? `  (${items[0].detail})` : ''));
        continue;
      }
      out.push(h('div', { class: 'diffline chg' }, '  ~ ', nameEl));
      for (const d of items) {
        const s = symbol[d.kind] || '!';
        out.push(h('div', { class: `diffline ${cls[s] || 'del'}` }, `      ${s} ${d.section ? d.section + ' ' : ''}${d.detail}${['added', 'removed', 'changed', 'missing', 'extra'].includes(d.kind) ? '' : `   [${d.kind}]`}`));
      }
    }
  }
  return h('div', {}, opts.banner ? h('div', { class: 'banner bad' }, opts.banner) : null, out);
}

function drawTab() {
  document.querySelectorAll('#tabs button').forEach((b) => b.classList.toggle('active', b.dataset.tab === S.tab));
  const A = S.analysis || { issues: [] };
  const errs = S.errors.length + A.issues.filter((i) => i.severity === 'error').length;
  const warns = A.issues.filter((i) => i.severity === 'warning').length;
  $('#issue-count').textContent = errs || warns ? `(${errs}E ${warns}W)` : '';
  const body = $('#tabbody');
  if (S.tab === 'yaml' && body.dataset.tab === 'yaml') return; // keep in-progress edits
  body.dataset.tab = S.tab;
  if (S.tab === 'issues') {
    fill(body,
      ...S.errors.map((e) => h('div', { class: 'issue' }, h('span', { class: 'sev error' }, 'invalid'), e)),
      ...A.issues.map((i) => h('div', { class: 'issue', onclick: () => i.refs[0] && selectRef(i.refs[0]) },
        h('span', { class: `sev ${i.severity}` }, i.severity), h('span', { class: 'muted' }, i.code + ': '), i.message)),
      (!S.errors.length && !A.issues.length) ? h('div', { class: 'banner ok' }, 'no issues') : null,
    );
  } else if (S.tab === 'diff') {
    fill(body,
      h('div', { class: 'toolbar-row' },
        btn('Diff vs baseline', () => runDiff('baseline'), 'primary'), btn('Diff vs live graph', () => runDiff('live')),
        btn('Set baseline…', baselineDialog), h('span', { class: 'muted' }, 'baseline: ' + (S.baseline || 'none'))),
      S.lastDiff ? [h('div', { class: 'muted' }, `changes from ${S.lastDiff.against} to the working graph`), diffView(S.lastDiff.differences)] : h('p', { class: 'muted' }, 'Run a diff to see what changed.'));
  } else if (S.tab === 'conform') {
    let ignore = '';
    fill(body,
      h('div', { class: 'toolbar-row' },
        btn('Check running graph against this graph', () => runConform(ignore), 'primary'),
        text('', (v) => { ignore = v; }, { placeholder: 'ignore patterns, comma separated (e.g. /rviz*)', style: { width: '320px' } })),
      S.lastConform ? diffView(S.lastConform, { okText: 'the running graph conforms', banner: S.lastConform.some((d) => d.kind !== 'unverifiable') ? 'the running graph does NOT conform' : null })
        : h('p', { class: 'muted' }, 'Compares the live graph (nodl_observe on every node) with the working graph, node by node using nodl_conformance, plus node presence and container placement.'));
  } else if (S.tab === 'generate') {
    drawGenerateTab(body);
  } else if (S.tab === 'yaml') {
    const ta = h('textarea', { rows: 14, style: { height: '100%', minHeight: '200px' } }, 'loading…');
    fill(body, h('div', { class: 'toolbar-row' },
      btn('Apply', async () => {
        try {
          const r = await api('POST', 'parse-yaml', { text: ta.value });
          commit((doc) => { Object.keys(doc).forEach((k) => delete doc[k]); Object.assign(doc, r.data); });
          status('YAML applied', 'ok');
        } catch (e) { alert(e.message); }
      }, 'primary'),
      btn('Reload', () => { body.dataset.tab = ''; drawTab(); })), ta);
    pushDoc().then(() => api('GET', 'yaml')).then((r) => { ta.value = r.text; });
  }
}

function drawGenerateTab(body) {
  let out = S.outputDir || '';
  let overwrite = false;
  const plan = S.lastPlan;
  const rows = plan ? plan.files.map((f) => h('tr', { onclick: () => { S.planFile = f.path; drawTab(); } },
    h('td', { class: 'status-' + f.status }, f.status), h('td', { class: 'muted' }, f.owner), h('td', { class: 'mono' }, f.rel),
    h('td', { class: 'muted' }, (f.notes || []).join('; ')))) : [];
  const current = plan && plan.files.find((f) => f.path === S.planFile);
  fill(body,
    h('div', { class: 'toolbar-row' },
      h('span', {}, 'new packages in'), text(out, (v) => { out = v; }, { style: { width: '360px' } }),
      check(false, (v) => { overwrite = v; }, 'overwrite unmanaged packages'),
      btn('Preview', () => runGenerate(out, false, overwrite)), btn('Write files', () => runGenerate(out, true, overwrite), 'primary'),
      S.workspace ? h('span', { class: 'muted' }, 'existing packages are updated in place under ' + S.workspace) : null),
    plan ? [
      plan.warnings.map((w) => h('div', { class: 'issue' }, h('span', { class: 'sev warning' }, 'warning'), w)),
      plan.written?.length ? h('div', { class: 'banner ok' }, `wrote ${plan.written.length} file(s)`) : null,
      h('table', { class: 'files' }, rows),
      current ? h('pre', { class: 'code' }, current.status === 'new' ? current.content : (current.diff || current.content)) : null,
    ] : h('p', { class: 'muted' }, 'Generates one package per non-external package: NoDL documents (nodl_generate_cpp builds the base classes from them), implementation classes you own (only the override declarations and new stubs are ever touched), CMake and package.xml; plus a bringup package with the launch file. Preview first; nothing is written until you press Write.'),
  );
}

async function runDiff(against) {
  await pushDoc();
  const r = await guarded('Diff', () => api('POST', 'diff', { against }));
  if (r) { S.lastDiff = r; S.tab = 'diff'; drawTab(); }
}
async function runConform(ignore) {
  await pushDoc();
  const r = await guarded('Checking running graph', () => api('POST', 'conform', { ignore: ignore ? ignore.split(',').map((s) => s.trim()) : [] }));
  if (r) { S.lastConform = r.differences; S.tab = 'conform'; drawTab(); }
}
async function runGenerate(outputDir, write, overwrite) {
  if (write && !confirm(`Write generated files?\n(new packages go to ${outputDir})`)) return;
  await pushDoc();
  const r = await guarded(write ? 'Generating' : 'Planning generation', () => api('POST', 'generate', { output_dir: outputDir, write, overwrite_unmanaged: overwrite }));
  if (r) { S.lastPlan = r; S.outputDir = outputDir; S.tab = 'generate'; drawTab(); }
}

// ---------------------------------------------------------------------------
// toolbar + boot
// ---------------------------------------------------------------------------

function renderAll() {
  $('#docname').textContent = (S.path || '(unsaved)') + (S.errors.length ? '  ⚠ invalid' : '');
  drawGraph();
  drawTree();
  drawInspector();
  drawTab();
}

const ACTIONS = {
  new: async () => {
    const name = prompt('Graph name', 'my_graph');
    if (!name) return;
    const r = await guarded('New graph', () => api('POST', 'new', { name }));
    if (r) applyState(r);
  },
  open: async () => {
    const path = prompt('Graph file path on the server', S.path || '');
    if (!path) return;
    const r = await guarded('Opening', () => api('POST', 'open', { path }));
    if (r) applyState(r);
  },
  save: async () => {
    if (!S.path) return ACTIONS.saveas();
    await pushDoc();
    const r = await guarded('Saving', () => api('POST', 'save', {}));
    if (r) S.path = r.path;
  },
  saveas: async () => {
    const path = prompt('Save graph as (path on the server)', S.path || `${S.doc.name}.graph.yaml`);
    if (!path) return;
    await pushDoc();
    const r = await guarded('Saving', () => api('POST', 'save', { path }));
    if (r) { S.path = r.path; renderAll(); }
  },
  undo, redo,
  observe: observeDialog,
  baseline: baselineDialog,
  'add-package': addPackageDialog,
  'add-node': () => addNodeDialog(),
  'add-container': addContainerDialog,
  'add-topic': addTopicDialog,
  relayout: () => commit((doc) => { doc.layout = {}; }),
  direction: () => { S.dir = S.dir === 'TB' ? 'LR' : 'TB'; $('[data-act=direction]').textContent = S.dir === 'TB' ? '↓ TB' : '→ LR'; drawGraph(); fit(); },
  fit,
};

async function boot() {
  document.querySelectorAll('#toolbar [data-act]').forEach((b) => b.addEventListener('click', () => ACTIONS[b.dataset.act]()));
  document.querySelectorAll('#tabs button').forEach((b) => b.addEventListener('click', () => { S.tab = b.dataset.tab; drawTab(); }));
  $('#opt-services').addEventListener('change', (e) => { S.showSvc = e.target.checked; drawGraph(); });
  $('#opt-packages').addEventListener('change', (e) => { S.showPkg = e.target.checked; drawGraph(); });
  $('#opt-focus').addEventListener('change', (e) => { S.focus = e.target.checked; drawGraph(); fit(); });
  $('#opt-group').addEventListener('change', (e) => { setGroupBy(e.target.value); renderAll(); fit(); });
  $('#opt-bundle').addEventListener('change', (e) => { S.bundle = e.target.checked; renderAll(); fit(); });
  $('#opt-fanout').addEventListener('change', (e) => { S.fanout = Math.max(0, parseInt(e.target.value, 10) || 0); renderAll(); fit(); });
  $('#opt-topicns').addEventListener('change', (e) => { if (e.target.value !== 'custom') { collapseDepth(parseInt(e.target.value, 10)); renderAll(); fit(); } });
  $('#filter').addEventListener('input', (e) => { S.filter = e.target.value; drawTree(); });
  window.addEventListener('keydown', (e) => {
    const inField = ['INPUT', 'TEXTAREA', 'SELECT'].includes(document.activeElement.tagName);
    if ((e.ctrlKey || e.metaKey) && e.key === 's') { e.preventDefault(); ACTIONS.save(); return; }
    if (inField) return;
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'z') { e.preventDefault(); (e.shiftKey ? redo : undo)(); }
    else if ((e.ctrlKey || e.metaKey) && e.key === 'y') { e.preventDefault(); redo(); }
    else if (e.key === 'f') fit();
    else if ((e.key === 'Delete' || e.key === 'Backspace') && S.sel) {
      const { kind, id } = S.sel;
      if (kind === 'node' && confirm(`Delete ${id}?`)) { commit((doc) => { delete doc.instances[id]; delete doc.layout['node:' + id]; }); select(null); }
      else if (kind === 'topic') deleteTopic(id);
      else if (kind === 'definition') deleteDefinition(id);
      else if (kind === 'package') deletePackage(id);
    } else if (e.key === 'Escape') { $('#modal').hidden = true; select(null); }
  });
  setupCanvas();
  applyState(await api('GET', 'state'));
  if (location.hash.length > 1) selectRef(decodeURIComponent(location.hash.slice(1)));
  window.addEventListener('hashchange', () => location.hash.length > 1 && selectRef(decodeURIComponent(location.hash.slice(1))));
  api('GET', 'types').then((r) => { $('#types').replaceChildren(...r.types.map((t) => h('option', { value: t }))); });
}

boot().catch((e) => status('failed to load: ' + e.message, 'err'));
