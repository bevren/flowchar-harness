"""Tool maker agent: implements the tool definitions the architect created.

The architect leaves the shared registry (registry/tools.json) full of tool
*definitions* — name, description, JSON-Schema parameters — that have no code.
This agent writes, for each unimplemented tool, a Python handler that runs the
tool against a sqlite database, plus the CREATE TABLE statements it needs.

Every submission is executed against a fresh in-memory database before it is
accepted, so only runnable implementations are stored. Generated code runs in a
restricted namespace (curated builtins + a small allow-list of stdlib modules;
no open/eval/exec/network). It is still model-written code executed locally —
review registry/tools.json before wiring implementations into a real run.

Usage:
    python agent/tool_maker.py                 # implement every unimplemented tool
    python agent/tool_maker.py --tool check_stock
"""
import argparse
import builtins
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

from openai import OpenAI

from agent_loop import DEFAULT_TOOLS, Tracer, run_episode, strip_image
from assemble_env import merge_schemas
from tool_registry import ToolRegistry

TOOL_MAKER_SYSTEM_PROMPT = """You are a tool-implementation engineer. You are given tool definitions (name,
description, and a JSON-Schema `parameters` object). For each one you write a Python function that executes
the tool against a sqlite database.

Contract for every implementation:
- Define exactly ONE function: `def <tool_name>(db, args):` where `db` is a sqlite3.Connection with
  row_factory = sqlite3.Row, and `args` is a dict whose keys match the tool's parameters.
- Return a dict whose top-level "status" is exactly "ok" on success. This "status" key is reserved for the
  call protocol — never put a domain value in it (a ticket's or order's own status, etc.). Put domain fields
  under their own keys, e.g. "ticket_status", "order_state".
- If the tool definition lists `outcomes`, it is a decision point: the handler MUST return an "outcome" field
  whose value is one of those exact outcomes (that is how the workflow routes). Your sample_args should make
  the handler return one of them.
- On a domain error (row not found, precondition not met), return {"status": "error", "error": "..."}.
- Use only `args`, the database, and these modules if needed: json, re, math, datetime, random, collections,
  itertools, statistics. No file, network, or os access.

The database schema is SHARED across all tools:
- Call get_schema first. It shows every table that already exists (from previously implemented tools) and the
  seed rows. Reuse those tables and columns — read the ids that the seed rows actually contain.
- Your setup_sql must only CREATE tables that do not exist yet, plus your own INSERT seed rows. Never
  redefine an existing table with a different shape; if a table exists, query it as-is.
- Always write INSERTs with explicit column lists (INSERT INTO t (a, b) VALUES ...): other tools may add
  columns to the same table, and positional inserts will break.

Alongside the code you provide:
- setup_sql: CREATE TABLE statements for NEW tables only, plus a few INSERT rows so the function can be
  exercised.
- sample_args: a valid arguments dict that should make the function succeed against the shared schema.

How to work:
1. Call list_unimplemented and get_schema to see what needs doing and what tables already exist.
2. For each tool: get_tool to read its definition, then submit_implementation. Your code is run immediately
   against the shared schema (existing tables + your setup_sql, all seed rows) and called with sample_args.
   Every previously implemented tool is also re-run: a submission that breaks a co-tool is rejected. On any
   failure you get the reason back — fix it and submit again.
3. When list_unimplemented is empty, call end_task with status "completed".

## Using the think tool
Before submitting, use the think tool to plan the table shape, the query, the return dict, and the decision
outcome (if any). The think tool only records reasoning; it changes nothing."""


TOOL_MAKER_TOOLS = [
    {'type': 'function', 'function': {
        'name': 'list_unimplemented',
        'description': 'List the tools that still need an implementation (name + description).',
        'parameters': {'type': 'object', 'properties': {}, 'required': []},
    }},
    {'type': 'function', 'function': {
        'name': 'get_schema',
        'description': 'Show the shared database schema: every table already defined by implemented tools '
                       '(merged) and the seed rows. Reuse these tables; only create tables that are missing.',
        'parameters': {'type': 'object', 'properties': {}, 'required': []},
    }},
    {'type': 'function', 'function': {
        'name': 'get_tool',
        'description': 'Get one tool definition: description and JSON-Schema parameters.',
        'parameters': {'type': 'object', 'properties': {'name': {'type': 'string'}}, 'required': ['name']},
    }},
    {'type': 'function', 'function': {
        'name': 'submit_implementation',
        'description': 'Submit a Python implementation for a tool. It is executed against a fresh sqlite '
                       'database seeded with setup_sql and called with sample_args; only runnable code is stored.',
        'parameters': {'type': 'object', 'properties': {
            'name': {'type': 'string', 'description': 'the tool being implemented'},
            'setup_sql': {'type': 'string', 'description': 'CREATE TABLE (+ optional INSERT) statements the handler needs'},
            'code': {'type': 'string', 'description': 'def <name>(db, args): ... returning a dict'},
            'sample_args': {'type': 'object', 'description': 'arguments that make the handler succeed against setup_sql'},
        }, 'required': ['name', 'setup_sql', 'code', 'sample_args']},
    }},
]

