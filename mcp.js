// Minimal MCP client for the app server: reads mcp.json at the repo root,
// connects to each server (stdio subprocess or streamable HTTP), and returns
// their tool definitions so the frontend can import them into a chart.
const fs = require('fs');
const path = require('path');
const { spawn } = require('child_process');
const readline = require('readline');

const PROTOCOL_VERSION = '2025-03-26';
const CONFIG_PATH = path.join(__dirname, 'mcp.json');

function loadConfig() {
  if (!fs.existsSync(CONFIG_PATH)) return null;
  return JSON.parse(fs.readFileSync(CONFIG_PATH, 'utf-8'));
}

// stdio transport: newline-delimited JSON-RPC on the child's stdin/stdout
function stdioListTools(spec, timeoutMs) {
  return new Promise((resolve, reject) => {
    const child = spawn(spec.command, spec.args || [], {
      cwd: __dirname,
      env: { ...process.env, ...(spec.env || {}) },
      stdio: ['pipe', 'pipe', 'ignore'],
    });
    const rl = readline.createInterface({ input: child.stdout });
    const pending = new Map();
    let nextId = 1;
    let done = false;
    const finish = (err, tools) => {
      if (done) return;
      done = true;
      clearTimeout(timer);
      rl.close();
      child.kill();
      err ? reject(err) : resolve(tools);
    };
    const timer = setTimeout(() => finish(new Error(`timed out after ${timeoutMs}ms`)), timeoutMs);
    child.on('error', (e) => finish(e));
    child.on('exit', () => finish(new Error('server process exited before responding')));

    const send = (msg) => child.stdin.write(JSON.stringify(msg) + '\n');
    const request = (method, params) => new Promise((res, rej) => {
      const id = nextId++;
      pending.set(id, { res, rej });
      send({ jsonrpc: '2.0', id, method, params });
    });
    rl.on('line', (line) => {
      let msg;
      try { msg = JSON.parse(line); } catch { return; }
      const p = msg.id != null && pending.get(msg.id);
      if (!p) return;
      pending.delete(msg.id);
      msg.error ? p.rej(new Error(msg.error.message || 'MCP error')) : p.res(msg.result || {});
    });

    (async () => {
      await request('initialize', {
        protocolVersion: PROTOCOL_VERSION,
        capabilities: {},
        clientInfo: { name: 'flowchart-maker', version: '1.0' },
      });
      send({ jsonrpc: '2.0', method: 'notifications/initialized' });
      const tools = [];
      let cursor;
      do {
        const r = await request('tools/list', cursor ? { cursor } : {});
        tools.push(...(r.tools || []));
        cursor = r.nextCursor;
      } while (cursor);
      finish(null, tools);
    })().catch((e) => finish(e));
  });
}

// streamable-HTTP transport: JSON-RPC POSTed to one endpoint
async function httpListTools(spec, timeoutMs) {
  let sessionId = null;
  let nextId = 1;
  const post = async (msg) => {
    const r = await fetch(spec.url, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        Accept: 'application/json, text/event-stream',
        ...(sessionId ? { 'Mcp-Session-Id': sessionId } : {}),
      },
      body: JSON.stringify(msg),
      signal: AbortSignal.timeout(timeoutMs),
    });
    sessionId = r.headers.get('mcp-session-id') || sessionId;
    const text = await r.text();
    if (!text.trim()) return null;
    const ctype = (r.headers.get('content-type') || '').toLowerCase();
    if (ctype.includes('text/event-stream')) {
      for (const line of text.split('\n')) {
        if (!line.startsWith('data:')) continue;
        try {
          const m = JSON.parse(line.slice(5).trim());
          if (m.id === msg.id) return m;
        } catch { /* skip non-JSON events */ }
      }
      return null;
    }
    return JSON.parse(text);
  };
  const request = async (method, params) => {
    const got = await post({ jsonrpc: '2.0', id: nextId++, method, params });
    if (!got) throw new Error(`empty response to ${method}`);
    if (got.error) throw new Error(got.error.message || 'MCP error');
    return got.result || {};
  };
  await request('initialize', {
    protocolVersion: PROTOCOL_VERSION,
    capabilities: {},
    clientInfo: { name: 'flowchart-maker', version: '1.0' },
  });
  await post({ jsonrpc: '2.0', method: 'notifications/initialized' });
  const tools = [];
  let cursor;
  do {
    const r = await request('tools/list', cursor ? { cursor } : {});
    tools.push(...(r.tools || []));
    cursor = r.nextCursor;
  } while (cursor);
  return tools;
}

// All servers' tools, one entry per server; failures are per-server, not fatal.
async function listAllTools(timeoutMs = 10000) {
  const cfg = loadConfig();
  if (!cfg) return { configured: false, servers: [] };
  const entries = Object.entries(cfg.mcpServers || {});
  const servers = await Promise.all(entries.map(async ([name, spec]) => {
    try {
      const raw = spec.url ? await httpListTools(spec, timeoutMs) : await stdioListTools(spec, timeoutMs);
      return {
        name,
        tools: raw.map((t) => ({
          name: t.name,
          description: t.description || '',
          parameters: t.inputSchema || { type: 'object', properties: {}, required: [] },
        })),
      };
    } catch (e) {
      return { name, error: e.message, tools: [] };
    }
  }));
  return { configured: true, servers };
}

module.exports = { listAllTools };
