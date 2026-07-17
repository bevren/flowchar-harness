"""Assemble a runnable environment from implemented registry tools.

The architect designs a workflow and the tool maker implements each tool (a
sqlite handler + the CREATE TABLE / seed SQL it assumes). This script stitches a
set of those implemented tools into a single environments/<slug>/env.py that the
executor agent can run — no hand-written env.py.

It:
  - merges every tool's schema into one SCHEMA (tables unioned by name, columns
    unioned so independently-generated tools still share one database);
  - collects each tool's seed rows into seed() (applied best-effort);
  - embeds each tool's handler code and builds the HANDLERS map;
  - writes a SCENARIOS stub for you to fill with data-forcing setups + checks.

Then it smoke-tests the result: loads the generated env through the same
loader agent_loop uses, seeds a database, and calls every handler with the
sample args the tool maker recorded — proving the tools run together.

Usage:
    python agent/assemble_env.py --name support-triage \\
        --tools fetch_ticket_details,classify_priority,escalate_to_oncall,send_auto_reply
    python agent/assemble_env.py --name orders --export exports/Order_processing_...  # tools from tools.json

Generated env.py contains model-written handler code executed with full
privileges (like any hand-written env.py). Review it before running.
"""
import argparse
import json
import re
import sys
from pathlib import Path

from environment import load_env
from tool_registry import ToolRegistry

CONSTRAINT_KW = ('primary', 'foreign', 'unique', 'check', 'constraint')


def split_statements(sql):
    """Split a SQL script into statements on top-level semicolons."""
    out, depth, cur = [], 0, []
    for ch in sql or '':
        if ch == '(':
            depth += 1
        elif ch == ')':
            depth = max(0, depth - 1)
        if ch == ';' and depth == 0:
            s = ''.join(cur).strip()
            if s:
                out.append(s)
            cur = []
        else:
            cur.append(ch)
    tail = ''.join(cur).strip()
    if tail:
        out.append(tail)
    return out


