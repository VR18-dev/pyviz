# DECISIONS.md

Shared source of truth for the code-visualization tool. Chats in this project
cannot see each other, so this file carries the decisions. Read it at the start
of a chat. Update it at the end.

Last updated: 2026-06-29 (Phase 2 build chat: schema pass + schema view built and verified).

---

## What this project is

A personal tool that visualizes a Python project's structure and, eventually,
its live execution. Three phases, in build order. No AI features. Standalone
first; a VSCode extension is only a later possibility if the standalone proves
useful.

The static-versus-runtime line is kept explicit everywhere in this file, because
the two are different engines and must never blur:

- Static = reads code without running it. Phases 1 and 2.
- Runtime = watches code execute. Phase 3, the glow.

### Phase 1 (static, file level)

Parse a Python project's files and their imports. Render an interactive diagram
of how files connect. Click a file node to see its functions and classes.

### Phase 2 (static, schema level)

For a schema or models file, show the tables, how they relate to each other, and
which files use them. Reads the source statically; it does not connect to a live
database.

### Phase 3 (runtime, the glow)

When the program runs, the currently executing file glows and the glow travels
along the connections as control moves between files. It splits across branches
when execution is concurrent (threads, async, multiprocessing) and rejoins as
those finish. This is the distinctive part of the project.

---

## Research: what already exists and where the gap is

Verified 2026-06-28. Grouped by the engine each tool uses.

### Static, import/file level

- pydeps (Python). Builds the import graph and renders a static Graphviz SVG.
  Closest to the Phase 1 core; it already draws the "files and imports" picture.
  But the SVG is static (no click-to-expand, no animation) and it hands you a
  picture, not a data structure you own.
- dependency-cruiser (JS/TS only). Import graph plus a rules engine, outputs
  dot/JSON/HTML. Wrong language, but a clean model to learn from for
  "graph plus machine-readable output."
- modulegraph (Python). A library (py2app/py2exe) that builds a module graph
  from bytecode. Library not viewer, import-level only, heavier than needed for
  a single project root.

### Static, symbol level, interactive

