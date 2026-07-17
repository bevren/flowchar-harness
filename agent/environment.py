"""Real tool environments backed by sqlite3.

An environment turns a flowchart's tools into actual implementations that
query and update a sqlite database populated with fake data and relations.
The routing "outcome" field in tool results is derived from the data itself
(stock levels, card validity, page counts, ...), not from a steering plan,
so collected episodes contain genuine tool calls against real state.

Environment contract — a folder containing env.py that defines:
    EXPORT    str, name prefix of the export folder this env implements
    SCHEMA    SQL DDL executed on a fresh in-memory database
    seed(db, rng)          populate baseline fake data + relations
    HANDLERS  {tool_name: fn(db, args) -> result_dict}; raise EnvError for
              domain errors (unknown id, precondition not met, ...)
    SCENARIOS list of dicts:
        name   scenario id, e.g. 'happy-path'
        path   the paths.json path id this scenario must route the agent down
        pattern   optional [tool, ...] — the target path's tool_sequence_pattern
        outcomes  optional [label, ...] — the decision outcomes along that path
        setup  fn(db, rng) -> task string; arranges the data so the workflow
               deterministically takes that path (set stock, card flags, ...)
        check  fn(db) -> None if the final database state is correct for this
               scenario, else a string describing what is wrong

    `path` is positional: paths.json numbers paths in edge order, so editing a
    workflow (the architect relabelling a branch, say) can renumber them and
    leave `path` pointing at a different route. Prefer `pattern`/`outcomes`,
    which name the route by what it does — see resolve_path().

CLI (inspect an environment without running the agent):
    python agent/environment.py environments/order-processing
    python agent/environment.py environments/order-processing --db peek.db --scenario happy-path
"""
import argparse
import importlib.util
import json
import random
import sqlite3
import sys
from pathlib import Path


class EnvError(Exception):
    """Domain-level tool failure; returned to the model as a normal error result."""


def path_outcomes(path):
    return [s['outcome'] for s in path.get('steps', []) if s.get('outcome')]


def resolve_path(scenario, paths_doc):
    """The path a scenario targets, as (path, error).

    Prefers the scenario's stored `pattern` (+ `outcomes`) over its `path` id:
    ids are positional, so a workflow edit that reorders edges silently makes an
    id point at a different route, and the scenario would then grade a correct
    agent against the wrong path. Falls back to the id when no pattern is stored
    (older environments) or when the pattern is ambiguous."""
    paths = paths_doc.get('paths') or []
    pattern = scenario.get('pattern')
    if pattern:
        hits = [p for p in paths
                if (p.get('tool_sequence_pattern') or p.get('tool_sequence')) == list(pattern)]
        want = scenario.get('outcomes')
        if want is not None and len(hits) > 1:
            hits = [p for p in hits if path_outcomes(p) == list(want)]
        if len(hits) == 1:
            return hits[0], None
        if not hits:
            return None, (f"no path runs {list(pattern)}"
                          + (f' with outcomes {want}' if want else '')
                          + ' — the workflow no longer has this route')
        # several identical routes: fall back to the id below
    pid = scenario.get('path')
    for p in paths:
        if p['id'] == pid:
            return p, None
    return None, f'no path #{pid} in this workflow'


def load_env(env_dir):
    env_dir = Path(env_dir)
    env_py = env_dir / 'env.py'
    if not env_py.exists():
        sys.exit(f'not an environment folder (no env.py): {env_dir}')
    spec = importlib.util.spec_from_file_location(f'flowenv_{env_dir.name}', env_py)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.NAME = env_dir.name
    return mod


class EnvSession:
    """One episode's live database + tool dispatcher.

    Each session gets a fresh seeded database, then the scenario's setup
    arranges the data for its target path and produces the task input.
    """

    def __init__(self, env, tools_by_name, rng, scenario, db_path=':memory:'):
        self.env = env
        self.tools = tools_by_name
        self.scenario = scenario
        self.db = sqlite3.connect(db_path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(env.SCHEMA)
        env.seed(self.db, rng)
        self.task = scenario['setup'](self.db, rng)
        self.db.commit()

    def call(self, name, args):
        handler = self.env.HANDLERS.get(name)
        if handler is None:
            return {'status': 'error', 'error': f"unknown tool '{name}'"}
        schema = self.tools.get(name)
        if schema:
            required = schema['function']['parameters'].get('required', [])
            missing = [k for k in required if k not in args]
            if missing:
                return {'status': 'error',
                        'error': f"missing required parameter(s): {', '.join(missing)}"}
        try:
            result = handler(self.db, args)
            self.db.commit()
            return result
        except EnvError as e:
            self.db.rollback()
            return {'status': 'error', 'error': str(e)}

    def check(self):
        """Final-state verification for this scenario: None if OK, else an error string."""
        fn = self.scenario.get('check')
        return fn(self.db) if fn else None

    def close(self):
        self.db.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('env', help='environment folder')
    ap.add_argument('--db', help='also write the seeded database to this file for inspection')
    ap.add_argument('--scenario', help='apply this scenario setup before writing --db')
    ap.add_argument('--seed', type=int, default=None)
    args = ap.parse_args()

    env = load_env(args.env)
    rng = random.Random(args.seed)
    print(f'environment: {env.NAME} (export prefix: {getattr(env, "EXPORT", "?")})')
    print(f'tools: {", ".join(env.HANDLERS)}')
    print(f'\nscenarios:')
    for sc in env.SCENARIOS:
        s_rng = random.Random(args.seed)
        db = sqlite3.connect(':memory:')
        db.row_factory = sqlite3.Row
        db.executescript(env.SCHEMA)
        env.seed(db, s_rng)
        task = sc['setup'](db, s_rng)
        db.close()
        print(f'  - {sc["name"]}  (target path #{sc["path"]})')
        print(f'      task: {task}')

    if args.db:
        db_file = Path(args.db)
        if db_file.exists():
            db_file.unlink()
        scenario = next((s for s in env.SCENARIOS if s['name'] == args.scenario), None) \
            if args.scenario else {'name': '(seed only)', 'path': None,
                                   'setup': lambda db, rng: '(no scenario applied)'}
        if args.scenario and scenario is None:
            sys.exit(f'no scenario named {args.scenario!r}')
        session = EnvSession(env, {}, rng, scenario, db_path=str(db_file))
        session.db.commit()
        tables = [r[0] for r in session.db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")]
        print(f'\nwrote {db_file} with scenario {scenario["name"]!r}')
        for t in tables:
            n = session.db.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
            print(f'  {t}: {n} rows')
        session.close()


if __name__ == '__main__':
    main()