# ---- restricted execution environment for generated handlers ----
_SAFE_BUILTINS = {n: getattr(builtins, n) for n in [
    'abs', 'all', 'any', 'bool', 'dict', 'divmod', 'enumerate', 'filter', 'float', 'format', 'frozenset',
    'getattr', 'hasattr', 'int', 'isinstance', 'len', 'list', 'map', 'max', 'min', 'range', 'repr',
    'reversed', 'round', 'set', 'sorted', 'str', 'sum', 'tuple', 'zip', 'print',
    'KeyError', 'ValueError', 'TypeError', 'IndexError', 'Exception', 'True', 'False', 'None',
] if hasattr(builtins, n)}
_ALLOWED_IMPORTS = {'json', 're', 'math', 'datetime', 'random', 'collections', 'itertools', 'statistics'}


def _safe_import(name, *a, **k):
    if name.split('.')[0] not in _ALLOWED_IMPORTS:
        raise ImportError(f'import of {name!r} is not allowed in a tool implementation')
    return builtins.__import__(name, *a, **k)


_SAFE_BUILTINS['__import__'] = _safe_import


def _safe_globals():
    import collections
    import datetime
    import itertools
    import math
    import random
    import re
    import statistics
    return {'__builtins__': _SAFE_BUILTINS, 'json': json, 're': re, 'math': math, 'datetime': datetime,
            'random': random, 'sqlite3': sqlite3, 'collections': collections, 'itertools': itertools,
            'statistics': statistics}


def validate_implementation(name, setup_sql, code, sample_args):
    """Run a candidate handler against a fresh db. Returns (result_dict, None) on
    success or (None, error_string) on any failure."""
    db = sqlite3.connect(':memory:')
    db.row_factory = sqlite3.Row
    try:
        if setup_sql:
            db.executescript(setup_sql)
        g = _safe_globals()
        exec(compile(code, f'<tool:{name}>', 'exec'), g)
        fn = g.get(name)
        if not callable(fn):
            return None, f'the code must define a function named {name}(db, args)'
        result = fn(db, dict(sample_args or {}))
        db.commit()
        if not isinstance(result, dict):
            return None, 'the handler must return a dict'
        return result, None
    except Exception as e:
        return None, f'{type(e).__name__}: {e}'
    finally:
        db.close()


def run_sample(schema_sql, fixtures, name, code, sample_args):
    """Execute one handler against the shared merged schema with all seed rows.
    Returns (result_dict, None) or (None, error_string). Seed rows that do not
    fit the merged schema are skipped (same semantics as an assembled env)."""
    db = sqlite3.connect(':memory:')
    db.row_factory = sqlite3.Row
    skipped = []
    try:
        if schema_sql:
            db.executescript(schema_sql)
        for f in fixtures or []:
            try:
                db.executescript(f)
            except sqlite3.Error as e:
                skipped.append(f'{f.strip()[:70]}... ({e})')
        g = _safe_globals()
        exec(compile(code, f'<tool:{name}>', 'exec'), g)
        fn = g.get(name)
        if not callable(fn):
            return None, f'the code must define a function named {name}(db, args)'
        result = fn(db, dict(sample_args or {}))
        db.commit()
        if not isinstance(result, dict):
            return None, 'the handler must return a dict'
        return result, None
    except Exception as e:
        msg = f'{type(e).__name__}: {e}'
        if skipped:
            msg += f' — note: {len(skipped)} seed statement(s) did not fit the shared schema and were skipped, e.g. {skipped[0]}'
        return None, msg
    finally:
        db.close()


