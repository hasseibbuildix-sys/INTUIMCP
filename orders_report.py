"""Ad-hoc order report — list portal orders in a date range, no Sheet needed.

Self-contained: uses only the portal client + parser, so it needs nothing
beyond an authenticated session in .env (INTUI_SESSION_COOKIE or login). It does
NOT touch Google Sheets or the local snapshot store.

    # every order whose pickup falls in July 2026 (scan up to 10 list pages)
    python orders_report.py --from 2026-07-01 --to 2026-07-31 --pages 10

    python orders_report.py --from 01/07/2026 --to 31/07/2026   # DD/MM/YYYY ok
    python orders_report.py --from 2026-07-01 --to 2026-07-31 --field order_created
    python orders_report.py --from 2026-07-01 --to 2026-07-31 --json > july.json

Dates are inclusive and may be written as YYYY-MM-DD or DD/MM/YYYY.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys

from intui_client import IntuiAuthError, IntuiClient, IntuiFetchError
from intui_parsers import in_date_range, parse_order

REPORT_FIELDS = ["order_id", "status", "pickup_datetime", "pickup_from",
                 "dropoff_to", "pax_total", "client_name", "price_gross",
                 "currency", "order_created"]


async def collect(pages: int, date_from: str, date_to: str, field: str) -> tuple[list[dict], int]:
    async with IntuiClient() as client:
        ids = await client.discover_order_ids(pages=pages)
        raws = await client.fetch_orders(ids)

    records = [parse_order(r.order_id, r.html, r.url) for r in raws]
    kept: list[dict] = []
    undated = 0
    for rec in records:
        value = rec.get(field)
        if value in (None, ""):
            undated += 1
            continue
        if in_date_range(value, date_from, date_to):
            kept.append(rec)
    kept.sort(key=lambda r: str(r.get(field) or ""))
    return kept, undated


def _fmt_table(records: list[dict], field: str) -> str:
    if not records:
        return "(no orders in range)"
    lines = [f"{'order_id':<14} {'pickup':<16} {'status':<10} route"]
    for r in records:
        route = f"{r.get('pickup_from') or '?'} -> {r.get('dropoff_to') or '?'}"
        price = f"{r.get('price_gross')} {r.get('currency') or ''}".strip()
        lines.append(
            f"{str(r.get('order_id')):<14} {str(r.get(field) or ''):<16} "
            f"{str(r.get('status') or ''):<10} {route}"
            + (f"  [{price}]" if price and price != "None" else "")
        )
    return "\n".join(lines)


async def main() -> int:
    ap = argparse.ArgumentParser(description="List Intui orders within a date range.")
    ap.add_argument("--from", dest="date_from", required=True,
                    help="Start date (inclusive), YYYY-MM-DD or DD/MM/YYYY")
    ap.add_argument("--to", dest="date_to", required=True,
                    help="End date (inclusive), YYYY-MM-DD or DD/MM/YYYY")
    ap.add_argument("--pages", type=int, default=10,
                    help="Order-list pages to scan (default 10)")
    ap.add_argument("--field", choices=["pickup_datetime", "order_created"],
                    default="pickup_datetime",
                    help="Which date to filter on (default pickup_datetime)")
    ap.add_argument("--json", action="store_true", help="Emit JSON instead of a table")
    args = ap.parse_args()

    try:
        records, undated = await collect(args.pages, args.date_from, args.date_to, args.field)
    except IntuiAuthError as exc:
        print(f"AUTH error: {exc}\n\nSet INTUI_SESSION_COOKIE in .env and retry.",
              file=sys.stderr)
        return 2
    except IntuiFetchError as exc:
        print(f"Network error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        payload = [{k: r.get(k) for k in REPORT_FIELDS} for r in records]
        print(json.dumps({"count": len(records), "field": args.field,
                          "from": args.date_from, "to": args.date_to,
                          "undated_skipped": undated, "orders": payload},
                         indent=2, default=str))
    else:
        print(f"{len(records)} order(s) with {args.field} in "
              f"[{args.date_from} .. {args.date_to}]"
              + (f"  ({undated} undated order(s) skipped)" if undated else ""))
        print(_fmt_table(records, args.field))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
