"""Scenario-designer agent: writes the setup/check functions an assembled
environment needs so the executor agent can run it under agent_loop --env.

An assembled env (from assemble_env.py) has SCHEMA + seed + HANDLERS but only a
stub SCENARIOS. This agent reads the env's schema and handler code and the
workflow's paths, then for each path writes:
  - setup(db, rng) -> task: arranges the seeded database so the workflow
    deterministically routes down that path, and returns the task input;
  - check(db) -> None | str: verifies the final database state for that path.

Every submission is validated offline before it is accepted: the setup is run,
a supplied "golden" tool-call sequence is executed against the resulting
database, and the scenario is kept only if the calls match the path's tool
pattern, the handlers actually emit the path's decision outcomes (proving the
setup forces this path), and check() passes on that correct run.

Usage:
    python agent/scenario_designer.py --env environments/order-generated \\
        --paths exports/Order_processing_2026-07-15T10-00-31
"""
import argparse
import json
import os
import random
import re
import sqlite3
import sys
import time
from pathlib import Path

from openai import OpenAI

from agent_loop import DEFAULT_TOOLS, Tracer, run_episode, strip_image
from environment import load_env
from tool_maker import _safe_globals
from verifier import matches_pattern

SCENARIO_DESIGNER_SYSTEM_PROMPT = """You are a scenario designer. You are given a runnable environment (a sqlite
SCHEMA, a seed function, and tool HANDLERS whose code you can read) and a set of workflow paths. For each
path you write two Python functions so that an agent running the workflow is deterministically routed down
that path and can be graded.

For each path write:
- def setup(db, rng):  arrange the seeded database so the workflow takes THIS path, then return a task string.
  Read the handler code to see what each tool reads and what "outcome" it returns for which data — then set
  that data. Example: if a decision routes on stock level, INSERT/UPDATE the row so the stock makes the
  handler return the outcome this path needs. The returned task must give the agent the entry id(s) it needs;
  values the agent can obtain from tool results should NOT be pre-stated.
- def check(db):  return None if the final database state is correct for this path (e.g. the order ended up
  'cancelled', a payment row exists), otherwise a short string naming what is wrong.

You must also supply golden_calls: a correct sequence of {tool, args} calls that walks this path, using ids
that exist after your setup. Your submission is executed immediately: setup runs, the golden calls run against
the database, and it is accepted only if the tool sequence matches the path, the handlers emit the path's
decision outcomes, and check() returns None. If it fails you get the reason — fix setup/check/golden_calls and
resubmit.

Some workflow tools may be listed in the env's MCP_TOOLS: they are implemented by external MCP servers, not
by a handler in this environment. Include them in golden_calls at their place in the path (they are dispatched
live during validation), but remember the database cannot influence their results — route decisions with the
sqlite-backed tools' data, and do not write checks about MCP tools' effects.

How to work:
1. Call inspect_env to read the schema, the handler code, and the paths.
2. For each path: submit_scenario with setup_code, check_code, and golden_calls. Fix and resubmit on error.
3. When every path has an accepted scenario, call end_task with status "completed".

## Using the think tool
Before submitting, use think to trace the path: which handler decides each branch, what data forces the
outcome this path needs, and what the end state should be. The think tool records reasoning only."""


DESIGNER_TOOLS = [
    {'type': 'function', 'function': {
        'name': 'inspect_env',
        'description': 'Return the environment source (schema, seed, handler code) and the workflow paths '
                       '(each with its tool sequence and the decision outcomes along it).',
        'parameters': {'type': 'object', 'properties': {}, 'required': []},
    }},
    {'type': 'function', 'function': {
        'name': 'get_path',
        'description': 'Return one path in full detail (every node/decision step).',
        'parameters': {'type': 'object', 'properties': {'path_id': {'type': 'integer'}}, 'required': ['path_id']},
    }},
    {'type': 'function', 'function': {
        'name': 'submit_scenario',
        'description': 'Submit setup + check + golden_calls for one path. Executed and validated immediately; '
                       'only accepted if it forces the path and check() passes.',
        'parameters': {'type': 'object', 'properties': {
            'path_id': {'type': 'integer'},
            'name': {'type': 'string', 'description': 'short scenario name, e.g. "out-of-stock"'},
            'setup_code': {'type': 'string', 'description': 'def setup(db, rng): ... return task_string'},
            'check_code': {'type': 'string', 'description': 'def check(db): ... return None or an error string'},
            'golden_calls': {'type': 'array', 'description': 'ordered [{"tool":..,"args":{..}}] walking the path',
                             'items': {'type': 'object', 'properties': {
                                 'tool': {'type': 'string'}, 'args': {'type': 'object'}}}},
        }, 'required': ['path_id', 'name', 'setup_code', 'check_code', 'golden_calls']},
    }},
]


