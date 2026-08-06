"""Browser-driven order report — the reliable path past Cloudflare.

When copied cookies keep getting a Cloudflare 403 (strict bot protection), stop
transplanting sessions and just use a real browser. This opens a normal Chrome
window; you log in once (and clear any Cloudflare challenge yourself, like a
human), then the script reads the orders list and detail pages straight out of
that authenticated browser and filters them by date. No cookie, no cf_clearance,
no fingerprint matching — Cloudflare sees a genuine browser because it is one.

Setup (on the machine with Chrome):
    pip install playwright
    # No 'playwright install' needed if you have Google Chrome — this uses it
    # via channel="chrome". Otherwise run:  playwright install chromium
    # and pass --channel chromium

Run:
    python orders_browser.py --from 2026-07-01 --to 2026-07-31 --pages 20
    python orders_browser.py --from 01/07/2026 --to 31/07/2026 --json > july.json

If Cloudflare blocks the auto-launched window (it can detect Playwright's
automation flags), attach to a browser YOU start instead — Cloudflare treats it
as a normal browser. Close all Edge windows first, then in PowerShell:

    & "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe" `
        --remote-debugging-port=9222 --user-data-dir="$env:USERPROFILE\\edge-intui"
    # (for Chrome: "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe")
    # Log into the portal in that window, then in a SECOND PowerShell tab:
    python orders_browser.py --from 2026-07-01 --to 2026-07-31 --cdp http://localhost:9222

Dates inclusive, YYYY-MM-DD or DD/MM/YYYY. Filters on pickup_datetime by default
(--field order_created for booking date). No Google Sheet involved.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from urllib.parse import urlencode

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sys.exit("playwright is not installed. Run:  pip install playwright")

import intui_config as cfg
from intui_client import ORDER_CODE_RE, ORDER_ID_RE, IntuiClient
from intui_parsers import in_date_range, parse_order

REPORT_FIELDS = ["order_id", "status", "pickup_datetime", "pickup_from",
                 "dropoff_to", "pax_total", "client_name", "price_gross",
                 "currency", "order_created"]


def _page_url(page: int) -> str:
    params = IntuiClient._page_params(page)
    return f"{cfg.ORDERS_LIST_URL}?{urlencode(params)}" if params else cfg.ORDERS_LIST_URL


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


def collect(args) -> tuple[list[dict], int]:
    with sync_playwright() as p:
        owns_browser = True
        if args.cdp:
            # Attach to a browser YOU started with --remote-debugging-port. Since
            # you launched it (not Playwright), Cloudflare sees a normal browser,
            # not an automated one — this is the way past strict bot protection.
            # Try the given URL, then a 127.0.0.1 variant: "localhost" frequently
            # resolves to IPv6 (::1) while the debug port only listens on IPv4.
            endpoints = [args.cdp]
            if "localhost" in args.cdp:
                endpoints.append(args.cdp.replace("localhost", "127.0.0.1"))
            browser = None
            last_exc: Exception | None = None
            for ep in endpoints:
                try:
                    browser = p.chromium.connect_over_cdp(ep)
                    break
                except Exception as exc:  # noqa: BLE001
                    last_exc = exc
            if browser is None:
                sys.exit(
                    f"Could not attach to a browser at {args.cdp}: {last_exc}\n\n"
                    "Checklist:\n"
                    "  1. FULLY close Edge first:  taskkill /F /IM msedge.exe\n"
                    "  2. Launch it with the debug port (see this file's header).\n"
                    "  3. In that Edge, open http://127.0.0.1:9222/json/version — it "
                    "must show JSON. If it doesn't, the port isn't on.\n"
                    "  4. Re-run with:  --cdp http://127.0.0.1:9222"
                )
            owns_browser = False  # never close the user's own browser
            context = browser.contexts[0] if browser.contexts else browser.new_context()
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(cfg.ORDERS_LIST_URL, wait_until="domcontentloaded")
        else:
            launch_kwargs = {"headless": False}
            if args.channel:
                launch_kwargs["channel"] = args.channel
            try:
                browser = p.chromium.launch(**launch_kwargs)
            except Exception as exc:  # noqa: BLE001
                sys.exit(f"Could not launch the browser (channel={args.channel!r}): {exc}\n"
                         "Try --channel chromium after running:  playwright install chromium")
            page = browser.new_context().new_page()
            page.goto(cfg.ORDERS_LIST_URL, wait_until="domcontentloaded")

        print("\n" + "=" * 68, file=sys.stderr)
        print(" Log in to the portal in the browser window (and clear any Cloudflare", file=sys.stderr)
        print(" check). When you can SEE your orders list, come back here and press", file=sys.stderr)
        print(" ENTER to start the export.", file=sys.stderr)
        print("=" * 68, file=sys.stderr)
        input()

        ids: list[str] = []
        known: set[str] = set()
        for pageno in range(1, max(1, args.pages) + 1):
            page.goto(_page_url(pageno), wait_until="domcontentloaded")
            html = page.content()
            found = ORDER_ID_RE.findall(html) or ORDER_CODE_RE.findall(html)
            new_on_page = 0
            for oid in found:
                key = oid.lower()
                if key not in known:
                    known.add(key)
                    ids.append(oid)
                    new_on_page += 1
            if new_on_page == 0 and pageno > 1:
                break
            if pageno < args.pages:
                time.sleep(cfg.REQUEST_DELAY)
        print(f"discovered {len(ids)} order id(s); reading detail pages...", file=sys.stderr)

        records: list[dict] = []
        for i, oid in enumerate(ids[: cfg.MAX_DETAIL_FETCH]):
            url = f"{cfg.ORDER_DETAIL_URL}?order_id={oid}"
            page.goto(url, wait_until="domcontentloaded")
            records.append(parse_order(oid, page.content(), url))
            if i < len(ids) - 1:
                time.sleep(cfg.REQUEST_DELAY)
        if owns_browser:
            browser.close()  # leave a user-started (--cdp) browser running

    kept: list[dict] = []
    undated = 0
    for rec in records:
        value = rec.get(args.field)
        if value in (None, ""):
            undated += 1
            continue
        if in_date_range(value, args.date_from, args.date_to):
            kept.append(rec)
    kept.sort(key=lambda r: str(r.get(args.field) or ""))
    return kept, undated


def main() -> int:
    ap = argparse.ArgumentParser(description="List Intui orders in a date range via a real browser.")
    ap.add_argument("--from", dest="date_from", required=True,
                    help="Start date (inclusive), YYYY-MM-DD or DD/MM/YYYY")
    ap.add_argument("--to", dest="date_to", required=True,
                    help="End date (inclusive), YYYY-MM-DD or DD/MM/YYYY")
    ap.add_argument("--pages", type=int, default=20, help="Order-list pages to scan")
    ap.add_argument("--field", choices=["pickup_datetime", "order_created"],
                    default="pickup_datetime", help="Which date to filter on")
    ap.add_argument("--channel", default="chrome",
                    help="Browser channel: 'chrome' (default, uses installed Chrome), "
                         "'msedge', or 'chromium' (needs: playwright install chromium)")
    ap.add_argument("--cdp", default=None,
                    help="Attach to a browser YOU started with --remote-debugging-port "
                         "(e.g. http://localhost:9222) instead of launching one. Use this "
                         "when Cloudflare blocks the auto-launched window.")
    ap.add_argument("--json", action="store_true", help="Emit JSON instead of a table")
    args = ap.parse_args()
    if args.channel.lower() in ("", "chromium", "none"):
        args.channel = None

    records, undated = collect(args)

    if args.json:
        payload = [{k: r.get(k) for k in REPORT_FIELDS} for r in records]
        print(json.dumps({"count": len(records), "field": args.field,
                          "from": args.date_from, "to": args.date_to,
                          "undated_skipped": undated, "orders": payload},
                         indent=2, default=str))
    else:
        print(f"\n{len(records)} order(s) with {args.field} in "
              f"[{args.date_from} .. {args.date_to}]"
              + (f"  ({undated} undated skipped)" if undated else ""))
        print(_fmt_table(records, args.field))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
