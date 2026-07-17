"""Architect agent: reviews flowchart workflows and improves them.

Unlike the executor agent (agent_loop.py), which *runs* a workflow, the
architect *edits* one. It reviews the workflow's nodes/edges/tools, finds
issues (process steps with no tool, disconnected nodes, placeholder names,
tools with no description...), and fixes them with real editing tools:
create_tool, assign_tool, update_node, add_edge.

Two modes, sharing the same tools and the same issue detector:

    # 1. Live — improve one of your app's flowcharts; edits saved back via the API
    python agent/architect.py --chart 1

    # 2. Scenarios — seeded flawed workflows -> traces + dataset entries
    python agent/architect.py --scenarios --runs 2 --out architect.jsonl

Validity (both modes): end_task(status="completed") AND the final workflow has
no remaining issues (find_issues == []). The review tool and the grader share
find_issues, so the model can see exactly what it will be judged on.
"""
import argparse
import copy
import json
import os
import sys
import time
import urllib.error
import urllib.request
from collections import defaultdict
from pathlib import Path

from openai import OpenAI

from agent_loop import (DEFAULT_TOOLS, DEFAULT_TOOL_NAMES, Tracer, run_episode, strip_image)
from tool_registry import ToolRegistry

YELLOW = '#FFD644'  # start/end (terminal) node colour in the app

ARCHITECT_SYSTEM_PROMPT = """You are a workflow architect. You are given an agent workflow described as a
flowchart (nodes, edges, and the tools attached to nodes) and you improve it until it is ready to run.

What a good workflow looks like:
- Every PROCESS step (a node that performs an action) has exactly one tool assigned to it.
- Terminal nodes (start/end) and DECISION nodes (diamonds) never have tools.
- Every node is connected into the flow (no disconnected nodes).
- Every branch leaving a decision node is labelled (e.g. "Yes"/"No").
- A decision routes on the outcome of the tool feeding it, so that tool must declare `outcomes` equal to the
  decision's branch labels. If a process step leads into a decision, give its tool `outcomes` = that decision's
  branch labels (create_tool with `outcomes`, or call create_tool again on the tool to set them), and make the
  branch labels match. This is what lets the tool maker return the right outcome and the workflow route.
- No node has placeholder text (empty, "TODO", "FIXME", "???").
- Every tool has a clear description and a valid JSON-Schema `parameters` object.

Reusing the shared tool library:
- You are given a tool library — every tool that already exists across all workflows, and whether it is
  already implemented. ALWAYS prefer an existing tool over inventing a new one: if a library tool fits a
  step, call create_tool with that exact name to reuse it (its stored definition is used), then assign_tool.
- Tools marked "implemented via MCP" are provided live by external MCP servers. They are just as reusable
  as any other implemented tool — assign them to process nodes exactly the same way.
- If discover_mcp_tools / import_mcp_tool are available, more tools exist on connected MCP servers that are
  NOT in the library yet. Search them with discover_mcp_tools using keywords from the task (e.g. a git task
  -> query "git"), and import_mcp_tool ONLY the ones a step in THIS workflow needs. Do not import unrelated
  MCP tools. Once imported, an MCP tool is assigned like any other.
- Only invent a brand-new tool (a name not in the library) when nothing existing fits. New tools you create
  are added to the library for the tool maker to implement later.

Revising with run feedback:
- If get_run_feedback is available, this workflow has already been executed by agents and some episodes
  failed. Call it: each finding names the scenario that failed, what went wrong, and a suggested fix. These
  are real failures the static review cannot see (a branch label no tool ever returns, a missing step, the
  wrong tool on a node). Fix them with the editing tools, and say in end_task which findings you addressed.
- A finding may be wrong. If a suggested fix would break the workflow, do not apply it — explain why in
  end_task instead.

How to work:
1. Call review_workflow first to see the current workflow and the list of issues.
2. Fix each issue with the editing tools:
   - create_tool then assign_tool for a process step that lacks a tool. Reuse a library tool if one fits;
     otherwise name the new tool for the action the node performs (snake_case), write a one-line
     description, and give it the parameters that action needs.
   - update_node to rename a node with placeholder text.
   - add_edge to connect a disconnected node into the flow.
   - update_edge to label an unlabelled decision branch (identify the edge by its edge_id from review_workflow).
3. Call review_workflow again to confirm no issues remain.
4. Call end_task with status "completed" once the workflow has no issues, or "aborted" if an issue
   cannot be fixed with the available tools (explain which).

Do not invent tools for decision or terminal nodes. Base tool names and parameters on what each step
actually does, using the node text and the surrounding flow — never on information you don't have.

## Using the think tool
Before acting on a review result, use the think tool as a scratchpad to list the issues, decide which tool
fixes each, and check that a planned tool would not create a new issue (e.g. an empty description). The
think tool only records your reasoning; it changes nothing."""


# ---------- editing tools exposed to the model ----------

