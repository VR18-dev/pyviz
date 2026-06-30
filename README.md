# pyviz: static file-import graph + schema view + runtime glow

Parses a Python project and renders its files, imports, and database schema as an
interactive graph in the browser, then animates a real execution trace as a glow
over that same graph. The static passes read source with `ast` and never import,
run, or connect to anything; the runtime pass replays a recorded trace and never
re-parses source.

This is the full three-phase plan. See DECISIONS.md for the plan, the data-model
contract, and the build results.

- Phase 1 (static, file level): file nodes with their functions and classes, and
  the import edges between project files.
- Phase 2 (static, schema level): table nodes from a SQLAlchemy 2.0 models file,
  foreign-key edges between tables, and uses_table edges from each file to the
  tables it imports. Same graph.json, new node and edge kinds.
- Phase 3 (runtime, file level): a glow that replays a viztracer trace over the
  file nodes. The active file glows, the glow pulses along an import edge when
  control moves between files, and concurrent threads show as multiple glows that
  split and rejoin. Separate runtime.json file; the static graph is untouched.

## Files

    graph_builder.py     parser and graph builder (stdlib ast + pathlib only)
    trace_reducer.py     reduces a viztracer trace + graph.json to runtime.json
    concurrent_demo.py   test fixture: two worker threads for the split/rejoin check
    verify_phase1.py     checks file/import targets (scoped to kind=file / type=import)
    verify_phase2.py     checks schema targets (tables, foreign keys, uses_table)
    verify_phase3.py     checks runtime targets (sequential and concurrent glow)
    make_inline.py       regenerates index_inline.html from index.html + graph.json (+ runtime.json)
    index.html           front-end, fetches graph.json and runtime.json (must be served)
    index_inline.html    same page with graph.json and runtime.json inlined (opens by double-click)
    vendor/              cytoscape, dagre, cytoscape-dagre (no CDN, no build)
    graph.json           sample static graph generated from /mnt/project
    runtime.json         sample runtime timeline from the sequential test trace
    DECISIONS.md         plan, contract, and build results
    .gitignore           keeps __pycache__/ and *.pyc out of the repo

## Generate graph.json

No dependencies beyond the standard library. The schema pass runs automatically;
a project with no SQLAlchemy models simply yields zero table nodes.

    python graph_builder.py /path/to/project -o graph.json

Default project dir is /mnt/project, default output is graph.json.

## View the graph

The front-end fetches graph.json, which a browser blocks over file:// (CORS), so
serve the folder rather than double-clicking index.html:

    cd <this folder>
    python -m http.server 8000

Then open http://127.0.0.1:8000/index.html

To eyeball the render with no server, open index_inline.html by double-click. It
carries graph.json inlined, so it does not fetch anything. The shipped index.html
still loads graph.json through the swappable data source, which is the seam a
later phase replaces with a live stream.

In the page:

- View toggle (top of the side panel): files, schema, both, or runtime.
  - files: file nodes and import edges (Phase 1).
  - schema: table nodes and foreign-key edges, plus the files that use tables and
    their uses_table edges. Files that use no table are hidden in this view.
  - both: everything.
  - runtime: the same file nodes and import edges as the files view, plus a
    timeline scrubber that replays runtime.json as a glow (Phase 3, below).
- Click a file node to see its functions and classes with line ranges.
- Click a table node to see its columns, with primary keys (PK) and foreign keys
  (FK to the referenced table) marked.
- Click an edge to see its detail: imported names and deferred flag for imports,
  the via column and referenced table for foreign keys, the file/table pair for
  uses_table.
- Legend: solid blue import, dashed deferred import, solid amber foreign key,
  dotted teal uses_table; box = file, barrel = table.

## Regenerate the inline page

index_inline.html must never be hand-edited. After regenerating graph.json or
runtime.json (or editing index.html), rebuild the inline page so they stay in
sync:

    python make_inline.py --runtime runtime.json

It reads index.html as the template and injects the current graph.json as
window.GRAPH_DATA and, with --runtime, runtime.json as window.RUNTIME_DATA. Drop
--runtime to inline the static graph only.

## Phase 3: the runtime glow

Phase 3 replays a real execution trace as a glow over the file nodes. Three
steps: capture a trace with viztracer, reduce it to runtime.json, view it.

### 1. Capture a trace

viztracer is the capture engine (`pip install viztracer`). pyviz does not ship a
tracer. The raw trace is large: a trivial `verify_load.py` run with no flags is
about 184 MB and a million events, and the default circular buffer overflows and
drops the earliest events. Shrink it at capture time.

Single-threaded program. `--include_files <root>` keeps only frames under the
project root, which makes the trace small and clean:

    cd /path/to/project
    python -m viztracer --ignore_c_function --include_files /path/to/project \
        -o trace.json -- verify_load.py /path/to/project

That run reduces to about 1.5 MB and 11k events here.

