"""Phase 3 acceptance checks for the runtime glow.

Validates a reduced runtime.json against the static graph and against the two
acceptance targets from the build plan:

  A. Sequential trace (verify_load.py under viztracer): one MainThread stream,
     the active file alternates between verify_load.py and allocare.py starting
     at verify_load.py, no other project file ever activates, and at least one
     verify_load.py -> allocare.py transition rides a static import edge.

  B. Concurrent trace (concurrent_demo.py under viztracer): at least three
     streams (MainThread plus two workers); the two worker streams are active on
     two DIFFERENT project files at the same instant (the split); and the
     workers clear so the final instant has at most one active stream (the
     rejoin).

Universal check (both targets): every activation node is a kind=="file" node id
in graph.json, and every stream id is "pid:tid".

Note on target A: the original plan predicted "2 activation segments". The real
reduced trace has 7, strictly alternating verify_load.py <-> allocare.py, because
verify_load drives allocare in several phases (find_files, load, then the demo
print loop). The check asserts the durable shape (alternation between exactly
those two files, starting at verify_load) rather than a literal segment count.

Usage:
  # check an already-reduced runtime.json (auto-detects A vs B by stream count)
  python verify_phase3.py --graph graph.json --runtime runtime.json

  # force a target
  python verify_phase3.py --graph graph.json --runtime runtime.json --mode sequential
  python verify_phase3.py --graph graph.json --runtime runtime.json --mode concurrent

  # reduce a raw viztracer trace first, then check
  python verify_phase3.py --graph graph.json --trace trace_seq.json
"""
import argparse
import bisect
import json
import sys

from trace_reducer import reduce_trace

SEQ_FILES = {"verify_load.py", "allocare.py"}
SEQ_FIRST = "verify_load.py"


def load_graph(path):
    return json.loads(open(path, encoding="utf-8").read())


def get_runtime(args, graph):
    if args.runtime:
        return json.loads(open(args.runtime, encoding="utf-8").read())
    if args.trace:
        return reduce_trace(args.trace, graph)
    sys.stderr.write("need --runtime runtime.json or --trace trace.json\n")
    raise SystemExit(2)


# ---- universal checks -------------------------------------------------------

def check_universal(runtime, graph):
    out = []
    file_nodes = {n["id"] for n in graph["nodes"] if n.get("kind") == "file"}

    bad_nodes = sorted({a["node"] for a in runtime["activations"]
                        if a["node"] not in file_nodes})
    out.append(("every activation node is a graph file node",
                not bad_nodes,
                "invented nodes: " + ", ".join(bad_nodes) if bad_nodes else
                f"{len(runtime['activations'])} activations, all in graph"))

    bad_ids = [s for s in runtime["streams"]
               if s["id"] != f"{s['pid']}:{s['tid']}"]
    out.append(("every stream id is pid:tid",
                not bad_ids,
                "bad: " + ", ".join(s["id"] for s in bad_ids) if bad_ids else
                f"{len(runtime['streams'])} streams"))

    # time sanity: per stream, activations are ordered and non-degenerate.
    ok_time = True
    detail = "t < t_end and ordered within each stream"
    by = {}
    for a in runtime["activations"]:
        by.setdefault(a["stream"], []).append(a)
    for sid, acts in by.items():
        for a in acts:
            if not (a["t"] < a["t_end"]):
                ok_time = False
                detail = f"non-positive span in {sid}: {a}"
                break
        ts = [a["t"] for a in acts]
        if ts != sorted(ts):
            ok_time = False
            detail = f"activations out of order in {sid}"
        if not ok_time:
            break
    out.append(("activation spans are ordered and positive", ok_time, detail))

    # transitions reference real edges only as import vs none, and the nodes exist.
    bad_tr = [t for t in runtime["transitions"]
              if t["from"] not in file_nodes or t["to"] not in file_nodes
              or t["edge"] not in ("import", "none")]
    out.append(("transitions reference graph nodes with valid edge tag",
                not bad_tr,
                f"{len(bad_tr)} malformed" if bad_tr else
                f"{len(runtime['transitions'])} transitions"))
    return out


# ---- target A: sequential ---------------------------------------------------

def check_sequential(runtime):
    out = []
    streams = runtime["streams"]
    out.append(("exactly 1 stream",
                len(streams) == 1,
                f"{len(streams)} streams"))
    out.append(("stream is MainThread",
                bool(streams) and streams[0]["name"] == "MainThread",
                streams[0]["name"] if streams else "no streams"))

    acts = runtime["activations"]
    touched = {a["node"] for a in acts}
    out.append(("files touched == {verify_load.py, allocare.py}",
                touched == SEQ_FILES,
                "touched: " + ", ".join(sorted(touched))))

    seq = [a["node"] for a in acts]
    out.append(("first active file is verify_load.py",
                bool(seq) and seq[0] == SEQ_FIRST,
                seq[0] if seq else "empty"))

    alt = all(seq[i] != seq[i - 1] for i in range(1, len(seq)))
    in_set = all(n in SEQ_FILES for n in seq)
    out.append(("strict alternation between exactly those two files",
                alt and in_set and len(seq) >= 2,
                f"{len(seq)} segments: " + " -> ".join(seq)))

    imp = [t for t in runtime["transitions"]
           if t["from"] == "verify_load.py" and t["to"] == "allocare.py"
           and t["edge"] == "import"]
    out.append(("at least one verify_load.py -> allocare.py import transition",
                len(imp) >= 1,
                f"{len(imp)} import transitions"))
    return out


