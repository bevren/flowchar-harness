"""LLM judge: explains *why* an executor episode passed or failed, and whose fault it was.

The deterministic verdict (call sequence matches the target path + end_task
completed + the scenario's database check) already decides whether an episode is
valid — that stays the dataset gate. What it cannot say is *why* a failure
happened, and that is the thing the architect needs: a workflow whose decision
branches are unlabelled fails differently from an agent that simply skipped a
step, and only the first is fixable by editing the flowchart.

So the judge reads the workflow, the scenario, the target path and the actual
call/result transcript, and returns:

    verdict  pass | fail        (its own read; the deterministic flag is ground truth)
    fault    none | workflow | agent | environment
    diagnosis                   one or two sentences
    workflow_fixes              concrete edits — only when fault == "workflow"

Only "workflow" faults become architect feedback (see scoreboard.py).
"""
import json

from agent_loop import chat

JUDGE_SYSTEM_PROMPT = """You are judging one episode of an agent executing a workflow described by a flowchart.

You are given: the workflow, the scenario's task, the tool-call sequence the workflow's target path
requires, the agent's actual tool calls with their results, and the deterministic checks (did the calls match
the path, did it close the task, did the final database state pass the scenario's check).

Decide WHY the episode ended the way it did, and assign fault to exactly one of:
- "none": the episode succeeded and nothing needs fixing.
- "workflow": the flowchart itself is at fault — a step has no tool or the wrong tool, a decision branch is
  unlabelled or its label cannot match any outcome the feeding tool returns, the routing is ambiguous or
  contradictory, a needed step is missing, or the task cannot be executed as drawn. Editing the flowchart
  would fix it.
- "agent": the workflow is sound but the agent misbehaved — skipped or repeated a step, took the wrong
  branch despite a clear outcome, invented arguments, or stopped early.
- "environment": neither — a tool errored for a reason outside the workflow's control (bad seed data, a
  failing external/MCP server, a handler bug).

Be strict about the difference: only blame "workflow" when a change to the flowchart (its nodes, edges,
branch labels, or assigned tools) is what would fix it. If the agent had everything it needed and still got
it wrong, that is "agent".

Call submit_verdict exactly once. Keep the diagnosis to one or two sentences, naming the specific node,
branch, or tool involved. Give workflow_fixes only for a "workflow" fault: each one a concrete edit, e.g.
"label the 'Urgent?' branch to 'escalate' with 'Yes'" or "assign a tool to the 'Notify customer' step"."""

JUDGE_TOOL = {
    'type': 'function',
    'function': {
        'name': 'submit_verdict',
        'description': 'Report the judgement for this episode.',
        'parameters': {
            'type': 'object',
            'properties': {
                'verdict': {'type': 'string', 'enum': ['pass', 'fail'],
                            'description': 'Did the agent execute the workflow correctly?'},
                'fault': {'type': 'string', 'enum': ['none', 'workflow', 'agent', 'environment'],
                          'description': 'Who is at fault; "none" when the episode passed.'},
                'diagnosis': {'type': 'string',
                              'description': 'One or two sentences naming the specific node/branch/tool.'},
                'workflow_fixes': {'type': 'array', 'items': {'type': 'string'},
                                   'description': 'Concrete flowchart edits; only for fault "workflow".'},
            },
            'required': ['verdict', 'fault', 'diagnosis'],
        },
    },
}

MAX_RESULT_CHARS = 400


def calls_with_results(messages):
    """Pair each tool call in a transcript with the result it received."""
    results = {}
    for m in messages:
        if m.get('role') == 'tool' and m.get('tool_call_id'):
            results[m['tool_call_id']] = m.get('content')
    out = []
    for m in messages:
        if m.get('role') != 'assistant':
            continue
        for tc in m.get('tool_calls') or []:
            fn = tc.get('function') or {}
            res = results.get(tc.get('id'))
            if isinstance(res, str) and len(res) > MAX_RESULT_CHARS:
                res = res[:MAX_RESULT_CHARS] + '…(truncated)'
            out.append({'tool': fn.get('name'), 'arguments': fn.get('arguments'), 'result': res})
    return out


def transcript_text(pairs):
    lines = []
    for i, p in enumerate(pairs, 1):
        lines.append(f"{i}. {p['tool']}({p['arguments']})")
        lines.append(f"   -> {p['result']}")
    return '\n'.join(lines) or '(the agent made no tool calls)'


def judge_episode(client, model, *, workflow_name, workflow_text, scenario, task, expected,
                  messages, valid, matched_path_id, target_path_id, end_status, state_error,
                  temperature=0.0):
    """Judge one episode. Returns {verdict, fault, diagnosis, fixes} — never raises:
    a judge failure degrades to fault 'unknown' rather than losing the episode."""
    checks = [
        f"- call sequence matched the target path: {'yes' if matched_path_id == target_path_id else 'no'}"
        + (f' (it matched path #{matched_path_id} instead)' if matched_path_id and matched_path_id != target_path_id
           else ' (it matched no path in the workflow)' if not matched_path_id else ''),
        f"- end_task status: {end_status or 'never called'}",
        f"- final database state check: {state_error or 'passed'}",
        f"- deterministic verdict: {'VALID' if valid else 'INVALID'}",
    ]
    user = (f'Workflow "{workflow_name}":\n{workflow_text}\n\n'
            f"Scenario '{scenario}' — target path #{target_path_id}.\n"
            f'Task given to the agent: {task}\n\n'
            f"Tool calls the target path requires: {expected}\n\n"
            f"What the agent actually did:\n{transcript_text(calls_with_results(messages))}\n\n"
            'Deterministic checks:\n' + '\n'.join(checks) +
            '\n\nJudge this episode with submit_verdict.')
    try:
        resp = chat(client, model, [{'role': 'system', 'content': JUDGE_SYSTEM_PROMPT},
                                    {'role': 'user', 'content': user}],
                    [JUDGE_TOOL], temperature,
                    tool_choice={'type': 'function', 'function': {'name': 'submit_verdict'}})
        tc = (resp.choices[0].message.tool_calls or [None])[0]
        if tc is None:
            return {'verdict': None, 'fault': 'unknown', 'diagnosis': 'the judge returned no verdict',
                    'fixes': []}
        args = json.loads(tc.function.arguments or '{}')
    except Exception as e:
        return {'verdict': None, 'fault': 'unknown', 'diagnosis': f'judge error: {e}', 'fixes': []}
    fault = args.get('fault') or 'unknown'
    fixes = args.get('workflow_fixes') or []
    if fault != 'workflow':
        fixes = []   # only workflow faults produce architect feedback
    return {'verdict': args.get('verdict'), 'fault': fault,
            'diagnosis': (args.get('diagnosis') or '').strip(), 'fixes': fixes}