def _subsequence(want, got):
    it = iter(got)
    return all(w in it for w in want)


def validate_scenario(env, path, setup_code, check_code, golden_calls, mcp=None):
    """Run the scenario offline. Returns (task, None) if it forces the path and
    check() passes, else (None, error_string). Golden calls to the env's
    MCP_TOOLS are dispatched live to their MCP server via `mcp`."""
    db = sqlite3.connect(':memory:')
    db.row_factory = sqlite3.Row
    try:
        db.executescript(env.SCHEMA)
        env.seed(db, random.Random(0))
        g = _safe_globals()
        exec(compile(setup_code, '<setup>', 'exec'), g)
        setup = g.get('setup')
        if not callable(setup):
            return None, 'setup_code must define a function: def setup(db, rng)'
        task = setup(db, random.Random(0))
        db.commit()
        if not isinstance(task, str) or not task.strip():
            return None, 'setup(db, rng) must return a non-empty task string'
        gc2 = _safe_globals()
        exec(compile(check_code, '<check>', 'exec'), gc2)
        check = gc2.get('check')
        if not callable(check):
            return None, 'check_code must define a function: def check(db)'

        names, outcomes = [], []
        mcp_tools = getattr(env, 'MCP_TOOLS', []) or []
        for gc in golden_calls or []:
            nm, cargs = gc.get('tool'), gc.get('args') or {}
            if nm in env.HANDLERS:
                res = env.HANDLERS[nm](db, dict(cargs))
                db.commit()
            elif nm in mcp_tools:
                if mcp is None or not mcp.owns(nm):
                    return None, (f"golden call uses MCP tool '{nm}' but no MCP connection is available "
                                  '(run scenario_designer with --mcp)')
                res = mcp.call(nm, cargs)
            else:
                return None, f"golden call uses unknown tool '{nm}'"
            names.append(nm)
            if isinstance(res, dict) and res.get('status') == 'error':
                return None, f"golden call {nm}({json.dumps(cargs)}) errored: {res.get('error')}"
            if isinstance(res, dict) and res.get('outcome'):
                outcomes.append(res['outcome'])

        pattern = path.get('tool_sequence_pattern') or path.get('tool_sequence') or []
        if not matches_pattern(names, pattern):
            return None, f"golden call tools {names} do not match path pattern {pattern}"
        want = [s['outcome'] for s in path['steps'] if s.get('outcome')]
        if not _subsequence(want, outcomes):
            return None, (f"handlers did not emit this path's decision outcomes {want} "
                          f"(got {outcomes}); the setup does not force this path")
        err = check(db)
        if err is not None:
            return None, f"check() reported a fault on a correct run: {err}"
        return task, None
    except Exception as e:
        return None, f'{type(e).__name__}: {e}'
    finally:
        db.close()


def path_summary(paths):
    out = []
    for p in paths:
        outs = [s['outcome'] for s in p['steps'] if s.get('outcome')]
        out.append({'id': p['id'], 'tool_sequence': p.get('tool_sequence'),
                    'pattern': p.get('tool_sequence_pattern'), 'decision_outcomes': outs})
    return out


