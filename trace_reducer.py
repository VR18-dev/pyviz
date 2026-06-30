"""Reduce a viztracer trace to a file-level activation timeline (runtime.json).

This is the runtime side of Phase 3. It is NOT static: it consumes a real
execution trace. It does not parse source and does not touch the static graph
build. It joins the trace to the existing static graph by node id and emits a
separate, additive runtime.json.

Input:
  - a viztracer Chrome-trace JSON: {"traceEvents": [...]} . Function events have
    ph "X" with pid, tid, ts (microseconds, float), dur, and a name encoding the
    location as "func (/abs/path/file.py:lineno)". C/builtin calls have no path
    and are dropped. Thread names come from ph "M" "thread_name" metadata.
  - graph.json (from the static phases). Its meta.project_root is stripped off
    each event's absolute path; the result must equal a kind=="file" node id to
    be kept. Everything else (stdlib, site-packages, the tool itself) is dropped.

Output: runtime.json, keyed on the same node ids as graph.json.

Model: the active file in a stream at any instant is the DEEPEST project-file
frame covering that instant. Library frames are not project files, so they are
transparent and the active file does not flicker off during library calls.
Consecutive identical active files collapse into one activation span.

The raw trace can be 100MB+. Events are streamed with ijson when it is available
so the whole file is never held in memory; otherwise it falls back to json.load.

    python trace_reducer.py <trace.json> --graph graph.json -o runtime.json
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone

# "func (/abs/path/file.py:123)" -> func, path, lineno. C/builtin names have no
# trailing " (path:line)" and fail this match, so they are dropped.
NAME_RE = re.compile(r"^(?P<func>.*) \((?P<path>.*):(?P<line>\d+)\)$")


def iter_trace_events(path: str):
    """Yield trace event dicts one at a time.

    Uses ijson if present so a multi-hundred-MB trace is never fully loaded.
    Falls back to json.load otherwise (fine for small, already-reduced traces).
    """
    try:
        import ijson  # type: ignore
    except Exception:
        with open(path, "rb") as fh:
            data = json.load(fh)
        for e in data.get("traceEvents", []):
            yield e
        return
    with open(path, "rb") as fh:
        for e in ijson.items(fh, "traceEvents.item"):
            yield e


def to_rel(abs_path: str, project_root: str) -> str | None:
    """Project-root-relative POSIX path, or None if not under the root."""
    rel = os.path.relpath(abs_path, project_root)
    if rel.startswith(".."):
        return None
    return rel.replace(os.sep, "/")


def deepest_timeline(spans: list[tuple[float, float, str]]) -> list[list]:
    """Collapse nested call spans into the deepest-frame timeline.

    spans: (start, end, node) for one stream. Calls in a single stream are
    properly nested (a call tree), so the active node at any instant is the
    innermost open span. Returns [[t, t_end, node], ...] with consecutive
    identical nodes merged across contiguous segments.
    """
    if not spans:
        return []
    # Outer before inner when starts tie: sort by start asc, then end desc.
    spans = sorted(spans, key=lambda s: (s[0], -s[1]))
    out: list[list] = []
    stack: list[tuple[float, str]] = []  # (end, node), innermost last
    t: float | None = None

    def emit(t1: float, node: str) -> None:
        nonlocal t
        if t is not None and t1 > t:
            out.append([t, t1, node])
            t = t1

    for start, end, node in spans:
        # close every open span that ended at or before this span starts; the
        # innermost (smallest end, top of stack) closes first.
        while stack and stack[-1][0] <= start:
            e_end, e_node = stack.pop()
            emit(e_end, e_node)
        # the current innermost is deepest from t up to this span's start.
        if stack:
            emit(start, stack[-1][1])
        t = start
        stack.append((end, node))
    while stack:
        e_end, e_node = stack.pop()
        emit(e_end, e_node)

    # merge consecutive identical, contiguous nodes.
    merged: list[list] = []
    for seg in out:
        if merged and merged[-1][2] == seg[2] and abs(merged[-1][1] - seg[0]) < 1e-9:
            merged[-1][1] = seg[1]
        else:
            merged.append([seg[0], seg[1], seg[2]])
    return merged


def reduce_trace(trace_path: str, graph: dict) -> dict:
    project_root = graph["meta"]["project_root"]
    file_nodes = {n["id"] for n in graph["nodes"] if n.get("kind") == "file"}
    import_edges = {
        (e["from"], e["to"]) for e in graph["edges"] if e.get("type") == "import"
    }

    # kept spans grouped by (pid, tid); stream/process names from metadata.
    spans_by_stream: dict[tuple[int, int], list[tuple[float, float, str]]] = {}
    thread_name: dict[tuple[int, int], str] = {}
    process_name: dict[int, str] = {}
    kept = 0
    seen = 0
    min_ts: float | None = None

    for e in iter_trace_events(trace_path):
        ph = e.get("ph")
        if ph == "M":
            name = e.get("name")
            args = e.get("args") or {}
            if name == "thread_name":
                thread_name[(e.get("pid"), e.get("tid"))] = args.get("name", "")
            elif name == "process_name":
                process_name[e.get("pid")] = args.get("name", "")
            continue
        if ph != "X":
            continue
        seen += 1
        nm = e.get("name", "")
        m = NAME_RE.match(nm)
        if not m:
            continue  # C/builtin, no path
        rel = to_rel(m.group("path"), project_root)
        if rel is None or rel not in file_nodes:
            continue  # stdlib, site-packages, or the tool's own code
        ts = float(e.get("ts", 0.0))
        dur = float(e.get("dur", 0.0))
        key = (e.get("pid"), e.get("tid"))
        spans_by_stream.setdefault(key, []).append((ts, ts + dur, rel))
        kept += 1
        if min_ts is None or ts < min_ts:
            min_ts = ts

    if kept == 0:
        sys.stderr.write(
            "ERROR: no trace events joined to a graph file node.\n"
            f"  graph project_root: {project_root}\n"
            f"  X events scanned:   {seen}\n"
            "The trace and the graph were produced against different roots, or the\n"
            "trace contains no project frames. Regenerate graph.json against the same\n"
            "root you traced (or pass --graph for that root). Not emitting an empty\n"
            "glow.\n"
        )
        raise SystemExit(2)

    t0 = min_ts or 0.0

    streams = []
    activations = []
    transitions = []
    duration = 0.0

    for key in sorted(spans_by_stream, key=lambda k: (k[0], k[1])):
        pid, tid = key
        # normalize time so the timeline starts at 0.
        spans = [(s - t0, e - t0, n) for (s, e, n) in spans_by_stream[key]]
        timeline = deepest_timeline(spans)
        if not timeline:
            continue
        sid = f"{pid}:{tid}"
        streams.append({
            "id": sid, "pid": pid, "tid": tid,
            "name": thread_name.get(key) or f"tid {tid}",
        })
        prev_node = None
        for t, t_end, node in timeline:
            activations.append({
                "stream": sid, "node": node,
                "t": round(t, 3), "t_end": round(t_end, 3),
            })
            if prev_node is not None:
                edge = "import" if (prev_node, node) in import_edges else "none"
                transitions.append({
                    "stream": sid, "t": round(t, 3),
                    "from": prev_node, "to": node, "edge": edge,
                })
            prev_node = node
            if t_end > duration:
                duration = t_end

    return {
        "meta": {
            "project_root": project_root,
            "trace_source": os.path.basename(trace_path),
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "phase": 3,
            "t0": t0,
            "duration": round(duration, 3),
        },
        "streams": streams,
        "activations": activations,
        "transitions": transitions,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="reduce a viztracer trace to runtime.json")
    ap.add_argument("trace", help="viztracer Chrome-trace JSON")
    ap.add_argument("--graph", default="graph.json", help="static graph.json")
    ap.add_argument("-o", "--output", default="runtime.json")
    args = ap.parse_args(argv)

    graph = json.loads(open(args.graph, encoding="utf-8").read())
    runtime = reduce_trace(args.trace, graph)
    with open(args.output, "w", encoding="utf-8") as fh:
        json.dump(runtime, fh, indent=2)

    streams = runtime["streams"]
    acts = runtime["activations"]
    nodes = sorted({a["node"] for a in acts})
    imp = sum(1 for t in runtime["transitions"] if t["edge"] == "import")
    print(f"wrote {args.output}")
    print(f"  streams       : {len(streams)}  ({', '.join(s['name'] for s in streams)})")
    print(f"  activations   : {len(acts)}")
    print(f"  transitions   : {len(runtime['transitions'])}  ({imp} along import edges)")
    print(f"  files touched : {nodes}")
    print(f"  duration (us) : {runtime['meta']['duration']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
