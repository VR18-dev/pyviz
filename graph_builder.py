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


# --- Phase 2: static schema pass (SQLAlchemy 2.0 declarative) ---------------
#
# Reads the ORM models from source with ast. No import, no DB connection, no
# reflection. Detects table classes, their columns, foreign keys, and which
# files use which tables, and emits table nodes plus foreign_key and uses_table
# edges into the same graph. Only the 2.0 declarative style is handled:
# `class Base(DeclarativeBase)`, `name: Mapped[...] = mapped_column(...)`,
# `ForeignKey("table.col")`.


def _call_func_name(node: ast.AST) -> str | None:
    """Function name of a call: foo(...) -> 'foo', mod.foo(...) -> 'foo'."""
    if not isinstance(node, ast.Call):
        return None
    f = node.func
    if isinstance(f, ast.Name):
        return f.id
    if isinstance(f, ast.Attribute):
        return f.attr
    return None


def _string_const(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _declarative_base_names(tree: ast.Module) -> set[str]:
    """Classes that ARE the declarative base, i.e. directly subclass
    DeclarativeBase. The base is not a table; tables subclass one of these names
    and add __tablename__. Older declarative_base() factory style is not handled.
    """
    names = set()
    for stmt in tree.body:
        if not isinstance(stmt, ast.ClassDef):
            continue
        for b in stmt.bases:
            if isinstance(b, ast.Name) and b.id == "DeclarativeBase":
                names.add(stmt.name)
            elif isinstance(b, ast.Attribute) and b.attr == "DeclarativeBase":
                names.add(stmt.name)
    return names


def _tablename_of(cls: ast.ClassDef) -> str | None:
    """The __tablename__ = "..." string in a class body, or None if absent."""
    for stmt in cls.body:
        if isinstance(stmt, ast.Assign):
            for t in stmt.targets:
                if isinstance(t, ast.Name) and t.id == "__tablename__":
                    return _string_const(stmt.value)
        elif isinstance(stmt, ast.AnnAssign):
            if isinstance(stmt.target, ast.Name) and stmt.target.id == "__tablename__":
                return _string_const(stmt.value)
    return None


def _foreign_key_table(call: ast.Call) -> str | None:
    """If a mapped_column(...) call contains ForeignKey("table.col"), return the
    table part. Walks the whole call so ForeignKey may sit in any position."""
    for sub in ast.walk(call):
        if isinstance(sub, ast.Call) and _call_func_name(sub) == "ForeignKey":
            for arg in sub.args:
                s = _string_const(arg)
                if s:
                    return s.split(".", 1)[0] if "." in s else s
    return None


def _has_primary_key(call: ast.Call) -> bool:
    for kw in call.keywords:
        if (kw.arg == "primary_key"
                and isinstance(kw.value, ast.Constant)
                and kw.value.value is True):
            return True
    return False


def extract_columns(cls: ast.ClassDef) -> list[dict]:
    """Columns of a table class: annotated assignments whose value is a
    mapped_column(...) call. relationship(...) attributes are not columns and are
    excluded. Order follows source order."""
    cols = []
    for stmt in cls.body:
        if not isinstance(stmt, ast.AnnAssign):
            continue
        if not isinstance(stmt.target, ast.Name):
            continue
        if _call_func_name(stmt.value) != "mapped_column":
            continue
        cols.append({
            "name": stmt.target.id,
            "primary_key": _has_primary_key(stmt.value),
            "foreign_key": _foreign_key_table(stmt.value),
        })
    return cols


def extract_tables(tree: ast.Module, node_id: str) -> list[dict]:
    """Table classes in one file: subclass a declarative base AND define
    __tablename__. The declarative base itself is excluded (no __tablename__)."""
    base_names = _declarative_base_names(tree)
    tables = []
    for stmt in tree.body:
        if not isinstance(stmt, ast.ClassDef):
            continue
        if stmt.name in base_names:
            continue
        base_ids = {b.id for b in stmt.bases if isinstance(b, ast.Name)}
        if not (base_ids & base_names):
            continue
        tablename = _tablename_of(stmt)
        if tablename is None:
            continue
        tables.append({
            "id": f"table:{stmt.name}",
            "kind": "table",
            "classname": stmt.name,
            "tablename": tablename,
            "defined_in": node_id,
            "columns": extract_columns(stmt),
            "data": {},
        })
    return tables


def schema_edges(table_nodes: list[dict],
                 import_edges: list[dict]) -> tuple[list[dict], list[dict], int]:
    """Build foreign_key edges (table -> table) and uses_table edges
    (file -> table). Returns (fk_edges, uses_edges, unresolved_fk_count).

    foreign_key: each column with a ForeignKey resolves its referenced tablename
    to the owning table node. ForeignKey uses tablenames, node ids use class
    names, so resolution goes through the tablename -> table map.

    uses_table: for each import edge that pulls a table class name out of the
    file that defines that table, the importing file is recorded as using it.
    Deduped per (file, table). A file importing only Base gets none.
    """
    by_classname = {t["classname"]: t for t in table_nodes}
    by_tablename = {t["tablename"]: t for t in table_nodes}

    fk_edges = []
    unresolved = 0
    for t in table_nodes:
        for col in t["columns"]:
            ref = col["foreign_key"]
            if ref is None:
                continue
            parent = by_tablename.get(ref)
            if parent is None:
                unresolved += 1
                continue
            fk_edges.append({
                "from": t["id"],
                "to": parent["id"],
                "type": "foreign_key",
                "via": col["name"],
                "ref_table": ref,
            })

    seen = set()
    use_edges = []
    for e in import_edges:
        for name in e.get("names", []):
            t = by_classname.get(name)
            if t is None or t["defined_in"] != e["to"]:
                continue
            key = (e["from"], t["id"])
            if key in seen:
                continue
            seen.add(key)
            use_edges.append({"from": e["from"], "to": t["id"], "type": "uses_table"})

    fk_edges.sort(key=lambda x: (x["from"], x["to"], x["via"]))
    use_edges.sort(key=lambda x: (x["from"], x["to"]))
    return fk_edges, use_edges, unresolved


def build_graph(root: Path) -> dict:
    root = root.resolve()
    files = discover_py_files(root)
    index = build_module_index(root, files)

    nodes = []
    import_edges = []
    trees: dict[str, ast.Module] = {}
    for f in files:
        rel = f.relative_to(root)
        node_id = rel.as_posix()
        source = f.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(f))
        trees[node_id] = tree

        header_ids = header_import_ids(tree)
        nodes.append({
            "id": node_id,
            "module": module_name_for(rel.parts),
            "kind": "file",
            "symbols": extract_symbols(tree),
            "data": {},
        })
        import_edges.extend(collect_edges(tree, node_id, rel.parts, index, header_ids))

    import_edges.sort(key=lambda e: (e["from"], e["to"], e["lineno"]))

    # Phase 2 schema pass. File nodes and import edges above are not touched; the
    # table nodes and schema edges are appended, so the Phase 1 portion of the
    # graph is unchanged.
    table_nodes: list[dict] = []
    for node_id in sorted(trees):
        table_nodes.extend(extract_tables(trees[node_id], node_id))
    table_nodes.sort(key=lambda t: t["classname"])
    fk_edges, use_edges, unresolved_fk = schema_edges(table_nodes, import_edges)

    return {
        "meta": {
            "project_root": str(root),
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "phase": 2,
            "unresolved_foreign_keys": unresolved_fk,
        },
        "nodes": nodes + table_nodes,
        "edges": import_edges + fk_edges + use_edges,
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
    files = sum(1 for n in graph["nodes"] if n["kind"] == "file")
    tables = sum(1 for n in graph["nodes"] if n["kind"] == "table")
    et: dict[str, int] = {}
    for e in graph["edges"]:
        et[e["type"]] = et.get(e["type"], 0) + 1
    edge_summary = ", ".join(f"{et[k]} {k}" for k in sorted(et))
    print(f"wrote {args.output}: {files} file nodes, {tables} table nodes; "
          f"edges: {edge_summary or 'none'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
