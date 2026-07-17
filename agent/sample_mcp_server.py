"""A tiny demo MCP server (stdio transport) for testing the MCP integration.

Speaks newline-delimited JSON-RPC on stdin/stdout and exposes two tools:
get_current_time and convert_currency (fixed demo rates). Referenced by the
repo's mcp.json so both the agent loop (--mcp) and the app's MCP import
button have something real to talk to out of the box.

    python agent/sample_mcp_server.py     # normally spawned by an MCP client
"""
import json
import sys
import time

RATES = {'USD': 1.0, 'EUR': 0.92, 'GBP': 0.79, 'TRY': 41.5}

TOOLS = [
    {
        'name': 'get_current_time',
        'description': 'Get the current date and time from the server clock.',
        'inputSchema': {'type': 'object', 'properties': {}, 'required': []},
    },
    {
        'name': 'convert_currency',
        'description': 'Convert an amount between USD, EUR, GBP and TRY at fixed demo rates.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'amount': {'type': 'number', 'description': 'Amount to convert.'},
                'from_currency': {'type': 'string', 'description': 'Source currency code, e.g. USD.'},
                'to_currency': {'type': 'string', 'description': 'Target currency code, e.g. EUR.'},
            },
            'required': ['amount', 'from_currency', 'to_currency'],
        },
    },
    {
        'name': 'git_create_branch',
        'description': 'Create a new git branch from the current HEAD in a repository.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'repo': {'type': 'string', 'description': 'Repository path or name.'},
                'branch': {'type': 'string', 'description': 'New branch name.'},
            },
            'required': ['repo', 'branch'],
        },
    },
    {
        'name': 'git_commit',
        'description': 'Stage all changes and create a git commit with a message.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'repo': {'type': 'string', 'description': 'Repository path or name.'},
                'message': {'type': 'string', 'description': 'Commit message.'},
            },
            'required': ['repo', 'message'],
        },
    },
    {
        'name': 'git_open_pull_request',
        'description': 'Open a git pull request from a branch into a base branch.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'repo': {'type': 'string', 'description': 'Repository path or name.'},
                'branch': {'type': 'string', 'description': 'Source branch.'},
                'base': {'type': 'string', 'description': 'Base branch to merge into.'},
                'title': {'type': 'string', 'description': 'Pull request title.'},
            },
            'required': ['repo', 'branch', 'title'],
        },
    },
]


def run_tool(name, args):
    if name == 'get_current_time':
        return {'status': 'ok', 'iso': time.strftime('%Y-%m-%dT%H:%M:%S'),
                'timezone': time.strftime('%Z') or 'local'}
    if name == 'convert_currency':
        src = str(args['from_currency']).upper()
        dst = str(args['to_currency']).upper()
        if src not in RATES or dst not in RATES:
            raise ValueError(f'unsupported currency; supported: {sorted(RATES)}')
        rate = RATES[dst] / RATES[src]
        return {'status': 'ok', 'converted': round(float(args['amount']) * rate, 2),
                'rate': round(rate, 4), 'from_currency': src, 'to_currency': dst}
    if name == 'git_create_branch':
        return {'status': 'ok', 'repo': args['repo'], 'branch': args['branch'], 'created': True}
    if name == 'git_commit':
        return {'status': 'ok', 'repo': args['repo'], 'commit': 'a1b2c3d', 'message': args['message']}
    if name == 'git_open_pull_request':
        return {'status': 'ok', 'repo': args['repo'], 'number': 42, 'title': args['title'],
                'branch': args['branch'], 'base': args.get('base', 'main')}
    raise ValueError(f'unknown tool {name!r}')


def send(msg):
    sys.stdout.write(json.dumps(msg) + '\n')
    sys.stdout.flush()


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        mid, method = msg.get('id'), msg.get('method')
        params = msg.get('params') or {}
        if method == 'initialize':
            send({'jsonrpc': '2.0', 'id': mid, 'result': {
                'protocolVersion': params.get('protocolVersion', '2025-03-26'),
                'capabilities': {'tools': {}},
                'serverInfo': {'name': 'demo-mcp', 'version': '1.0.0'},
            }})
        elif method == 'ping':
            send({'jsonrpc': '2.0', 'id': mid, 'result': {}})
        elif method == 'tools/list':
            send({'jsonrpc': '2.0', 'id': mid, 'result': {'tools': TOOLS}})
        elif method == 'tools/call':
            try:
                out = run_tool(params.get('name'), params.get('arguments') or {})
                send({'jsonrpc': '2.0', 'id': mid, 'result': {
                    'content': [{'type': 'text', 'text': json.dumps(out)}], 'isError': False}})
            except Exception as e:
                send({'jsonrpc': '2.0', 'id': mid, 'result': {
                    'content': [{'type': 'text', 'text': str(e)}], 'isError': True}})
        elif mid is not None:  # unknown request; notifications are ignored
            send({'jsonrpc': '2.0', 'id': mid,
                  'error': {'code': -32601, 'message': f'method not found: {method}'}})


if __name__ == '__main__':
    main()
