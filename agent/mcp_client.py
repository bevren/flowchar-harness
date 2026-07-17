"""Minimal MCP (Model Context Protocol) client — stdlib only.

Reads an mcp.json config ({"mcpServers": {name: {command, args, env} | {url}}}),
connects to each server (stdio subprocess, or streamable HTTP when the spec has
a "url"), lists its tools, and exposes them in OpenAI function-calling format so
the agent loop can inject them into an episode's toolset and dispatch the
model's calls back to the owning server.

If two servers expose the same tool name, the later one is exposed as
"<server>__<tool>"; routing maps the exposed name back to the real one.

    python agent/mcp_client.py                          # list tools from ./mcp.json
    python agent/mcp_client.py --call get_current_time --args "{}"
"""
import argparse
import json
import os
import queue
import subprocess
import threading
import urllib.request
from pathlib import Path

PROTOCOL_VERSION = '2025-03-26'


class MCPError(Exception):
    pass


class _StdioTransport:
    """Newline-delimited JSON-RPC over a child process's stdin/stdout."""

    def __init__(self, command, args, env=None, cwd=None):
        full_env = dict(os.environ)
        full_env.update(env or {})
        self.proc = subprocess.Popen(
            [command] + list(args or []),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            cwd=cwd, env=full_env, text=True, encoding='utf-8',
        )
        self._q = queue.Queue()
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self):
        for line in self.proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                self._q.put(json.loads(line))
            except json.JSONDecodeError:
                pass
        self._q.put(None)  # EOF marker

    def send(self, msg):
        if self.proc.poll() is not None:
            raise MCPError('server process exited')
        self.proc.stdin.write(json.dumps(msg) + '\n')
        self.proc.stdin.flush()

    def request(self, msg, timeout):
        self.send(msg)
        while True:
            try:
                got = self._q.get(timeout=timeout)
            except queue.Empty:
                raise MCPError(f"no response to '{msg['method']}' within {timeout}s")
            if got is None:
                raise MCPError('server closed the connection')
            if got.get('id') == msg['id'] and 'method' not in got:
                return got
            # a request from the server: we support none, decline politely
            if got.get('method') and got.get('id') is not None:
                self.send({'jsonrpc': '2.0', 'id': got['id'],
                           'error': {'code': -32601, 'message': 'method not supported by client'}})
            # notifications and unrelated messages are skipped

    def notify(self, msg):
        self.send(msg)

    def close(self):
        try:
            self.proc.terminate()
            self.proc.wait(timeout=3)
        except Exception:
            pass


class _HttpTransport:
    """Streamable-HTTP transport: JSON-RPC POSTed to one endpoint. Handles both
    plain JSON responses and single-response SSE bodies."""

    def __init__(self, url, timeout=15):
        self.url = url
        self.timeout = timeout
        self.session_id = None

    def _post(self, msg):
        headers = {'Content-Type': 'application/json',
                   'Accept': 'application/json, text/event-stream'}
        if self.session_id:
            headers['Mcp-Session-Id'] = self.session_id
        req = urllib.request.Request(self.url, data=json.dumps(msg).encode('utf-8'), headers=headers)
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            sid = r.headers.get('mcp-session-id')
            if sid:
                self.session_id = sid
            ctype = (r.headers.get('content-type') or '').lower()
            body = r.read().decode('utf-8', 'replace')
        if not body.strip():
            return None
        if 'text/event-stream' in ctype:
            want = msg.get('id')
            for line in body.splitlines():
                if line.startswith('data:'):
                    try:
                        m = json.loads(line[5:].strip())
                    except json.JSONDecodeError:
                        continue
                    if m.get('id') == want:
                        return m
            raise MCPError('no matching response in SSE stream')
        return json.loads(body)

    def request(self, msg, timeout=None):
        got = self._post(msg)
        if got is None:
            raise MCPError(f"empty response to '{msg['method']}'")
        return got

    def notify(self, msg):
        try:
            self._post(msg)
        except Exception:
            pass  # notifications are fire-and-forget

    def close(self):
        pass


class MCPServer:
    """One configured MCP server: handshake, tools/list, tools/call.

    Requests are serialized with a lock: one transport carries all traffic for
    this server, so concurrent callers (the orchestrator runs episodes in
    parallel) must not interleave request/response pairs on it."""

    def __init__(self, name, spec, cwd=None, timeout=15):
        self.name = name
        self.timeout = timeout
        self._id = 0
        self._lock = threading.Lock()
        if spec.get('url'):
            self.transport = _HttpTransport(spec['url'], timeout=timeout)
        elif spec.get('command'):
            self.transport = _StdioTransport(spec['command'], spec.get('args'),
                                             env=spec.get('env'), cwd=cwd)
        else:
            raise MCPError(f"server '{name}' needs either 'command' or 'url' in mcp.json")

    def _request(self, method, params):
        with self._lock:
            self._id += 1
            got = self.transport.request(
                {'jsonrpc': '2.0', 'id': self._id, 'method': method, 'params': params},
                self.timeout)
        if got.get('error'):
            raise MCPError(got['error'].get('message') or str(got['error']))
        return got.get('result') or {}

    def connect(self):
        info = self._request('initialize', {
            'protocolVersion': PROTOCOL_VERSION,
            'capabilities': {},
            'clientInfo': {'name': 'flowchart-agent', 'version': '1.0'},
        })
        self.transport.notify({'jsonrpc': '2.0', 'method': 'notifications/initialized'})
        return info

    def list_tools(self):
        tools, cursor = [], None
        while True:
            res = self._request('tools/list', {'cursor': cursor} if cursor else {})
            tools.extend(res.get('tools') or [])
            cursor = res.get('nextCursor')
            if not cursor:
                return tools

    def call_tool(self, name, arguments):
        res = self._request('tools/call', {'name': name, 'arguments': arguments or {}})
        text = '\n'.join(c.get('text', '') for c in (res.get('content') or [])
                         if c.get('type') == 'text').strip()
        if res.get('isError'):
            return {'status': 'error', 'error': text or 'tool call failed'}
        structured = res.get('structuredContent')
        if isinstance(structured, dict):
            return structured
        try:
            parsed = json.loads(text)
        except (json.JSONDecodeError, TypeError):
            parsed = None
        if isinstance(parsed, dict):
            return parsed
        return {'status': 'ok', 'content': parsed if parsed is not None else text}

    def close(self):
        self.transport.close()