ARCHITECT_TOOLS = [
    {'type': 'function', 'function': {
        'name': 'review_workflow',
        'description': 'Return the current workflow (nodes with their roles and assigned tools, edges, and '
                       'defined tools) together with the list of outstanding issues. Call this first, and '
                       'again after edits to confirm the workflow is clean.',
        'parameters': {'type': 'object', 'properties': {}, 'required': []},
    }},
    {'type': 'function', 'function': {
        'name': 'create_tool',
        'description': 'Define a new tool for the workflow (OpenAI function-calling format). Returns its tool_id, '
                       'which you then attach to a node with assign_tool. If the tool feeds a decision node, pass '
                       "`outcomes` — the exact set of the decision's branch labels the tool may return. Calling "
                       'create_tool again for an existing tool with `outcomes` updates just its outcomes.',
        'parameters': {'type': 'object', 'properties': {
            'name': {'type': 'string', 'description': 'snake_case tool name, e.g. "check_stock"'},
            'description': {'type': 'string', 'description': 'One line describing what the tool does.'},
            'parameters': {'type': 'object', 'description': 'A JSON-Schema object: '
                           '{"type":"object","properties":{...},"required":[...]}'},
            'outcomes': {'type': 'array', 'items': {'type': 'string'},
                         'description': 'routing outcomes for a decision-feeding tool, e.g. ["In stock","Out of stock"]'},
        }, 'required': ['name']},  # description+parameters required for new tools, enforced in the handler
    }},
    {'type': 'function', 'function': {
        'name': 'assign_tool',
        'description': 'Attach an existing tool to a process node. Fails for decision or terminal nodes.',
        'parameters': {'type': 'object', 'properties': {
            'node_id': {'type': 'string'},
            'tool_id': {'type': 'string'},
        }, 'required': ['node_id', 'tool_id']},
    }},
    {'type': 'function', 'function': {
        'name': 'update_node',
        'description': 'Change a node\'s text (and optionally its colour or type). Use it to give a node a '
                       'meaningful name.',
        'parameters': {'type': 'object', 'properties': {
            'node_id': {'type': 'string'},
            'text': {'type': 'string'},
            'color': {'type': 'string', 'description': 'optional hex colour'},
            'type': {'type': 'string', 'enum': ['rect', 'diamond'], 'description': 'optional shape change'},
        }, 'required': ['node_id']},
    }},
    {'type': 'function', 'function': {
        'name': 'add_edge',
        'description': 'Connect two nodes with a directed arrow, optionally labelled (labels name decision branches).',
        'parameters': {'type': 'object', 'properties': {
            'from_node': {'type': 'string'},
            'to_node': {'type': 'string'},
            'label': {'type': 'string'},
        }, 'required': ['from_node', 'to_node']},
    }},
    {'type': 'function', 'function': {
        'name': 'update_edge',
        'description': 'Relabel an existing edge (use this to name an unlabelled decision branch). Identify the '
                       'edge by its edge_id, or by its from_node and to_node.',
        'parameters': {'type': 'object', 'properties': {
            'edge_id': {'type': 'string', 'description': 'the edge id, e.g. "e2" (from review_workflow)'},
            'from_node': {'type': 'string', 'description': 'alternative locator: the source node id'},
            'to_node': {'type': 'string', 'description': 'alternative locator: the target node id'},
            'label': {'type': 'string', 'description': 'the new branch label, e.g. "Yes" / "No"'},
        }, 'required': ['label']},
    }},
]


# extra tool, added only when the architect is revising with run feedback
ARCHITECT_FEEDBACK_TOOLS = [
    {'type': 'function', 'function': {
        'name': 'get_run_feedback',
        'description': 'Return the findings from actually running this workflow: the episodes that failed, '
                       'the judge\'s diagnosis of each, and the fixes it suggested. These are real failures '
                       'observed at run time, not static issues — fix them as well as the issues from '
                       'review_workflow.',
        'parameters': {'type': 'object', 'properties': {}, 'required': []},
    }},
]

# extra tools, added only when the architect is run with a live MCP connection,
# so it can pull in ONLY the MCP tools relevant to the task instead of all of them
ARCHITECT_MCP_TOOLS = [
    {'type': 'function', 'function': {
        'name': 'discover_mcp_tools',
        'description': 'Search the connected MCP servers for tools relevant to this workflow. Pass a query '
                       '(keywords from the task, e.g. "git commit") to narrow it; omit it to list all available '
                       'MCP tools. Returns each tool\'s name, description and server, and whether it is already '
                       'imported. Import only the ones this workflow actually needs with import_mcp_tool.',
        'parameters': {'type': 'object', 'properties': {
            'query': {'type': 'string', 'description': 'keywords to match against tool name/description'},
        }, 'required': []},
    }},
    {'type': 'function', 'function': {
        'name': 'import_mcp_tool',
        'description': 'Import one MCP tool (by its exact name from discover_mcp_tools) into this workflow and the '
                       'shared library as an already-implemented tool. Returns its tool_id, which you then attach '
                       'to a process node with assign_tool. Only import tools this workflow needs.',
        'parameters': {'type': 'object', 'properties': {
            'name': {'type': 'string', 'description': 'exact MCP tool name from discover_mcp_tools'},
        }, 'required': ['name']},
    }},
]


class ArchitectError(Exception):
    """Domain error surfaced to the model as a normal error tool result."""


# ---------- workflow analysis (shared by review_workflow and the grader) ----------

def role(node):
    if node.get('type') == 'diamond':
        return 'decision'
    if (node.get('color') or '').upper() == YELLOW:
        return 'terminal'
    return 'process'


PLACEHOLDERS = ('todo', 'fixme', '???', 'tbd', 'xxx')


