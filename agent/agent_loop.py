"""Agent loop: run an LLM against an exported flowchart and collect a dataset.

For each path in paths.json the model is shown the flowchart screenshot and
given the tools from tools.json. Tool results steer it along the target path
(the "outcome" field names the arrow label to follow; loop nodes are made to
repeat a random number of times). The verifier then checks the model's actual
tool-call sequence, and valid episodes are appended to a JSONL dataset.

Usage:
    set OPENROUTER_API_KEY=sk-or-...
    python agent/agent_loop.py                          # newest folder in exports/
    python agent/agent_loop.py --export exports/Order_processing_2026-07-15T10-00-00
    python agent/agent_loop.py --model anthropic/claude-sonnet-4.5 --runs 3 --out dataset.jsonl
"""
import argparse
import base64
import copy
import json
import os
import random
import sys
import threading
import time
from pathlib import Path

from openai import OpenAI

from environment import resolve_path
from verifier import matches_pattern, verify

SYSTEM_PROMPT = """You are a workflow-execution agent. The user gives you a flowchart image describing a workflow.

Rules:
- Follow the flowchart exactly, starting from the start node.
- A node annotated with "gear tool_name" below it requires calling that tool. Nodes without a tool annotation are pass-through steps.
- Call exactly ONE tool at a time, then wait for its result.
- Tool results may contain an "outcome" field. Match its value against the labels on the flowchart's outgoing arrows to decide where to go next.
- An arrow that points back to the same node is a loop: if the outcome matches the loop arrow's label, call that same tool again.
- Use only information that is actually available — the flowchart, the task input, and previous tool results — for tool arguments. Never invent values, and never ask the user questions.
- Some available tools may be general-purpose helpers that do not appear on the flowchart. You may call one when a workflow step genuinely needs information from it, but the flowchart's own tool steps must still be executed exactly, in order.
- When the workflow reaches an end node, call end_task with status "completed".
- If you cannot proceed — for example a tool requires an argument whose value is not available anywhere — call end_task with status "aborted" and say what is missing.

## Using the think tool
Before taking any action or responding after receiving tool results, use the think tool as a scratchpad to:
- List the specific rules that apply to the current request
- Check if all required information is collected
- Verify that the planned action complies with all policies
- Iterate over tool results for correctness

The think tool does not obtain new information or change any state — it only records your reasoning. Use it whenever complex reasoning or working memory is helpful, then proceed with the actual workflow tool call."""

END_TASK_TOOL = {
    'type': 'function',
    'function': {
        'name': 'end_task',
        'description': 'Close the task. Call with status "completed" when the workflow reaches an end node, '
                       'or status "aborted" when you cannot proceed (e.g. required information is not available).',
        'parameters': {
            'type': 'object',
            'properties': {
                'status': {'type': 'string', 'enum': ['completed', 'aborted']},
                'reason': {'type': 'string', 'description': 'One line: why the task is being closed, or what is missing.'},
            },
            'required': ['status', 'reason'],
        },
    },
}

THINK_TOOL = {
    'type': 'function',
    'function': {
        'name': 'think',
        'description': 'Use the tool to think about something. It will not obtain new information or change '
                       'the database, but just append the thought to the log. Use it when complex reasoning '
                       'or some cache memory is needed.',
        'parameters': {
            'type': 'object',
            'properties': {
                'thought': {'type': 'string', 'description': 'A thought to think about.'},
            },
            'required': ['thought'],
        },
    },
}

# default tools appended to every chart's own tools.json
DEFAULT_TOOLS = [THINK_TOOL, END_TASK_TOOL]
DEFAULT_TOOL_NAMES = {'think', 'end_task'}  # not part of any workflow path