class MCPManager:
    """Connects every server in the config, merges their tools under collision-
    safe exposed names, and routes calls back to the owning server."""

    def __init__(self, config_path, cwd=None, timeout=15):
        config_path = Path(config_path)
        if not config_path.exists():
            raise MCPError(f'MCP config not found: {config_path}')
        cfg = json.loads(config_path.read_text(encoding='utf-8'))
        self.servers = {}   # name -> MCPServer
        self.errors = {}    # name -> failure message
        self._route = {}    # exposed tool name -> (server name, real tool name)
        self._tools = []    # exposed tools, OpenAI function-calling format
        for name, spec in (cfg.get('mcpServers') or {}).items():
            try:
                srv = MCPServer(name, spec, cwd=cwd, timeout=timeout)
                srv.connect()
                listed = srv.list_tools()
            except Exception as e:
                self.errors[name] = str(e)
                continue
            self.servers[name] = srv
            for t in listed:
                exposed = t['name']
                if exposed in self._route:
                    exposed = f"{name}__{t['name']}"
                if exposed in self._route:
                    continue
                self._route[exposed] = (name, t['name'])
                self._tools.append({'type': 'function', 'function': {
                    'name': exposed,
                    'description': t.get('description', ''),
                    'parameters': t.get('inputSchema') or {'type': 'object', 'properties': {}},
                }})

    def openai_tools(self):
        return list(self._tools)

    def exposed_names(self):
        return set(self._route)

    def owns(self, name):
        return name in self._route

    def call(self, name, args):
        if name not in self._route:
            return {'status': 'error', 'error': f'unknown MCP tool {name!r}'}
        server_name, real = self._route[name]
        try:
            return self.servers[server_name].call_tool(real, args or {})
        except Exception as e:
            return {'status': 'error', 'error': f'MCP call failed: {e}'}

    def describe(self):
        lines = []
        for name, srv in self.servers.items():
            owned = sorted(e for e, (s, _) in self._route.items() if s == name)
            lines.append(f'{name}: {", ".join(owned) or "(no tools)"}')
        for name, err in self.errors.items():
            lines.append(f'{name}: FAILED — {err}')
        return '\n'.join(lines)

    def close(self):
        for srv in self.servers.values():
            srv.close()


def merge_tools(base_tools, manager):
    """Split the manager's tools against a workflow's toolset.

    Returns (extra_tools, aux_names): MCP tools whose names are NOT in the
    workflow get injected as auxiliary tools (exempt from path verification);
    ones that ARE in the workflow need no injection — the MCP server simply
    becomes their live implementation."""
    have = {t['function']['name'] for t in base_tools}
    extra = [t for t in manager.openai_tools() if t['function']['name'] not in have]
    return extra, {t['function']['name'] for t in extra}


def sync_registry(registry, config_path, cwd=None, only=None):
    """Connect the MCP servers in config_path, import their tools into the
    shared ToolRegistry as implemented 'mcp' entries, and disconnect. `only`
    (a set of names) limits the import to those tools.
    Returns (added, updated, conflicts, server_errors)."""
    mgr = MCPManager(config_path, cwd=cwd)
    try:
        added, updated, conflicts = registry.sync_mcp(mgr, only=only)
        if added or updated:
            registry.save()
        errors = dict(mgr.errors)
    finally:
        mgr.close()
    return added, updated, conflicts, errors


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--config', default=None, help='mcp.json path (default: repo root mcp.json)')
    ap.add_argument('--call', help='call this tool once and print the result')
    ap.add_argument('--args', default='{}', help='JSON arguments for --call')
    ap.add_argument('--sync', action='store_true',
                    help='import the tools into registry/tools.json as implemented MCP library entries')
    args = ap.parse_args()

    root = Path(__file__).resolve().parent.parent
    cfg = Path(args.config) if args.config else root / 'mcp.json'
    mgr = MCPManager(cfg, cwd=root)
    print(mgr.describe() or '(no servers configured)')
    if args.call:
        result = mgr.call(args.call, json.loads(args.args))
        print(json.dumps(result, indent=2, ensure_ascii=False))
    if args.sync:
        from tool_registry import ToolRegistry
        reg = ToolRegistry(root / 'registry' / 'tools.json')
        added, updated, conflicts = reg.sync_mcp(mgr)
        if added or updated:
            reg.save()
        print(f'registry sync: added {added or "[]"}, updated {updated or "[]"}'
              + (f', conflicts (sqlite tools kept): {conflicts}' if conflicts else ''))
    mgr.close()


if __name__ == '__main__':
    main()
