"""Phase 1 graph builder.

Parses a Python project directory with stdlib ast and pathlib, then emits a
single graph.json describing file nodes (with their top-level functions and
classes) and the import edges between intra-project files.

Static only: ast parses source without importing or running it. Imports are
collected from the full ast tree, so mid-file and function-local imports are
seen, not just the ones at the top of the file.

Scope is file-to-file imports plus per-file symbol lists. No call edges, no
schema parsing, no runtime. Those are later phases and must attach to this same
JSON contract without a rewrite.

Usage:
    python graph_builder.py <project_dir> [-o graph.json]
"""
from __future__ import annotations

import argparse
import ast
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

# Directories we never descend into. They hold environments, caches, or vendored
# code that is not part of the project being mapped.
SKIP_DIRS = {
    ".git", ".hg", ".svn", "__pycache__", ".venv", "venv", "env",
    "node_modules", ".mypy_cache", ".pytest_cache", ".tox", "build", "dist",
    ".idea", ".vscode",
}


def discover_py_files(root: Path) -> list[Path]:
    """Return the .py files under root, skipping the noise directories above.

    Only files ending in .py become nodes. Anything else in the tree is ignored,
    which is why the .xlsx and .md files in the test project never appear.
    """
    files = []
    for path in root.rglob("*.py"):
        if any(part in SKIP_DIRS for part in path.relative_to(root).parts):
            continue
        files.append(path)
    return sorted(files)


def module_name_for(rel_parts: tuple[str, ...]) -> str:
    """Dotted module path from the project root for a file's relative parts.

    pkg/sub.py     -> "pkg.sub"
    pkg/__init__.py-> "pkg"
    models.py      -> "models"
    """
    parts = list(rel_parts)
    parts[-1] = parts[-1][:-3]  # strip .py
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def build_module_index(root: Path, files: list[Path]) -> dict[str, str]:
    """Map dotted module path -> node id (root-relative POSIX path).

    This assumes the target directory is the import root (what is on sys.path),
    which is true for the test project. A src/ layout would need the root pointed
    at the source dir. Documented as a Phase 1 assumption.
    """
    index = {}
    for f in files:
        rel = f.relative_to(root)
        node_id = rel.as_posix()
        index[module_name_for(rel.parts)] = node_id
    return index


def _is_docstring(stmt: ast.stmt) -> bool:
    return (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and isinstance(stmt.value.value, str)
    )


def header_import_ids(tree: ast.Module) -> set[int]:
    """ids of the import statements in the file header.

    Header = an optional leading module docstring followed by a run of imports.
    The first statement that is neither the leading docstring nor an import ends
    the header. Imports in the header are normal top-of-file imports
    (deferred=false). Every other import, whether it sits below real code at
    module level or inside a function or class, is deferred=true.
    """
    ids: set[int] = set()
    seen_non_import = False
    for i, stmt in enumerate(tree.body):
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            if not seen_non_import:
                ids.add(id(stmt))
        elif i == 0 and _is_docstring(stmt):
            continue
        else:
            seen_non_import = True
    return ids


def extract_symbols(tree: ast.Module) -> dict:
    """Top-level functions and classes for one file.

    Only module-level definitions are collected. Methods are the functions
    defined directly in a class body. Nested functions and inner classes are not
    listed; that detail is not needed for click-to-expand and would inflate the
    output.
    """
    functions = []
    classes = []
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            functions.append({
                "name": stmt.name,
                "lineno": stmt.lineno,
                "end": getattr(stmt, "end_lineno", None),
            })
        elif isinstance(stmt, ast.ClassDef):
            methods = [
                b.name for b in stmt.body
                if isinstance(b, (ast.FunctionDef, ast.AsyncFunctionDef))
            ]
            classes.append({
                "name": stmt.name,
                "lineno": stmt.lineno,
                "end": getattr(stmt, "end_lineno", None),
                "methods": methods,
            })
    return {"functions": functions, "classes": classes}