class ToolMakerStore:
    def __init__(self, registry, targets):
        self.registry = registry
        self.targets = set(targets)   # names this run is responsible for
        self.done = []

    def _context(self, candidate=None):
        """(implemented co-tools, merged schema, all fixtures) — optionally with a
        candidate submission folded in."""
        impl = [t for t in self.registry.implemented()
                if candidate is None or t['name'] != candidate['name']]
        schema, fixtures = merge_schemas(impl + ([candidate] if candidate else []))
        return impl, schema, fixtures

    def call(self, name, args):
        if name == 'list_unimplemented':
            pending = [t for t in self.registry.unimplemented() if t['name'] in self.targets]
            return {'status': 'ok', 'unimplemented': [{'name': t['name'], 'description': t['description']}
                                                      for t in pending], 'count': len(pending)}
        if name == 'get_schema':
            _, schema, fixtures = self._context()
            return {'status': 'ok', 'schema': schema or '(no tables yet — you are defining the first ones)',
                    'seed_rows': fixtures}
        if name == 'get_tool':
            t = self.registry.get(args.get('name', ''))
            if not t:
                return {'status': 'error', 'error': f"no tool named '{args.get('name')}' in the registry"}
            return {'status': 'ok', 'name': t['name'], 'description': t['description'],
                    'parameters': t['parameters'], 'outcomes': t.get('outcomes'),
                    'implemented': t['implemented']}
        if name == 'submit_implementation':
            tname = args.get('name', '')
            if not self.registry.has(tname):
                return {'status': 'error', 'error': f"no tool named '{tname}' in the registry"}
            if self.registry.is_mcp(tname):
                return {'status': 'error', 'error': f"'{tname}' is implemented externally by an MCP server; "
                        'it needs no sqlite implementation'}
            candidate = {'name': tname, 'table_sql': args.get('setup_sql', ''),
                         'code': args.get('code', ''), 'sample_args': args.get('sample_args') or {}}
            impl, schema, fixtures = self._context(candidate)
            result, err = run_sample(schema, fixtures, tname, candidate['code'], candidate['sample_args'])
            if err:
                return {'status': 'error', 'error': f'implementation did not run under the shared schema: {err} '
                        '(call get_schema to see the existing tables and seed rows)'}
            sample_status = result.get('status')
            if sample_status == 'error':
                return {'status': 'error', 'error': "the sample run returned a domain error "
                        f"({result.get('error')!r}); provide setup_sql and sample_args that make the "
                        "handler succeed with status 'ok'"}
            if sample_status != 'ok':
                return {'status': 'error', 'error': "the handler must return top-level \"status\": \"ok\" on "
                        f"success (got status={sample_status!r}); the top-level status is reserved for the "
                        "protocol — put any domain status under a different key (e.g. 'ticket_status')"}
            declared = self.registry.get(tname).get('outcomes')
            if declared:
                got = result.get('outcome')
                if got is None:
                    return {'status': 'error', 'error': f"this tool declares outcomes {declared}; the handler "
                            "must return an 'outcome' field (route this sample to one of them)"}
                if got not in declared:
                    return {'status': 'error', 'error': f"returned outcome {got!r} is not one of the declared "
                            f'outcomes {declared}; the handler must only return declared outcomes'}
            # coherence gate: every already-implemented co-tool must still pass under
            # the schema merged with this submission (pre-existing failures exempt)
            base_schema = base_fixtures = None
            broken = []
            for t in impl:
                if not (t.get('code') and t.get('sample_args') is not None):
                    continue
                r2, e2 = run_sample(schema, fixtures, t['name'], t['code'], t['sample_args'])
                failed = e2 or (isinstance(r2, dict) and r2.get('status') != 'ok')
                if not failed:
                    continue
                if base_schema is None:
                    base_schema, base_fixtures = merge_schemas(impl)
                r0, e0 = run_sample(base_schema, base_fixtures, t['name'], t['code'], t['sample_args'])
                was_ok = not e0 and isinstance(r0, dict) and r0.get('status') == 'ok'
                if was_ok:
                    reason = e2 or r2.get('error') or f"returned status {r2.get('status')!r}"
                    broken.append(f"{t['name']}: {reason}")
            if broken:
                return {'status': 'error', 'error': 'this submission changes the shared schema in a way that '
                        'breaks co-tool(s): ' + ' | '.join(broken) +
                        ' — reuse the existing tables as-is (see get_schema) instead of redefining them'}
            self.registry.set_implementation(tname, args.get('setup_sql', ''), args.get('code', ''),
                                             sample_args=args.get('sample_args') or {})
            self.registry.save()
            if tname not in self.done:
                self.done.append(tname)
            return {'status': 'ok', 'implemented': tname, 'sample_result': result,
                    'remaining': len([t for t in self.registry.unimplemented() if t['name'] in self.targets])}
        return {'status': 'error', 'error': f"unknown tool '{name}'"}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--tool', action='append', help='implement only this tool (repeatable); default: all unimplemented')
    ap.add_argument('--model', default='xiaomi/mimo-v2.5')
    ap.add_argument('--out', default='tool_maker.jsonl')
    ap.add_argument('--api-key', default=os.environ.get('OPENROUTER_API_KEY'))
    ap.add_argument('--base-url', default='https://openrouter.ai/api/v1')
    ap.add_argument('--temperature', type=float, default=0.2)
    ap.add_argument('--max-steps', type=int, default=60)
    ap.add_argument('--reasoning', action='store_true')
    args = ap.parse_args()

    if not args.api_key:
        sys.exit('No API key. Set OPENROUTER_API_KEY or pass --api-key.')

    root = Path(__file__).resolve().parent.parent
    registry = ToolRegistry(root / 'registry' / 'tools.json')
    targets = args.tool or [t['name'] for t in registry.unimplemented()]
    targets = [n for n in targets if registry.has(n) and not registry.get(n)['implemented']]
    if not targets:
        print('Nothing to do: every registered tool is already implemented.')
        return

    client = OpenAI(base_url=args.base_url, api_key=args.api_key,
                    default_headers={'X-Title': 'flowchart-tool-maker'})
    stamp = time.strftime('%Y%m%d-%H%M%S')
    tracer = Tracer(root / 'traces' / f'{stamp}_tool-maker.jsonl')
    tracer.emit('run_start', flowchart='tool maker', model=args.model, export='registry',
                image=None, paths=len(targets), runs=1, env='tool_maker')
    print(f'implementing {len(targets)} tool(s): {", ".join(targets)} | model: {args.model}')

    store = ToolMakerStore(registry, targets)
    tools = TOOL_MAKER_TOOLS + DEFAULT_TOOLS
    defs = '\n'.join(f"  - {registry.get(n)['description']}  ->  {n}"
                     f"({', '.join(registry.get(n)['parameters'].get('properties', {}))})" for n in targets)
    intro = ('Implement the following tool definitions from the registry. Each needs a runnable sqlite-backed '
             'handler.\n\nTools to implement:\n' + defs +
             '\n\nStart with list_unimplemented, implement each with submit_implementation, and finish with end_task.')
    tracer.emit('episode_start', path_id=None, run=1, task=f'implement {len(targets)} tool(s)',
                expected=[f'{len(targets)} tool(s) to implement'])

    messages, calls = run_episode(
        client, args.model, None, tools, [], args.temperature, max_steps=args.max_steps,
        tracer=tracer, want_reasoning=args.reasoning, executor=store.call,
        system_prompt=TOOL_MAKER_SYSTEM_PROMPT, intro=intro,
    )

    names = [c['name'] for c in calls]
    end_status = calls[-1]['arguments'].get('status') if (calls and calls[-1]['name'] == 'end_task') else None
    remaining = [t['name'] for t in registry.unimplemented() if t['name'] in set(targets)]
    valid = end_status == 'completed' and not remaining
    tracer.emit('episode_end', path_id=None, run=1, valid=valid, got=names,
                end_status=end_status, state_error='; '.join(f'{n} still unimplemented' for n in remaining) or None)
    tracer.emit('run_end', valid=int(valid), invalid=int(not valid), out=str(args.out))

    print(f'\nimplemented: {store.done}')
    if remaining:
        print(f'still unimplemented: {remaining}')
    print(f'end_task: {end_status or "not called"} | valid: {valid}')

    entry = {
        'id': f'tool-maker-{stamp}', 'kind': 'tool_maker', 'model': args.model,
        'targets': targets, 'implemented': store.done, 'remaining': remaining,
        'end_task': calls[-1]['arguments'] if names and names[-1] == 'end_task' else None,
        'valid': valid, 'tools': tools, 'messages': strip_image(messages, ''),
        'created_at': time.strftime('%Y-%m-%dT%H:%M:%S'),
    }
    out_path = Path(args.out) if valid else Path(args.out).with_suffix('.rejected.jsonl')
    with out_path.open('a', encoding='utf-8') as f:
        f.write(json.dumps(entry, ensure_ascii=False) + '\n')
    print(f'saved episode -> {out_path}')


if __name__ == '__main__':
    main()