def _split_top_commas(s):
    parts, depth, cur = [], 0, []
    for ch in s:
        if ch == '(':
            depth += 1
        elif ch == ')':
            depth -= 1
        if ch == ',' and depth == 0:
            parts.append(''.join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    if ''.join(cur).strip():
        parts.append(''.join(cur).strip())
    return parts


CREATE_RE = re.compile(r'CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?["\'`\[]?(\w+)["\'`\]]?\s*\((.*)\)\s*$',
                       re.IGNORECASE | re.DOTALL)


def parse_create(stmt):
    """(table_name, [column defs], [table constraints]) or None."""
    m = CREATE_RE.match(stmt.strip())
    if not m:
        return None
    name = m.group(1)
    cols, constraints = [], []
    for item in _split_top_commas(m.group(2)):
        first = item.split('(', 1)[0].split()[0].strip('`"\'[]').lower() if item.split() else ''
        if first in CONSTRAINT_KW:
            constraints.append(item)
        else:
            colname = item.split()[0].strip('`"\'[]')
            cols.append((colname, item))
    return name, cols, constraints


def merge_schemas(tools):
    """Union each tool's CREATE TABLE statements by table name, unioning columns."""
    tables = {}   # name -> {'cols': {colname: def}, 'constraints': [..]}
    order = []
    fixtures = []
    for t in tools:
        for stmt in split_statements(t.get('table_sql') or ''):
            head = stmt.strip()[:12].upper()
            if head.startswith('CREATE'):
                parsed = parse_create(stmt)
                if not parsed:
                    continue
                name, cols, constraints = parsed
                if name not in tables:
                    tables[name] = {'cols': {}, 'constraints': list(constraints)}
                    order.append(name)
                for colname, coldef in cols:
                    tables[name]['cols'].setdefault(colname, coldef)
            elif head.startswith('INSERT'):
                fixtures.append(stmt + ';')
    ddl = []
    for name in order:
        lines = [f'  {d}' for d in tables[name]['cols'].values()]
        lines += [f'  {c}' for c in tables[name]['constraints']]
        ddl.append(f'CREATE TABLE IF NOT EXISTS {name} (\n' + ',\n'.join(lines) + '\n);')
    return '\n\n'.join(ddl), fixtures


def build_env_source(slug, export_prefix, tools, scenario_path):
    # MCP tools have no sqlite handler: they are dispatched live to their MCP
    # server at runtime (agent_loop --mcp), so they get no code/schema here.
    sqlite_tools = [t for t in tools if t.get('source') != 'mcp']
    mcp_names = [t['name'] for t in tools if t.get('source') == 'mcp']
    schema, fixtures = merge_schemas(sqlite_tools)
    handlers_src = []
    for t in sqlite_tools:
        handlers_src.append(f'# ---- {t["name"]}: {t["description"]}\n{t["code"].strip()}')
    handlers_map = ',\n    '.join(f"'{t['name']}': {t['name']}" for t in sqlite_tools)
    fixtures_lit = ',\n    '.join(repr(f) for f in fixtures) or ''
    entry = tools[0]
    sample = json.dumps(entry.get('sample_args') or {})
    task_literal = repr(f'Run the workflow. Sample entry arguments: {sample}')
    mcp_note = f'\nMCP tools (no handler here; run with agent_loop --mcp): {", ".join(mcp_names)}' \
        if mcp_names else ''
    src = f'''"""AUTO-GENERATED by assemble_env.py — assembled from registry tools.

Tools: {', '.join(t['name'] for t in tools)}{mcp_note}
The handler code below is model-written (tool maker). Review before trusting.
Fill in SCENARIOS with data-forcing setups + checks to collect data with agent_loop --env.
"""
import sqlite3

from environment import EnvError

EXPORT = {export_prefix!r}

SCHEMA = """
{schema}
"""

_FIXTURES = [
    {fixtures_lit}
]


def seed(db, rng):
    for stmt in _FIXTURES:
        try:
            db.executescript(stmt)
        except sqlite3.Error:
            pass  # a fixture that does not fit the merged schema is skipped


{chr(10).join(handlers_src)}


HANDLERS = {{
    {handlers_map}
}}

# workflow tools implemented externally by MCP servers; agent_loop --mcp
# dispatches their calls live, and scenario_designer --mcp validates with them
MCP_TOOLS = {mcp_names!r}


# TODO: replace this stub with real scenarios. `setup` should arrange the seeded
# database so the workflow takes `path` #{scenario_path}, and `check` should return
# None when the final database state is correct, else a string describing the fault.
def _stub_setup(db, rng):
    return {task_literal}


SCENARIOS = [
    {{'name': 'smoke', 'path': {scenario_path}, 'setup': _stub_setup, 'check': lambda db: None}},
]
'''
    return src


def smoke_test(env_dir, tools):
    """Load the generated env the same way agent_loop does and call every handler."""
    import sqlite3
    env = load_env(env_dir)
    db = sqlite3.connect(':memory:')
    db.row_factory = sqlite3.Row
    db.executescript(env.SCHEMA)
    import random
    env.seed(db, random.Random(0))
    db.commit()
    rows = {}
    for name in [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]:
        rows[name] = db.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
    print(f'  schema: {len(rows)} table(s) — ' + ', '.join(f'{k}({v})' for k, v in rows.items()))
    ok = 0
    for t in tools:
        name = t['name']
        if t.get('source') == 'mcp':
            print(f'  {name} -> MCP tool, dispatched live at runtime (not smoke-tested)')
            continue
        args = t.get('sample_args') or {}
        try:
            res = env.HANDLERS[name](db, dict(args))
            db.commit()
            status = res.get('status') if isinstance(res, dict) else '?'
            extra = f" outcome={res.get('outcome')}" if isinstance(res, dict) and res.get('outcome') else ''
            print(f'  {name}({json.dumps(args)}) -> {status}{extra}')
            ok += 1 if status == 'ok' else 0
        except Exception as e:
            print(f'  {name}({json.dumps(args)}) -> RAISED {type(e).__name__}: {e}')
    db.close()
    return ok


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--name', required=True, help='slug for environments/<slug>/')
    ap.add_argument('--tools', help='comma-separated registry tool names')
    ap.add_argument('--export', help='export folder; tool names read from its tools.json, EXPORT set to match')
    ap.add_argument('--no-smoke', action='store_true', help='skip the smoke test')
    ap.add_argument('--mcp', nargs='?', const='mcp.json', default=None, metavar='CONFIG',
                    help='sync the MCP servers in CONFIG (default mcp.json at repo root) into the '
                         'registry first, so workflow tools implemented by MCP servers resolve')
    args = ap.parse_args()

    root = Path(__file__).resolve().parent.parent
    registry = ToolRegistry(root / 'registry' / 'tools.json')

    export_prefix = args.name
    if args.export:
        export_dir = Path(args.export)
        names = [t['function']['name'] for t in json.loads((export_dir / 'tools.json').read_text(encoding='utf-8'))]
        export_prefix = export_dir.name.rsplit('_', 2)[0]  # strip the timestamp suffix
    elif args.tools:
        names = [n.strip() for n in args.tools.split(',') if n.strip()]
    else:
        sys.exit('provide --tools or --export')

    # resolve only THIS workflow's MCP-backed tools into the registry (not all of them)
    if args.mcp:
        from mcp_client import sync_registry
        cfg = Path(args.mcp)
        if not cfg.exists():
            cfg = root / args.mcp
        unresolved = {n for n in names if not (registry.has(n) and registry.get(n)['implemented'])}
        added, updated, conflicts, errors = sync_registry(registry, cfg, cwd=root, only=unresolved)
        for sname, err in errors.items():
            print(f"mcp: server '{sname}' failed: {err}")
        print(f'mcp: resolved from MCP — added {added or "[]"}, refreshed {updated or "[]"}'
              + (f', conflicts kept as sqlite: {conflicts}' if conflicts else ''))

    missing = [n for n in names if not registry.has(n)]
    unimpl = [n for n in names if registry.has(n) and not registry.get(n)['implemented']]
    if missing:
        sys.exit(f'not in the registry: {missing}')
    if unimpl:
        sys.exit(f'not yet implemented (run tool_maker first): {unimpl}')

    tools = [registry.get(n) for n in names]
    scenario_path = 1
    if args.export:
        paths = json.loads((Path(args.export) / 'paths.json').read_text(encoding='utf-8')).get('paths', [])
        if paths:
            scenario_path = paths[0]['id']

    env_dir = root / 'environments' / args.name
    env_dir.mkdir(parents=True, exist_ok=True)
    src = build_env_source(args.name, export_prefix, tools, scenario_path)
    (env_dir / 'env.py').write_text(src, encoding='utf-8')
    print(f'wrote {env_dir / "env.py"}  ({len(tools)} tools)')

    if not args.no_smoke:
        print('smoke test:')
        ok = smoke_test(env_dir, tools)
        n_sqlite = len([t for t in tools if t.get('source') != 'mcp'])
        print(f'  {ok}/{n_sqlite} handler(s) returned status ok against the shared database')


if __name__ == '__main__':
    main()
