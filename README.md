# pyviz Phase 1: static file-import graph

Parses a Python project and renders its files and imports as an interactive
graph in the browser. Static only: the parser reads source with `ast` and never
imports or runs the target code.

This is Phase 1 of a three-phase plan. See DECISIONS.md for the full plan, the
data-model contract, and the build results. Phases 2 (schema view) and 3 (the
runtime glow) are not built here and attach to the same graph.json contract.

## Files

    graph_builder.py     parser and graph builder (stdlib ast + pathlib only)
    verify_phase1.py     checks the output against the acceptance targets
    index.html           front-end, fetches graph.json (must be served)
    index_inline.html    same page with graph.json inlined (opens by double-click)
    vendor/              cytoscape, dagre, cytoscape-dagre (no CDN, no build)
    graph.json           sample output generated from /mnt/project
    DECISIONS.md         plan, contract, and Phase 1 build results

## Generate graph.json

No dependencies beyond the standard library.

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

In the page: click a file node to see its functions and classes with line ranges
in the side panel. Click an edge to see its imported names and whether it is
deferred. Solid edges are top-of-file imports, dashed edges are deferred
(mid-file or function-local).

## Verify

    python verify_phase1.py /mnt/project

It re-derives the node set, edge set, per-file symbol counts, and deferred flags
and prints a pass/fail line per check, then OK or FAIL. It also dumps every
import the walk found, internal and external, so you can see the parser descends
into function bodies.

## Limits

- Dynamically built imports (importlib, computed __import__) are invisible to a
  static parser. Documented, not handled here.
- The target directory is treated as the import root. A src/ layout needs the
  root pointed at the source dir.
- The browser canvas paint is not verifiable headlessly. The graph data, the
  library wiring, and the layout run are verified; the visual render must be
  eyeballed by serving the page or opening index_inline.html.