def find_issues(doc):
    """All outstanding problems with a workflow. The architect's job is to make
    this return []. Only issues fixable with the editing tools are reported."""
    issues = []
    tool_ids = {t['id'] for t in doc['tools']}
    tool_by_id = {t['id']: t for t in doc['tools']}
    node_by_id = {n['id']: n for n in doc['nodes']}
    incident = defaultdict(int)
    out_edges = defaultdict(list)
    in_edges = defaultdict(list)
    for e in doc['edges']:
        incident[e['from_node']] += 1
        incident[e['to_node']] += 1
        out_edges[e['from_node']].append(e)
        in_edges[e['to_node']].append(e)
    for n in doc['nodes']:
        r = role(n)
        text = (n.get('text') or '').strip()
        if not text or any(p in text.lower() for p in PLACEHOLDERS):
            issues.append({'node': n['id'], 'kind': 'placeholder_text',
                           'detail': f"node '{n['id']}' has placeholder text {text!r}"})
        if r == 'decision':
            labels = []
            for e in out_edges[n['id']]:
                lbl = (e.get('label') or '').strip()
                if not lbl:
                    issues.append({'edge': e['id'], 'kind': 'unlabeled_branch',
                                   'detail': f"decision '{text or n['id']}' has an unlabeled branch "
                                             f"(edge {e['id']}) to '{e['to_node']}'"})
                else:
                    labels.append(lbl)
            # A decision routes on the outcome of the tool feeding it: that tool's
            # declared outcomes must be exactly this decision's branch labels.
            feeder_tool = None
            for e in in_edges[n['id']]:
                src = node_by_id.get(e['from_node'])
                if src and role(src) == 'process' and src.get('tool_id') in tool_by_id:
                    feeder_tool = tool_by_id[src['tool_id']]
                    break
            if feeder_tool is not None and labels:
                declared = feeder_tool.get('outcomes')
                if not declared:
                    issues.append({'node': n['id'], 'kind': 'undeclared_outcomes',
                                   'detail': f"tool '{feeder_tool['name']}' feeds decision '{text or n['id']}' "
                                             f"but declares no outcomes; declare outcomes = {sorted(labels)}"})
                elif set(declared) != set(labels):
                    issues.append({'node': n['id'], 'kind': 'outcome_mismatch',
                                   'detail': f"tool '{feeder_tool['name']}' outcomes {sorted(declared)} do not "
                                             f"match decision '{text or n['id']}' branch labels {sorted(labels)}"})
        if r == 'process' and not n.get('tool_id'):
            issues.append({'node': n['id'], 'kind': 'missing_tool',
                           'detail': f"process node '{text or n['id']}' has no tool assigned"})
        if n.get('tool_id') and n['tool_id'] not in tool_ids:
            issues.append({'node': n['id'], 'kind': 'dangling_tool',
                           'detail': f"node '{text or n['id']}' points at unknown tool '{n['tool_id']}'"})
        if r != 'process' and n.get('tool_id'):
            issues.append({'node': n['id'], 'kind': 'tool_on_nonprocess',
                           'detail': f"{r} node '{text or n['id']}' should not have a tool"})
        if incident[n['id']] == 0:
            issues.append({'node': n['id'], 'kind': 'disconnected_node',
                           'detail': f"node '{text or n['id']}' is not connected to the flow"})
    for t in doc['tools']:
        if not (t.get('description') or '').strip():
            issues.append({'tool': t['id'], 'kind': 'empty_description',
                           'detail': f"tool '{t['name']}' has no description"})
        params = t.get('parameters')
        if not isinstance(params, dict) or params.get('type') != 'object':
            issues.append({'tool': t['id'], 'kind': 'bad_parameters',
                           'detail': f"tool '{t['name']}' parameters must be a JSON-Schema object"})
    return issues


def describe(doc):
    """Human-readable snapshot of a workflow, for the intro and review results."""
    lines = [f"Workflow: {doc.get('name', '(unnamed)')}", '', 'Nodes:']
    tool_name = {t['id']: t['name'] for t in doc['tools']}
    for n in doc['nodes']:
        tid = n.get('tool_id')
        tool = f'{tid} ({tool_name.get(tid, "?")})' if tid else '—'
        lines.append(f"  [{n['id']}] {role(n)}: {n.get('text', '')!r}  tool={tool}")
    lines.append('')
    lines.append('Edges:')
    for e in doc['edges'] or ['(none)']:
        if isinstance(e, str):
            lines.append('  (none)')
        else:
            lbl = f"  \"{e['label']}\"" if e.get('label') else '  (no label)'
            lines.append(f"  [{e['id']}] {e['from_node']} -> {e['to_node']}{lbl}")
    lines.append('')
    lines.append('Defined tools:')
    for t in doc['tools'] or []:
        out = f"  outcomes={t['outcomes']}" if t.get('outcomes') else ''
        lines.append(f"  {t['id']} {t['name']}: {t.get('description', '') or '(no description)'}{out}")
    if not doc['tools']:
        lines.append('  (none)')
    return '\n'.join(lines)


# ---------- editable workflow + tool dispatch ----------

