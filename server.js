const express = require('express');
const path = require('path');
const fs = require('fs');
const { db, init, insertContent } = require('./db');
const { listAllTools } = require('./mcp');

const app = express();
const PORT = process.env.PORT || 3000;

app.use(express.json({ limit: '30mb' }));
app.use(express.static(path.join(__dirname, 'public')));

// List all flowcharts (metadata only)
app.get('/api/flowcharts', (req, res) => {
  db.all('SELECT id, name, updated_at FROM flowcharts ORDER BY updated_at DESC', (err, rows) => {
    if (err) return res.status(500).json({ error: err.message });
    res.json(rows);
  });
});

// Get one flowchart with its nodes and edges
app.get('/api/flowcharts/:id', (req, res) => {
  const id = req.params.id;
  db.get('SELECT id, name, updated_at FROM flowcharts WHERE id = ?', [id], (err, chart) => {
    if (err) return res.status(500).json({ error: err.message });
    if (!chart) return res.status(404).json({ error: 'Flowchart not found' });
    db.all('SELECT id, type, x, y, w, h, text, color, font_size, tool_id FROM nodes WHERE flowchart_id = ?', [id], (err, nodes) => {
      if (err) return res.status(500).json({ error: err.message });
      db.all(
        'SELECT id, from_node, to_node, from_side, to_side, label, font_size FROM edges WHERE flowchart_id = ?',
        [id],
        (err, edges) => {
          if (err) return res.status(500).json({ error: err.message });
          db.all('SELECT id, name, description, parameters, outcomes FROM tools WHERE flowchart_id = ?', [id], (err, tools) => {
            if (err) return res.status(500).json({ error: err.message });
            for (const t of tools) {
              try { t.parameters = JSON.parse(t.parameters); } catch { t.parameters = {}; }
              try { t.outcomes = t.outcomes ? JSON.parse(t.outcomes) : null; } catch { t.outcomes = null; }
            }
            res.json({ ...chart, nodes, edges, tools });
          });
        }
      );
    });
  });
});

// Create a flowchart (optionally with content)
app.post('/api/flowcharts', (req, res) => {
  const { name = 'Untitled', nodes = [], edges = [], tools = [] } = req.body || {};
  db.run('INSERT INTO flowcharts (name) VALUES (?)', [name], function (err) {
    if (err) return res.status(500).json({ error: err.message });
    const id = this.lastID;
    insertContent(id, nodes, edges, tools, (err) => {
      if (err) return res.status(500).json({ error: err.message });
      res.status(201).json({ id, name });
    });
  });
});

// Save (replace) a flowchart's name and content
app.put('/api/flowcharts/:id', (req, res) => {
  const id = req.params.id;
  const { name = 'Untitled', nodes = [], edges = [], tools = [] } = req.body || {};
  db.get('SELECT id FROM flowcharts WHERE id = ?', [id], (err, row) => {
    if (err) return res.status(500).json({ error: err.message });
    if (!row) return res.status(404).json({ error: 'Flowchart not found' });
    db.serialize(() => {
      db.run('BEGIN TRANSACTION');
      db.run("UPDATE flowcharts SET name = ?, updated_at = datetime('now') WHERE id = ?", [name, id]);
      db.run('DELETE FROM nodes WHERE flowchart_id = ?', [id]);
      db.run('DELETE FROM edges WHERE flowchart_id = ?', [id]);
      db.run('DELETE FROM tools WHERE flowchart_id = ?', [id]);
      insertContent(id, nodes, edges, tools, (err) => {
        if (err) {
          db.run('ROLLBACK');
          return res.status(500).json({ error: err.message });
        }
        db.run('COMMIT', (err) => {
          if (err) return res.status(500).json({ error: err.message });
          res.json({ ok: true, id: Number(id), name });
        });
      });
    });
  });
});

// Export a flowchart: write screenshot.png, tools.json and paths.json to disk
app.post('/api/flowcharts/:id/export', (req, res) => {
  const { image, tools = [], paths: toolPaths = {} } = req.body || {};
  if (!image || !image.startsWith('data:image/png;base64,')) {
    return res.status(400).json({ error: 'image must be a PNG data URL' });
  }
  db.get('SELECT name FROM flowcharts WHERE id = ?', [req.params.id], (err, chart) => {
    if (err) return res.status(500).json({ error: err.message });
    if (!chart) return res.status(404).json({ error: 'Flowchart not found' });
    const safeName = chart.name.replace(/[^a-z0-9-_]+/gi, '_').slice(0, 40) || 'flowchart';
    const stamp = new Date().toISOString().replace(/[:.]/g, '-').slice(0, 19);
    const dir = path.join(__dirname, 'exports', `${safeName}_${stamp}`);
    try {
      fs.mkdirSync(dir, { recursive: true });
      fs.writeFileSync(path.join(dir, 'screenshot.png'), Buffer.from(image.split(',')[1], 'base64'));
      fs.writeFileSync(path.join(dir, 'tools.json'), JSON.stringify(tools, null, 2));
      fs.writeFileSync(path.join(dir, 'paths.json'), JSON.stringify(toolPaths, null, 2));
    } catch (e) {
      return res.status(500).json({ error: e.message });
    }
    res.json({ ok: true, dir });
  });
});

// List tools exposed by the MCP servers configured in mcp.json
app.get('/api/mcp/tools', async (req, res) => {
  try {
    const result = await listAllTools();
    if (!result.configured) {
      return res.status(404).json({ error: 'No mcp.json found at the project root.' });
    }
    res.json(result);
  } catch (e) {
    res.status(500).json({ error: e.message });
  }
});

// Delete a flowchart
app.delete('/api/flowcharts/:id', (req, res) => {
  db.run('DELETE FROM flowcharts WHERE id = ?', [req.params.id], function (err) {
    if (err) return res.status(500).json({ error: err.message });
    if (this.changes === 0) return res.status(404).json({ error: 'Flowchart not found' });
    res.json({ ok: true });
  });
});

init((err) => {
  if (err) {
    console.error('Failed to initialise database:', err);
    process.exit(1);
  }
  app.listen(PORT, () => {
    console.log(`Flowchart maker running at http://localhost:${PORT}`);
  });
});
