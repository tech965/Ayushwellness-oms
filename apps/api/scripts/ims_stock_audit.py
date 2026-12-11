"""Read-only audit of every IMS warehouse and every stock display.

    python scripts/ims_stock_audit.py            # summary
    python scripts/ims_stock_audit.py --json     # the full report

Runs in a read-only transaction (it cannot write) and prints products, SKUs,
warehouse codes and quantities only. Exit code 1 when anything does not
reconcile. See app/services/ims_stock_audit.py for what is checked.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db.session import AsyncSessionLocal  # noqa: E402
from app.services import ims_reconciliation, ims_stock_audit  # noqa: E402


async def run() -> dict:
    async with AsyncSessionLocal() as session, ims_reconciliation.read_only(session):
        return await ims_stock_audit.audit(session)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--json", action="store_true", help="print the full report")
    report = asyncio.run(run())
    if parser.parse_args().json:
        print(json.dumps(report, indent=1, default=str))
        return 0 if report["ok"] else 1
    print(
        f"checked {report['records']} stock records, {report['products']} products, "
        f"{report['skus']} SKUs in warehouses {', '.join(report['warehouses'])}"
    )
    for w in report["ledger"]:
        state = "OK" if w["ok"] else f"{w['issue_count']} issue(s): {w['categories']}"
        print(
            f"  ledger {w['warehouse']}: {w['total_units']} units on "
            f"{w['items_with_balance']} records -- {state}"
        )
    print("  book balance (products):", report["book_by_warehouse"])
    for m in report["display_mismatch"]:
        print(
            f"  DISPLAY {m['product']} @ {m['warehouse']}: book {m['book_balance']}, "
            f"overview {m['overview']}, picker {m['picker']}"
        )
    for d in report["duplicate_skus"]:
        print(
            f"  DUPLICATE SKU {d['sku']}: "
            + "; ".join(f"{r['record'][:8]} {r['by_warehouse']}" for r in d["records"])
        )
    for r in report["renamed_catalogue_skus"]:
        print(f"  RENAMED {r['sku']} listed as {r['catalogue_sku']}: {r['by_warehouse']}")
    for b in report["bundle_stock"]:
        print(f"  BUNDLE STOCK {b['sku'] or '(no SKU)'} {b['name']}: {b['by_warehouse']}")
    print("RESULT:", "consistent" if report["ok"] else "NOT consistent")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