# ---- target B: concurrent ---------------------------------------------------

def _active_at(intervals_by_stream, starts_by_stream, t):
    """Set of stream ids active at instant t. intervals are (start, end, node),
    sorted by start; starts is the parallel list of start times for bisect."""
    active = {}
    for sid, ivs in intervals_by_stream.items():
        starts = starts_by_stream[sid]
        i = bisect.bisect_right(starts, t) - 1
        # walk back a little in case of touching intervals; spans here do not
        # overlap within a stream (deepest-frame timeline is a partition), so the
        # single candidate is enough, but guard the boundary.
        while i >= 0:
            s, e, n = ivs[i]
            if s <= t < e:
                active[sid] = n
                break
            if e <= t:
                break
            i -= 1
    return active


def check_concurrent(runtime):
    out = []
    streams = runtime["streams"]
    names = {s["id"]: s["name"] for s in streams}
    out.append(("at least 3 streams (MainThread + 2 workers)",
                len(streams) >= 3,
                f"{len(streams)} streams: " + ", ".join(s["name"] for s in streams)))

    by = {}
    for a in runtime["activations"]:
        by.setdefault(a["stream"], []).append((a["t"], a["t_end"], a["node"]))
    for sid in by:
        by[sid].sort()
    starts = {sid: [iv[0] for iv in ivs] for sid, ivs in by.items()}

    # SPLIT via an event sweep: max number of simultaneously active streams that
    # sit on >= 2 distinct nodes. >= 2 means two different files glow at once.
    events = []
    for sid, ivs in by.items():
        for s, e, n in ivs:
            events.append((s, 1, sid, n))
            events.append((e, -1, sid, n))
    events.sort(key=lambda x: (x[0], x[1]))
    cur = {}
    split_ok = False
    split_detail = "never two streams on different files at once"
    for t, d, sid, n in events:
        if d == 1:
            cur[sid] = n
        else:
            cur.pop(sid, None)
        if len(cur) >= 2 and len(set(cur.values())) >= 2:
            split_ok = True
            pair = sorted(set(cur.values()))
            split_detail = (f"at t~{t:.0f}: "
                            + " || ".join(f"{names.get(s, s)}:{cur[s]}" for s in cur))
            break
    out.append(("split: two streams active on different files at the same instant",
                split_ok, split_detail))

    # REJOIN: at the final instant at most one stream is active, and it is not the
    # case that both workers are still active at the end.
    end_t = max((iv[1] for ivs in by.values() for iv in ivs), default=0.0)
    eps = max(end_t * 1e-6, 0.001)
    active_end = _active_at(by, starts, end_t - eps)
    out.append(("rejoin: <= 1 stream active at the final instant",
                len(active_end) <= 1,
                "active at end: "
                + (", ".join(f"{names.get(s, s)}" for s in active_end) or "none")))

    # the split must precede the rejoin, which the two checks together imply; make
    # the worker-clearing explicit too.
    worker_ids = [s["id"] for s in streams if s["name"] != "MainThread"]
    workers_at_end = [w for w in worker_ids if w in active_end]
    out.append(("worker streams have cleared by the final instant",
                not workers_at_end,
                "still active: "
                + (", ".join(names.get(w, w) for w in workers_at_end) or "none")))
    return out


# ---- driver -----------------------------------------------------------------

def run(runtime, graph, mode):
    if mode == "auto":
        mode = "sequential" if len(runtime["streams"]) <= 1 else "concurrent"

    groups = [("universal", check_universal(runtime, graph))]
    if mode == "sequential":
        groups.append(("sequential (target A)", check_sequential(runtime)))
    else:
        groups.append(("concurrent (target B)", check_concurrent(runtime)))

    all_ok = True
    for title, results in groups:
        print(f"\n[{title}]")
        for label, ok, detail in results:
            all_ok = all_ok and ok
            mark = "ok " if ok else "FAIL"
            print(f"  {mark}  {label}  ({detail})")
    print()
    print("PHASE 3 VERIFY: " + ("OK" if all_ok else "FAILED"))
    return 0 if all_ok else 1


def main(argv=None):
    ap = argparse.ArgumentParser(description="Phase 3 runtime acceptance checks")
    ap.add_argument("--graph", default="graph.json")
    ap.add_argument("--runtime", help="reduced runtime.json to check")
    ap.add_argument("--trace", help="raw viztracer trace to reduce, then check")
    ap.add_argument("--mode", choices=["auto", "sequential", "concurrent"],
                    default="auto")
    args = ap.parse_args(argv)

    graph = load_graph(args.graph)
    runtime = get_runtime(args, graph)
    return run(runtime, graph, args.mode)


if __name__ == "__main__":
    raise SystemExit(main())
