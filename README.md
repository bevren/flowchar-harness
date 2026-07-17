# flowchart harness

Turn flowchart workflows into LLM tool-calling training data — and into environments the
agents actually run against.

You draw a workflow (or let an agent design one). The harness turns it into a runnable
sqlite-backed environment with real tool implementations, runs agents through every path,
verifies what they did against the flowchart, and writes the valid episodes to a dataset.
Agents that fail are judged, and the design flaws they expose are fed back to the agent that
drew the workflow.

```
   flowchart          architect ──> tool maker ──> assemble_env ──> scenario designer
   (app or agent)         │             │                                  │
                          │             └── registry/tools.json            │
                          │                 (shared tool library)          v
                          │                                        environments/<x>/env.py
                          │                                                 │
                          │                                                 v
                          │                                          executor agent
                          │                                                 │
                          │                                                 v
                          └────────── scoreboard <── judge <──────── orchestrator
                             (feedback: which workflows work)         (many agents,
                                                                       in parallel)
```

## The app

A Miro-style flowchart editor (Node + Express + sqlite3) at `http://localhost:3000`.

```bash
npm install
node server.js
```

Draw process steps (rectangles), decisions (diamonds), and terminals (yellow). Attach a tool
to each process step in the Tools sidebar (OpenAI function-calling format). **Export** writes
`exports/<chart>_<stamp>/` containing `screenshot.png`, `tools.json`, and `paths.json` — every
path through the chart, with the tool sequence and branch outcomes along it.

A decision routes on the `outcome` its feeding tool returns, so that tool declares
`outcomes` matching the branch labels. A self-loop on a node means "may repeat" (`tool+`).

## The agents

All agents run on [OpenRouter](https://openrouter.ai) (`set OPENROUTER_API_KEY=sk-or-...`,
default model `xiaomi/mimo-v2.5`, override with `--model`). Every agent gets a `think`
scratchpad tool and closes with `end_task`. Every run is traced to `traces/*.jsonl` —
watch one with `python agent/trace_viewer.py`.

| Agent | What it does |
| --- | --- |
| `agent_loop.py` | Executor: runs a workflow, verifies the call sequence against `paths.json` |
| `architect.py` | Designs/reviews workflows: creates tools, assigns them to nodes, labels branches |
| `tool_maker.py` | Implements registry tools as sqlite handlers, against one shared schema |
| `assemble_env.py` | Composes implemented tools into a runnable `environments/<x>/env.py` |
| `scenario_designer.py` | Writes each path's `setup` (force the route) and `check` (grade the end state) |
| `orchestrator.py` | Runs many workflows' agents in parallel, judges them, keeps score |
| `judge.py` | Explains each failure and assigns fault: workflow / agent / environment |
| `paths.py` | Enumerates a workflow's paths in Python (no browser needed) |

```bash
# run every workflow's agents in parallel, judge them, record the results
python agent/orchestrator.py --all --mcp --concurrency 5
python agent/scoreboard.py                       # which workflows work, and why not

# design a workflow, implement its tools, make it runnable, run it
python agent/architect.py --chart 1 --mcp
python agent/tool_maker.py
python agent/paths.py --chart 1 --emit exports/my-flow_1
python agent/assemble_env.py --name my-flow --export exports/my-flow_1 --mcp
python agent/scenario_designer.py --env environments/my-flow --paths exports/my-flow_1
python agent/agent_loop.py --env my-flow --mcp
```

## Environments

An environment is `environments/<slug>/env.py`: a `SCHEMA`, a `seed(db, rng)` that fills it
with fake data and relations, `HANDLERS` mapping each tool to `fn(db, args) -> dict`, and
`SCENARIOS`. Each episode gets a fresh in-memory database.

A scenario arranges the data so the workflow *deterministically* takes one route
(`setup`), and grades the final database state (`check`). It binds to its route by
`pattern`/`outcomes` rather than the positional path id — editing a workflow renumbers its
paths, and an id alone would silently point at a different route.

An episode is **valid** only if the agent's calls match the target path, it called
`end_task` with `completed`, and the database check passes.

## The feedback loop

The orchestrator spawns one agent per scenario per run, each with its own database and
trace. The judge assigns fault to every failure — and only `workflow` faults become
feedback, because an agent slip is not something editing the flowchart can fix. Those land
in `registry/scoreboard.json`:

```bash
python agent/orchestrator.py --workflow support-triage   # 0/2 — fault=workflow
python agent/architect.py --chart 11 --feedback          # revise from the findings
python agent/orchestrator.py --workflow support-triage   # 2/2 — the revision holds
```

This catches what static review cannot: branch labels wired backwards, a label no tool ever
returns, a missing step. The architect is told a finding may be wrong, and to say so rather
than apply a bad fix.

## MCP

Tools can come from [MCP](https://modelcontextprotocol.io) servers listed in `mcp.json`
(stdio or streamable HTTP). `agent/sample_mcp_server.py` ships as a demo.

- **In the app**: the ⇩ MCP button lists every server's tools; pick the ones to import.
- **For the architect**: `--mcp` lets it `discover_mcp_tools` by keyword from the task and
  `import_mcp_tool` only what the workflow needs — a git workflow imports the git tools, not
  the whole catalog.
- **At run time**: `--mcp` dispatches those tools live. An MCP tool matching a workflow tool
  name becomes its implementation; the rest are auxiliary (callable, not path-verified).

## Note on generated code

The tool maker writes handler code with a restricted namespace (no `os`, file, or network
imports), but the assembled `environments/<x>/env.py` runs with full privileges like any
Python file. Review a generated env before running it.