class Tracer:
    """Appends one JSON event per line to a trace file, flushed immediately so
    the trace viewer can follow along in real time. Writes are locked so a
    tracer can be shared by concurrent episodes without interleaving lines."""

    def __init__(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._f = path.open('a', encoding='utf-8')
        self._lock = threading.Lock()

    def emit(self, event_type, **data):
        rec = {'type': event_type, 'ts': time.strftime('%H:%M:%S'), **data}
        line = json.dumps(rec, ensure_ascii=False) + '\n'
        with self._lock:
            self._f.write(line)
            self._f.flush()


def extract_reasoning(msg):
    """Reasoning text from an OpenRouter response message, if any."""
    r = getattr(msg, 'reasoning', None)
    if r:
        return r
    details = getattr(msg, 'reasoning_details', None) or []
    texts = []
    for d in details:
        if isinstance(d, dict):
            t = d.get('text') or d.get('summary')
            if t:
                texts.append(t)
    return '\n'.join(texts) or None


def build_plan(path, rng, loop_min, loop_max):
    """Expand a path into the exact tool calls we expect, plus the steering
    result to return for each call."""
    steps = path['steps']
    plan = []  # list of (tool_name, result_dict)
    for idx, s in enumerate(steps):
        if 'tool' not in s:
            continue
        # The arrow label that routes from this tool to the next one: it can
        # sit on the tool's own step or on decision steps in between.
        outcome = None
        for later in steps[idx:]:
            if later is not s and 'tool' in later:
                break
            if later.get('outcome'):
                outcome = later['outcome']
                break
        repeats = rng.randint(loop_min, loop_max) if s.get('loop') else 1
        loop_outcome = s.get('loop_condition', 'repeat')
        for k in range(repeats):
            result = {'status': 'ok'}
            if k < repeats - 1:
                result['outcome'] = loop_outcome
            elif outcome:
                result['outcome'] = outcome
            plan.append((s['tool'], result))
    return plan


def chat(client, model, messages, tools, temperature, retries=2, want_reasoning=False,
         tool_choice='auto'):
    """One completion call with retries; OpenRouter can return errors in-body
    (choices = None) as well as raise."""
    # our transcript keeps a 'reasoning' key on assistant messages — strip it
    # before sending, providers may reject unknown fields
    send = [{k: v for k, v in m.items() if k != 'reasoning'} for m in messages]
    extra = {'extra_body': {'reasoning': {'enabled': True}}} if want_reasoning else {}
    for attempt in range(retries + 1):
        try:
            resp = client.chat.completions.create(
                model=model, messages=send, tools=tools,
                tool_choice=tool_choice, temperature=temperature, **extra,
            )
            if resp.choices:
                return resp
            err = getattr(resp, 'error', None) or 'response had no choices'
        except Exception as e:
            if attempt == retries:
                raise
            err = e
        print(f'  retrying after error: {err}')
        time.sleep(2 * (attempt + 1))
    raise RuntimeError(f'API kept failing: {err}')


def run_episode(client, model, image_data_url, tools, plan, temperature, max_steps,
                tracer=None, want_reasoning=False, task=None, executor=None,
                system_prompt=None, intro=None, aux_executor=None, aux_names=frozenset()):
    """Drive one conversation until end_task or the step budget. Returns (messages, calls).

    Tool results come from `executor(name, args)` when given (a real environment),
    otherwise from the steering plan. `image_data_url` may be None for text-only
    workflows (e.g. the architect), and `system_prompt`/`intro` override the defaults.
    Tools in `aux_names` (e.g. injected MCP tools that are not part of the workflow)
    are dispatched live to `aux_executor` without advancing the steering plan."""
    if intro is None:
        intro = 'Here is the workflow flowchart. Execute it from the start node using the available tools.'
    if task:
        intro += '\n\nTask input: ' + task
    user_content = [{'type': 'text', 'text': intro}]
    if image_data_url:
        user_content.append({'type': 'image_url', 'image_url': {'url': image_data_url}})
    messages = [
        {'role': 'system', 'content': system_prompt or SYSTEM_PROMPT},
        {'role': 'user', 'content': user_content},
    ]
    calls = []
    steps = 0
    plan_i = 0  # index into the steering plan; advances only on real workflow calls
    while steps < max_steps:
        resp = chat(client, model, messages, tools, temperature, want_reasoning=want_reasoning)
        msg = resp.choices[0].message
        tool_calls = msg.tool_calls or []
        reasoning = extract_reasoning(msg)
        amsg = {
            'role': 'assistant',
            'content': msg.content,
            'tool_calls': [tc.model_dump(exclude_none=True) for tc in tool_calls] or None,
        }
        if reasoning:
            amsg['reasoning'] = reasoning
        messages.append(amsg)
        if tracer:
            tracer.emit('assistant', content=msg.content, reasoning=reasoning,
                        tool_calls=[{'name': tc.function.name, 'arguments': tc.function.arguments}
                                    for tc in tool_calls])
        if not tool_calls:
            break
        for tc in tool_calls:
            name = tc.function.name
            try:
                args = json.loads(tc.function.arguments or '{}')
            except json.JSONDecodeError:
                args = {'_raw': tc.function.arguments}
            calls.append({'name': name, 'arguments': args})
            if name == 'end_task':
                result = {'status': 'ok', 'note': 'task closed'}
                messages.append({'role': 'tool', 'tool_call_id': tc.id, 'content': json.dumps(result)})
                if tracer:
                    tracer.emit('tool_result', name=name, result=result,
                                call_index=len(calls), expected=None)
                return messages, calls
            if name == 'think':
                # scratchpad only: log it, don't touch the plan/steering or the environment
                result = {'status': 'ok', 'logged': True}
                messages.append({'role': 'tool', 'tool_call_id': tc.id, 'content': json.dumps(result)})
                if tracer:
                    tracer.emit('tool_result', name=name, result=result,
                                call_index=len(calls), expected=None)
                steps += 1
                continue
            if name in aux_names:
                # auxiliary (MCP) tool: answered live by its server, not part of
                # the workflow path — the steering plan does not advance
                result = aux_executor(name, args) if aux_executor is not None else \
                    {'status': 'error', 'error': f'no executor for auxiliary tool {name!r}'}
                messages.append({'role': 'tool', 'tool_call_id': tc.id, 'content': json.dumps(result, ensure_ascii=False)})
                if tracer:
                    tracer.emit('tool_result', name=name, result=result,
                                call_index=len(calls), expected=None)
                steps += 1
                continue
            if executor is not None:
                result = executor(name, args)
                expected_name = None
            elif plan_i < len(plan) and plan[plan_i][0] == name:
                result = plan[plan_i][1]
                expected_name = plan[plan_i][0]
            else:
                result = {'status': 'error', 'error': f"unexpected tool call '{name}'"}
                expected_name = plan[plan_i][0] if plan_i < len(plan) else None
            messages.append({'role': 'tool', 'tool_call_id': tc.id, 'content': json.dumps(result, ensure_ascii=False)})
            if tracer:
                tracer.emit('tool_result', name=name, result=result, call_index=plan_i + 1,
                            expected=expected_name)
            plan_i += 1
            steps += 1
    return messages, calls


def strip_image(messages, image_ref):
    """Deep-copy messages, replacing base64 image URLs with a file reference."""
    out = copy.deepcopy(messages)
    for m in out:
        if isinstance(m.get('content'), list):
            for part in m['content']:
                url = part.get('image_url', {}).get('url', '') if isinstance(part, dict) else ''
                if url.startswith('data:'):
                    part['image_url']['url'] = image_ref
    return out


def newest_export(root):
    dirs = [d for d in Path(root).iterdir() if d.is_dir() and (d / 'paths.json').exists()]
    if not dirs:
        sys.exit(f'No export folders with paths.json found in {root}. Click Export in the app first.')
    return max(dirs, key=lambda d: d.stat().st_mtime)


def run_env_mode(args, env, EnvSession, base_tools, tools, paths_doc, export_dir,
                 image_path, image_data_url, client, rng, tracer, save, workflow_text=None,
                 mcp=None, mcp_aux=frozenset()):
    """Episodes against a real sqlite-backed environment: each scenario seeds a
    fresh database arranged so the data routes the agent down its target path.
    Validity = call sequence matches the target path's pattern + end_task
    completed + the final database state passes the scenario's check.

    With `mcp`, workflow tools that have no env handler are dispatched to their
    MCP server, and injected non-workflow MCP tools (`mcp_aux`) are answered
    live but excluded from path verification."""
    tools_by_name = {t['function']['name']: t for t in base_tools}
    exempt = DEFAULT_TOOL_NAMES | set(mcp_aux)
    handlers = getattr(env, 'HANDLERS', {})
    # architect-designed workflows have no screenshot: show the flow as text instead
    text_intro = None
    if image_data_url is None and workflow_text:
        text_intro = ('Here is the workflow, in text form. Execute it from the start node using the '
                      'available tools.\n\n' + workflow_text)

    for scenario in env.SCENARIOS:
        target_path, perr = resolve_path(scenario, paths_doc)
        if target_path is None:
            sys.exit(f"scenario '{scenario['name']}': {perr}")
        target_id = target_path['id']
        pattern = target_path.get('tool_sequence_pattern') or target_path['tool_sequence']
        for run in range(1, args.runs + 1):
            session = EnvSession(env, tools_by_name, rng, scenario)

            def dispatch(name, call_args, _session=session):
                # workflow tool with no sqlite handler but an MCP owner -> live MCP call
                if mcp is not None and name not in handlers and mcp.owns(name):
                    return mcp.call(name, call_args)
                return _session.call(name, call_args)

            print(f"\nscenario '{scenario['name']}' run {run} (target path #{target_id})")
            print(f'  task:      {session.task}')
            print(f'  expecting  {pattern} + end_task')
            tracer.emit('episode_start', path_id=target_id, run=run,
                        scenario=scenario['name'], task=session.task,
                        expected=pattern + ['end_task'])
            try:
                messages, calls = run_episode(
                    client, args.model, image_data_url, tools, [],
                    args.temperature, max_steps=args.max_steps,
                    tracer=tracer, want_reasoning=args.reasoning,
                    task=session.task, executor=dispatch, intro=text_intro,
                    aux_executor=mcp.call if mcp is not None else None, aux_names=mcp_aux,
                )
            except Exception as e:
                print(f'  API error, skipping: {e}')
                tracer.emit('error', message=str(e))
                session.close()
                continue

            names = [c['name'] for c in calls]
            workflow_calls = [n for n in names if n not in exempt]
            ended = bool(calls) and calls[-1]['name'] == 'end_task'
            end_args = calls[-1]['arguments'] if ended else None
            end_status = (end_args or {}).get('status')
            state_err = session.check()
            session.close()
            matched = verify(workflow_calls, paths_doc)
            valid = (end_status == 'completed' and matched is not None
                     and matched['id'] == target_id and state_err is None)
            print(f'  got        {names}')
            print(f'  end_task: {end_status or "not called"} | db state: {state_err or "OK"} | valid: {valid}' +
                  (f' (matches path #{matched["id"]})' if matched else ' (matches no path)'))
            tracer.emit('episode_end', path_id=target_id, run=run, valid=valid, got=names,
                        end_status=end_status, state_error=state_err,
                        matched_path_id=matched['id'] if matched else None)

            save({
                'id': f'{export_dir.name}#env-{scenario["name"]}r{run}',
                'flowchart': paths_doc.get('flowchart'),
                'image': str(image_path),
                'model': args.model,
                'env': env.NAME,
                'scenario': scenario['name'],
                'path_id': target_id,
                'task': session.task,
                'tool_sequence_pattern': pattern,
                'tool_calls': calls,
                'end_task': end_args,
                'valid': valid,
                'matched_path_id': matched['id'] if matched else None,
                'state_check': state_err or 'ok',
                'mcp_tools': sorted(mcp.exposed_names()) if mcp is not None else None,
                'tools': tools,
                'messages': strip_image(messages, str(image_path)),
                'created_at': time.strftime('%Y-%m-%dT%H:%M:%S'),
            }, valid)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--export', help='export folder (screenshot.png + tools.json + paths.json); default: newest in exports/')
    ap.add_argument('--model', default='xiaomi/mimo-v2.5', help='OpenRouter model id (must support vision + tools)')
    ap.add_argument('--runs', type=int, default=1, help='episodes per path (default 1)')
    ap.add_argument('--out', default='dataset.jsonl', help='output JSONL for valid episodes')
    ap.add_argument('--api-key', default=os.environ.get('OPENROUTER_API_KEY'), help='defaults to OPENROUTER_API_KEY env var')
    ap.add_argument('--base-url', default='https://openrouter.ai/api/v1')
    ap.add_argument('--temperature', type=float, default=0.2)
    ap.add_argument('--loop-min', type=int, default=2, help='min repetitions for a loop node')
    ap.add_argument('--loop-max', type=int, default=4, help='max repetitions for a loop node')
    ap.add_argument('--seed', type=int, default=None)
    ap.add_argument('--reasoning', action='store_true',
                    help="request reasoning via OpenRouter's reasoning param (needs a reasoning-capable model)")
    ap.add_argument('--task', default=None,
                    help='task input given to the agent (the concrete values tools need, '
                         'e.g. "Order ORD-1001: 2x USB-C cable, card ending 4242")')
    ap.add_argument('--env', default=None,
                    help='run against a real sqlite-backed environment instead of steered results: '
                         'folder name in environments/ or a path (e.g. order-processing). '
                         'Scenarios in the environment define the task input and the expected path.')
    ap.add_argument('--max-steps', type=int, default=30,
                    help='step budget per episode in --env mode (default 30)')
    ap.add_argument('--mcp', nargs='?', const='mcp.json', default=None, metavar='CONFIG',
                    help='connect the MCP servers in CONFIG (default mcp.json at repo root), '
                         'inject their tools into the episode toolset, and dispatch their '
                         'calls live. MCP tools sharing a workflow tool name become that '
                         "tool's implementation; the rest are auxiliary (not path-verified).")
    args = ap.parse_args()

    if not args.api_key:
        sys.exit('No API key. Set OPENROUTER_API_KEY or pass --api-key.')

    root = Path(__file__).resolve().parent.parent

    env = None
    if args.env:
        from environment import load_env, EnvSession
        env_dir = Path(args.env)
        if not env_dir.exists():
            env_dir = root / 'environments' / args.env
        env = load_env(env_dir)

    if args.export:
        export_dir = Path(args.export)
    elif env is not None and getattr(env, 'EXPORT', None):
        # newest export produced from the flowchart this environment implements
        candidates = [d for d in (root / 'exports').iterdir()
                      if d.is_dir() and d.name.startswith(env.EXPORT) and (d / 'paths.json').exists()]
        if not candidates:
            sys.exit(f"no export folder starting with '{env.EXPORT}' found in exports/")
        export_dir = max(candidates, key=lambda d: d.stat().st_mtime)
    else:
        export_dir = newest_export(root / 'exports')
    image_path = export_dir / 'screenshot.png'
    # end_task is a default tool: always appended to the chart's own tools
    base_tools = json.loads((export_dir / 'tools.json').read_text(encoding='utf-8'))

    mcp, mcp_aux, mcp_extra = None, set(), []
    if args.mcp:
        from mcp_client import MCPManager, merge_tools
        cfg = Path(args.mcp)
        if not cfg.exists():
            cfg = root / args.mcp
        mcp = MCPManager(cfg, cwd=root)
        for sname, err in mcp.errors.items():
            print(f"mcp: server '{sname}' failed: {err}")
        mcp_extra, mcp_aux = merge_tools(base_tools, mcp)
        routed = sorted(mcp.exposed_names() - mcp_aux)
        print(f'mcp: {len(mcp.exposed_names())} tool(s) from {len(mcp.servers)} server(s)'
              + (f' | injected as auxiliary: {sorted(mcp_aux)}' if mcp_aux else '')
              + (f' | implementing workflow tools: {routed}' if routed else ''))

    tools = base_tools + mcp_extra + DEFAULT_TOOLS

    # an assembled env may rely on MCP-implemented workflow tools
    env_mcp_tools = (getattr(env, 'MCP_TOOLS', None) or []) if env is not None else []
    if env_mcp_tools:
        unreachable = [n for n in env_mcp_tools if mcp is None or not mcp.owns(n)]
        if unreachable:
            sys.exit(f'environment {env.NAME!r} dispatches {unreachable} to MCP servers: '
                     'run with --mcp (and check those servers expose the tools)')
    paths_doc = json.loads((export_dir / 'paths.json').read_text(encoding='utf-8'))
    # app exports have a screenshot; architect-designed workflows have workflow.txt instead
    workflow_text = None
    if image_path.exists():
        image_data_url = 'data:image/png;base64,' + base64.b64encode(image_path.read_bytes()).decode()
    else:
        image_data_url = None
        wf = export_dir / 'workflow.txt'
        if not wf.exists():
            sys.exit(f'no screenshot.png or workflow.txt in {export_dir}')
        workflow_text = wf.read_text(encoding='utf-8')

    client = OpenAI(base_url=args.base_url, api_key=args.api_key,
                    default_headers={'X-Title': 'flowchart-agent'})
    rng = random.Random(args.seed)

    tracer = Tracer(root / 'traces' / f'{time.strftime("%Y%m%d-%H%M%S")}_{export_dir.name}.jsonl')
    tracer.emit('run_start', flowchart=paths_doc.get('flowchart'), model=args.model,
                export=export_dir.name, image=str(image_path.resolve()),
                paths=len(paths_doc['paths']), runs=args.runs,
                env=env.NAME if env is not None else None,
                mcp=sorted(mcp.exposed_names()) if mcp is not None else None)

    mode = f'env: {env.NAME} ({len(env.SCENARIOS)} scenarios)' if env is not None \
        else f'{len(paths_doc["paths"])} path(s), steered'
    print(f'flowchart: {paths_doc.get("flowchart")} | {mode} | model: {args.model}')
    print(f'trace: {tracer.path}  (open with: python agent/trace_viewer.py)')
    valid_count = invalid_count = 0
    out_path = Path(args.out)
    rejected_path = out_path.with_suffix('.rejected.jsonl')

    def save(entry, valid):
        nonlocal valid_count, invalid_count
        target = out_path if valid else rejected_path
        with target.open('a', encoding='utf-8') as f:
            f.write(json.dumps(entry, ensure_ascii=False) + '\n')
        if valid:
            valid_count += 1
        else:
            invalid_count += 1

    if env is not None:
        run_env_mode(args, env, EnvSession, base_tools, tools, paths_doc, export_dir,
                     image_path, image_data_url, client, rng, tracer, save,
                     workflow_text=workflow_text, mcp=mcp, mcp_aux=mcp_aux)
        tracer.emit('run_end', valid=valid_count, invalid=invalid_count, out=str(out_path))
        if mcp is not None:
            mcp.close()
        print(f'\ndone: {valid_count} valid -> {out_path}' +
              (f', {invalid_count} invalid -> {rejected_path}' if invalid_count else ''))
        return

    for path in paths_doc['paths']:
        for run in range(1, args.runs + 1):
            plan = build_plan(path, rng, args.loop_min, args.loop_max)
            plan_names = [name for name, _ in plan]
            label = f'path #{path["id"]} run {run}'
            expected = plan_names + ['end_task']
            print(f'\n{label}: expecting {expected}')
            tracer.emit('episode_start', path_id=path['id'], run=run, expected=expected)
            try:
                messages, calls = run_episode(
                    client, args.model, image_data_url, tools, plan,
                    args.temperature, max_steps=len(plan) + 6,
                    tracer=tracer, want_reasoning=args.reasoning, task=args.task,
                    aux_executor=mcp.call if mcp is not None else None, aux_names=mcp_aux,
                )
            except Exception as e:
                print(f'  API error, skipping: {e}')
                tracer.emit('error', message=str(e))
                continue

            names = [c['name'] for c in calls]
            workflow_calls = [n for n in names if n not in DEFAULT_TOOL_NAMES and n not in mcp_aux]
            ended = bool(calls) and calls[-1]['name'] == 'end_task'
            end_args = calls[-1]['arguments'] if ended else None
            end_status = (end_args or {}).get('status')
            valid = workflow_calls == plan_names and end_status == 'completed'
            matched = verify(workflow_calls, paths_doc)
            print(f'  got       {names}')
            print(f'  end_task: {end_status or "not called"} | valid: {valid}' +
                  (f' (matches path #{matched["id"]})' if matched else ' (matches no path)'))
            tracer.emit('episode_end', path_id=path['id'], run=run, valid=valid, got=names,
                        end_status=end_status,
                        matched_path_id=matched['id'] if matched else None)

            entry = {
                'id': f'{export_dir.name}#p{path["id"]}r{run}',
                'flowchart': paths_doc.get('flowchart'),
                'image': str(image_path),
                'model': args.model,
                'path_id': path['id'],
                'task': args.task,
                'expected_tools': plan_names,
                'tool_sequence_pattern': path.get('tool_sequence_pattern'),
                'tool_calls': calls,
                'end_task': end_args,
                'valid': valid,
                'matched_path_id': matched['id'] if matched else None,
                'mcp_tools': sorted(mcp.exposed_names()) if mcp is not None else None,
                'tools': tools,
                'messages': strip_image(messages, str(image_path)),
                'created_at': time.strftime('%Y-%m-%dT%H:%M:%S'),
            }
            save(entry, valid)

    tracer.emit('run_end', valid=valid_count, invalid=invalid_count, out=str(out_path))
    if mcp is not None:
        mcp.close()
    print(f'\ndone: {valid_count} valid -> {out_path}' +
          (f', {invalid_count} invalid -> {rejected_path}' if invalid_count else ''))


if __name__ == '__main__':
    main()
