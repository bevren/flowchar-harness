const sqlite3 = require('sqlite3').verbose();
const path = require('path');

const db = new sqlite3.Database(path.join(__dirname, 'flowcharts.db'));

const SCHEMA = `
CREATE TABLE IF NOT EXISTS flowcharts (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  name       TEXT NOT NULL DEFAULT 'Untitled',
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS nodes (
  id           TEXT NOT NULL,
  flowchart_id INTEGER NOT NULL REFERENCES flowcharts(id) ON DELETE CASCADE,
  type         TEXT NOT NULL DEFAULT 'rect',
  x            REAL NOT NULL,
  y            REAL NOT NULL,
  w            REAL NOT NULL,
  h            REAL NOT NULL,
  text         TEXT NOT NULL DEFAULT '',
  color        TEXT NOT NULL DEFAULT '#A9A3F0',
  font_size    REAL NOT NULL DEFAULT 14,
  tool_id      TEXT,
  PRIMARY KEY (id, flowchart_id)
);

CREATE TABLE IF NOT EXISTS tools (
  id           TEXT NOT NULL,
  flowchart_id INTEGER NOT NULL REFERENCES flowcharts(id) ON DELETE CASCADE,
  name         TEXT NOT NULL,
  description  TEXT NOT NULL DEFAULT '',
  parameters   TEXT NOT NULL DEFAULT '{}',
  outcomes     TEXT,
  PRIMARY KEY (id, flowchart_id)
);

CREATE TABLE IF NOT EXISTS edges (
  id           TEXT NOT NULL,
  flowchart_id INTEGER NOT NULL REFERENCES flowcharts(id) ON DELETE CASCADE,
  from_node    TEXT NOT NULL,
  to_node      TEXT NOT NULL,
  from_side    TEXT NOT NULL DEFAULT 'bottom',
  to_side      TEXT NOT NULL DEFAULT 'top',
  label        TEXT NOT NULL DEFAULT '',
  font_size    REAL NOT NULL DEFAULT 12,
  PRIMARY KEY (id, flowchart_id)
);
`;

// Example diagram: the classic order-processing flow.
const SEED = {
  name: 'Order processing',
  nodes: [
    { id: 'order',      type: 'rect',    x: 80,  y: 90,  w: 130, h: 52, text: 'Order',               color: '#FFD644' },
    { id: 'receive_o',  type: 'rect',    x: 80,  y: 210, w: 130, h: 52, text: 'Receive order',       color: '#A9A3F0' },
    { id: 'check_st',   type: 'rect',    x: 80,  y: 330, w: 130, h: 52, text: 'Check stock',         color: '#A9A3F0' },
    { id: 'in_stock',   type: 'diamond', x: 260, y: 312, w: 130, h: 90, text: 'In stock?',           color: '#57AEF0' },
    { id: 'cancel',     type: 'rect',    x: 430, y: 202, w: 130, h: 52, text: 'Cancel order',        color: '#A9A3F0' },
    { id: 'check_cc',   type: 'rect',    x: 250, y: 492, w: 130, h: 56, text: 'Check credit card',   color: '#A9A3F0' },
    { id: 'card_valid', type: 'diamond', x: 430, y: 475, w: 130, h: 90, text: 'Card valid?',         color: '#57AEF0' },
    { id: 'process_cc', type: 'rect',    x: 610, y: 492, w: 130, h: 56, text: 'Process credit card', color: '#A9A3F0' },
    { id: 'deliver',    type: 'rect',    x: 610, y: 342, w: 130, h: 52, text: 'Deliver',             color: '#A9A3F0' },
    { id: 'receive',    type: 'rect',    x: 610, y: 140, w: 130, h: 52, text: 'Receive',             color: '#FFD644' }
  ],
  edges: [
    { id: 'e1',  from_node: 'order',      to_node: 'receive_o',  from_side: 'bottom', to_side: 'top',    label: '' },
    { id: 'e2',  from_node: 'receive_o',  to_node: 'check_st',   from_side: 'bottom', to_side: 'top',    label: '' },
    { id: 'e3',  from_node: 'check_st',   to_node: 'in_stock',   from_side: 'right',  to_side: 'left',   label: '' },
    { id: 'e4',  from_node: 'in_stock',   to_node: 'cancel',     from_side: 'top',    to_side: 'left',   label: 'Out of stock' },
    { id: 'e5',  from_node: 'in_stock',   to_node: 'check_cc',   from_side: 'bottom', to_side: 'top',    label: 'In stock' },
    { id: 'e6',  from_node: 'check_cc',   to_node: 'card_valid', from_side: 'right',  to_side: 'left',   label: '' },
    { id: 'e7',  from_node: 'card_valid', to_node: 'process_cc', from_side: 'right',  to_side: 'left',   label: 'Valid' },
    { id: 'e8',  from_node: 'card_valid', to_node: 'cancel',     from_side: 'top',    to_side: 'bottom', label: 'Invalid' },
    { id: 'e9',  from_node: 'process_cc', to_node: 'deliver',    from_side: 'top',    to_side: 'bottom', label: '' },
    { id: 'e10', from_node: 'deliver',    to_node: 'receive',    from_side: 'top',    to_side: 'bottom', label: '' }
  ]
};