Threaded program. Do NOT use `--include_files` when threads matter. On Python
3.12 (the sys.monitoring backend) `--include_files` drops every thread except the
main one, which erases the concurrency. Trace without it and let the reducer do
the filtering; keep the workload shallow so the trace stays under the buffer:

    cd /path/to/project
    cp /path/to/pyviz/concurrent_demo.py .
    python -m viztracer --ignore_c_function -o trace.json -- concurrent_demo.py

concurrent_demo.py is the bundled fixture: two worker threads in two different
project modules plus the main thread, sized by a shared wall-clock deadline so the
split (two files active at once) is reproducible.

viztracer writes Chrome-trace JSON: `{"traceEvents": [...]}`. Python function
events carry their location in the name as `func (/abs/path/file.py:lineno)`; C
and builtin calls have no path and the reducer drops them.

### 2. Reduce the trace to runtime.json

    python trace_reducer.py trace.json --graph graph.json -o runtime.json

The reducer streams the trace (it does not load the whole file into memory),
parses each event's path, strips `meta.project_root` from graph.json off it, and
keeps only paths that match a `kind=file` node id. Per thread it computes the
active file as the deepest open project frame at each instant (library frames are
transparent, so the active file does not flicker off during a library call),
collapses consecutive identical files into activation spans, and tags each
file-to-file transition `import` if that static import edge exists, else `none`.
If no event joins to a graph node, the trace and graph were built against
different roots: the reducer says so and stops rather than emit an empty glow.

The graph you pass must share the root you traced. graph.json here was generated
from /mnt/project and the sample runtime.json was traced there too, so they match.
If you trace a copy at another path, regenerate graph.json against that path (or
pass the reducer a graph whose project_root matches the trace).

### 3. View the glow

Serve the folder and open index.html, or open index_inline.html by double-click
(it carries the sample runtime.json inlined). Click the runtime view, then play.

- The scrubber plays, pauses, and seeks; the speed control runs slower than real
  time (default 0.1x) because these traces last well under a second.
- Each active file glows. Each thread gets its own glow color, shown in the
  per-stream legend, so a split reads as two differently colored glows at once.
- When control moves between files along a static import edge, that edge pulses.
- Clicking nodes and edges still shows their Phase 1/2 detail in this view.

### Honest properties

- This is replay of a recorded trace, not live streaming. Live is deferred. The
  trace source is a swappable function (createTraceSource) mirroring the graph
  source, so a live stream can replace it without touching the player.
- A file glows only while its own Python frames are on the stack. A file whose
  work is delegated to a library stays dark even though it is statically imported.
  For the test project, database.py, main.py, schemas.py, and reconciliation.py
  never light up in the sequential run: their work runs as SQLAlchemy internals or
  is never called. The runtime glow and the static import graph do not fully
  coincide, and that gap is the point.
- The one subtlety: a module lights up at import time, while its own module-body
  frame is on the stack, and stays lit through the library work that body triggers
  (models.py glows for its SQLAlchemy mapper setup in the concurrent trace). The
  "stays dark" property is about call-time delegation, not import-time execution.
- The browser canvas paint is not verifiable headlessly. The reducer output, the
  acceptance checks, and that the JS parses and the glow logic is wired are
  verified; the animation itself must be eyeballed by serving the page.

verify_phase1 re-derives the file node set, import edge set, per-file symbol
counts, and deferred flags (scoped to the file/import part of the combined graph),
and prints a pass/fail line per check. It also dumps every import the walk found,
internal and external, so you can see the parser descends into function bodies.

verify_phase2 re-derives the 14 table nodes (classname, tablename, column count,
primary key), the 14 foreign-key edges, and the 26 uses_table edges with their
per-file breakdown, and prints a pass/fail line per check.

## Cleanup carried in this build

- Removed a stray graph_builder compiled bytecode file and added .gitignore so
  __pycache__/ and *.pyc are never committed.
- Vendor libraries live under vendor/ with the dotted names index.html expects:
  cytoscape.min.js, dagre.min.js, cytoscape-dagre.js.
- index_inline.html is now generated by make_inline.py from index.html and
  graph.json, so it cannot drift from a regenerated graph.

## Limits

- Schema parsing handles only SQLAlchemy 2.0 declarative style: a class that
  subclasses DeclarativeBase and defines __tablename__, with columns written as
  name: Mapped[...] = mapped_column(...). The older declarative_base() factory,
  Column()-style attributes, and dynamically built models are not parsed.
- Pydantic models (schemas.py here) are API response models, not tables, and are
  excluded. They are ordinary classes with no __tablename__, so the table
  detector skips them.
- Dynamically built imports (importlib, computed __import__) are invisible to a
  static parser. Documented, not handled here.
- The target directory is treated as the import root. A src/ layout needs the
  root pointed at the source dir.
- The browser canvas paint is not verifiable headlessly. The graph data, the
  library wiring, and a dagre layout run over the combined graph are verified;
  the visual render must be eyeballed by serving the page or opening
  index_inline.html.