class DesignerStore:
    def __init__(self, env, env_source, paths, mcp=None):
        self.env = env
        self.env_source = env_source
        self.paths = {p['id']: p for p in paths}
        self.scenarios = {}   # path_id -> scenario dict
        self.mcp = mcp

    def call(self, name, args):
        if name == 'inspect_env':
            return {'status': 'ok', 'env_source': self.env_source,
                    'paths': path_summary(list(self.paths.values()))}
        if name == 'get_path':
            p = self.paths.get(args.get('path_id'))
            if not p:
                return {'status': 'error', 'error': f"no path #{args.get('path_id')}"}
            return {'status': 'ok', 'path': p}
        if name == 'submit_scenario':
            pid = args.get('path_id')
            p = self.paths.get(pid)
            if not p:
                return {'status': 'error', 'error': f"no path #{pid}"}
            task, err = validate_scenario(self.env, p, args.get('setup_code', ''),
                                          args.get('check_code', ''), args.get('golden_calls') or [],
                                          mcp=self.mcp)
            if err:
                return {'status': 'error', 'error': f'scenario rejected: {err}'}
            # bind the scenario to the route itself, not just to the positional
            # path id: a later workflow edit can renumber paths
            self.scenarios[pid] = {'name': args['name'], 'path': pid, 'task_example': task,
                                   'pattern': p.get('tool_sequence_pattern') or p.get('tool_sequence') or [],
                                   'outcomes': [s['outcome'] for s in p['steps'] if s.get('outcome')],
                                   'setup_code': args['setup_code'], 'check_code': args['check_code']}
            return {'status': 'ok', 'accepted': args['name'], 'path_id': pid,
                    'remaining': [i for i in self.paths if i not in self.scenarios]}
        return {'status': 'error', 'error': f"unknown tool '{name}'"}


def rewrite_env_scenarios(env_py, scenarios):
    """Replace the SCENARIOS block in env.py with the generated scenarios."""
    text = env_py.read_text(encoding='utf-8')
    # drop the stub helpers and the SCENARIOS assignment (everything from the
    # first of these markers to end of file)
    cut = len(text)
    for marker in (r'\n# TODO: replace this stub', r'\ndef _stub_setup', r'\nSCENARIOS\s*='):
        m = re.search(marker, text)
        if m:
            cut = min(cut, m.start())
    head = text[:cut].rstrip() + '\n\n\n# === scenarios generated by scenario_designer ===\n'
    body, entries = [], []
    for sc in scenarios:
        slug = re.sub(r'\W+', '_', sc['name']).strip('_')
        setup_src = sc['setup_code'].strip().replace('def setup(', f'def _setup_{slug}(', 1)
        check_src = sc['check_code'].strip().replace('def check(', f'def _check_{slug}(', 1)
        body.append(setup_src + '\n\n' + check_src)
        entries.append(f"    {{'name': {sc['name']!r}, 'path': {sc['path']}, "
                       f"'pattern': {sc.get('pattern') or []!r}, "
                       f"'outcomes': {sc.get('outcomes') or []!r}, "
                       f"'setup': _setup_{slug}, 'check': _check_{slug}}}")
    out = head + '\n\n'.join(body) + '\n\n\nSCENARIOS = [\n' + ',\n'.join(entries) + ',\n]\n'
    env_py.write_text(out, encoding='utf-8')