function insertContent(flowchartId, nodes, edges, tools, cb) {
  const nodeStmt = db.prepare(
    'INSERT INTO nodes (id, flowchart_id, type, x, y, w, h, text, color, font_size, tool_id) VALUES (?,?,?,?,?,?,?,?,?,?,?)'
  );
  for (const n of nodes) {
    nodeStmt.run(n.id, flowchartId, n.type, n.x, n.y, n.w, n.h, n.text, n.color, n.font_size || 14, n.tool_id || null);
  }
  nodeStmt.finalize();

  const toolStmt = db.prepare(
    'INSERT INTO tools (id, flowchart_id, name, description, parameters, outcomes) VALUES (?,?,?,?,?,?)'
  );
  for (const t of tools || []) {
    const params = typeof t.parameters === 'string' ? t.parameters : JSON.stringify(t.parameters || {});
    // outcomes: the branch labels a decision-feeding tool may return (null when it feeds no decision)
    const outcomes = t.outcomes && t.outcomes.length ? JSON.stringify(t.outcomes) : null;
    toolStmt.run(t.id, flowchartId, t.name, t.description || '', params, outcomes);
  }
  toolStmt.finalize();

  const edgeStmt = db.prepare(
    'INSERT INTO edges (id, flowchart_id, from_node, to_node, from_side, to_side, label, font_size) VALUES (?,?,?,?,?,?,?,?)'
  );
  for (const e of edges) {
    edgeStmt.run(e.id, flowchartId, e.from_node, e.to_node, e.from_side, e.to_side, e.label, e.font_size || 12);
  }
  edgeStmt.finalize(cb);
}

function init(done) {
  db.serialize(() => {
    db.run('PRAGMA foreign_keys = ON');
    db.exec(SCHEMA, (err) => {
      if (err) return done(err);
      // migrations for databases created before font_size existed (errors
      // mean the column is already there and are safe to ignore)
      db.run('ALTER TABLE nodes ADD COLUMN font_size REAL NOT NULL DEFAULT 14', () => {});
      db.run('ALTER TABLE edges ADD COLUMN font_size REAL NOT NULL DEFAULT 12', () => {});
      db.run('ALTER TABLE nodes ADD COLUMN tool_id TEXT', () => {});
      db.run('ALTER TABLE tools ADD COLUMN outcomes TEXT', () => {});
      db.get('SELECT COUNT(*) AS n FROM flowcharts', (err, row) => {
        if (err) return done(err);
        if (row.n > 0) return done(null);
        db.run('INSERT INTO flowcharts (name) VALUES (?)', [SEED.name], function (err) {
          if (err) return done(err);
          insertContent(this.lastID, SEED.nodes, SEED.edges, [], done);
        });
      });
    });
  });
}

module.exports = { db, init, insertContent };