class ArchitectStore:
    ALLOWED = {'review_workflow', 'create_tool', 'assign_tool', 'update_node', 'add_edge', 'update_edge'}

    def __init__(self, doc, tools_by_name, registry=None, created_by='architect', mcp=None,
                 feedback=None):
        self.doc = doc
        self.tools_by_name = tools_by_name
        self.registry = registry           # shared ToolRegistry, or None
        self.created_by = created_by
        self.mcp = mcp                     # live MCPManager, or None
        self.feedback = feedback           # {'text':.., 'findings':[..]} from the scoreboard, or None
        self.allowed = set(self.ALLOWED)
        if mcp is not None:
            self.allowed |= {'discover_mcp_tools', 'import_mcp_tool'}
        if feedback:
            self.allowed.add('get_run_feedback')
        self.changes = []  # human-readable edit log for the live summary

    def _node(self, nid):
        for n in self.doc['nodes']:
            if n['id'] == nid:
                return n
        raise ArchitectError(f"no node with id '{nid}'")

    def _new_id(self, items, prefix):
        existing = {it['id'] for it in items}
        k = 1
        while f'{prefix}-{k}' in existing:
            k += 1
        return f'{prefix}-{k}'

    # tool handlers -------------------------------------------------
    def review_workflow(self, args):
        issues = find_issues(self.doc)
        return {'status': 'ok', 'workflow': describe(self.doc),
                'issues': [i['detail'] for i in issues], 'issue_count': len(issues)}

    def _add_to_workflow(self, name, description, parameters, outcomes=None):
        """Ensure a tool with this name is in the workflow's tool list; return its id.
        A tool already in the workflow keeps its definition, but missing outcomes are
        backfilled — otherwise reusing a library tool could never declare them."""
        for t in self.doc['tools']:
            if t['name'] == name:
                if outcomes and not t.get('outcomes'):
                    t['outcomes'] = list(outcomes)
                return t['id']
        tid = self._new_id(self.doc['tools'], 'tool')
        self.doc['tools'].append({'id': tid, 'name': name, 'description': description,
                                  'parameters': parameters, 'outcomes': list(outcomes) if outcomes else None})
        return tid

    def _wf_tool(self, name):
        for t in self.doc['tools']:
            if t['name'] == name:
                return t
        return None

    @staticmethod
    def _clean_outcomes(args):
        outcomes = args.get('outcomes')
        if outcomes is None:
            return None
        if not isinstance(outcomes, list) or not all(isinstance(o, str) and o.strip() for o in outcomes):
            raise ArchitectError('outcomes must be a list of non-empty strings')
        return [o.strip() for o in outcomes]

    def create_tool(self, args):
        name = (args.get('name') or '').strip()
        if not name:
            raise ArchitectError('tool name is required')
        outcomes = self._clean_outcomes(args)
        # Reuse a tool that already exists in the shared library rather than duplicating it.
        if self.registry and self.registry.has(name):
            reg = self.registry.get(name)
            eff_outcomes = reg.get('outcomes') or outcomes
            tid = self._add_to_workflow(name, reg['description'], reg['parameters'], eff_outcomes)
            if outcomes and not reg.get('outcomes'):
                self.registry.set_outcomes(name, outcomes)
                self.registry.save()
            self.changes.append(f'reused library tool {name} ({tid})')
            return {'status': 'ok', 'tool_id': tid, 'name': name, 'reused': True,
                    'implemented': reg['implemented'], 'outcomes': eff_outcomes}
        # Existing workflow tool: allow updating its outcomes.
        existing = self._wf_tool(name)
        if existing:
            if outcomes is None:
                raise ArchitectError(f"a tool named '{name}' already exists in this workflow")
            existing['outcomes'] = outcomes
            if self.registry and self.registry.has(name):
                self.registry.set_outcomes(name, outcomes)
                self.registry.save()
            self.changes.append(f'set outcomes on {name}: {outcomes}')
            return {'status': 'ok', 'tool_id': existing['id'], 'name': name, 'updated': True, 'outcomes': outcomes}
        params = args.get('parameters')
        if isinstance(params, str):
            try:
                params = json.loads(params)
            except json.JSONDecodeError:
                raise ArchitectError('parameters must be a JSON-Schema object')
        if not isinstance(params, dict) or params.get('type') != 'object':
            raise ArchitectError('parameters must be a JSON-Schema object like '
                                 '{"type":"object","properties":{...},"required":[...]}')
        desc = (args.get('description') or '').strip()
        if not desc:
            raise ArchitectError('description is required so the tool is self-explanatory')
        tid = self._add_to_workflow(name, desc, params, outcomes)
        if self.registry:
            self.registry.add_definition(name, desc, params, outcomes=outcomes, created_by=self.created_by)
            self.registry.save()
        self.changes.append(f'created tool {tid} ({name})')
        return {'status': 'ok', 'tool_id': tid, 'name': name, 'reused': False,
                'implemented': False, 'outcomes': outcomes}

    def assign_tool(self, args):
        n = self._node(args['node_id'])
        if role(n) != 'process':
            raise ArchitectError(f"cannot assign a tool to a {role(n)} node; only process nodes take tools")
        if not any(t['id'] == args['tool_id'] for t in self.doc['tools']):
            raise ArchitectError(f"no tool with id '{args['tool_id']}' (create it first)")
        n['tool_id'] = args['tool_id']
        self.changes.append(f"assigned {args['tool_id']} to node {n['id']}")
        return {'status': 'ok', 'node_id': n['id'], 'tool_id': args['tool_id']}

    def update_node(self, args):
        n = self._node(args['node_id'])
        touched = []
        for field in ('text', 'color', 'type'):
            if field in args and args[field] is not None:
                n[field] = args[field]
                touched.append(field)
        if not touched:
            raise ArchitectError('nothing to update: provide text, color, or type')
        self.changes.append(f"updated node {n['id']} ({', '.join(touched)})")
        return {'status': 'ok', 'node_id': n['id'], 'updated': touched, 'text': n.get('text')}

    def add_edge(self, args):
        self._node(args['from_node'])
        self._node(args['to_node'])
        eid = self._new_id(self.doc['edges'], 'e')
        edge = {'id': eid, 'from_node': args['from_node'], 'to_node': args['to_node'],
                'from_side': 'bottom', 'to_side': 'top', 'label': args.get('label', '') or '', 'font_size': 12}
        self.doc['edges'].append(edge)
        self.changes.append(f"added edge {args['from_node']} -> {args['to_node']}")
        return {'status': 'ok', 'edge_id': eid}

    def _find_edge(self, args):
        if args.get('edge_id'):
            for e in self.doc['edges']:
                if e['id'] == args['edge_id']:
                    return e
            raise ArchitectError(f"no edge with id '{args['edge_id']}'")
        if args.get('from_node') and args.get('to_node'):
            hits = [e for e in self.doc['edges']
                    if e['from_node'] == args['from_node'] and e['to_node'] == args['to_node']]
            if not hits:
                raise ArchitectError(f"no edge from '{args['from_node']}' to '{args['to_node']}'")
            if len(hits) > 1:
                raise ArchitectError('several edges match; identify it by edge_id instead')
            return hits[0]
        raise ArchitectError('identify the edge by edge_id, or by both from_node and to_node')

    def update_edge(self, args):
        e = self._find_edge(args)
        e['label'] = args['label']
        self.changes.append(f"labelled edge {e['id']} ({e['from_node']} -> {e['to_node']}) {args['label']!r}")
        return {'status': 'ok', 'edge_id': e['id'], 'label': args['label']}

    def get_run_feedback(self, args):
        if not self.feedback:
            raise ArchitectError('no run feedback for this workflow')
        return {'status': 'ok', 'summary': self.feedback['text'],
                'findings': self.feedback['findings'], 'count': len(self.feedback['findings'])}

    # MCP discovery/import (only exposed when run with a live MCP connection) ----
    def discover_mcp_tools(self, args):
        if self.mcp is None:
            raise ArchitectError('no MCP connection for this run')
        q = (args.get('query') or '').strip().lower()
        imported = set(self.registry.mcp_names()) if self.registry else set()
        found = []
        for t in self.mcp.openai_tools():
            fn = t['function']
            server = self.mcp._route[fn['name']][0]
            hay = (fn['name'] + ' ' + fn.get('description', '')).lower()
            if q and q not in hay:
                continue
            found.append({'name': fn['name'], 'description': fn.get('description', ''),
                          'server': server, 'imported': fn['name'] in imported})
        return {'status': 'ok', 'query': args.get('query') or None,
                'count': len(found), 'mcp_tools': found}

    def import_mcp_tool(self, args):
        if self.mcp is None:
            raise ArchitectError('no MCP connection for this run')
        name = (args.get('name') or '').strip()
        if not self.mcp.owns(name):
            raise ArchitectError(f"no MCP tool named '{name}'; call discover_mcp_tools to see available names")
        fn = next(t['function'] for t in self.mcp.openai_tools() if t['function']['name'] == name)
        if self.registry:
            self.registry.sync_mcp(self.mcp, only={name})
            self.registry.save()
        tid = self._add_to_workflow(name, fn.get('description', ''), fn.get('parameters'))
        self.changes.append(f'imported MCP tool {name} ({tid})')
        return {'status': 'ok', 'tool_id': tid, 'name': name, 'source': 'mcp',
                'implemented': True, 'server': self.mcp._route[name][0]}

    def call(self, name, args):
        handler = getattr(self, name, None)
        if handler is None or name not in self.allowed:
            return {'status': 'error', 'error': f"unknown tool '{name}'"}
        schema = self.tools_by_name.get(name)
        if schema:
            required = schema['function']['parameters'].get('required', [])
            missing = [k for k in required if k not in args]
            if missing:
                return {'status': 'error', 'error': f"missing required parameter(s): {', '.join(missing)}"}
        try:
            return handler(args)
        except ArchitectError as e:
            return {'status': 'error', 'error': str(e)}


