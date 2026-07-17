"""Which workflows work, and which don't — the memory between orchestrator runs.

The orchestrator runs executor agents against every workflow and judges each
episode. It records the outcome here, keyed by workflow name, so that:

  - you can see at a glance which workflows pass and which regress;
  - the architect can be handed the *reasons* its workflows failed
    (architect.py --feedback) and revise them, instead of re-reviewing blind.

Stored as registry/scoreboard.json under the repo root.

Each workflow entry:
    name, env, export
    last_run: {run_at, model, episodes, valid, pass_rate, faults{}}
    history:  [last_run, ...]  (newest first, capped)
    open_feedback: [{scenario, path_id, fault, diagnosis, fixes[], seen_at}]
                   — workflow-fault findings the architect has not addressed yet
    revisions: [{revised_at, by, changes[], cleared_feedback}]

`open_feedback` only ever holds findings the judge blamed on the WORKFLOW: an
agent slip or a flaky tool is not something editing the flowchart can fix.
"""
import json
import time
from pathlib import Path

HISTORY_LIMIT = 20


class Scoreboard:
    def __init__(self, path):
        self.path = Path(path)
        self.workflows = {}
        if self.path.exists():
            data = json.loads(self.path.read_text(encoding='utf-8'))
            self.workflows = data.get('workflows', {})

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({'workflows': self.workflows}, ensure_ascii=False, indent=2),
                             encoding='utf-8')

    # ---- reads ----
    def get(self, name):
        return self.workflows.get(name)

    def names(self):
        return list(self.workflows)

    def open_feedback(self, name):
        w = self.workflows.get(name)
        return list(w.get('open_feedback') or []) if w else []

    def feedback_text(self, name):
        """The architect-facing brief: how the workflow did and what to fix."""
        w = self.workflows.get(name)
        if not w:
            return None
        last = w.get('last_run') or {}
        lines = [f"Last run ({last.get('run_at', '?')}, model {last.get('model', '?')}): "
                 f"{last.get('valid', 0)}/{last.get('episodes', 0)} episodes passed"
                 + (f" — pass rate {last.get('pass_rate')}%." if last.get('pass_rate') is not None else '.')]
        fb = self.open_feedback(name)
        if not fb:
            lines.append('No outstanding workflow-fault feedback.')
            return '\n'.join(lines)
        lines.append('')
        lines.append('Findings blamed on the WORKFLOW design (fix these):')
        for i, f in enumerate(fb, 1):
            lines.append(f"  {i}. scenario '{f['scenario']}' (path #{f['path_id']}): {f['diagnosis']}")
            for fix in f.get('fixes') or []:
                lines.append(f"       suggested fix: {fix}")
        return '\n'.join(lines)

    def summary_rows(self):
        rows = []
        for name, w in self.workflows.items():
            last = w.get('last_run') or {}
            rows.append({'workflow': name, 'env': w.get('env'),
                         'episodes': last.get('episodes', 0), 'valid': last.get('valid', 0),
                         'pass_rate': last.get('pass_rate'), 'open_feedback': len(w.get('open_feedback') or []),
                         'run_at': last.get('run_at')})
        return rows

    # ---- writes ----
    def record_run(self, name, env, export, model, episodes):
        """Record one orchestrator sweep of a workflow. `episodes` is a list of
        dicts with: scenario, path_id, run, valid, fault, verdict, diagnosis, fixes.
        Workflow-fault findings replace this workflow's open feedback."""
        total = len(episodes)
        valid = sum(1 for e in episodes if e['valid'])
        faults = {}
        for e in episodes:
            if not e['valid']:
                faults[e.get('fault') or 'unknown'] = faults.get(e.get('fault') or 'unknown', 0) + 1
        run = {'run_at': time.strftime('%Y-%m-%dT%H:%M:%S'), 'model': model, 'episodes': total,
               'valid': valid, 'pass_rate': round(100 * valid / total) if total else None,
               'faults': faults}
        w = self.workflows.setdefault(name, {'name': name, 'history': [], 'open_feedback': [],
                                             'revisions': []})
        w['env'] = env
        w['export'] = export
        w['last_run'] = run
        w['history'] = ([run] + (w.get('history') or []))[:HISTORY_LIMIT]
        w['open_feedback'] = [
            {'scenario': e['scenario'], 'path_id': e['path_id'], 'fault': e['fault'],
             'diagnosis': e.get('diagnosis') or '', 'fixes': e.get('fixes') or [],
             'seen_at': run['run_at']}
            for e in episodes if not e['valid'] and e.get('fault') == 'workflow'
        ]
        return run

    def mark_revised(self, name, changes, by='architect'):
        """The architect edited this workflow in response to the feedback: log the
        revision and clear the open feedback (it describes the old design)."""
        w = self.workflows.get(name)
        if not w:
            return None
        rev = {'revised_at': time.strftime('%Y-%m-%dT%H:%M:%S'), 'by': by,
               'changes': list(changes), 'cleared_feedback': len(w.get('open_feedback') or [])}
        w.setdefault('revisions', []).insert(0, rev)
        w['open_feedback'] = []
        return rev


def main():
    import sys
    sb = Scoreboard(Path(__file__).resolve().parent.parent / 'registry' / 'scoreboard.json')
    if not sb.workflows:
        print(f'no runs recorded yet in {sb.path}')
        return
    if len(sys.argv) > 1 and sys.argv[1] == '--json':
        print(json.dumps(sb.workflows, indent=2))
        return
    print(f'{len(sb.workflows)} workflow(s) in {sb.path}\n')
    print(f'{"workflow":<28}{"env":<18}{"passed":>10}{"rate":>7}{"feedback":>10}')
    for r in sb.summary_rows():
        rate = f"{r['pass_rate']}%" if r['pass_rate'] is not None else '-'
        print(f"{r['workflow'][:27]:<28}{(r['env'] or '-')[:17]:<18}"
              f"{str(r['valid']) + '/' + str(r['episodes']):>10}{rate:>7}{r['open_feedback']:>10}")
    for name in sb.names():
        fb = sb.open_feedback(name)
        if fb:
            print(f'\n{name}:')
            print(sb.feedback_text(name))


if __name__ == '__main__':
    main()
