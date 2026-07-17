"""A persistent, shared library of tools across workflows.

The architect *defines* tools (name, description, JSON-Schema parameters) while
designing workflows; the tool maker *implements* them (a Python handler over a
sqlite database). Both read and write this one registry so that:

  - the architect sees every tool that already exists — and which are already
    implemented — before it creates or assigns anything, so it reuses instead
    of duplicating;
  - the tool maker knows exactly which definitions still need an implementation.

Stored as registry/tools.json under the repo root; implementation code lives
inline as a string so a tool is fully self-describing.

Each entry:
    name, description, parameters        (the definition, from the architect)
    implemented: bool
    table_sql: str | None                (DDL the handler needs)
    code: str | None                     (def <name>(db, args) -> dict)
    created_by, created_at
    implemented_by, implemented_at
    source: 'sqlite' | 'mcp'             (mcp = implemented externally by an MCP
                                          server; no table_sql/code, calls are
                                          dispatched live at runtime)
"""
import json
import time
from pathlib import Path


class ToolRegistry:
    def __init__(self, path):
        self.path = Path(path)
        self.tools = {}
        if self.path.exists():
            data = json.loads(self.path.read_text(encoding='utf-8'))
            self.tools = data.get('tools', {})

    # ---- persistence ----
    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({'tools': self.tools}, ensure_ascii=False, indent=2),
                             encoding='utf-8')

    # ---- reads ----
    def has(self, name):
        return name in self.tools

    def get(self, name):
        return self.tools.get(name)

    def names(self):
        return list(self.tools)

    def unimplemented(self):
        return [t for t in self.tools.values() if not t.get('implemented')]

    def implemented(self):
        return [t for t in self.tools.values() if t.get('implemented')]

    def is_mcp(self, name):
        t = self.tools.get(name)
        return bool(t) and t.get('source') == 'mcp'

    def mcp_names(self):
        return [t['name'] for t in self.tools.values() if t.get('source') == 'mcp']

    def catalog(self):
        """Definitions in the app's OpenAI function-calling shape."""
        return [{'type': 'function', 'function': {
            'name': t['name'], 'description': t['description'], 'parameters': t['parameters']}}
            for t in self.tools.values()]

    def catalog_text(self):
        if not self.tools:
            return '(the tool library is empty)'
        lines = []
        for t in self.tools.values():
            if t.get('source') == 'mcp':
                flag = 'implemented via MCP'
            else:
                flag = 'implemented' if t.get('implemented') else 'not yet implemented'
            out = f" · outcomes: {t['outcomes']}" if t.get('outcomes') else ''
            lines.append(f"  - {t['name']} [{flag}]: {t['description']}{out}")
        return '\n'.join(lines)

    # ---- writes ----
    def add_definition(self, name, description, parameters, outcomes=None, created_by='architect'):
        """Register a new tool definition. If the name already exists, the stored
        (canonical) definition is kept and returned unchanged. `outcomes` is the
        list of routing outcome strings a decision-feeding tool may return."""
        if name in self.tools:
            return self.tools[name]
        self.tools[name] = {
            'name': name, 'description': description, 'parameters': parameters,
            'outcomes': list(outcomes) if outcomes else None,
            'implemented': False, 'table_sql': None, 'code': None, 'sample_args': None,
            'created_by': created_by, 'created_at': time.strftime('%Y-%m-%dT%H:%M:%S'),
            'implemented_by': None, 'implemented_at': None,
        }
        return self.tools[name]

    def set_outcomes(self, name, outcomes):
        self.tools[name]['outcomes'] = list(outcomes) if outcomes else None
        return self.tools[name]

    def sync_mcp(self, manager, only=None):
        """Import/refresh the tools an MCPManager exposes as implemented library
        entries (source 'mcp'). The MCP server is the source of truth for
        description and parameters; declared outcomes are kept. A name that is
        already a sqlite-implemented tool is NOT overwritten — it is reported as
        a conflict. `only` (a set of names) limits the import to those tools.
        Returns (added, updated, conflicts) name lists."""
        added, updated, conflicts = [], [], []
        route = {t['function']['name']: t['function'] for t in manager.openai_tools()
                 if only is None or t['function']['name'] in only}
        for name, fn in route.items():
            existing = self.tools.get(name)
            if existing and existing.get('source') != 'mcp' and existing.get('implemented'):
                conflicts.append(name)
                continue
            server = manager._route[name][0]
            if existing:
                changed = (existing['description'] != fn.get('description', '')
                           or existing['parameters'] != fn.get('parameters')
                           or existing.get('source') != 'mcp')
                existing.update({
                    'description': fn.get('description', ''), 'parameters': fn.get('parameters'),
                    'implemented': True, 'source': 'mcp',
                    'implemented_by': f'mcp:{server}',
                })
                if changed:
                    existing['implemented_at'] = time.strftime('%Y-%m-%dT%H:%M:%S')
                    updated.append(name)
            else:
                now = time.strftime('%Y-%m-%dT%H:%M:%S')
                self.tools[name] = {
                    'name': name, 'description': fn.get('description', ''),
                    'parameters': fn.get('parameters'), 'outcomes': None,
                    'implemented': True, 'source': 'mcp',
                    'table_sql': None, 'code': None, 'sample_args': None,
                    'created_by': f'mcp:{server}', 'created_at': now,
                    'implemented_by': f'mcp:{server}', 'implemented_at': now,
                }
                added.append(name)
        return added, updated, conflicts

    def set_implementation(self, name, table_sql, code, sample_args=None, implemented_by='tool_maker'):
        t = self.tools[name]
        t['table_sql'] = table_sql
        t['code'] = code
        t['sample_args'] = sample_args
        t['implemented'] = True
        t['source'] = 'sqlite'
        t['implemented_by'] = implemented_by
        t['implemented_at'] = time.strftime('%Y-%m-%dT%H:%M:%S')
        return t


if __name__ == '__main__':
    import sys
    reg = ToolRegistry(Path(__file__).resolve().parent.parent / 'registry' / 'tools.json')
    if len(sys.argv) > 1 and sys.argv[1] == '--json':
        print(json.dumps(reg.tools, indent=2))
    else:
        print(f'{len(reg.tools)} tool(s) in {reg.path}')
        print(reg.catalog_text())
