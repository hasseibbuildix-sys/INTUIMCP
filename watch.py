"""Standalone poller — keeps the Google Sheet live without an MCP client attached.

    python watch.py --once            # single sync, ideal for cron
    python watch.py --interval 600    # loop every 10 minutes
    python watch.py --once --pages 5  # deeper scan
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import datetime

from intui_client import IntuiClient
from intui_parsers import parse_order
from intui_sheets import SheetSync, build_order_row
from intui_store import Store


async def sync_once(pages: int, verbose: bool = True) -> int:
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    async with IntuiClient() as client:
        ids = await client.discover_order_ids(pages=pages)
        raws = await client.fetch_orders(ids)

    records = [parse_order(r.order_id, r.html, r.url) for r in raws]
    store = Store()
    events, rows = [], []

    for record in records:
        evs = store.diff(record)
        store.upsert(record, evs)
        first_seen, last_seen = store.meta(record["order_id"])
        events.extend(evs)
        rows.append(build_order_row(record, evs, first_seen, last_seen))

    sync = SheetSync()
    sync.ensure_tabs()
    counts = sync.upsert_orders(rows)
    logged = sync.append_changes(events)

    if verbose:
        print(f"[{stamp}] {len(records)} orders | "
              f"+{counts['inserted']} new rows, ~{counts['updated']} updated | "
              f"{logged} change(s)")
        for ev in events:
            print(f"    {ev['change_type']:<14} {ev['order_id']:<14} "
                  f"{ev.get('field') or '':<18} {ev.get('old_value')} -> {ev.get('new_value')}")
    return len(events)


async def main() -> int:
    ap = argparse.ArgumentParser(description="Poll Intui fleet orders into a Google Sheet.")
    ap.add_argument("--once", action="store_true", help="Run a single sync and exit")
    ap.add_argument("--interval", type=int, default=600, help="Seconds between syncs in loop mode")
    ap.add_argument("--pages", type=int, default=2, help="Order list pages to scan per run")
    args = ap.parse_args()

    if args.once:
        await sync_once(args.pages)
        return 0

    print(f"Watching Intui fleet orders every {args.interval}s. Ctrl-C to stop.")
    while True:
        try:
            await sync_once(args.pages)
        except Exception as exc:  # noqa: BLE001 - a daemon must not die on one bad poll
            print(f"[error] {type(exc).__name__}: {exc}", file=sys.stderr)
        await asyncio.sleep(args.interval)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
