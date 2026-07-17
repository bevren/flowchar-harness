/* Flowchart editor — SVG canvas, REST persistence */
(() => {
  const SVG_NS = 'http://www.w3.org/2000/svg';
  const svg = document.getElementById('canvas');
  const viewport = document.getElementById('viewport');
  const edgesLayer = document.getElementById('edges-layer');
  const nodesLayer = document.getElementById('nodes-layer');
  const overlayLayer = document.getElementById('overlay-layer');
  const nodeToolbar = document.getElementById('node-toolbar');
  const edgeToolbar = document.getElementById('edge-toolbar');
  const textEditor = document.getElementById('text-editor');
  const statusEl = document.getElementById('status');
  const chartNameEl = document.getElementById('chart-name');
  const chartSelectEl = document.getElementById('chart-select');
  const zoomLevelEl = document.getElementById('zoom-level');

  const BORDER = {
    '#FFD644': '#D9A600', '#A9A3F0': '#6C63D6', '#57AEF0': '#2280C8',
    '#F9A8C7': '#DB5E92', '#B7E28A': '#7CB93E', '#E5E7EB': '#9CA3AF'
  };
  const STUB = 24; // how far a connector exits a shape before turning

  const toolListEl = document.getElementById('tool-list');
  const toolEditorEl = document.getElementById('tool-editor');
  const assignSectionEl = document.getElementById('assign-section');
  const assignToolEl = document.getElementById('assign-tool');
  const assignNodeNameEl = document.getElementById('assign-node-name');

  // ---------- State ----------
  const doc = { id: null, name: 'Untitled', nodes: [], edges: [], tools: [] };
  const view = { x: 40, y: 20, scale: 1 };
  let tool = 'select';
  let selection = null;            // { kind: 'node'|'edge', id }
  let hoveredNodeId = null;
  let drag = null;                 // active mouse interaction
  let dirty = false;
  const undoStack = [];
  const redoStack = [];

  const uid = () => 'n' + Math.random().toString(36).slice(2, 9) + Date.now().toString(36).slice(-3);
  const getNode = (id) => doc.nodes.find((n) => n.id === id);
  const getTool = (id) => doc.tools.find((t) => t.id === id);

  // ---------- Coordinates ----------
  function toWorld(clientX, clientY) {
    const r = svg.getBoundingClientRect();
    return {
      x: (clientX - r.left - view.x) / view.scale,
      y: (clientY - r.top - view.y) / view.scale
    };
  }
  function toScreen(wx, wy) {
    const r = svg.getBoundingClientRect();
    return { x: wx * view.scale + view.x + r.left, y: wy * view.scale + view.y + r.top };
  }

  // ---------- Geometry ----------
  function portPoint(node, side) {
    const cx = node.x + node.w / 2;
    const cy = node.y + node.h / 2;
    switch (side) {
      case 'top': return { x: cx, y: node.y };
      case 'bottom': return { x: cx, y: node.y + node.h };
      case 'left': return { x: node.x, y: cy };
      case 'right': return { x: node.x + node.w, y: cy };
    }
  }

  function nearestSide(node, point) {
    let best = 'top';
    let bestDist = Infinity;
    for (const side of ['top', 'bottom', 'left', 'right']) {
      const p = portPoint(node, side);
      const d = (p.x - point.x) ** 2 + (p.y - point.y) ** 2;
      if (d < bestDist) { bestDist = d; best = side; }
    }
    return best;
  }

  function nodeAt(point, excludeId) {
    for (let i = doc.nodes.length - 1; i >= 0; i--) {
      const n = doc.nodes[i];
      if (n.id === excludeId) continue;
      if (point.x >= n.x - 6 && point.x <= n.x + n.w + 6 && point.y >= n.y - 6 && point.y <= n.y + n.h + 6) {
        return n;
      }
    }
    return null;
  }

  const DIR = { top: { x: 0, y: -1 }, bottom: { x: 0, y: 1 }, left: { x: -1, y: 0 }, right: { x: 1, y: 0 } };
  const CW = { top: 'right', right: 'bottom', bottom: 'left', left: 'top' };

  // Orthogonal route from a node back to itself, looping outside its bounds.
  function routeSelfLoop(node, fromSide, toSide) {
    if (toSide === fromSide) toSide = CW[toSide];
    const D = 34;
    const p1 = portPoint(node, fromSide);
    const p2 = portPoint(node, toSide);
    const a = { x: p1.x + DIR[fromSide].x * D, y: p1.y + DIR[fromSide].y * D };
    const b = { x: p2.x + DIR[toSide].x * D, y: p2.y + DIR[toSide].y * D };
    const fromVert = fromSide === 'top' || fromSide === 'bottom';
    const toVert = toSide === 'top' || toSide === 'bottom';
    let mids;
    if (fromVert !== toVert) {
      // adjacent sides — one corner just outside the node
      mids = fromVert ? [{ x: b.x, y: a.y }] : [{ x: a.x, y: b.y }];
    } else if (fromVert) {
      // top ↔ bottom — go around the right side
      const mx = node.x + node.w + D;
      mids = [{ x: mx, y: a.y }, { x: mx, y: b.y }];
    } else {
      // left ↔ right — go around the top
      const my = node.y - D;
      mids = [{ x: a.x, y: my }, { x: b.x, y: my }];
    }
    return [p1, a, ...mids, b, p2];
  }

  // Orthogonal route between two ports; returns list of points.
  function routeEdge(from, fromSide, to, toSide) {
    const a = { x: from.x + DIR[fromSide].x * STUB, y: from.y + DIR[fromSide].y * STUB };
    const b = { x: to.x + DIR[toSide].x * STUB, y: to.y + DIR[toSide].y * STUB };
    const fromVert = fromSide === 'top' || fromSide === 'bottom';
    const toVert = toSide === 'top' || toSide === 'bottom';
    let mids;
    if (fromVert && toVert) {
      const my = (a.y + b.y) / 2;
      mids = [{ x: a.x, y: my }, { x: b.x, y: my }];
    } else if (!fromVert && !toVert) {
      const mx = (a.x + b.x) / 2;
      mids = [{ x: mx, y: a.y }, { x: mx, y: b.y }];
    } else if (fromVert && !toVert) {
      mids = [{ x: a.x, y: b.y }];
    } else {
      mids = [{ x: b.x, y: a.y }];
    }
    const pts = [from, a, ...mids, b, to];
    // drop consecutive duplicates / collinear points
    const out = [pts[0]];
    for (let i = 1; i < pts.length; i++) {
      const prev = out[out.length - 1];
      if (Math.abs(pts[i].x - prev.x) < 0.01 && Math.abs(pts[i].y - prev.y) < 0.01) continue;
      out.push(pts[i]);
    }
    for (let i = out.length - 2; i > 0; i--) {
      const p0 = out[i - 1], p1 = out[i], p2 = out[i + 1];
      if ((p0.x === p1.x && p1.x === p2.x) || (p0.y === p1.y && p1.y === p2.y)) out.splice(i, 1);
    }
    return out;
  }

  function distToSegment(p, a, b) {
    const dx = b.x - a.x, dy = b.y - a.y;
    const lenSq = dx * dx + dy * dy;
    const t = lenSq === 0 ? 0 : Math.max(0, Math.min(1, ((p.x - a.x) * dx + (p.y - a.y) * dy) / lenSq));
    return Math.hypot(p.x - (a.x + t * dx), p.y - (a.y + t * dy));
  }

  function edgePoints(e) {
    const from = getNode(e.from_node);
    const to = getNode(e.to_node);
    if (!from || !to) return null;
    if (from === to) return routeSelfLoop(from, e.from_side, e.to_side);
    return routeEdge(portPoint(from, e.from_side), e.from_side, portPoint(to, e.to_side), e.to_side);
  }

  function edgeAt(point) {
    const threshold = 10 / view.scale;
    for (const e of doc.edges) {
      const pts = edgePoints(e);
      if (!pts) continue;
      for (let i = 0; i < pts.length - 1; i++) {
        if (distToSegment(point, pts[i], pts[i + 1]) <= threshold) return e;
      }
    }
    return null;
  }

  function pathMidpoint(pts) {
    let total = 0;
    const lens = [];
    for (let i = 0; i < pts.length - 1; i++) {
      const l = Math.hypot(pts[i + 1].x - pts[i].x, pts[i + 1].y - pts[i].y);
      lens.push(l);
      total += l;
    }
    let target = total / 2;
    for (let i = 0; i < lens.length; i++) {
      if (target <= lens[i]) {
        const t = lens[i] === 0 ? 0 : target / lens[i];
        return {
          x: pts[i].x + (pts[i + 1].x - pts[i].x) * t,
          y: pts[i].y + (pts[i + 1].y - pts[i].y) * t
        };
      }
      target -= lens[i];
    }
    return pts[Math.floor(pts.length / 2)];
  }

  // ---------- Rendering ----------
  function el(tag, attrs = {}) {
    const e = document.createElementNS(SVG_NS, tag);
    for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v);
    return e;
  }

  function wrapText(text, maxChars) {
    const lines = [];
    for (const raw of text.split('\n')) {
      // hard-break words longer than a line so nothing can overflow
      const words = [];
      for (const w of raw.split(' ')) {
        if (w.length <= maxChars) words.push(w);
        else for (let i = 0; i < w.length; i += maxChars) words.push(w.slice(i, i + maxChars));
      }
      let line = '';
      for (const w of words) {
        if (line && (line + ' ' + w).length > maxChars) {
          lines.push(line);
          line = w;
        } else {
          line = line ? line + ' ' + w : w;
        }
      }
      lines.push(line);
    }
    return lines;
  }

  const nodeFont = (n) => n.font_size || 14;
  const nodeLineH = (n) => Math.round(nodeFont(n) * 1.25);
  const edgeFont = (e) => e.font_size || 12;

  function nodeMaxChars(n) {
    const charW = nodeFont(n) * 0.54;
    return Math.max(4, Math.floor((n.type === 'diamond' ? n.w * 0.6 : n.w - 20) / charW));
  }

  // Grow a node's height so its wrapped text always fits.
  function autoSizeNode(n) {
    const lines = wrapText(n.text, nodeMaxChars(n));
    const required = lines.length * nodeLineH(n) + (n.type === 'diamond' ? 50 : 26);
    if (n.h < required) n.h = required;
  }

  function renderNode(n) {
    const g = el('g', { class: 'node' + (selection?.kind === 'node' && selection.id === n.id ? ' selected' : '') });
    g.dataset.id = n.id;

    let shape;
    if (n.type === 'diamond') {
      const cx = n.x + n.w / 2, cy = n.y + n.h / 2;
      shape = el('path', {
        d: `M${cx} ${n.y} L${n.x + n.w} ${cy} L${cx} ${n.y + n.h} L${n.x} ${cy} Z`,
        class: 'shape', fill: n.color, stroke: BORDER[n.color] || '#666', 'stroke-linejoin': 'round'
      });
    } else {
      shape = el('rect', {
        x: n.x, y: n.y, width: n.w, height: n.h, rx: 8,
        class: 'shape', fill: n.color, stroke: BORDER[n.color] || '#666'
      });
    }
    g.appendChild(shape);

    const lines = wrapText(n.text, nodeMaxChars(n));
    const lineH = nodeLineH(n);
    const startY = n.y + n.h / 2 - ((lines.length - 1) * lineH) / 2;
    for (let i = 0; i < lines.length; i++) {
      const t = el('text', {
        x: n.x + n.w / 2, y: startY + i * lineH,
        'text-anchor': 'middle', 'dominant-baseline': 'central',
        'font-size': nodeFont(n), 'font-weight': 600, fill: '#1f2430'
      });
      t.textContent = lines[i];
      g.appendChild(t);
    }

    const tool = n.tool_id && getTool(n.tool_id);
    if (tool) {
      const badge = el('text', {
        x: n.x + n.w / 2, y: n.y + n.h + 12,
        'text-anchor': 'middle', 'font-size': 10.5,
        'font-family': 'Consolas, monospace', fill: '#6d28d9'
      });
      badge.textContent = '⚙ ' + tool.name;
      g.appendChild(badge);
    }
    return g;
  }

  function renderPorts(n) {
    const g = el('g', { class: 'ports' });
    for (const side of ['top', 'bottom', 'left', 'right']) {
      const p = portPoint(n, side);
      const c = el('circle', { cx: p.x, cy: p.y, r: 5, class: 'port' });
      c.dataset.nodeId = n.id;
      c.dataset.side = side;
      g.appendChild(c);
    }
    return g;
  }

  function renderHandles(n) {
    const g = el('g', { class: 'handles' });
    const corners = [
      ['nw', n.x, n.y], ['ne', n.x + n.w, n.y],
      ['sw', n.x, n.y + n.h], ['se', n.x + n.w, n.y + n.h]
    ];
    for (const [dir, x, y] of corners) {
      const r = el('rect', { x: x - 4.5, y: y - 4.5, width: 9, height: 9, rx: 2, class: 'handle handle-' + dir });
      r.dataset.nodeId = n.id;
      r.dataset.dir = dir;
      g.appendChild(r);
    }
    return g;
  }

  function renderEdge(e) {
    const pts = edgePoints(e);
    if (!pts) return null;
    const d = pts.map((p, i) => `${i === 0 ? 'M' : 'L'}${p.x} ${p.y}`).join(' ');

    const g = el('g', { class: 'edge' + (selection?.kind === 'edge' && selection.id === e.id ? ' selected' : '') });
    g.dataset.id = e.id;
    g.appendChild(el('path', { d, class: 'edge-hit' }));
    g.appendChild(el('path', { d, class: 'edge-line', 'marker-end': 'url(#arrow)', 'stroke-linejoin': 'round' }));

    if (e.label) {
      const fs = edgeFont(e);
      const mid = pathMidpoint(pts);
      const w = e.label.length * fs * 0.55 + 10;
      const h = fs + 6;
      g.appendChild(el('rect', {
        x: mid.x - w / 2, y: mid.y - h / 2, width: w, height: h, rx: 3, class: 'edge-label-bg'
      }));
      const t = el('text', {
        x: mid.x, y: mid.y, 'text-anchor': 'middle', 'dominant-baseline': 'central', class: 'edge-label'
      });
      t.style.fontSize = fs + 'px';
      t.textContent = e.label;
      g.appendChild(t);
    }
    return g;
  }

  function render() {
    viewport.setAttribute('transform', `translate(${view.x} ${view.y}) scale(${view.scale})`);
    zoomLevelEl.textContent = Math.round(view.scale * 100) + '%';

    edgesLayer.replaceChildren(...doc.edges.map(renderEdge).filter(Boolean));
    nodesLayer.replaceChildren(...doc.nodes.map(renderNode));

    overlayLayer.replaceChildren();
    const portsNodeId = hoveredNodeId || (selection?.kind === 'node' ? selection.id : null);
    const portsNode = portsNodeId && getNode(portsNodeId);
    if (portsNode && (tool === 'select' || tool === 'connect') && !drag) {
      overlayLayer.appendChild(renderPorts(portsNode));
    }
    if (selection?.kind === 'node' && tool === 'select' && (!drag || drag.kind === 'resize')) {
      const sel = getNode(selection.id);
      if (sel) overlayLayer.appendChild(renderHandles(sel));
    }
    if (drag?.kind === 'edge-draw') {
      const from = portPoint(getNode(drag.fromNode), drag.fromSide);
      overlayLayer.appendChild(el('path', {
        d: `M${from.x} ${from.y} L${drag.cursor.x} ${drag.cursor.y}`,
        stroke: '#4262ff', 'stroke-width': 1.6, 'stroke-dasharray': '5 4', fill: 'none',
        'marker-end': 'url(#arrow)'
      }));
    }

    updateNodeToolbar();
    updateAssignPanel();
  }

  function updateNodeToolbar() {
    const wrap = svg.getBoundingClientRect();
    nodeToolbar.classList.add('hidden');
    edgeToolbar.classList.add('hidden');
    if (drag || !selection) return;

    if (selection.kind === 'node') {
      const n = getNode(selection.id);
      if (!n) return;
      const p = toScreen(n.x + n.w / 2, n.y);
      nodeToolbar.classList.remove('hidden');
      nodeToolbar.style.left = p.x - wrap.left - nodeToolbar.offsetWidth / 2 + 'px';
      nodeToolbar.style.top = p.y - wrap.top - 52 + 'px';
    } else {
      const e = doc.edges.find((x) => x.id === selection.id);
      const pts = e && edgePoints(e);
      if (!pts) return;
      const mid = pathMidpoint(pts);
      const p = toScreen(mid.x, mid.y);
      edgeToolbar.classList.remove('hidden');
      edgeToolbar.style.left = p.x - wrap.left - edgeToolbar.offsetWidth / 2 + 'px';
      edgeToolbar.style.top = p.y - wrap.top - 48 + 'px';
    }
  }

  // ---------- History / dirty ----------
  function snapshot() {
    return JSON.stringify({ nodes: doc.nodes, edges: doc.edges, name: doc.name, tools: doc.tools });
  }
  function pushHistory() {
    undoStack.push(snapshot());
    if (undoStack.length > 60) undoStack.shift();
    redoStack.length = 0;
  }
  function restore(s) {
    const data = JSON.parse(s);
    doc.nodes = data.nodes;
    doc.edges = data.edges;
    doc.name = data.name;
    doc.tools = data.tools || [];
    chartNameEl.value = doc.name;
    selection = null;
    markDirty();
    renderToolList();
    render();
  }
  function undo() {
    if (!undoStack.length) return;
    redoStack.push(snapshot());
    restore(undoStack.pop());
  }
  function redo() {
    if (!redoStack.length) return;
    undoStack.push(snapshot());
    restore(redoStack.pop());
  }
  function markDirty() {
    dirty = true;
    statusEl.textContent = 'Unsaved changes';
    statusEl.className = 'status dirty';
  }
  function markSaved() {
    dirty = false;
    statusEl.textContent = 'Saved';
    statusEl.className = 'status saved';
  }

  // ---------- Tools ----------
  function setTool(t) {
    tool = t;
    document.querySelectorAll('#toolbar .tool[data-tool]').forEach((b) => {
      b.classList.toggle('active', b.dataset.tool === t);
    });
    svg.className.baseVal = t === 'select' ? '' : 'tool-' + t;
  }

  document.querySelectorAll('#toolbar .tool[data-tool]').forEach((b) => {
    b.addEventListener('click', () => setTool(b.dataset.tool));
  });

  // ---------- Mouse interaction ----------
  // Double-clicks are detected manually: render() rebuilds the SVG DOM between
  // the two clicks, so the browser's native dblclick never fires on a shape.
  let lastDown = { t: 0, x: 0, y: 0 };

  svg.addEventListener('mousedown', (ev) => {
    if (ev.button === 0) {
      const now = Date.now();
      const isDouble = now - lastDown.t < 400
        && Math.hypot(ev.clientX - lastDown.x, ev.clientY - lastDown.y) < 6;
      lastDown = { t: now, x: ev.clientX, y: ev.clientY };
      if (isDouble && !editing) {
        const w = toWorld(ev.clientX, ev.clientY);
        const n = nodeAt(w);
        const e = n ? null : edgeAt(w);
        if (n || e) {
          ev.preventDefault();
          drag = null;
          svg.classList.remove('panning');
          if (n) editNodeText(n); else editEdgeLabel(e);
          return;
        }
      }
    }
    // any other canvas interaction commits and closes an open text editor
    if (editing) closeEditor(true);
    if (ev.button === 1 || (ev.button === 0 && ev.target.id === 'bg' && tool === 'select')) {
      // pan
      drag = { kind: 'pan', startX: ev.clientX, startY: ev.clientY, vx: view.x, vy: view.y };
      svg.classList.add('panning');
      if (ev.target.id === 'bg') { selection = null; render(); }
      ev.preventDefault();
      return;
    }
    if (ev.button !== 0) return;
    const w = toWorld(ev.clientX, ev.clientY);

    if (tool === 'rect' || tool === 'diamond') {
      pushHistory();
      const node = tool === 'rect'
        ? { id: uid(), type: 'rect', x: w.x - 65, y: w.y - 26, w: 130, h: 52, text: 'Process', color: '#A9A3F0' }
        : { id: uid(), type: 'diamond', x: w.x - 65, y: w.y - 45, w: 130, h: 90, text: 'Decision?', color: '#57AEF0' };
      doc.nodes.push(node);
      selection = { kind: 'node', id: node.id };
      markDirty();
      setTool('select');
      render();
      return;
    }

    if (ev.target.classList?.contains('handle')) {
      const n = getNode(ev.target.dataset.nodeId);
      drag = {
        kind: 'resize', id: n.id, dir: ev.target.dataset.dir,
        orig: { x: n.x, y: n.y, w: n.w, h: n.h }, start: w, resized: false
      };
      ev.preventDefault();
      return;
    }

    const port = ev.target.classList?.contains('port') ? ev.target : null;
    if (port) {
      drag = { kind: 'edge-draw', fromNode: port.dataset.nodeId, fromSide: port.dataset.side, cursor: w };
      render();
      return;
    }

    const nodeG = ev.target.closest('.node');
    if (nodeG) {
      const n = getNode(nodeG.dataset.id);
      if (tool === 'connect') {
        drag = { kind: 'edge-draw', fromNode: n.id, fromSide: nearestSide(n, w), cursor: w };
      } else {
        selection = { kind: 'node', id: n.id };
        drag = { kind: 'move', id: n.id, offX: w.x - n.x, offY: w.y - n.y, moved: false };
      }
      render();
      return;
    }

    const edgeG = ev.target.closest('.edge');
    if (edgeG) {
      selection = { kind: 'edge', id: edgeG.dataset.id };
      render();
      return;
    }

    // empty canvas with connect tool → nothing; otherwise deselect
    selection = null;
    if (tool === 'connect') {
      drag = { kind: 'pan', startX: ev.clientX, startY: ev.clientY, vx: view.x, vy: view.y };
      svg.classList.add('panning');
    }
    render();
  });

  window.addEventListener('mousemove', (ev) => {
    if (!drag) {
      // track hovered node so we can show its ports
      const w = toWorld(ev.clientX, ev.clientY);
      const over = ev.target.closest?.('.node, .ports');
      const id = over?.classList?.contains('ports')
        ? hoveredNodeId
        : over?.dataset?.id || (ev.target.classList?.contains('port') ? ev.target.dataset.nodeId : nodeAt(w)?.id) || null;
      if (id !== hoveredNodeId) {
        hoveredNodeId = id;
        render();
      }
      return;
    }
    const w = toWorld(ev.clientX, ev.clientY);
    if (drag.kind === 'pan') {
      view.x = drag.vx + (ev.clientX - drag.startX);
      view.y = drag.vy + (ev.clientY - drag.startY);
      render();
    } else if (drag.kind === 'move') {
      if (!drag.moved) { pushHistory(); drag.moved = true; }
      const n = getNode(drag.id);
      n.x = Math.round((w.x - drag.offX) / 2) * 2;
      n.y = Math.round((w.y - drag.offY) / 2) * 2;
      markDirty();
      render();
    } else if (drag.kind === 'resize') {
      if (!drag.resized) { pushHistory(); drag.resized = true; }
      const n = getNode(drag.id);
      const o = drag.orig;
      const dx = w.x - drag.start.x;
      const dy = w.y - drag.start.y;
      const MIN_W = 70, MIN_H = 40;
      let x1 = o.x, y1 = o.y, x2 = o.x + o.w, y2 = o.y + o.h;
      if (drag.dir.includes('w')) x1 = Math.min(o.x + dx, x2 - MIN_W);
      if (drag.dir.includes('e')) x2 = Math.max(o.x + o.w + dx, x1 + MIN_W);
      if (drag.dir.includes('n')) y1 = Math.min(o.y + dy, y2 - MIN_H);
      if (drag.dir.includes('s')) y2 = Math.max(o.y + o.h + dy, y1 + MIN_H);
      n.x = Math.round(x1); n.y = Math.round(y1);
      n.w = Math.round(x2 - x1); n.h = Math.round(y2 - y1);
      autoSizeNode(n);
      markDirty();
      render();
    } else if (drag.kind === 'edge-draw') {
      drag.cursor = w;
      render();
    }
  });

  window.addEventListener('mouseup', (ev) => {
    if (!drag) return;
    const current = drag;
    drag = null;
    svg.classList.remove('panning');
    if (current.kind === 'edge-draw') {
      const w = toWorld(ev.clientX, ev.clientY);
      const target = nodeAt(w);
      const isSelf = target && target.id === current.fromNode;
      const dragged = Math.hypot(ev.clientX - lastDown.x, ev.clientY - lastDown.y) >= 8;
      if (isSelf && !dragged) {
        // bare click on a port — not a loop
      } else if (isSelf && target.type !== 'rect') {
        alert('Only process (rectangle) shapes can loop back to themselves.');
      } else if (target) {
        pushHistory();
        let toSide = nearestSide(target, w);
        if (isSelf && toSide === current.fromSide) toSide = CW[toSide];
        doc.edges.push({
          id: uid(),
          from_node: current.fromNode,
          to_node: target.id,
          from_side: current.fromSide,
          to_side: toSide,
          label: isSelf ? 'repeat' : ''
        });
        markDirty();
        setTool('select');
      }
    }
    render();
  });

  // Native dblclick as a fallback (hit-tested by geometry, not DOM target)
  svg.addEventListener('dblclick', (ev) => {
    if (editing) return;
    const w = toWorld(ev.clientX, ev.clientY);
    const n = nodeAt(w);
    if (n) return editNodeText(n);
    const e = edgeAt(w);
    if (e) return editEdgeLabel(e);
  });

  // ---------- Inline text editing ----------
  let editing = null; // { commit(value) }

  // A textarea top-aligns its content; pad it so the text sits vertically
  // centered like the rendered node text. scrollHeight never reports less
  // than the set height, so collapse it briefly to measure the content.
  function centerEditorText() {
    const boxH = parseFloat(textEditor.style.height);
    textEditor.style.paddingTop = '4px';
    const prevH = textEditor.style.height;
    textEditor.style.height = '0px';
    const contentH = textEditor.scrollHeight - 8;
    textEditor.style.height = prevH;
    textEditor.style.paddingTop = Math.max(4, (boxH - contentH) / 2) + 'px';
  }

  function openEditor(screenRect, value, fontSize, commit) {
    const wrap = svg.getBoundingClientRect();
    textEditor.style.left = screenRect.x - wrap.left + 'px';
    textEditor.style.top = screenRect.y - wrap.top + 'px';
    textEditor.style.width = screenRect.w + 'px';
    textEditor.style.height = screenRect.h + 'px';
    textEditor.style.fontSize = fontSize + 'px';
    textEditor.value = value;
    textEditor.classList.remove('hidden');
    centerEditorText();
    textEditor.focus();
    textEditor.select();
    editing = { commit };
  }

  function closeEditor(save) {
    if (!editing) return;
    const { commit } = editing;
    editing = null;
    textEditor.classList.add('hidden');
    if (save) commit(textEditor.value.trim());
    render();
  }

  textEditor.addEventListener('keydown', (ev) => {
    if (ev.key === 'Enter' && !ev.shiftKey) { ev.preventDefault(); closeEditor(true); }
    if (ev.key === 'Escape') closeEditor(false);
    ev.stopPropagation();
  });
  textEditor.addEventListener('blur', () => closeEditor(true));
  textEditor.addEventListener('input', centerEditorText);

  function editNodeText(n) {
    if (!n) return;
    const tl = toScreen(n.x, n.y);
    openEditor(
      { x: tl.x, y: tl.y, w: n.w * view.scale, h: n.h * view.scale },
      n.text,
      nodeFont(n) * view.scale,
      (v) => {
        if (v !== n.text) { pushHistory(); n.text = v; autoSizeNode(n); markDirty(); }
      }
    );
  }

  function editEdgeLabel(e) {
    if (!e) return;
    const pts = edgePoints(e);
    if (!pts) return;
    const mid = pathMidpoint(pts);
    const s = toScreen(mid.x - 60, mid.y - 14);
    openEditor(
      { x: s.x, y: s.y, w: 120 * view.scale, h: 28 * view.scale },
      e.label,
      edgeFont(e) * view.scale,
      (v) => {
        if (v !== e.label) { pushHistory(); e.label = v; markDirty(); }
      }
    );
  }

  // ---------- Selection actions ----------
  function deleteSelection() {
    if (!selection) return;
    pushHistory();
    if (selection.kind === 'node') {
      const id = selection.id;
      doc.nodes = doc.nodes.filter((n) => n.id !== id);
      doc.edges = doc.edges.filter((e) => e.from_node !== id && e.to_node !== id);
    } else {
      doc.edges = doc.edges.filter((e) => e.id !== selection.id);
    }
    selection = null;
    markDirty();
    render();
  }

  nodeToolbar.querySelectorAll('.swatch').forEach((b) => {
    b.addEventListener('mousedown', (ev) => {
      ev.preventDefault();
      if (selection?.kind !== 'node') return;
      const n = getNode(selection.id);
      if (n && n.color !== b.dataset.color) {
        pushHistory();
        n.color = b.dataset.color;
        markDirty();
        render();
      }
    });
  });
  document.getElementById('btn-del-node').addEventListener('click', deleteSelection);
  document.getElementById('btn-del-edge').addEventListener('click', deleteSelection);

  document.querySelectorAll('.font-btn').forEach((b) => {
    b.addEventListener('mousedown', (ev) => {
      ev.preventDefault();
      ev.stopPropagation();
      const delta = Number(b.dataset.delta);
      if (selection?.kind === 'node') {
        const n = getNode(selection.id);
        if (!n) return;
        const next = Math.min(40, Math.max(8, nodeFont(n) + delta));
        if (next === nodeFont(n)) return;
        pushHistory();
        n.font_size = next;
        autoSizeNode(n);
      } else if (selection?.kind === 'edge') {
        const e = doc.edges.find((x) => x.id === selection.id);
        if (!e) return;
        const next = Math.min(32, Math.max(8, edgeFont(e) + delta));
        if (next === edgeFont(e)) return;
        pushHistory();
        e.font_size = next;
      } else {
        return;
      }
      markDirty();
      render();
    });
  });
  document.getElementById('btn-edge-label').addEventListener('mousedown', (ev) => {
    ev.preventDefault();
    ev.stopPropagation();
    if (selection?.kind !== 'edge') return;
    editEdgeLabel(doc.edges.find((e) => e.id === selection.id));
  });

  // ---------- Tools sidebar ----------
  const DEFAULT_PARAMS = JSON.stringify({ type: 'object', properties: {}, required: [] }, null, 2);
  let editingToolId = null; // null = editor closed, '' = creating new

  function toolUsageCount(toolId) {
    return doc.nodes.filter((n) => n.tool_id === toolId).length;
  }

  function renderToolList() {
    toolListEl.replaceChildren();
    if (!doc.tools.length) {
      const p = document.createElement('p');
      p.className = 'sb-empty';
      p.textContent = 'No tools yet. Click “+ Add” to create one.';
      toolListEl.appendChild(p);
      return;
    }
    for (const t of doc.tools) {
      const item = document.createElement('div');
      item.className = 'tool-item';
      const head = document.createElement('div');
      head.className = 'tool-item-head';
      const code = document.createElement('code');
      code.textContent = t.name;
      const actions = document.createElement('div');
      actions.className = 'tool-item-actions';
      const editBtn = document.createElement('button');
      editBtn.textContent = '✎';
      editBtn.title = 'Edit tool';
      editBtn.addEventListener('click', () => openToolEditor(t.id));
      const delBtn = document.createElement('button');
      delBtn.textContent = '🗑';
      delBtn.title = 'Delete tool';
      delBtn.addEventListener('click', () => deleteTool(t.id));
      actions.append(editBtn, delBtn);
      head.append(code, actions);
      item.appendChild(head);
      if (t.description) {
        const desc = document.createElement('div');
        desc.className = 'tool-item-desc';
        desc.textContent = t.description;
        item.appendChild(desc);
      }
      const used = toolUsageCount(t.id);
      if (used) {
        const usedEl = document.createElement('div');
        usedEl.className = 'tool-item-used';
        usedEl.textContent = `assigned to ${used} shape${used > 1 ? 's' : ''}`;
        item.appendChild(usedEl);
      }
      toolListEl.appendChild(item);
    }
  }

  function openToolEditor(toolId) {
    editingToolId = toolId || '';
    const t = toolId ? getTool(toolId) : null;
    document.getElementById('tool-editor-title').textContent = t ? 'Edit tool' : 'New tool';
    document.getElementById('tool-name').value = t ? t.name : '';
    document.getElementById('tool-desc').value = t ? t.description : '';
    document.getElementById('tool-params').value = t
      ? JSON.stringify(t.parameters, null, 2)
      : DEFAULT_PARAMS;
    toolEditorEl.style.display = '';
    document.getElementById('tool-name').focus();
  }

  function closeToolEditor() {
    editingToolId = null;
    toolEditorEl.style.display = 'none';
  }

  document.getElementById('btn-add-tool').addEventListener('click', () => openToolEditor(null));
  document.getElementById('btn-tool-cancel').addEventListener('click', closeToolEditor);

  // ---------- MCP import modal (select which tools to import) ----------
  const mcpModal = document.getElementById('mcp-modal');
  const mcpBody = document.getElementById('mcp-body');
  const mcpFilter = document.getElementById('mcp-filter');
  const mcpCount = document.getElementById('mcp-count');
  const mcpSelectAll = document.getElementById('mcp-selectall');
  let mcpServers = [];   // [{name, tools:[{name,description,parameters}], error}]

  function mcpVisibleBoxes() {
    return [...mcpBody.querySelectorAll('.mcp-tool:not(.exists):not(.filtered) input')];
  }

  function renderMcpModal() {
    const q = mcpFilter.value.trim().toLowerCase();
    const have = new Set(doc.tools.map((t) => t.name));
    mcpBody.replaceChildren();
    let shown = 0;
    for (const s of mcpServers) {
      const head = document.createElement('div');
      head.className = 'mcp-server-name';
      head.textContent = s.name;
      mcpBody.appendChild(head);
      if (s.error) {
        const err = document.createElement('div');
        err.className = 'mcp-server-err';
        err.textContent = 'unavailable: ' + s.error;
        mcpBody.appendChild(err);
        continue;
      }
      for (const t of s.tools) {
        const exists = have.has(t.name);
        const hay = (t.name + ' ' + (t.description || '')).toLowerCase();
        const filtered = q && !hay.includes(q);
        if (!filtered && !exists) shown++;
        const row = document.createElement('label');
        row.className = 'mcp-tool' + (exists ? ' exists' : '') + (filtered ? ' filtered' : '');
        if (filtered) row.style.display = 'none';
        const cb = document.createElement('input');
        cb.type = 'checkbox';
        cb.disabled = exists;
        cb.dataset.server = s.name;
        cb.dataset.name = t.name;
        cb.addEventListener('change', syncSelectAll);
        const main = document.createElement('div');
        main.className = 'mcp-tool-main';
        const title = document.createElement('div');
        const code = document.createElement('code');
        code.textContent = t.name;
        title.appendChild(code);
        if (exists) {
          const badge = document.createElement('span');
          badge.className = 'mcp-tool-badge';
          badge.textContent = 'already added';
          title.appendChild(badge);
        }
        main.appendChild(title);
        if (t.description) {
          const desc = document.createElement('div');
          desc.className = 'mcp-tool-desc';
          desc.textContent = t.description;
          main.appendChild(desc);
        }
        row.append(cb, main);
        mcpBody.appendChild(row);
      }
    }
    if (!mcpServers.length) {
      const empty = document.createElement('div');
      empty.className = 'modal-empty';
      empty.textContent = 'No MCP servers configured. Add them to mcp.json at the project root.';
      mcpBody.appendChild(empty);
    }
    mcpCount.textContent = shown ? `${shown} importable` : 'nothing to import';
    syncSelectAll();
  }

  function syncSelectAll() {
    const boxes = mcpVisibleBoxes();
    mcpSelectAll.disabled = boxes.length === 0;
    mcpSelectAll.checked = boxes.length > 0 && boxes.every((b) => b.checked);
  }

  function closeMcpModal() { mcpModal.classList.add('hidden'); }

  mcpFilter.addEventListener('input', renderMcpModal);
  mcpSelectAll.addEventListener('change', () => {
    for (const b of mcpVisibleBoxes()) b.checked = mcpSelectAll.checked;
  });
  document.getElementById('mcp-close').addEventListener('click', closeMcpModal);
  document.getElementById('mcp-cancel').addEventListener('click', closeMcpModal);
  mcpModal.addEventListener('mousedown', (e) => { if (e.target === mcpModal) closeMcpModal(); });
  window.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && !mcpModal.classList.contains('hidden')) closeMcpModal();
  });

  document.getElementById('btn-mcp-import').addEventListener('click', async (ev) => {
    const btn = ev.currentTarget;
    btn.disabled = true;
    const oldLabel = btn.textContent;
    btn.textContent = '…';
    try {
      const r = await fetch('/api/mcp/tools');
      const data = await r.json();
      if (!r.ok) throw new Error(data.error || r.statusText);
      mcpServers = data.servers || [];
      mcpFilter.value = '';
      renderMcpModal();
      mcpModal.classList.remove('hidden');
      mcpFilter.focus();
    } catch (e) {
      alert('Could not reach MCP servers: ' + e.message);
    } finally {
      btn.disabled = false;
      btn.textContent = oldLabel;
    }
  });

  document.getElementById('mcp-import').addEventListener('click', () => {
    const picked = [...mcpBody.querySelectorAll('.mcp-tool input:checked')];
    const byServer = new Map(mcpServers.map((s) => [s.name, s]));
    const have = new Set(doc.tools.map((t) => t.name));
    const toAdd = [];
    for (const cb of picked) {
      const name = cb.dataset.name;
      if (have.has(name)) continue;
      const t = (byServer.get(cb.dataset.server)?.tools || []).find((x) => x.name === name);
      if (!t) continue;
      have.add(name);
      toAdd.push({
        id: uid(),
        name: t.name,
        description: t.description || '',
        parameters: t.parameters || { type: 'object', properties: {}, required: [] },
      });
    }
    if (toAdd.length) {
      pushHistory();
      doc.tools.push(...toAdd);
      markDirty();
      renderToolList();
      render();
    }
    closeMcpModal();
  });

  document.getElementById('btn-tool-save').addEventListener('click', () => {
    const name = document.getElementById('tool-name').value.trim();
    if (!/^[a-zA-Z0-9_-]+$/.test(name)) {
      alert('Tool name must be non-empty and contain only letters, digits, _ or - (e.g. check_stock).');
      return;
    }
    if (doc.tools.some((t) => t.name === name && t.id !== editingToolId)) {
      alert(`A tool named "${name}" already exists.`);
      return;
    }
    let params;
    try {
      params = JSON.parse(document.getElementById('tool-params').value || '{}');
    } catch (e) {
      alert('Parameters is not valid JSON: ' + e.message);
      return;
    }
    pushHistory();
    const description = document.getElementById('tool-desc').value.trim();
    if (editingToolId) {
      const t = getTool(editingToolId);
      t.name = name;
      t.description = description;
      t.parameters = params;
    } else {
      doc.tools.push({ id: uid(), name, description, parameters: params });
    }
    closeToolEditor();
    markDirty();
    renderToolList();
    render();
  });

  function deleteTool(toolId) {
    const t = getTool(toolId);
    const used = toolUsageCount(toolId);
    if (!confirm(`Delete tool "${t.name}"${used ? ` (assigned to ${used} shape${used > 1 ? 's' : ''})` : ''}?`)) return;
    pushHistory();
    doc.tools = doc.tools.filter((x) => x.id !== toolId);
    for (const n of doc.nodes) if (n.tool_id === toolId) n.tool_id = null;
    if (editingToolId === toolId) closeToolEditor();
    markDirty();
    renderToolList();
    render();
  }

  // Assignment panel — only rebuilt when the selected node or tool set changes
  let assignPanelKey = '';
  function updateAssignPanel() {
    const n = selection?.kind === 'node' ? getNode(selection.id) : null;
    if (!n) {
      assignPanelKey = '';
      assignSectionEl.style.display = 'none';
      return;
    }
    const key = n.id + '|' + (n.tool_id || '') + '|' + doc.tools.map((t) => t.id + t.name).join(',');
    if (key === assignPanelKey) return;
    assignPanelKey = key;
    assignSectionEl.style.display = '';
    assignNodeNameEl.textContent = (n.type === 'diamond' ? '◇ ' : '▭ ') + (n.text || '(no text)');
    const none = document.createElement('option');
    none.value = '';
    none.textContent = '— none —';
    assignToolEl.replaceChildren(none, ...doc.tools.map((t) => {
      const o = document.createElement('option');
      o.value = t.id;
      o.textContent = t.name;
      return o;
    }));
    assignToolEl.value = n.tool_id || '';
  }

  assignToolEl.addEventListener('change', () => {
    if (selection?.kind !== 'node') return;
    const n = getNode(selection.id);
    if (!n) return;
    pushHistory();
    n.tool_id = assignToolEl.value || null;
    markDirty();
    renderToolList();
    render();
  });

  // ---------- Keyboard ----------
  window.addEventListener('keydown', (ev) => {
    if (editing || /^(INPUT|TEXTAREA|SELECT)$/.test(ev.target.tagName)) return;
    if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === 's') { ev.preventDefault(); save(); return; }
    if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === 'z') { ev.preventDefault(); undo(); return; }
    if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === 'y') { ev.preventDefault(); redo(); return; }
    if (ev.key === 'Delete' || ev.key === 'Backspace') { deleteSelection(); return; }
    if (ev.key === 'Escape') { selection = null; setTool('select'); render(); return; }
    const keys = { v: 'select', r: 'rect', d: 'diamond', c: 'connect' };
    if (keys[ev.key.toLowerCase()] && !ev.ctrlKey && !ev.metaKey) setTool(keys[ev.key.toLowerCase()]);
  });

  // ---------- Zoom ----------
  function zoomAt(clientX, clientY, factor) {
    const r = svg.getBoundingClientRect();
    const scale = Math.min(3, Math.max(0.2, view.scale * factor));
    const k = scale / view.scale;
    view.x = clientX - r.left - (clientX - r.left - view.x) * k;
    view.y = clientY - r.top - (clientY - r.top - view.y) * k;
    view.scale = scale;
    render();
  }

  svg.addEventListener('wheel', (ev) => {
    ev.preventDefault();
    if (editing) closeEditor(true);
    if (ev.ctrlKey || !ev.shiftKey) {
      zoomAt(ev.clientX, ev.clientY, ev.deltaY < 0 ? 1.12 : 1 / 1.12);
    } else {
      view.x -= ev.deltaY;
      render();
    }
  }, { passive: false });

  document.getElementById('zoom-in').addEventListener('click', () => {
    const r = svg.getBoundingClientRect();
    zoomAt(r.left + r.width / 2, r.top + r.height / 2, 1.2);
  });
  document.getElementById('zoom-out').addEventListener('click', () => {
    const r = svg.getBoundingClientRect();
    zoomAt(r.left + r.width / 2, r.top + r.height / 2, 1 / 1.2);
  });
  document.getElementById('zoom-fit').addEventListener('click', fitToContent);

  function fitToContent() {
    if (!doc.nodes.length) { view.x = 40; view.y = 20; view.scale = 1; render(); return; }
    const minX = Math.min(...doc.nodes.map((n) => n.x)) - 60;
    const minY = Math.min(...doc.nodes.map((n) => n.y)) - 60;
    const maxX = Math.max(...doc.nodes.map((n) => n.x + n.w)) + 60;
    const maxY = Math.max(...doc.nodes.map((n) => n.y + n.h)) + 60;
    const r = svg.getBoundingClientRect();
    view.scale = Math.min(2, Math.min(r.width / (maxX - minX), r.height / (maxY - minY)));
    view.x = (r.width - (maxX - minX) * view.scale) / 2 - minX * view.scale;
    view.y = (r.height - (maxY - minY) * view.scale) / 2 - minY * view.scale;
    render();
  }

  // ---------- Export ----------
  function toolsAsOpenAI() {
    return doc.tools.map((t) => ({
      type: 'function',
      function: {
        name: t.name,
        description: t.description,
        parameters: t.parameters
      }
    }));
  }

  // Enumerate every root→leaf walk through the graph. Any node with several
  // outgoing edges branches the path; edge labels become decision outcomes.
  function computePaths() {
    // A self-edge (node → itself) marks a loop node: it is not traversed,
    // it means the node's tool may be called several times in a row.
    const selfLoops = {};
    const outgoing = {};
    for (const e of doc.edges) {
      if (e.from_node === e.to_node) { selfLoops[e.from_node] = e; continue; }
      (outgoing[e.from_node] ??= []).push(e);
    }
    const hasIncoming = new Set(Object.values(outgoing).flat().map((e) => e.to_node));
    const starts = doc.nodes.filter((n) => !hasIncoming.has(n.id));

    const paths = [];
    const MAX_PATHS = 500;

    function walk(nodeId, usedEdges, steps) {
      if (paths.length >= MAX_PATHS) return;
      const n = getNode(nodeId);
      if (!n) return;
      const tool = n.tool_id && getTool(n.tool_id);
      const step = { node: n.text, type: n.type === 'diamond' ? 'decision' : 'action' };
      if (tool) step.tool = tool.name;
      const loop = selfLoops[n.id];
      if (loop) {
        step.loop = true;
        if (loop.label) step.loop_condition = loop.label;
      }
      const outs = (outgoing[n.id] || []).filter((e) => !usedEdges.has(e.id));
      if (!outs.length) {
        paths.push([...steps, step]);
        return;
      }
      for (const e of outs) {
        const branchStep = e.label ? { ...step, outcome: e.label } : step;
        walk(e.to_node, new Set([...usedEdges, e.id]), [...steps, branchStep]);
      }
    }

    for (const s of starts) walk(s.id, new Set(), []);

    return {
      flowchart: doc.name,
      exported_at: new Date().toISOString(),
      notes: 'Steps with "loop": true may repeat. In tool_sequence_pattern a trailing + means that tool may be called one or more times in a row; all other tools must be called exactly once, in order.',
      paths: paths.map((steps, i) => ({
        id: i + 1,
        steps,
        tool_sequence: steps.filter((s) => s.tool).map((s) => s.tool),
        tool_sequence_pattern: steps.filter((s) => s.tool).map((s) => s.tool + (s.loop ? '+' : ''))
      }))
    };
  }

  // Render the diagram (content bounds only, no UI chrome) to a PNG data URL.
  function buildScreenshot() {
    return new Promise((resolve, reject) => {
      const M = 50;
      const minX = Math.min(...doc.nodes.map((n) => n.x)) - M;
      const minY = Math.min(...doc.nodes.map((n) => n.y)) - M;
      const w = Math.max(...doc.nodes.map((n) => n.x + n.w)) + M - minX;
      const h = Math.max(...doc.nodes.map((n) => n.y + n.h)) + M - minY;

      const clone = svg.cloneNode(true);
      // CSS classes won't apply to a detached serialized SVG — inline the
      // computed styles (source and clone have identical element order)
      const src = svg.querySelectorAll('*');
      const dst = clone.querySelectorAll('*');
      const props = ['fill', 'stroke', 'stroke-width', 'stroke-linejoin', 'stroke-linecap',
        'stroke-dasharray', 'font-size', 'font-family', 'font-weight', 'opacity'];
      for (let i = 0; i < src.length; i++) {
        const cs = getComputedStyle(src[i]);
        for (const p of props) dst[i].style.setProperty(p, cs.getPropertyValue(p));
      }
      clone.querySelector('#bg').remove();
      clone.querySelector('#overlay-layer').replaceChildren();
      clone.querySelector('#viewport').removeAttribute('transform');
      const white = document.createElementNS(SVG_NS, 'rect');
      white.setAttribute('x', minX); white.setAttribute('y', minY);
      white.setAttribute('width', w); white.setAttribute('height', h);
      white.style.fill = '#ffffff';
      clone.insertBefore(white, clone.querySelector('#viewport'));
      clone.setAttribute('viewBox', `${minX} ${minY} ${w} ${h}`);
      clone.setAttribute('width', w);
      clone.setAttribute('height', h);

      const svgUrl = URL.createObjectURL(
        new Blob([new XMLSerializer().serializeToString(clone)], { type: 'image/svg+xml;charset=utf-8' })
      );
      const img = new Image();
      img.onload = () => {
        const scale = 2; // 2x for crisp text in LLM input
        const canvas = document.createElement('canvas');
        canvas.width = Math.round(w * scale);
        canvas.height = Math.round(h * scale);
        const ctx = canvas.getContext('2d');
        ctx.fillStyle = '#ffffff';
        ctx.fillRect(0, 0, canvas.width, canvas.height);
        ctx.drawImage(img, 0, 0, canvas.width, canvas.height);
        URL.revokeObjectURL(svgUrl);
        resolve(canvas.toDataURL('image/png'));
      };
      img.onerror = () => { URL.revokeObjectURL(svgUrl); reject(new Error('SVG rasterization failed')); };
      img.src = svgUrl;
    });
  }

  async function exportChart() {
    if (!doc.nodes.length) {
      alert('Nothing to export — the flowchart is empty.');
      return;
    }
    try {
      statusEl.textContent = 'Exporting…';
      statusEl.className = 'status';
      await save();
      selection = null;
      hoveredNodeId = null;
      fitToContent();
      const image = await buildScreenshot();
      const res = await api(`/api/flowcharts/${doc.id}/export`, {
        method: 'POST',
        body: JSON.stringify({ image, tools: toolsAsOpenAI(), paths: computePaths() })
      });
      markSaved();
      if (new URLSearchParams(location.search).has('export')) {
        console.log('EXPORTED: ' + res.dir);
      } else {
        alert('Exported to:\n' + res.dir + '\n\nscreenshot.png · tools.json · paths.json');
      }
    } catch (err) {
      statusEl.textContent = 'Export failed: ' + err.message;
      statusEl.className = 'status dirty';
    }
  }

  document.getElementById('btn-export').addEventListener('click', exportChart);

  // ---------- Persistence ----------
  async function api(path, opts) {
    const res = await fetch(path, {
      headers: { 'Content-Type': 'application/json' },
      ...opts
    });
    if (!res.ok) {
      const body = await res.json().catch(() => ({}));
      throw new Error(body.error || res.statusText);
    }
    return res.json();
  }

  async function refreshChartList() {
    const charts = await api('/api/flowcharts');
    chartSelectEl.replaceChildren(...charts.map((c) => {
      const o = document.createElement('option');
      o.value = c.id;
      o.textContent = c.name;
      return o;
    }));
    if (doc.id) chartSelectEl.value = doc.id;
    return charts;
  }

  async function loadChart(id) {
    const data = await api('/api/flowcharts/' + id);
    doc.id = data.id;
    doc.name = data.name;
    doc.nodes = data.nodes;
    doc.edges = data.edges;
    doc.tools = data.tools || [];
    doc.nodes.forEach(autoSizeNode);
    chartNameEl.value = doc.name;
    chartSelectEl.value = doc.id;
    selection = null;
    undoStack.length = 0;
    redoStack.length = 0;
    markSaved();
    renderToolList();
    fitToContent();
  }

  async function save() {
    doc.name = chartNameEl.value.trim() || 'Untitled';
    const body = JSON.stringify({ name: doc.name, nodes: doc.nodes, edges: doc.edges, tools: doc.tools });
    try {
      if (doc.id) {
        await api('/api/flowcharts/' + doc.id, { method: 'PUT', body });
      } else {
        const created = await api('/api/flowcharts', { method: 'POST', body });
        doc.id = created.id;
      }
      markSaved();
      refreshChartList();
    } catch (err) {
      statusEl.textContent = 'Save failed: ' + err.message;
      statusEl.className = 'status dirty';
    }
  }

  document.getElementById('btn-save').addEventListener('click', save);

  document.getElementById('btn-new').addEventListener('click', () => {
    if (dirty && !confirm('Discard unsaved changes?')) return;
    doc.id = null;
    doc.name = 'Untitled';
    doc.nodes = [];
    doc.edges = [];
    doc.tools = [];
    renderToolList();
    chartNameEl.value = doc.name;
    selection = null;
    undoStack.length = 0;
    redoStack.length = 0;
    view.x = 40; view.y = 20; view.scale = 1;
    markDirty();
    render();
  });

  document.getElementById('btn-delete').addEventListener('click', async () => {
    if (!doc.id) return;
    if (!confirm(`Delete "${doc.name}"? This cannot be undone.`)) return;
    await api('/api/flowcharts/' + doc.id, { method: 'DELETE' });
    const charts = await refreshChartList();
    if (charts.length) {
      await loadChart(charts[0].id);
    } else {
      document.getElementById('btn-new').click();
    }
  });

  chartSelectEl.addEventListener('change', async () => {
    if (dirty && !confirm('Discard unsaved changes?')) {
      chartSelectEl.value = doc.id ?? '';
      return;
    }
    await loadChart(chartSelectEl.value);
  });

  chartNameEl.addEventListener('input', markDirty);

  window.addEventListener('resize', render);
  window.addEventListener('beforeunload', (ev) => {
    if (dirty) ev.preventDefault();
  });

  // ---------- Boot ----------
  // Query params for automation: ?chart=<id> opens a specific chart,
  // ?export=1 runs Export immediately after loading (used headlessly).
  (async () => {
    renderToolList();
    const q = new URLSearchParams(location.search);
    try {
      const charts = await refreshChartList();
      if (q.get('chart')) await loadChart(q.get('chart'));
      else if (charts.length) await loadChart(charts[0].id);
      else render();
      if (q.has('export') && doc.nodes.length) await exportChart();
    } catch (err) {
      statusEl.textContent = 'Failed to load: ' + err.message;
      render();
    }
  })();
})();
