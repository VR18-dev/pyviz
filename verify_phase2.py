"""Check the schema pass against the Phase 2 acceptance targets.

Runs the builder on a directory (default /mnt/project) and asserts the table
nodes, foreign_key edges, and uses_table edges match the spec. Prints a
pass/fail line per check and a final OK or FAIL. Static only: build_graph parses
the models with ast and never imports or runs them.

    python verify_phase2.py [project_dir]
"""
from __future__ import annotations

import sys
from pathlib import Path

from graph_builder import build_graph

# classname -> (tablename, column count). Base is not a table and is absent.
EXPECTED_TABLES = {
    "CustodianBank":       ("custodian_banks",        4),
    "Client":              ("clients",                6),
    "Portfolio":           ("portfolios",             8),
    "PortfolioCurrency":   ("portfolio_currencies",   5),
    "CustodyAccount":      ("custody_accounts",       6),
    "CashAccount":         ("cash_accounts",          8),
    "Security":            ("securities",            16),
    "SecurityInterestDef": ("security_interest_defs", 9),
    "SecurityFeature":     ("security_features",      7),
    "FxRate":              ("fx_rates",               8),
    "Position":            ("positions",             24),
    "CashBalance":         ("cash_balances",         10),
    "TransactionHeader":   ("transaction_headers",   19),
    "TransactionMovement": ("transaction_movements", 20),
}

# foreign_key edges as (child classname, parent classname, via column).
EXPECTED_FK = {
    ("CashAccount",         "Portfolio",         "portfolio_id"),
    ("CashBalance",         "CashAccount",       "cash_account_id"),
    ("CustodyAccount",      "Portfolio",         "portfolio_id"),
    ("Portfolio",           "Client",            "client_id"),
    ("Portfolio",           "CustodianBank",     "custodian_id"),
    ("PortfolioCurrency",   "Portfolio",         "portfolio_id"),
    ("Position",            "CustodyAccount",    "custody_account_id"),
    ("Position",            "Security",          "security_id"),
    ("SecurityFeature",     "Security",          "security_id"),
    ("SecurityInterestDef", "Security",          "security_id"),
    ("TransactionHeader",   "Portfolio",         "portfolio_id"),
    ("TransactionMovement", "CashAccount",       "cash_account_id"),
    ("TransactionMovement", "Security",          "security_id"),
    ("TransactionMovement", "TransactionHeader", "header_id"),
}

# uses_table edges per file: file -> set of table classnames it uses.
EXPECTED_USES = {
    "allocare.py": {
        "CustodianBank", "Client", "Portfolio", "PortfolioCurrency",
        "CustodyAccount", "CashAccount", "Security", "SecurityInterestDef",
        "SecurityFeature", "FxRate", "Position", "CashBalance",
        "TransactionHeader", "TransactionMovement",
    },
    "main.py": {"Client", "Portfolio"},
    "reconciliation.py": {"Portfolio", "Position", "TransactionHeader", "TransactionMovement"},
    "verify_load.py": {"CashBalance", "Client", "Portfolio", "Position", "Security", "TransactionHeader"},
    "database.py": set(),
}


def main() -> int:
    root = Path(sys.argv[1] if len(sys.argv) > 1 else "/mnt/project")
    graph = build_graph(root)

    tables = [n for n in graph["nodes"] if n.get("kind") == "table"]
    by_id = {n["id"]: n for n in tables}
    fk_edges = [e for e in graph["edges"] if e.get("type") == "foreign_key"]
    use_edges = [e for e in graph["edges"] if e.get("type") == "uses_table"]

    checks = []

    # table node set: classname, tablename, column count.
    got_tables = {t["classname"]: (t["tablename"], len(t["columns"])) for t in tables}
    checks.append(("14 table nodes", len(tables) == 14, f"got {len(tables)}"))
    checks.append(("Base excluded", "Base" not in got_tables, "Base present as a table"))
    tbl_ok = got_tables == EXPECTED_TABLES
    tbl_detail = ""
    if not tbl_ok:
        diffs = []
        for k in set(got_tables) | set(EXPECTED_TABLES):
            if got_tables.get(k) != EXPECTED_TABLES.get(k):
                diffs.append(f"{k}: got {got_tables.get(k)} want {EXPECTED_TABLES.get(k)}")
        tbl_detail = "; ".join(diffs)
    checks.append(("table classname/tablename/column counts", tbl_ok, tbl_detail))

    # every table primary key is exactly [id].
    pk_bad = []
    for t in tables:
        pks = [c["name"] for c in t["columns"] if c["primary_key"]]
        if pks != ["id"]:
            pk_bad.append(f"{t['classname']}: {pks}")
    checks.append(("every table pk == [id]", not pk_bad, "; ".join(pk_bad)))

    # foreign_key edges.
    got_fk = {(by_id[e["from"]]["classname"], by_id[e["to"]]["classname"], e["via"])
              for e in fk_edges}
    checks.append(("14 foreign_key edges", len(fk_edges) == 14, f"got {len(fk_edges)}"))
    checks.append(("foreign_key edge set", got_fk == EXPECTED_FK,
                   f"missing {EXPECTED_FK - got_fk} extra {got_fk - EXPECTED_FK}"))
    checks.append(("zero unresolved foreign keys",
                   graph["meta"].get("unresolved_foreign_keys") == 0,
                   f"meta says {graph['meta'].get('unresolved_foreign_keys')}"))
    # every foreign_key edge points at a real table node.
    bad_fk = [e for e in fk_edges if e["to"] not in by_id]
    checks.append(("every fk resolves to a table node", not bad_fk, f"dangling: {bad_fk}"))

    # uses_table edges.
    got_uses: dict[str, set[str]] = {}
    for e in use_edges:
        got_uses.setdefault(e["from"], set()).add(by_id[e["to"]]["classname"])
    checks.append(("26 uses_table edges", len(use_edges) == 26, f"got {len(use_edges)}"))
    uses_ok = True
    uses_detail = []
    for f, want in EXPECTED_USES.items():
        have = got_uses.get(f, set())
        if have != want:
            uses_ok = False
            uses_detail.append(f"{f}: extra {sorted(have - want)} missing {sorted(want - have)}")
    # files not in the expected map should have no uses_table edges.
    for f in got_uses:
        if f not in EXPECTED_USES and got_uses[f]:
            uses_ok = False
            uses_detail.append(f"{f}: unexpected uses {sorted(got_uses[f])}")
    checks.append(("uses_table per-file breakdown", uses_ok, "; ".join(uses_detail)))

    print("=== phase 2 checks ===")
    all_ok = True
    for name, ok, detail in checks:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}")
        if not ok:
            print(f"         {detail}")
            all_ok = False

    print("\n=== table summary ===")
    for t in sorted(tables, key=lambda x: x["classname"]):
        fks = [(c["name"], c["foreign_key"]) for c in t["columns"] if c["foreign_key"]]
        print(f"  {t['classname']:20} {t['tablename']:24} "
              f"cols={len(t['columns']):2} fks={fks}")

    print("\n" + ("OK" if all_ok else "FAIL"))
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
