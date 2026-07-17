"""Enumerate a workflow's paths in Python — the browser-free port of the app's
computePaths(), so architect-designed workflows (which never touch the app) can
produce the paths.json the assembler and scenario designer consume.

A self-edge (node -> itself) marks a loop node: it is not traversed; it means
the node's tool may be called several times in a row (a trailing "+" in
tool_sequence_pattern). Decision branch labels become each step's `outcome`.

    python agent/paths.py --chart 1                       # from a live app chart
    python agent/paths.py --file workflow.json            # from a saved doc
    python agent/paths.py --file workflow.json --emit exports/my-flow_2026   # write an export folder

`--emit DIR` writes tools.json + paths.json + workflow.txt (a text stand-in for
the screenshot) so an architect-designed workflow can run through assemble_env,
scenario_designer, and agent_loop --env without the app.
"""
import argparse
import json
import sys
import time
import urllib.request
from pathlib import Path

MAX_PATHS = 500
YELLOW = '#FFD644'


def _role(node):
    if node.get('type') == 'diamond':
        return 'decision'
    if (node.get('color') or '').upper() == YELLOW:
        return 'terminal'
    return 'process'


def compute_paths(doc):
    """Return the paths.json structure for a workflow doc {name, nodes, edges, tools}."""
    nodes_by_id = {n['id']: n for n in doc['nodes']}
    tools_by_id = {t['id']: t for t in doc.get('tools', [])}

    self_loops, outgoing = {}, {}
    for e in doc['edges']:
        if e['from_node'] == e['to_node']:
            self_loops[e['from_node']] = e
            continue
        outgoing.setdefault(e['from_node'], []).append(e)

    has_incoming = {e['to_node'] for outs in outgoing.values() for e in outs}
    starts = [n for n in doc['nodes'] if n['id'] not in has_incoming]

    paths = []

    def walk(node_id, used_edges, steps):
        if len(paths) >= MAX_PATHS:
            return
        n = nodes_by_id.get(node_id)
        if not n:
            return
        step = {'node': n.get('text', n['id']),
                'type': 'decision' if n.get('type') == 'diamond' else 'action'}
        tool = tools_by_id.get(n.get('tool_id'))
        if tool:
            step['tool'] = tool['name']
        loop = self_loops.get(n['id'])
        if loop:
            step['loop'] = True
            if loop.get('label'):
                step['loop_condition'] = loop['label']
        outs = [e for e in outgoing.get(n['id'], []) if e['id'] not in used_edges]
        if not outs:
            paths.append(steps + [step])
            return
        for e in outs:
            branch = dict(step, outcome=e['label']) if e.get('label') else step
            walk(e['to_node'], used_edges | {e['id']}, steps + [branch])

    for s in starts:
        walk(s['id'], set(), [])

    return {
        'flowchart': doc.get('name'),
        'exported_at': time.strftime('%Y-%m-%dT%H:%M:%S'),
        'notes': ('Steps with "loop": true may repeat. In tool_sequence_pattern a trailing + means that '
                  'tool may be called one or more times in a row; all other tools must be called exactly '
                  'once, in order.'),
        'paths': [{
            'id': i + 1,
            'steps': steps,
            'tool_sequence': [s['tool'] for s in steps if s.get('tool')],
            'tool_sequence_pattern': [s['tool'] + ('+' if s.get('loop') else '') for s in steps if s.get('tool')],
        } for i, steps in enumerate(paths)],
    }


def to_openai_tools(doc):
    return [{'type': 'function', 'function': {
        'name': t['name'], 'description': t.get('description', ''), 'parameters': t.get('parameters', {})}}
        for t in doc.get('tools', [])]


def workflow_text(doc):
    """A text stand-in for the screenshot, describing the flow for the executor agent."""
    tool_name = {t['id']: t['name'] for t in doc.get('tools', [])}
    lines = [f"Workflow: {doc.get('name', '(unnamed)')}", '', 'Nodes:']
    for n in doc['nodes']:
        tid = n.get('tool_id')
        tool = f" — calls tool {tool_name.get(tid, tid)}" if tid else ''
        lines.append(f"  [{n['id']}] {_role(n)}: {n.get('text', '')!r}{tool}")
    lines.append('')
    lines.append('Arrows (label = branch to follow when a tool result outcome matches it):')
    for e in doc['edges']:
        if e['from_node'] == e['to_node']:
            lines.append(f"  {e['from_node']} loops on itself" + (f" while \"{e['label']}\"" if e.get('label') else ''))
        else:
            lbl = f"  \"{e['label']}\"" if e.get('label') else ''
            lines.append(f"  {e['from_node']} -> {e['to_node']}{lbl}")
    return '\n'.join(lines)


def write_export(doc, out_dir):
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / 'tools.json').write_text(json.dumps(to_openai_tools(doc), indent=2), encoding='utf-8')
    (out_dir / 'paths.json').write_text(json.dumps(compute_paths(doc), indent=2), encoding='utf-8')
    (out_dir / 'workflow.txt').write_text(workflow_text(doc), encoding='utf-8')
    return out_dir


def doc_from_chart(app_url, chart_id):
    with urllib.request.urlopen(f'{app_url}/api/flowcharts/{chart_id}', timeout=10) as r:
        return json.load(r)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument('--chart', type=int, help='live app chart id')
    src.add_argument('--file', help='workflow doc JSON ({name, nodes, edges, tools})')
    ap.add_argument('--app-url', default='http://localhost:3000')
    ap.add_argument('--out', help='write paths.json here (default: print)')
    ap.add_argument('--emit', help='write a full export folder (tools.json + paths.json + workflow.txt) here')
    args = ap.parse_args()

    doc = doc_from_chart(args.app_url, args.chart) if args.chart else \
        json.loads(Path(args.file).read_text(encoding='utf-8'))

    if args.emit:
        d = write_export(doc, args.emit)
        p = compute_paths(doc)
        print(f'wrote {d} — {len(p["paths"])} path(s), {len(doc.get("tools", []))} tool(s)')
        for pp in p['paths']:
            print(f"  path #{pp['id']}: {' -> '.join(pp['tool_sequence_pattern'])}")
        return

    result = compute_paths(doc)
    text = json.dumps(result, indent=2)
    if args.out:
        Path(args.out).write_text(text, encoding='utf-8')
        print(f'wrote {args.out} — {len(result["paths"])} path(s)')
    else:
        print(text)


if __name__ == '__main__':
    main()