def _resolve_relative(level: int, module: str | None, importer_rel: tuple[str, ...],
                      index: dict[str, str]) -> list[tuple[str, str]]:
    """Resolve a relative import to (target_node_id, import_name) pairs.

    importer_rel is the importing file's relative parts. The importing package is
    the directory the file sits in; level counts how many packages to climb.
    Best effort, since the test set has no relative imports. Two forms:
      from .mod import X     -> module given, one candidate package.mod
      from . import sub      -> module None, each name treated as a submodule
    """
    pkg = list(importer_rel[:-1])  # directory parts of the importer
    climb = level - 1
    if climb > len(pkg):
        return []
    base = pkg[: len(pkg) - climb] if climb else pkg
    out = []
    if module:
        dotted = ".".join(base + module.split("."))
        if dotted in index:
            out.append((index[dotted], module))
    return out  # `from . import name` submodule edges are not emitted in Phase 1


def collect_edges(tree: ast.Module, node_id: str, importer_rel: tuple[str, ...],
                  index: dict[str, str], header_ids: set[int]) -> list[dict]:
    """Walk the full tree and return intra-project import edges from this file.

    External imports (stdlib, third party) resolve to nothing and are dropped, so
    they never become nodes or edges. The walk descends into function and class
    bodies, which is why function-local imports are caught even though in the
    test set they are external and produce no edge.
    """
    edges = []
    for n in ast.walk(tree):
        if not isinstance(n, (ast.Import, ast.ImportFrom)):
            continue
        deferred = id(n) not in header_ids
        lineno = n.lineno

        if isinstance(n, ast.Import):
            # `import a, b` may resolve to several files; one edge per target.
            by_target: dict[str, list[str]] = {}
            for alias in n.names:
                target = index.get(alias.name)
                if target and target != node_id:
                    by_target.setdefault(target, []).append(alias.name)
            for target, names in by_target.items():
                edges.append(_edge(node_id, target, names, deferred, lineno))
        else:  # ImportFrom
            if n.level and n.level > 0:
                for target, _name in _resolve_relative(n.level, n.module, importer_rel, index):
                    if target != node_id:
                        names = [a.name for a in n.names]
                        edges.append(_edge(node_id, target, names, deferred, lineno))
            elif n.module:
                target = index.get(n.module)
                if target and target != node_id:
                    names = [a.name for a in n.names]
                    edges.append(_edge(node_id, target, names, deferred, lineno))
    return edges


def _edge(src: str, dst: str, names: list[str], deferred: bool, lineno: int) -> dict:
    return {
        "from": src,
        "to": dst,
        "type": "import",
        "names": names,
        "deferred": deferred,
        "lineno": lineno,
    }


def build_graph(root: Path) -> dict:
    root = root.resolve()
    files = discover_py_files(root)
    index = build_module_index(root, files)

    nodes = []
    edges = []
    for f in files:
        rel = f.relative_to(root)
        node_id = rel.as_posix()
        source = f.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(f))

        header_ids = header_import_ids(tree)
        nodes.append({
            "id": node_id,
            "module": module_name_for(rel.parts),
            "kind": "file",
            "symbols": extract_symbols(tree),
            "data": {},
        })
        edges.extend(collect_edges(tree, node_id, rel.parts, index, header_ids))

    edges.sort(key=lambda e: (e["from"], e["to"], e["lineno"]))
    return {
        "meta": {
            "project_root": str(root),
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "phase": 1,
        },
        "nodes": nodes,
        "edges": edges,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Phase 1 static file-import graph builder")
    ap.add_argument("project_dir", nargs="?", default="/mnt/project",
                    help="directory to parse (default: /mnt/project)")
    ap.add_argument("-o", "--output", default="graph.json", help="output JSON path")
    args = ap.parse_args(argv)

    root = Path(args.project_dir)
    if not root.is_dir():
        print(f"not a directory: {root}", file=sys.stderr)
        return 2

    graph = build_graph(root)
    Path(args.output).write_text(json.dumps(graph, indent=2), encoding="utf-8")
    print(f"wrote {args.output}: {len(graph['nodes'])} nodes, {len(graph['edges'])} edges")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