- Sourcetrail. The closest thing that ever existed to the Phase 1 + 2 vision:
  interactive graph, click a symbol to see its relationships, C/C++/Java/Python,
  fully offline. Archived end of 2021; survives only as community forks (a
  maintained fork, and Quarkslab's NumbatUI). Heavy C++/Qt desktop app, indexes
  to a DB, weak Python indexer, no runtime view. Reference design to study, not a
  base to build on.
- Sourcegraph. Code search and cross-references at scale. Killed its free and
  Cody Pro individual tiers mid-2025; now enterprise-only (around $16k/year) and
  pivoted to AI. Not a visual dependency-graph tool and not for one personal
  project. Irrelevant here.
- CodeSee. Was the browser-based dependency map. Shut down as a standalone
  product in February 2024, folded into GitKraken/Axosoft. Dead as a self-serve
  tool.

### Schema (Phase 2)

- SchemaSpy. Mature, but introspects a live database over JDBC and emits static
  HTML + ER diagrams. Phase 2 input here is a models/ORM file read statically,
  and the distinctive link is table-to-the-files-that-use-it. SchemaSpy does
  neither. Reference for ER rendering, not a component.

### Runtime (Phase 3)

- viztracer. Apache 2.0, actively maintained (v1.1.1, Nov 2025), Python 3.9+.
  Records every function entry/exit with timestamps, uses sys.monitoring on
  3.12+, handles threads, multiprocessing, subprocess, os.fork,
  concurrent.futures, and asyncio out of the box. Outputs Chrome-trace JSON
  (process id, thread id, file, function, start/end), viewed in Perfetto as a
  timeline/flamegraph. It does NOT render a glow over a dependency graph.
  Conclusion: viztracer is the capture engine for Phase 3, not a competitor to
  the visualization. Do not build a Python tracer from scratch.
- py-call-graph / pycallgraph2. Runtime-derived but produces a static
  post-mortem PNG after the run. Original unmaintained; the "2" fork is live.
  No animation, weak concurrency. Worse than viztracer as a data source.

### The real gap

No single tool does all three: an interactive static file-dependency graph, the
same graph reused as a schema/usage view, and real execution animated as a glow
traveling over that exact graph in time order, splitting across concurrent
threads/processes/async and rejoining. The pieces exist apart: Sourcetrail did
the interactive static graph (and is dead), viztracer does the runtime capture
(and shows a timeline, not a graph). The glow-over-the-dependency-graph driven by
a real trace is the novel part, and it is novel precisely because it requires
joining a static structural graph to a runtime event stream at file granularity,
which none of these tools build.

### Honest verdict on the plan

Phase 1 alone has low novelty. pydeps already draws the import graph; Sourcetrail
did the interactive version better. If a static picture were the whole goal, the
answer would be to run pydeps and stop. The reason to build Phase 1 is to own a
clean, extensible graph structure that the live tracer can attach to, which no
existing static tool exposes. Build Phase 1 as the substrate for Phase 3, not as
a product in itself. The glow is worth building and is the point.

---

## Phase 1 spec (only Phase 1)

### Stack

- Python 3.11+. Parser uses stdlib `ast` and `pathlib`. No heavy parser deps.
- Output: a single `graph.json`.
- Front-end: static HTML using Cytoscape.js with a layered layout
  (cytoscape-dagre or fcose). Vendored file or CDN, no build step.
- Serving Phase 1: generate a folder, open the HTML (or `python -m http.server`).
  No application server yet; that arrives with Phase 3.

### Parsing approach: ast, not pydeps/modulegraph

Reasons, in order:

1. `ast` gets imports and the per-file functions/classes in one pass over each
   file. pydeps/modulegraph give only the import graph, so the symbol pass would
   still be written by hand; they add a dependency without removing work.
2. `ast` never imports or runs the target code. It stays purely static, which is
   what Phase 1 must be and what keeps it safe on arbitrary projects.
   pydeps/modulegraph touch bytecode.
3. Full ownership of the data model, which Phases 2 and 3 need.

Verified on the project's own test input (the Banca Corner adapter, 7 modules):
10 internal import edges extracted correctly, per-file symbol counts correct
(models.py 15 classes, allocare.py 11 functions + 1 class, etc.). The ast walk
also catches the deferred mid-file `from models import (...)` in allocare.py and
the function-local imports inside the as-of queries.

Known Phase 1 limitation: ast cannot see dynamically built imports (importlib,
computed __import__). Rare; Phase 3's real trace catches actual runtime imports
anyway. Documented, not fixed now.

### Graph data model (the contract)

This is the thing that makes Phases 2 and 3 attach without a rewrite. Two
load-bearing decisions:

- Node id = project-root-relative POSIX path. Not the module name (names collide
  across packages), not the absolute path (not portable). viztracer events carry
  absolute file paths; at trace time, strip the project root to get the same
  relative path and join directly. This is what lets the glow land on the right
  node.
- Every edge carries a `type` discriminator. Phase 1 emits only `type: "import"`.
  Phase 2 adds `uses_table` edges and table nodes to the same structure. Phase 3
  streams `runtime` activations keyed on the same node ids. The renderer styles
  by type; the glow is a CSS class toggled on nodes/edges over time, which
  Cytoscape does natively.

Shape (informal):

```
{
  "meta":  { "project_root": "...", "generated_at": "...", "phase": 1 },
  "nodes": [
    {
      "id": "allocare.py",            // root-relative POSIX path, the join key
      "module": "allocare",
      "kind": "file",
      "symbols": {
        "functions": [ { "name": "load_corner", "lineno": 120, "end": 300 } ],
        "classes":   [ { "name": "LoadReport",  "lineno":  95, "end": 110,
                         "methods": [ ... ] } ]
      },
      "data": {}                       // open bucket for later phases
    }
  ],
  "edges": [
    {
      "from": "main.py",
      "to":   "allocare.py",
      "type": "import",                // discriminator; Phases 2/3 add new types
      "names": ["load_corner", "positions_as_of"],
      "deferred": false,               // true for function-local / mid-file imports
      "lineno": 14
    }
  ]
}
```

### Rendering and interactivity

A local web app, not a Qt desktop app and not a static Graphviz SVG. Reason:
animating a glow over edges in time order is trivial in Cytoscape and
clunky-to-impossible in the other two. It also keeps the VSCode-webview path open
for free.

Library: Cytoscape.js with a layered layout (dagre) or force layout (fcose).
It handles click events, expand/collapse, pan/zoom, and per-element class
toggling, and scales to hundreds of nodes. D3-force is more control for more
code; vis-network is simpler but less flexible; WebGL libs are overkill at this
size. Cytoscape is the default.

Phase 1 front-end: load `graph.json`, lay it out, render file nodes and import
edges, click a file node to show its functions and classes in a side panel or an
expanded node. Style via classes so the glow attaches later.

### In scope for Phase 1

Parse a project directory, build `graph.json` (file nodes with symbol lists,
import edges with imported names and a module-level-vs-deferred flag), render it
interactively, click a file node to see its functions and classes.

### Explicitly out of scope (do not build early)

- Schema parsing (Phase 2).
- Tracer, websocket, application server, live anything (Phase 3).
- VSCode extension.
- Function-to-function call edges. Phase 1 is file-to-file imports plus per-file
  symbol lists. Symbol lists are collected now only because they are free in the
  same ast pass and needed for click-to-expand.

### Cheap insurance before Phase 2

Confirm once that a viztracer-style event (absolute file path) maps onto the
relative-path node ids. The probe already keys nodes by path, so the join is
direct, but validating it protects the load-bearing decision before more is built
on top of it.

---

## Phase 1 build results (2026-06-29)

Phase 1 is built and verified against /mnt/project. Static only: the parser reads
source with ast and never imports or runs it.

### What was built

- graph_builder.py. stdlib ast + pathlib only, no third-party deps. CLI takes a
  project dir (default /mnt/project) and writes graph.json. Discovers .py files
  with rglob, extracts top-level functions and classes (classes carry method
  names) with lineno/end, walks the full ast tree for imports, resolves
  intra-project imports to file-to-file edges, drops stdlib and third-party
  imports.
- verify_phase1.py. Re-derives the acceptance targets (node set, edge set,
  per-file symbol counts, deferred flags) and prints pass/fail. Also dumps every
  import the walk found, internal and external, so the function-body descent is
  visible.
- index.html. Cytoscape.js front-end with the cytoscape-dagre layered layout,
  vendored (no CDN, no build step). Loads graph.json through a swappable source
  (createGraphSource), renders file nodes and import edges, click a node for its
  functions and classes, click an edge for its imported names and deferred flag.
  Node and edge styling is driven by CSS classes, and an unused .glow class is
  already in the stylesheet, so Phase 3 attaches by toggling a class.
- index_inline.html. Same page with graph.json inlined as window.GRAPH_DATA, so
  it renders from file:// by double-click. The shipped index.html has no
  GRAPH_DATA and fetches graph.json, keeping the swappable seam intact.
- vendor/ holds cytoscape 3.30.2, dagre 0.8.5, cytoscape-dagre 2.5.0.
- graph.json is the generated sample output for /mnt/project.

### Verified run output (verify_phase1.py /mnt/project)

    === checks ===
      [PASS] node set
      [PASS] zero non-.py nodes
      [PASS] edge set
      [PASS] edge count == 10
      [PASS] per-file symbol counts
      [PASS] allocare->models deferred=true
      [PASS] other 9 edges deferred=false
    OK

All seven acceptance targets reproduced independently:
- 7 file nodes: allocare, database, main, models, reconciliation, schemas,
  verify_load. Zero non-.py nodes.
- 10 import edges, exactly the expected set.
- Per-file (functions, classes): allocare (11,1), database (2,0), main (8,0),
  models (0,15), reconciliation (4,0), schemas (0,8), verify_load (2,0).
- allocare->models is deferred=true (the mid-file module-level
  `from models import (...)` at line 176). The other 9 are deferred=false.

The import dump confirmed the full-tree walk descends into function bodies: it
caught the function-local `from sqlalchemy import select` in allocare.py
(L510, L529) and `import glob` / `import re` inside main.py `_find_files`
(L54, L55). All are external, so they correctly produce no edges, exactly as the
spec predicted.

Rendering was also exercised headlessly: the three vendored libraries load, the
dagre layout registers via cytoscape.use, and a layout run positions all 7 nodes
at distinct coordinates over the 10 edges. The actual browser canvas paint is NOT
verifiable in this sandbox; it must be eyeballed by serving the page (or opening
index_inline.html). graph.json was confirmed to be valid JSON matching the
contract: meta {project_root, generated_at, phase:1}, node {id, module, kind,
symbols{functions,classes}, data:{}}, edge {from, to, type:"import", names,
deferred, lineno}.

### Build-time decisions

- Deferred rule. An import is deferred=false only if it is a module-level
  statement inside the file header, where the header is an optional leading
  docstring followed by an unbroken run of imports. The first statement that is
  neither ends the header. Every other import, whether module-level below real
  code or nested in a function or class, is deferred=true. This is what marks the
  mid-file allocare->models import deferred without special-casing it.
- One edge per import statement. Edges are not merged by (from,to). Each carries
  its own lineno and deferred flag, which is lossless and the right base for
  later phases. On the test set this still yields exactly 10, since no file
  imports the same project module twice. If a file did, it would show two edges
  to the same target, by design.
- Import root assumption. The target directory is treated as the import root
  (what sits on sys.path). True for /mnt/project. A src/ layout would need the
  root pointed at the source dir. Absolute imports resolve against a dotted
  module index built from each file's root-relative path; relative imports
  (from .mod import x) resolve against the importer's package. The test set has
  no relative imports, so that path is best-effort and documented, not exercised.
- Directory walk. rglob for *.py, skipping a fixed noise list (.git,
  __pycache__, .venv, venv, env, node_modules, caches, build, dist, .idea,
  .vscode). Only .py files become nodes, which is why the .xlsx and .md files in
  the test project never appear.
- Symbols. Only top-level functions and top-level classes are listed, with class
  methods being the functions defined directly in the class body. Nested
  functions and inner classes are not collected. That is all click-to-expand
  needs and it keeps the output small.
- Layout. cytoscape-dagre (layered, top-down), chosen over fcose because the
  import graph is a DAG-shaped hierarchy and a layered layout reads more clearly;
  fcose remains a one-line swap if a force layout is wanted later.
- Vendored, not CDN. The three libs are committed under vendor/ so the page has
  no network dependency at view time and no build step.

### Known limitations (Phase 1)

- ast cannot see dynamically built imports (importlib, computed __import__).
  Documented in the spec; Phase 3's real trace catches actual runtime imports.
- Imported names that are themselves submodules (from pkg import submod) are not
  resolved to edges; only the from-module is resolved. Not present in the test
  set.
- The browser canvas paint is unverified here (no browser in the sandbox). Serve
  the page or open index_inline.html to confirm the render.

---

## Phase 2 build results (2026-06-29)

Phase 2 is built and verified against /mnt/project. Static only: the schema pass
reads models.py with ast and never imports, runs, or reflects it. It extends the
Phase 1 graph_builder; it does not fork or rewrite it. The file nodes and import
edges from Phase 1 are byte-identical in the combined graph (verified by comparing
the kind=file / type=import subset against the Phase 1 graph.json), so Phase 1 is
untouched.

### What was built

- graph_builder.py schema pass. Same stdlib ast + pathlib, no third-party deps.
  Detects table classes (subclass a DeclarativeBase-derived base AND define
  __tablename__; the base itself, having no __tablename__, is excluded). Extracts
  per-table columns from `name: Mapped[...] = mapped_column(...)` annotated
  assignments; relationship(...) attributes are not columns. Per column it records
  name, primary_key (mapped_column has primary_key=True), and foreign_key (the
  table part of ForeignKey("table.col"), found by walking the mapped_column call).
  Emits one table node per table class, foreign_key edges table->table (resolved
  through a tablename->table map, since ForeignKey uses tablenames but node ids use
  class names), and uses_table edges file->table (each import edge that pulls a
  table class name out of the file that defines it, deduped per file/table). Table
  nodes and schema edges are appended after the file nodes and import edges, which
  are left in place.
- verify_phase1.py scoped. Its node/import checks now filter to kind=="file" and
  type=="import" so they still hold on the combined graph. All its original PASS
  lines reproduce: 7 file nodes, 10 import edges, the same per-file symbol counts,
  allocare->models still deferred=true.
- verify_phase2.py added. Re-derives the schema targets independently and prints
  pass/fail: the 14 table nodes (classname, tablename, column count, primary key),
  the 14 foreign_key edges by classname and via column, zero unresolved foreign
  keys, and the 26 uses_table edges with their per-file breakdown.
- index.html extended. Same Cytoscape canvas, dagre layout, swappable
  createGraphSource, and the inert .glow class seam. Adds a files / schema / both
  view toggle. Table nodes are styled distinctly from file nodes (barrel vs box,
  different colors), and foreign_key (amber, solid) and uses_table (teal, dotted)
  edges distinctly from import edges, all by CSS class so Phase 3 still attaches by
  class toggle. Clicking a table node lists its columns with PK and FK marked;
  file-node click-to-see-functions is unchanged.
- make_inline.py added. Regenerates index_inline.html from index.html + graph.json
  by injecting window.GRAPH_DATA, so the inline page can no longer drift from a
  regenerated graph. index_inline.html is no longer hand-edited.
- Cleanup carried: removed the stray graph_builder bytecode (.pyc) and added
  .gitignore (__pycache__/, *.pyc); placed the three vendor libs under vendor/ with
  the dotted names the pages load (cytoscape.min.js, dagre.min.js,
  cytoscape-dagre.js), correcting the underscore-named uploads.

### Verified run output

verify_phase2.py /mnt/project:

    === phase 2 checks ===
      [PASS] 14 table nodes
      [PASS] Base excluded
      [PASS] table classname/tablename/column counts
      [PASS] every table pk == [id]
      [PASS] 14 foreign_key edges
      [PASS] foreign_key edge set
      [PASS] zero unresolved foreign keys
      [PASS] every fk resolves to a table node
      [PASS] 26 uses_table edges
      [PASS] uses_table per-file breakdown
    OK

verify_phase1.py /mnt/project still prints all seven PASS lines on the combined
graph. The builder run reports: 7 file nodes, 14 table nodes; edges 10 import,
14 foreign_key, 26 uses_table.

Targets reproduced independently:
- 14 tables, Base excluded, every primary key [id]. Column counts:
  CustodianBank 4, Client 6, Portfolio 8, PortfolioCurrency 5, CustodyAccount 6,
  CashAccount 8, Security 16, SecurityInterestDef 9, SecurityFeature 7, FxRate 8,
  Position 24, CashBalance 10, TransactionHeader 19, TransactionMovement 20.
- 14 foreign_key edges, the exact child->parent set, zero unresolved.
- 26 uses_table edges: allocare.py 14, main.py 2, reconciliation.py 4,
  verify_load.py 6, database.py 0. models.py and schemas.py also contribute 0
  (models.py defines the tables but does not import them from itself; schemas.py
  imports no models).

Rendering was exercised headlessly: the three vendored libs load in node, the
dagre layout registers, and a layout run positions all 21 nodes (7 file + 14
table) at distinct finite coordinates over the 50 edges. The actual browser canvas
paint is NOT verifiable in this sandbox; it must be eyeballed by serving index.html
or opening index_inline.html. The HTML parses, the vendor script paths resolve, the
app script passes node --check, and the toggle and click handlers are wired.

### Contract additions (consistent with the Phase 1 contract)

- Table node id is "table:" + classname, kind "table". It carries classname,
  tablename, defined_in (the file node id), a columns list
  ({name, primary_key, foreign_key}), and the open data bucket. This keeps table
  ids in a separate namespace from file ids (which are paths), so the two never
  collide.
- foreign_key edge: {from: table:Child, to: table:Parent, type: "foreign_key",
  via: <column>, ref_table: <tablename>}.
- uses_table edge: {from: <file>, to: table:Class, type: "uses_table"}.
- meta.phase is bumped to 2 and meta carries unresolved_foreign_keys. File nodes
  and import edges keep their Phase 1 shape exactly; only additions, no mutations.
  The single graph.json now holds kind "file" and "table" nodes and edge types
  "import", "foreign_key", "uses_table". The edge.type discriminator the Phase 1
  contract already defined is what let this attach without restructuring.

### Build-time decisions

- Resolution direction. ForeignKey carries a tablename ("clients.id"); node ids
  are class names ("table:Client"). The pass builds a tablename->table map from the
  table nodes and resolves through it, counting any FK whose tablename is not a
  known table as unresolved (0 on this input).
- uses_table is derived from the existing import edges, not from a second source
  scan. A file uses a table iff it imports that table's class name out of the file
  that defines it. This reuses the Phase 1 import edges and keeps the two passes
  consistent; a file that imports only Base gets zero uses_table edges.
- Append, do not re-sort across kinds. File nodes then table nodes; import edges
  then foreign_key then uses_table. Each group is sorted within itself for a
  deterministic file. This keeps the Phase 1 subset positionally stable and easy to
  diff.
- Schema pass always runs; it is cheap and static. On a project with no SQLAlchemy
  models it yields zero table nodes and the graph is effectively Phase 1.

### Known limitations (Phase 2)

- Only SQLAlchemy 2.0 declarative is parsed: class subclassing DeclarativeBase
  with __tablename__, columns as name: Mapped[...] = mapped_column(...). The older
  declarative_base() factory, Column()-style attributes, table mixins, and
  dynamically built models are not handled. Documented, not built.
- Pydantic models are excluded by construction: they have no __tablename__, so the
  table detector skips them. schemas.py produces no table nodes.
- Composite primary keys and composite/named foreign-key constraints declared in
  __table_args__ (rather than on the column) are not parsed. The test models use
  single-column id primary keys and per-column ForeignKey, which are covered.
- Imported names that are submodules rather than table classes are ignored for
  uses_table (only class-name matches against the defining file count).
- Browser canvas paint is unverified here, as in Phase 1.

---

## Future-proofing decisions (so Phases 2 and 3 attach cleanly)

- Node id = project-root-relative POSIX path. (Phase 3 join key.)
- `edge.type` discriminator on every edge. (Phase 2 and 3 add new edge/node
  types to the same JSON.)
- `node.data` open bucket per node. (Later phases hang fields here without
  schema churn.)
- viztracer is the Phase 3 capture engine. The glow work is mapping its
  per-function events up to file nodes and animating them in time order; the
  capture itself is solved, do not rebuild it.
- Front-end reads from a swappable data source (a static `graph.json` now; a live
  socket/SSE stream in Phase 3). Keep that seam even though Phase 1 only needs the
  static file.

---

## Open questions / risks

- The glow carries the most technical risk, and it lives entirely on the
  static-to-runtime join. The join is direct by design (relative path), but it is
  unvalidated end to end until Phase 3.
- viztracer's asyncio view benefits from `--log_async` (tasks shown as threads).
  Worth checking how that maps to the split/rejoin model before Phase 3.
- Layout stability across re-parses matters once the glow animates over the
  graph; a jumpy layout would make the animation unreadable. Decide on a stable
  layout (seeded fcose or dagre) when Phase 1 rendering is built.

---

## Test input note

The Python project under `/mnt/project` (the Banca Corner / Allocare adapter) is a
test input for debugging the parser, not part of this tool and not training data.
It is a real 7-module project with module-level, mid-file, and function-local
imports, which makes it a good first parser target.
