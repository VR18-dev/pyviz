"""Phase 3 concurrency fixture: two worker threads in two different project
modules, plus the main thread, so the reduced runtime.json shows a split (two
files active at once) and a rejoin (only the main thread left at the end).

This is a TEST FIXTURE for the Phase 3 acceptance check, not part of the tool and
not part of the test project. It imports the Banca Corner test modules, so run it
from inside a copy of that project (the dir holding allocare.py and
reconciliation.py):

    python -m viztracer --ignore_c_function -o trace_conc.json -- concurrent_demo.py

Do NOT add --include_files here: on Python 3.12 (sys.monitoring) --include_files
drops every thread except the main one, which would erase the concurrency the
check needs. The workers call shallow project functions (no openpyxl), so the raw
trace stays well under the default buffer and the reducer does the file filtering.

worker-allocare loops over allocare.map_asset_class (one allocare.py frame per
call); worker-recon loops over reconciliation._tol (one reconciliation.py frame
per call). Both workers loop until a SHARED wall-clock deadline rather than a
fixed iteration count, so their active spans are guaranteed to overlap in time
(two different project files active at once) regardless of per-call cost. A fixed
iteration count would let the cheaper worker finish before the other ramped and
the overlap would flake. The main thread touches a project file before starting
the workers and again after they join, so it is its own stream and the final
state is the rejoin.
"""
import threading
import time
from decimal import Decimal

import allocare
import reconciliation

# How long both workers run concurrently. The deadline is shared, so both threads
# are alive for essentially this whole window: guaranteed overlap.
WORK_SECONDS = 0.15


def work_allocare(deadline: float) -> None:
    codes = ["10", "190", "330", "20117"]
    i = 0
    while time.monotonic() < deadline:
        allocare.map_asset_class(codes[i & 3])
        i += 1


def work_recon(deadline: float) -> None:
    i = 0
    while time.monotonic() < deadline:
        reconciliation._tol(Decimal(i % 1000 + 1))
        i += 1


def main() -> None:
    # main thread touches a project file first so it is a real stream.
    allocare.map_asset_class("10")

    deadline = time.monotonic() + WORK_SECONDS
    ta = threading.Thread(target=work_allocare, args=(deadline,), name="worker-allocare")
    tb = threading.Thread(target=work_recon, args=(deadline,), name="worker-recon")
    ta.start()
    tb.start()
    ta.join()
    tb.join()

    # workers have rejoined; the main thread alone touches a project file again.
    allocare.map_asset_class("190")


if __name__ == "__main__":
    main()