# ---------- scenarios: seeded flawed workflows ----------

def _node(nid, text, type='rect', color='#A9A3F0', tool_id=None):
    return {'id': nid, 'type': type, 'x': 0, 'y': 0, 'w': 130, 'h': 52,
            'text': text, 'color': color, 'font_size': 14, 'tool_id': tool_id}


def _edge(eid, a, b, label=''):
    return {'id': eid, 'from_node': a, 'to_node': b, 'from_side': 'bottom',
            'to_side': 'top', 'label': label, 'font_size': 12}


def scenario_fill_missing_tools():
    """A support-ticket workflow whose process steps have no tools at all."""
    doc = {'name': 'Support ticket triage', 'tools': [], 'nodes': [
        _node('start', 'New ticket', color=YELLOW),
        _node('fetch', 'Fetch ticket details'),
        _node('classify', 'Classify priority'),
        _node('urgent', 'Urgent?', type='diamond', color='#57AEF0'),
        _node('escalate', 'Escalate to on-call'),
        _node('reply', 'Send auto-reply'),
        _node('done', 'Done', color=YELLOW),
    ], 'edges': [
        _edge('e1', 'start', 'fetch'),
        _edge('e2', 'fetch', 'classify'),
        _edge('e3', 'classify', 'urgent'),
        _edge('e4', 'urgent', 'escalate', 'Yes'),
        _edge('e5', 'urgent', 'reply', 'No'),
        _edge('e6', 'escalate', 'done'),
        _edge('e7', 'reply', 'done'),
    ]}
    return doc


