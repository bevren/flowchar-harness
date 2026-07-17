"""Verify a tool-call sequence against a flowchart's paths.json.

A path's tool_sequence_pattern is a list of tool names; a trailing "+" means
that tool may be called one or more times in a row (a loop node). Every other
tool must be called exactly once, in order.

Usage (CLI):
    python verifier.py <export_dir | paths.json> tool1 tool2 tool3 ...

Prints the matched path id, or INVALID, and exits 0/1.
"""
import json
import sys
from pathlib import Path


def load_paths(p):
    """Load a paths.json document from a file path or an export directory."""
    p = Path(p)
    if p.is_dir():
        p = p / 'paths.json'
    return json.loads(p.read_text(encoding='utf-8'))


def matches_pattern(calls, pattern):
    """True if a list of tool names satisfies a tool_sequence_pattern."""
    i = 0
    for token in pattern:
        if token.endswith('+'):
            name = token[:-1]
            if i >= len(calls) or calls[i] != name:
                return False
            while i < len(calls) and calls[i] == name:
                i += 1
        else:
            if i >= len(calls) or calls[i] != token:
                return False
            i += 1
    return i == len(calls)


def verify(calls, paths_doc):
    """Return the first path dict whose pattern the call sequence satisfies, else None."""
    for p in paths_doc.get('paths', []):
        pattern = p.get('tool_sequence_pattern') or p.get('tool_sequence', [])
        if matches_pattern(calls, pattern):
            return p
    return None


if __name__ == '__main__':
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(2)
    doc = load_paths(sys.argv[1])
    calls = sys.argv[2:]
    match = verify(calls, doc)
    if match:
        print(f"VALID — matches path #{match['id']}: {match.get('tool_sequence_pattern')}")
        sys.exit(0)
    print('INVALID — no path matches', calls)
    sys.exit(1)
