"""Orchestrator: run many workflows' agents in parallel, judge them, keep score.

Every other agent here handles one thing at a time. This one fans out: it
discovers the runnable workflows (an environment with scenarios + the export of
the flowchart it implements), spawns an executor agent per scenario per run —
each with its own seeded database and its own trace — collects every result,
has the judge explain each failure and assign fault, and writes the outcome to
the scoreboard.

That scoreboard is the loop back to the architect: workflow-fault findings
become the feedback `architect.py --feedback` reads when revising a workflow, so
a design flaw found by running is fixed by the agent that drew it.

    python agent/orchestrator.py --all                       # every discoverable workflow
    python agent/orchestrator.py --workflow support-triage --workflow intl-refund
    python agent/orchestrator.py --all --runs 2 --concurrency 4 --mcp
    python agent/orchestrator.py --all --no-judge            # deterministic sweep only
    python agent/scoreboard.py                               # read the scoreboard

Environments run model-written handler code with full privileges. Review a
generated env.py before orchestrating it.
"""
import argparse
import base64
import json
import os
import random
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from openai import OpenAI

from agent_loop import DEFAULT_TOOLS, DEFAULT_TOOL_NAMES, Tracer, run_episode, strip_image
from environment import load_env, EnvSession, resolve_path
from judge import judge_episode
from scoreboard import Scoreboard
from verifier import verify


def discover(root, only=None):
    """Runnable workflows: an environment with SCENARIOS + the newest export of
    the flowchart it implements. Returns (workflows, skipped)."""
    workflows, skipped = [], []
    env_root = root / 'environments'
    for env_dir in sorted(d for d in env_root.iterdir() if d.is_dir() and (d / 'env.py').exists()):
        if only and env_dir.name not in only:
            continue
        try:
            env = load_env(env_dir)
        except Exception as e:
            skipped.append((env_dir.name, f'does not import: {e}'))
            continue
        scenarios = getattr(env, 'SCENARIOS', None) or []
        if not scenarios:
            skipped.append((env_dir.name, 'no scenarios'))
            continue
        prefix = getattr(env, 'EXPORT', None)
        if not prefix:
            skipped.append((env_dir.name, 'no EXPORT prefix'))
            continue
        cands = [d for d in (root / 'exports').iterdir()
                 if d.is_dir() and d.name.startswith(prefix) and (d / 'paths.json').exists()]
        if not cands:
            skipped.append((env_dir.name, f"no export starting with '{prefix}'"))
            continue
        export = max(cands, key=lambda d: d.stat().st_mtime)
        paths_doc = json.loads((export / 'paths.json').read_text(encoding='utf-8'))
        workflows.append({'env': env, 'env_dir': env_dir, 'export': export, 'paths_doc': paths_doc,
                          'name': paths_doc.get('flowchart') or env_dir.name})
    if only:
        found = {w['env_dir'].name for w in workflows} | {s[0] for s in skipped}
        for n in only:
            if n not in found:
                skipped.append((n, 'no such environment'))
    return workflows, skipped


def load_intro(export):
    """(image_data_url, workflow_text) for a workflow — app exports have a
    screenshot, architect-designed ones have workflow.txt."""
    img = export / 'screenshot.png'
    if img.exists():
        return 'data:image/png;base64,' + base64.b64encode(img.read_bytes()).decode(), None
    wf = export / 'workflow.txt'
    return None, wf.read_text(encoding='utf-8') if wf.exists() else None


