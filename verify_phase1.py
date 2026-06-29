"""Check the graph builder output against the Phase 1 acceptance targets.

Runs the builder on a directory (default /mnt/project) and asserts the node set,
edge set, per-file symbol counts, and deferred flags match the spec. Prints a
pass/fail line per check and a final OK or FAIL. Also dumps every import the
walk found, internal and external, so the function-local descent is visible.

    python verify_phase1.py [project_dir]
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

from graph_builder import build_graph, discover_py_files, header_import_ids

EXPECTED_NODES = {
    "allocare.py", "database.py", "main.py", "models.py",
    "reconciliation.py", "schemas.py", "verify_load.py",
}

EXPECTED_EDGES = {
    ("allocare.py", "models.py"),
    ("database.py", "models.py"),
    ("main.py", "allocare.py"),
    ("main.py", "database.py"),
    ("main.py", "models.py"),
    ("main.py", "reconciliation.py"),
    ("main.py", "schemas.py"),
    ("reconciliation.py", "models.py"),
    ("verify_load.py", "allocare.py"),
    ("verify_load.py", "models.py"),
}

EXPECTED_SYMBOLS = {
    "allocare.py": (11, 1),
    "database.py": (2, 0),
    "main.py": (8, 0),
    "models.py": (0, 15),
    "reconciliation.py": (4, 0),
    "schemas.py": (0, 8),
    "verify_load.py": (2, 0),
}


def main() -> int:
    root = Path(sys.argv[1] if len(sys.argv) > 1 else "/mnt/project")
    graph = build_graph(root)

    # The graph now also carries Phase 2 table nodes and schema edges. The Phase 1
    # checks below are scoped to the file/import subset so they hold unchanged on
    # the combined graph.
    file_nodes = [n for n in graph["nodes"] if n.get("kind") == "file"]
    import_edges = [e for e in graph["edges"] if e.get("type") == "import"]

    checks = []

    nodes = {n["id"] for n in file_nodes}
    checks.append(("node set", nodes == EXPECTED_NODES,
                   f"got {sorted(nodes)}"))

    non_py = [n["id"] for n in file_nodes if not n["id"].endswith(".py")]
    checks.append(("zero non-.py file nodes", not non_py, f"non-py: {non_py}"))

    edges = {(e["from"], e["to"]) for e in import_edges}
    checks.append(("edge set", edges == EXPECTED_EDGES,
                   f"missing {EXPECTED_EDGES - edges} extra {edges - EXPECTED_EDGES}"))
    checks.append(("edge count == 10", len(import_edges) == 10,
                   f"got {len(import_edges)}"))

    sym_ok = True
    sym_detail = []
    by_id = {n["id"]: n for n in file_nodes}
    for fid, (ef, ec) in EXPECTED_SYMBOLS.items():
        n = by_id.get(fid, {"symbols": {"functions": [], "classes": []}})
        gf = len(n["symbols"]["functions"])
        gc = len(n["symbols"]["classes"])
        if (gf, gc) != (ef, ec):
            sym_ok = False
            sym_detail.append(f"{fid}: got ({gf},{gc}) want ({ef},{ec})")
    checks.append(("per-file symbol counts", sym_ok, "; ".join(sym_detail)))

    deferred = {(e["from"], e["to"]): e["deferred"] for e in import_edges}
    am = deferred.get(("allocare.py", "models.py"))
    checks.append(("allocare->models deferred=true", am is True, f"got {am}"))
    others_false = all(
        v is False for k, v in deferred.items() if k != ("allocare.py", "models.py")
    )
    checks.append(("other 9 edges deferred=false", others_false,
                   f"deferred map {deferred}"))

    print("=== checks ===")
    all_ok = True
    for name, ok, detail in checks:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}")
        if not ok:
            print(f"         {detail}")
            all_ok = False

    print("\n=== every import the walk found (internal + external) ===")
    files = discover_py_files(root.resolve())
    for f in files:
        rel = f.relative_to(root.resolve()).as_posix()
        tree = ast.parse(f.read_text(encoding="utf-8"))
        hids = header_import_ids(tree)
        for n in ast.walk(tree):
            if isinstance(n, ast.Import):
                mods = ",".join(a.name for a in n.names)
                kind = "import"
            elif isinstance(n, ast.ImportFrom):
                mods = ("." * (n.level or 0)) + (n.module or "")
                kind = "from"
            else:
                continue
            dflag = "deferred" if id(n) not in hids else "header"
            print(f"  {rel:18} L{n.lineno:<4} {kind:6} {mods:32} {dflag}")

    print("\n" + ("OK" if all_ok else "FAIL"))
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