def scenario_wire_and_name():
    """A refund workflow with a disconnected node, a placeholder name, and a
    couple of missing tools; one good tool is already present."""
    doc = {'name': 'Refund request', 'tools': [
        {'id': 'tool-1', 'name': 'lookup_customer', 'description': 'Look up the customer by id',
         'parameters': {'type': 'object', 'properties': {'customer_id': {'type': 'string'}},
                        'required': ['customer_id']}},
    ], 'nodes': [
        _node('start', 'Refund request', color=YELLOW),
        _node('lookup', 'Look up customer', tool_id='tool-1'),
        _node('check', 'Refund allowed?', type='diamond', color='#57AEF0'),
        _node('refund', 'Issue refund'),
        _node('reject', 'TODO: rejection step'),   # placeholder name + no tool
        _node('done', 'Done', color=YELLOW),
    ], 'edges': [
        _edge('e1', 'start', 'lookup'),
        _edge('e2', 'lookup', 'check'),
        _edge('e3', 'check', 'refund', 'Yes'),
        _edge('e4', 'refund', 'done'),
        # 'reject' is disconnected: no edge in or out
    ]}
    return doc


def scenario_label_branches():
    """An approval workflow whose decision branches are unlabelled; the process
    steps already have tools, so the only issues are the two unlabelled branches."""
    doc = {'name': 'Approval routing', 'tools': [
        {'id': 'tool-1', 'name': 'send_approval', 'description': 'Send an approval notice to the requester',
         'parameters': {'type': 'object', 'properties': {'request_id': {'type': 'string'}},
                        'required': ['request_id']}},
        {'id': 'tool-2', 'name': 'send_rejection', 'description': 'Send a rejection notice to the requester',
         'parameters': {'type': 'object', 'properties': {'request_id': {'type': 'string'}},
                        'required': ['request_id']}},
    ], 'nodes': [
        _node('start', 'Request', color=YELLOW),
        _node('check', 'Approved?', type='diamond', color='#57AEF0'),
        _node('approve', 'Send approval', tool_id='tool-1'),
        _node('reject', 'Send rejection', tool_id='tool-2'),
        _node('done', 'Done', color=YELLOW),
    ], 'edges': [
        _edge('e1', 'start', 'check'),
        _edge('e2', 'check', 'approve'),   # unlabeled branch
        _edge('e3', 'check', 'reject'),    # unlabeled branch
        _edge('e4', 'approve', 'done'),
        _edge('e5', 'reject', 'done'),
    ]}
    return doc


SCENARIOS = [
    {'name': 'fill-missing-tools', 'seed': scenario_fill_missing_tools,
     'task': 'Every action step in this triage workflow is missing its tool. '
             'Review the workflow and make it ready to run.'},
    {'name': 'wire-and-name', 'seed': scenario_wire_and_name,
     'task': 'This refund workflow has problems. Review it and fix everything so it is ready to run.'},
    {'name': 'label-branches', 'seed': scenario_label_branches,
     'task': 'This approval workflow has unlabelled decision branches. '
             'Review it and label them so it is ready to run.'},
]


# ---------- live app backend (HTTP) ----------

def api_get(app_url, cid):
    with urllib.request.urlopen(f'{app_url}/api/flowcharts/{cid}', timeout=10) as r:
        return json.load(r)