def load_paths(spec):
    p = Path(spec)
    if p.is_dir():
        p = p / 'paths.json'
    return json.loads(p.read_text(encoding='utf-8'))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--env', required=True, help='assembled environment folder to add scenarios to')
    ap.add_argument('--paths', required=True, help='export folder or paths.json with the target paths')
    ap.add_argument('--model', default='xiaomi/mimo-v2.5')
    ap.add_argument('--out', default='scenario_designer.jsonl')
    ap.add_argument('--api-key', default=os.environ.get('OPENROUTER_API_KEY'))
    ap.add_argument('--base-url', default='https://openrouter.ai/api/v1')
    ap.add_argument('--temperature', type=float, default=0.2)
    ap.add_argument('--max-steps', type=int, default=60)
    ap.add_argument('--reasoning', action='store_true')
    ap.add_argument('--mcp', nargs='?', const='mcp.json', default=None, metavar='CONFIG',
                    help='connect the MCP servers in CONFIG (default mcp.json at repo root) so golden '
                         "calls to the env's MCP_TOOLS can be validated with live dispatch")
    args = ap.parse_args()

    if not args.api_key:
        sys.exit('No API key. Set OPENROUTER_API_KEY or pass --api-key.')

    root = Path(__file__).resolve().parent.parent
    env_dir = Path(args.env)
    env_py = env_dir / 'env.py'
    env = load_env(env_dir)

    mcp = None
    if args.mcp:
        from mcp_client import MCPManager
        cfg = Path(args.mcp)
        if not cfg.exists():
            cfg = root / args.mcp
        mcp = MCPManager(cfg, cwd=root)
        for sname, err in mcp.errors.items():
            print(f"mcp: server '{sname}' failed: {err}")
    env_mcp_tools = getattr(env, 'MCP_TOOLS', []) or []
    if env_mcp_tools and mcp is None:
        print(f'note: this env uses MCP tools {env_mcp_tools} — run with --mcp or golden calls '
              'that use them will be rejected')
    env_source = env_py.read_text(encoding='utf-8')
    paths_doc = load_paths(args.paths)
    paths = paths_doc.get('paths', [])
    if not paths:
        sys.exit('no paths found')

    client = OpenAI(base_url=args.base_url, api_key=args.api_key,
                    default_headers={'X-Title': 'flowchart-scenario-designer'})
    stamp = time.strftime('%Y%m%d-%H%M%S')
    tracer = Tracer(root / 'traces' / f'{stamp}_scenario-designer-{env_dir.name}.jsonl')
    tracer.emit('run_start', flowchart=paths_doc.get('flowchart', env_dir.name), model=args.model,
                export=env_dir.name, image=None, paths=len(paths), runs=1, env='scenario_designer')
    print(f'designing scenarios for {env_dir.name}: {len(paths)} path(s) | model: {args.model}')

    store = DesignerStore(env, env_source, paths, mcp=mcp)
    tools = DESIGNER_TOOLS + DEFAULT_TOOLS
    summary = '\n'.join(f"  path #{s['id']}: {' -> '.join(s['tool_sequence'] or [])}"
                        f"   decisions: {s['decision_outcomes']}" for s in path_summary(paths))
    intro = ('Design one scenario per path for this environment so the executor agent can run it.\n\n'
             'Paths:\n' + summary +
             '\n\nStart with inspect_env to read the schema and handler code, then submit_scenario for each path.')
    tracer.emit('episode_start', path_id=None, run=1, task=f'design {len(paths)} scenario(s)',
                expected=[f'{len(paths)} scenario(s) to design'])

    messages, calls = run_episode(
        client, args.model, None, tools, [], args.temperature, max_steps=args.max_steps,
        tracer=tracer, want_reasoning=args.reasoning, executor=store.call,
        system_prompt=SCENARIO_DESIGNER_SYSTEM_PROMPT, intro=intro,
    )

    names = [c['name'] for c in calls]
    end_status = calls[-1]['arguments'].get('status') if (calls and calls[-1]['name'] == 'end_task') else None
    designed = [store.scenarios[i] for i in store.paths if i in store.scenarios]
    remaining = [i for i in store.paths if i not in store.scenarios]
    valid = end_status == 'completed' and not remaining
    tracer.emit('episode_end', path_id=None, run=1, valid=valid, got=names, end_status=end_status,
                state_error='; '.join(f'path #{i} has no scenario' for i in remaining) or None)

    if designed:
        rewrite_env_scenarios(env_py, designed)
        load_env(env_dir)  # sanity check it imports
        print(f'wrote {len(designed)} scenario(s) into {env_py}')
        for sc in designed:
            print(f"  - {sc['name']} (path #{sc['path']})")
    if remaining:
        print(f'paths without a scenario: {remaining}')
    print(f'end_task: {end_status or "not called"} | valid: {valid}')

    tracer.emit('run_end', valid=int(valid), invalid=int(not valid), out=str(args.out))
    entry = {
        'id': f'scenario-designer-{env_dir.name}-{stamp}', 'kind': 'scenario_designer', 'model': args.model,
        'env': env_dir.name, 'paths': [p['id'] for p in paths],
        'scenarios': [{'name': s['name'], 'path': s['path'], 'task_example': s['task_example']} for s in designed],
        'remaining': remaining, 'end_task': calls[-1]['arguments'] if names and names[-1] == 'end_task' else None,
        'valid': valid, 'tools': tools, 'messages': strip_image(messages, ''),
        'created_at': time.strftime('%Y-%m-%dT%H:%M:%S'),
    }
    out_path = Path(args.out) if valid else Path(args.out).with_suffix('.rejected.jsonl')
    with out_path.open('a', encoding='utf-8') as f:
        f.write(json.dumps(entry, ensure_ascii=False) + '\n')
    print(f'saved episode -> {out_path}')
    if mcp is not None:
        mcp.close()


if __name__ == '__main__':
    main()