def run_job(job, args, client, mcp, stamp, root, print_lock):
    """One agent episode: fresh seeded database, own trace, judged afterwards."""
    wf, scenario, run = job['wf'], job['scenario'], job['run']
    # auxiliary tools are per-workflow: an MCP tool this workflow owns is part of
    # its path, while the same tool is merely auxiliary to a workflow without it
    mcp_aux = job['mcp_aux']
    env, paths_doc = wf['env'], wf['paths_doc']
    target, perr = resolve_path(scenario, paths_doc)
    if target is None:
        return {'wf': wf, 'scenario': scenario['name'], 'path_id': scenario.get('path'), 'run': run,
                'valid': False, 'fault': 'workflow', 'verdict': 'fail',
                'diagnosis': f"the scenario's target route is gone: {perr}",
                'fixes': ['restore the route this scenario targets, or re-run the scenario designer '
                          'so the environment matches the current workflow'],
                'calls': [], 'messages': [], 'task': None, 'end_status': None,
                'state_error': perr, 'matched_path_id': None,
                'pattern': scenario.get('pattern') or [], 'error': None}

    target_id = target['id']
    pattern = target.get('tool_sequence_pattern') or target['tool_sequence']
    slug = f"{wf['env_dir'].name}-{scenario['name']}-r{run}"
    tracer = Tracer(root / 'traces' / f'{stamp}_orch-{slug}.jsonl')
    tracer.emit('run_start', flowchart=wf['name'], model=args.model, export=wf['export'].name,
                image=None, paths=len(paths_doc['paths']), runs=1, env=env.NAME)

    image_data_url, workflow_text = job['intro']
    text_intro = None
    if image_data_url is None and workflow_text:
        text_intro = ('Here is the workflow, in text form. Execute it from the start node using the '
                      'available tools.\n\n' + workflow_text)

    handlers = getattr(env, 'HANDLERS', {})
    session = EnvSession(env, job['tools_by_name'], random.Random(args.seed), scenario)

    def dispatch(name, call_args):
        if mcp is not None and name not in handlers and mcp.owns(name):
            return mcp.call(name, call_args)
        return session.call(name, call_args)

    tracer.emit('episode_start', path_id=target_id, run=run, scenario=scenario['name'],
                task=session.task, expected=pattern + ['end_task'])
    error = None
    try:
        messages, calls = run_episode(
            client, args.model, image_data_url, job['tools'], [], args.temperature,
            max_steps=args.max_steps, tracer=tracer, want_reasoning=args.reasoning,
            task=session.task, executor=dispatch, intro=text_intro,
            aux_executor=mcp.call if mcp is not None else None, aux_names=mcp_aux,
        )
    except Exception as e:
        tracer.emit('error', message=str(e))
        session.close()
        return {'wf': wf, 'scenario': scenario['name'], 'path_id': target_id, 'run': run,
                'valid': False, 'fault': 'environment', 'verdict': 'fail',
                'diagnosis': f'the episode could not run: {e}', 'fixes': [], 'calls': [],
                'messages': [], 'task': None, 'end_status': None, 'state_error': None,
                'matched_path_id': None, 'pattern': pattern, 'error': str(e)}

    names = [c['name'] for c in calls]
    exempt = DEFAULT_TOOL_NAMES | set(mcp_aux)
    workflow_calls = [n for n in names if n not in exempt]
    ended = bool(calls) and calls[-1]['name'] == 'end_task'
    end_args = calls[-1]['arguments'] if ended else None
    end_status = (end_args or {}).get('status')
    state_err = session.check()
    task = session.task
    session.close()
    matched = verify(workflow_calls, paths_doc)
    valid = (end_status == 'completed' and matched is not None
             and matched['id'] == target_id and state_err is None)
    tracer.emit('episode_end', path_id=target_id, run=run, valid=valid, got=names,
                end_status=end_status, state_error=state_err,
                matched_path_id=matched['id'] if matched else None)

    verdict = {'verdict': 'pass' if valid else 'fail', 'fault': 'none' if valid else 'unknown',
               'diagnosis': '', 'fixes': []}
    if not args.no_judge:
        verdict = judge_episode(
            client, args.judge_model or args.model, workflow_name=wf['name'],
            workflow_text=workflow_text or '(the agent was shown the flowchart image)',
            scenario=scenario['name'], task=task, expected=pattern, messages=messages, valid=valid,
            matched_path_id=matched['id'] if matched else None, target_path_id=target_id,
            end_status=end_status, state_error=state_err)
        tracer.emit('assistant', content=f"judge: {verdict['verdict']} | fault: {verdict['fault']} | "
                    f"{verdict['diagnosis']}", reasoning=None, tool_calls=[])

    with print_lock:
        mark = 'PASS' if valid else 'FAIL'
        print(f"  [{mark}] {wf['name']} / {scenario['name']} r{run}: {names}")
        if not valid:
            print(f"         fault={verdict['fault']} — {verdict['diagnosis'] or 'no diagnosis'}")

    return {'wf': wf, 'scenario': scenario['name'], 'path_id': target_id, 'run': run,
            'valid': valid, 'fault': verdict['fault'], 'verdict': verdict['verdict'],
            'diagnosis': verdict['diagnosis'], 'fixes': verdict['fixes'], 'calls': calls,
            'messages': messages, 'task': task, 'end_status': end_status, 'state_error': state_err,
            'matched_path_id': matched['id'] if matched else None, 'pattern': pattern,
            'end_task': end_args, 'error': None}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sel = ap.add_mutually_exclusive_group(required=True)
    sel.add_argument('--all', action='store_true', help='every discoverable workflow')
    sel.add_argument('--workflow', action='append', metavar='ENV',
                     help='environment folder name to run (repeatable)')
    ap.add_argument('--model', default='xiaomi/mimo-v2.5', help='OpenRouter model id for the executor agents')
    ap.add_argument('--judge-model', default=None, help='model for the judge (default: --model)')
    ap.add_argument('--runs', type=int, default=1, help='episodes per scenario (default 1)')
    ap.add_argument('--concurrency', type=int, default=4, help='agents to run at once (default 4)')
    ap.add_argument('--out', default='orchestrator.jsonl', help='JSONL for judged episodes')
    ap.add_argument('--api-key', default=os.environ.get('OPENROUTER_API_KEY'))
    ap.add_argument('--base-url', default='https://openrouter.ai/api/v1')
    ap.add_argument('--temperature', type=float, default=0.2)
    ap.add_argument('--max-steps', type=int, default=30)
    ap.add_argument('--seed', type=int, default=None)
    ap.add_argument('--reasoning', action='store_true')
    ap.add_argument('--no-judge', action='store_true', help='skip the LLM judge (deterministic verdicts only)')
    ap.add_argument('--mcp', nargs='?', const='mcp.json', default=None, metavar='CONFIG',
                    help='connect the MCP servers in CONFIG so workflows using MCP tools can run')
    args = ap.parse_args()

    if not args.api_key:
        sys.exit('No API key. Set OPENROUTER_API_KEY or pass --api-key.')

    root = Path(__file__).resolve().parent.parent
    workflows, skipped = discover(root, only=set(args.workflow) if args.workflow else None)
    for name, why in skipped:
        print(f'skipping {name}: {why}')
    if not workflows:
        sys.exit('no runnable workflows found (need environments/<x>/env.py with SCENARIOS + a matching export)')

    mcp = None
    if args.mcp:
        from mcp_client import MCPManager, merge_tools
        cfg = Path(args.mcp)
        if not cfg.exists():
            cfg = root / args.mcp
        mcp = MCPManager(cfg, cwd=root)
        for sname, err in mcp.errors.items():
            print(f"mcp: server '{sname}' failed: {err}")
        print(f'mcp: {len(mcp.exposed_names())} tool(s) from {len(mcp.servers)} server(s)')

    # per-workflow toolsets, and the MCP tools each one needs
    jobs = []
    for wf in workflows:
        base_tools = json.loads((wf['export'] / 'tools.json').read_text(encoding='utf-8'))
        extra, aux = ([], set())
        if mcp is not None:
            extra, aux = merge_tools(base_tools, mcp)
        needed = getattr(wf['env'], 'MCP_TOOLS', None) or []
        missing = [n for n in needed if mcp is None or not mcp.owns(n)]
        if missing:
            print(f"skipping {wf['env_dir'].name}: needs MCP tools {missing} (run with --mcp)")
            continue
        wf['tools'] = base_tools + extra + DEFAULT_TOOLS
        wf['tools_by_name'] = {t['function']['name']: t for t in base_tools}
        wf['intro'] = load_intro(wf['export'])
        if wf['intro'] == (None, None):
            print(f"skipping {wf['env_dir'].name}: export has no screenshot.png or workflow.txt")
            continue
        for scenario in wf['env'].SCENARIOS:
            for run in range(1, args.runs + 1):
                jobs.append({'wf': wf, 'scenario': scenario, 'run': run, 'tools': wf['tools'],
                             'tools_by_name': wf['tools_by_name'], 'intro': wf['intro'],
                             'mcp_aux': aux})
    if not jobs:
        sys.exit('nothing to run')

    client = OpenAI(base_url=args.base_url, api_key=args.api_key,
                    default_headers={'X-Title': 'flowchart-orchestrator'})
    stamp = time.strftime('%Y%m%d-%H%M%S')
    print_lock = threading.Lock()
    ran = sorted({j['wf']['name'] for j in jobs})
    print(f'orchestrating {len(ran)} workflow(s), {len(jobs)} episode(s), '
          f'{args.concurrency} at a time | model: {args.model}'
          + ('' if args.no_judge else f" | judge: {args.judge_model or args.model}"))
    for n in ran:
        print(f'  - {n}')

    t0 = time.time()
    results = []
    with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        futures = [pool.submit(run_job, j, args, client, mcp, stamp, root, print_lock)
                   for j in jobs]
        for f in as_completed(futures):
            results.append(f.result())
    elapsed = time.time() - t0

    # ---- record + report ----
    # The scoreboard is keyed by workflow NAME because that is what the architect
    # revises. Several environments can implement the same chart, so their
    # episodes are merged into one entry rather than overwriting each other.
    sb = Scoreboard(root / 'registry' / 'scoreboard.json')
    out_path = Path(args.out)
    rejected_path = out_path.with_suffix('.rejected.jsonl')
    valid_total = sum(1 for r in results if r['valid'])
    by_name = {}
    for r in results:
        by_name.setdefault(r['wf']['name'], []).append(r)
    for name, mine in by_name.items():
        envs = sorted({r['wf']['env_dir'].name for r in mine})
        exports = sorted({r['wf']['export'].name for r in mine})
        sb.record_run(name, ', '.join(envs), ', '.join(exports), args.model, mine)
    sb.save()

    for r in results:
        entry = {
            'id': f"orch-{stamp}-{r['wf']['env_dir'].name}-{r['scenario']}-r{r['run']}",
            'kind': 'orchestrator', 'flowchart': r['wf']['name'], 'env': r['wf']['env_dir'].name,
            'export': r['wf']['export'].name, 'model': args.model, 'scenario': r['scenario'],
            'path_id': r['path_id'], 'run': r['run'], 'task': r['task'],
            'tool_sequence_pattern': r['pattern'], 'tool_calls': r['calls'],
            'end_task': r.get('end_task'), 'valid': r['valid'],
            'matched_path_id': r['matched_path_id'], 'state_check': r['state_error'] or 'ok',
            'judge': {'verdict': r['verdict'], 'fault': r['fault'], 'diagnosis': r['diagnosis'],
                      'workflow_fixes': r['fixes']},
            'tools': r['wf'].get('tools'),
            'messages': strip_image(r['messages'], str(r['wf']['export'] / 'screenshot.png')),
            'created_at': time.strftime('%Y-%m-%dT%H:%M:%S'),
        }
        target = out_path if r['valid'] else rejected_path
        with target.open('a', encoding='utf-8') as f:
            f.write(json.dumps(entry, ensure_ascii=False) + '\n')

    print(f'\n{"workflow":<28}{"passed":>9}{"rate":>7}   faults')
    for name, mine in sorted(by_name.items()):
        ok = sum(1 for r in mine if r['valid'])
        faults = {}
        for r in mine:
            if not r['valid']:
                faults[r['fault']] = faults.get(r['fault'], 0) + 1
        fault_s = ', '.join(f'{k}x{v}' for k, v in faults.items()) or '-'
        print(f"{name[:27]:<28}{str(ok) + '/' + str(len(mine)):>9}"
              f"{str(round(100 * ok / len(mine))) + '%':>7}   {fault_s}")

    needs_work = [n for n in sb.names() if sb.open_feedback(n)]
    print(f'\n{valid_total}/{len(results)} episode(s) passed in {elapsed:.0f}s '
          f'-> {out_path}' + (f', failures -> {rejected_path}' if valid_total < len(results) else ''))
    print(f'scoreboard: {sb.path}')
    if needs_work:
        print('\nworkflows with workflow-fault feedback for the architect:')
        for n in needs_work:
            fixes = sum(len(f.get('fixes') or []) for f in sb.open_feedback(n))
            print(f'  - {n}: {len(sb.open_feedback(n))} finding(s), {fixes} suggested fix(es)')
        print('  revise one with: python agent/architect.py --chart <id> --feedback')
    if mcp is not None:
        mcp.close()


if __name__ == '__main__':
    main()