def api_put(app_url, cid, doc):
    body = json.dumps({'name': doc['name'], 'nodes': doc['nodes'],
                       'edges': doc['edges'], 'tools': doc['tools']}).encode('utf-8')
    req = urllib.request.Request(f'{app_url}/api/flowcharts/{cid}', data=body, method='PUT',
                                 headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.load(r)


# ---------- episode driver ----------

def run_one(store, client, args, tracer, label, task):
    arch_tools = (ARCHITECT_TOOLS + (ARCHITECT_MCP_TOOLS if store.mcp is not None else [])
                  + (ARCHITECT_FEEDBACK_TOOLS if store.feedback else []))
    tools = arch_tools + DEFAULT_TOOLS
    issues_before = [i['detail'] for i in find_issues(store.doc)]
    catalog = store.registry.catalog_text() if store.registry else '(no shared library)'
    fb_note = ''
    if store.feedback:
        fb_note = ('\n\nThis workflow has been RUN and some episodes failed. Feedback from those runs:\n'
                   + store.feedback['text'] +
                   '\n\nCall get_run_feedback for the full findings. Fix these run-time failures as well as '
                   'any static issues below.')
    mcp_note = ''
    if store.mcp is not None:
        n = len(store.mcp.exposed_names())
        mcp_note = (f'\n\n{n} tool(s) are also available from connected MCP servers but are NOT in the '
                    'library above. Do not list them blindly — call discover_mcp_tools with keywords from '
                    'the task to find ones relevant to THIS workflow, then import_mcp_tool only those you '
                    'will actually assign to a node.')
    intro = ('Here is a workflow to review and improve.\n\n' + describe(store.doc) +
             '\n\nShared tool library (reuse these before inventing new tools):\n' + catalog +
             mcp_note + fb_note +
             '\n\nOutstanding issues:\n' +
             ('\n'.join(f'- {d}' for d in issues_before) if issues_before else '(none detected)') +
             '\n\nFix every issue, then confirm with review_workflow and close with end_task.')
    tracer.emit('episode_start', path_id=None, run=label, scenario=task[:0] or None,
                task=task, expected=[f'{len(issues_before)} issue(s) to fix'])

    messages, calls = run_episode(
        client, args.model, None, tools, [], args.temperature,
        max_steps=args.max_steps, tracer=tracer, want_reasoning=args.reasoning,
        task=task, executor=store.call,
        system_prompt=ARCHITECT_SYSTEM_PROMPT, intro=intro,
    )
    names = [c['name'] for c in calls]
    ended = bool(calls) and calls[-1]['name'] == 'end_task'
    end_args = calls[-1]['arguments'] if ended else None
    end_status = (end_args or {}).get('status')
    issues_after = [i['detail'] for i in find_issues(store.doc)]
    valid = end_status == 'completed' and not issues_after
    tracer.emit('episode_end', path_id=None, run=label, valid=valid, got=names,
                end_status=end_status, state_error='; '.join(issues_after) or None)
    return messages, calls, end_args, end_status, issues_before, issues_after, valid


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument('--chart', type=int, help='improve this live app flowchart (edits saved back)')
    mode.add_argument('--scenarios', action='store_true', help='run the seeded flawed-workflow scenarios')
    ap.add_argument('--model', default='xiaomi/mimo-v2.5', help='OpenRouter model id')
    ap.add_argument('--runs', type=int, default=1, help='episodes per scenario')
    ap.add_argument('--out', default='architect.jsonl', help='output JSONL for valid episodes')
    ap.add_argument('--api-key', default=os.environ.get('OPENROUTER_API_KEY'))
    ap.add_argument('--base-url', default='https://openrouter.ai/api/v1', help='OpenRouter base url')
    ap.add_argument('--app-url', default='http://localhost:3000', help='flowchart app base url (live mode)')
    ap.add_argument('--temperature', type=float, default=0.2)
    ap.add_argument('--max-steps', type=int, default=40)
    ap.add_argument('--reasoning', action='store_true')
    ap.add_argument('--seed', type=int, default=None)
    ap.add_argument('--mcp', nargs='?', const='mcp.json', default=None, metavar='CONFIG',
                    help='connect the MCP servers in CONFIG (default mcp.json at repo root) so the architect '
                         'can discover and import ONLY the MCP tools relevant to the task (via '
                         'discover_mcp_tools / import_mcp_tool), instead of importing them all')
    ap.add_argument('--feedback', action='store_true',
                    help='revise using the orchestrator scoreboard: the workflow-fault findings from real '
                         'runs are given to the architect, and a successful revision clears them')
    args = ap.parse_args()

    if not args.api_key:
        sys.exit('No API key. Set OPENROUTER_API_KEY or pass --api-key.')
    if args.feedback and not args.chart:
        sys.exit('--feedback applies to a live chart (--chart N); seeded scenarios have no run history.')

    root = Path(__file__).resolve().parent.parent
    registry = ToolRegistry(root / 'registry' / 'tools.json')
    mcp = None
    if args.mcp:
        from mcp_client import MCPManager
        cfg = Path(args.mcp)
        if not cfg.exists():
            cfg = root / args.mcp
        mcp = MCPManager(cfg, cwd=root)
        for sname, err in mcp.errors.items():
            print(f"mcp: server '{sname}' failed: {err}")
        print(f'mcp: {len(mcp.exposed_names())} tool(s) available from {len(mcp.servers)} server(s) — '
              'the architect will import only task-relevant ones')
    client = OpenAI(base_url=args.base_url, api_key=args.api_key,
                    default_headers={'X-Title': 'flowchart-architect'})
    stamp = time.strftime('%Y%m%d-%H%M%S')
    tag = f'chart{args.chart}' if args.chart else 'scenarios'
    tracer = Tracer(root / 'traces' / f'{stamp}_architect-{tag}.jsonl')
    out_path = Path(args.out)
    rejected_path = out_path.with_suffix('.rejected.jsonl')
    valid_count = invalid_count = 0

    def save(entry, valid):
        nonlocal valid_count, invalid_count
        target = out_path if valid else rejected_path
        with target.open('a', encoding='utf-8') as f:
            f.write(json.dumps(entry, ensure_ascii=False) + '\n')
        if valid:
            valid_count += 1
        else:
            invalid_count += 1

    tool_schemas = (ARCHITECT_TOOLS + (ARCHITECT_MCP_TOOLS if mcp is not None else [])
                    + (ARCHITECT_FEEDBACK_TOOLS if args.feedback else []))
    tools_full = tool_schemas + DEFAULT_TOOLS
    tools_by_name = {t['function']['name']: t for t in tool_schemas}

    # ---- live mode ----
    if args.chart:
        try:
            doc = api_get(args.app_url, args.chart)
        except urllib.error.URLError as e:
            sys.exit(f'cannot reach the app at {args.app_url} ({e}). Start it with: node server.js')
        except urllib.error.HTTPError as e:
            sys.exit(f'chart {args.chart} not available: {e}')
        tracer.emit('run_start', flowchart=doc.get('name'), model=args.model,
                    export=f'live chart #{args.chart}', image=None, paths=1, runs=1, env='architect')
        print(f"live chart #{args.chart}: {doc.get('name')} | model: {args.model}")

        sb = feedback = None
        if args.feedback:
            from scoreboard import Scoreboard
            sb = Scoreboard(root / 'registry' / 'scoreboard.json')
            findings = sb.open_feedback(doc.get('name'))
            if findings:
                feedback = {'text': sb.feedback_text(doc.get('name')), 'findings': findings}
                print(f'  feedback: {len(findings)} workflow-fault finding(s) from the last orchestrator run')
            elif sb.get(doc.get('name')):
                print('  feedback: this workflow has run history but no outstanding workflow-fault findings')
            else:
                print(f"  feedback: no run history for '{doc.get('name')}' — "
                      'run: python agent/orchestrator.py --all')

        store = ArchitectStore(doc, tools_by_name, registry=registry,
                               created_by=doc.get('name') or f'chart{args.chart}', mcp=mcp,
                               feedback=feedback)
        task = ('Review this workflow and fix all issues so it is ready to run.' if not feedback else
                'This workflow failed when it was run. Use get_run_feedback to see why, fix the workflow, '
                'and also fix any static issues.')
        (messages, calls, end_args, end_status, before, after, valid) = run_one(
            store, client, args, tracer, 'live', task)
        print(f"  issues before: {len(before)} | after: {len(after)} | end_task: {end_status or 'not called'}")
        for c in store.changes:
            print(f'    · {c}')
        if end_status == 'completed' and store.changes:
            api_put(args.app_url, args.chart, store.doc)
            print(f'  saved {len(store.changes)} edit(s) back to the app.')
        elif end_status != 'completed':
            print('  not saved (task was not completed) — the app is unchanged.')
        else:
            print('  no edits were needed.')
        # the feedback described the old design: a saved revision retires it
        if sb is not None and feedback and end_status == 'completed' and store.changes:
            rev = sb.mark_revised(doc.get('name'), store.changes)
            sb.save()
            print(f"  scoreboard: cleared {rev['cleared_feedback']} finding(s) — re-run the orchestrator "
                  'to see whether the revision holds.')
        save({
            'id': f'architect-chart{args.chart}-{stamp}', 'kind': 'architect', 'mode': 'live',
            'flowchart': doc.get('name'), 'model': args.model, 'chart_id': args.chart,
            'issues_before': before, 'issues_after': after, 'tool_calls': calls,
            'end_task': end_args, 'valid': valid, 'tools': tools_full,
            'feedback_findings': feedback['findings'] if feedback else None,
            'messages': strip_image(messages, ''), 'created_at': time.strftime('%Y-%m-%dT%H:%M:%S'),
        }, valid)
        tracer.emit('run_end', valid=valid_count, invalid=invalid_count, out=str(out_path))
        if mcp is not None:
            mcp.close()
        return

    # ---- scenario mode ----
    tracer.emit('run_start', flowchart='architect scenarios', model=args.model,
                export='scenarios', image=None, paths=len(SCENARIOS), runs=args.runs, env='architect')
    print(f'architect scenarios: {len(SCENARIOS)} | runs each: {args.runs} | model: {args.model}')
    for sc in SCENARIOS:
        for run in range(1, args.runs + 1):
            doc = sc['seed']()
            store = ArchitectStore(doc, tools_by_name, registry=registry,
                                   created_by=sc['name'], mcp=mcp)
            print(f"\nscenario '{sc['name']}' run {run}")
            (messages, calls, end_args, end_status, before, after, valid) = run_one(
                store, client, args, tracer, run, sc['task'])
            print(f"  issues before: {len(before)} | after: {len(after)} | "
                  f"end_task: {end_status or 'not called'} | valid: {valid}")
            if after:
                print('    remaining: ' + '; '.join(after))
            save({
                'id': f'architect-{sc["name"]}-r{run}', 'kind': 'architect', 'mode': 'scenario',
                'scenario': sc['name'], 'flowchart': doc['name'], 'model': args.model,
                'task': sc['task'], 'issues_before': before, 'issues_after': after,
                'tool_calls': calls, 'end_task': end_args, 'valid': valid, 'tools': tools_full,
                'final_workflow': store.doc, 'messages': strip_image(messages, ''),
                'created_at': time.strftime('%Y-%m-%dT%H:%M:%S'),
            }, valid)

    tracer.emit('run_end', valid=valid_count, invalid=invalid_count, out=str(out_path))
    if mcp is not None:
        mcp.close()
    print(f'\ndone: {valid_count} valid -> {out_path}' +
          (f', {invalid_count} invalid -> {rejected_path}' if invalid_count else ''))


if __name__ == '__main__':
    main()
