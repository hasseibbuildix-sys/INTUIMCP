"""Cloudflare-aware order report for fleet.intui.travel.

The portal sits behind Cloudflare, which fingerprints the TLS/HTTP2 handshake.
A plain httpx/requests client is served the "Just a moment..." JS challenge even
when it sends a valid cf_clearance cookie, because its handshake is not a
browser's. This script uses curl_cffi to impersonate a real Chrome handshake, so
a cf_clearance minted by your browser is accepted and the real pages load.

Setup (on the machine whose browser is logged into the portal):
    pip install curl_cffi

    # In .env:
    #   INTUI_SESSION_COOKIE   fresh cookie header, MUST include cf_clearance
    #   INTUI_IMPERSONATE      match your Chrome, e.g. chrome131 (chrome://version)
    #   leave INTUI_USER_AGENT BLANK so curl_cffi's identity stays self-consistent

    python orders_cf.py --from 2026-07-01 --to 2026-07-31 --pages 20
    python orders_cf.py --from 01/07/2026 --to 31/07/2026 --json > july.json

Dates are inclusive, YYYY-MM-DD or DD/MM/YYYY. Filters on pickup_datetime by
default (--field order_created for booking date). No Google Sheet involved.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

try:
    from curl_cffi import requests as cfreq
except ImportError:
    sys.exit("curl_cffi is not installed. Run:  pip install curl_cffi")

import intui_config as cfg
from intui_client import (
    ORDER_CODE_RE,
    ORDER_ID_RE,
    IntuiClient,
    _looks_like_login_page,
    _parse_cookie_header,
)
from intui_parsers import in_date_range, parse_order

REPORT_FIELDS = ["order_id", "status", "pickup_datetime", "pickup_from",
                 "dropoff_to", "pax_total", "client_name", "price_gross",
                 "currency", "order_created"]


def _looks_like_cf_challenge(html: str) -> bool:
    low = html.lower()
    return ("just a moment" in low or "challenge-platform" in low
            or "cf-chl" in low or "challenges.cloudflare.com" in low)


def make_session() -> "cfreq.Session":
    try:
        session = cfreq.Session(impersonate=cfg.IMPERSONATE)
    except (RuntimeError, ValueError) as exc:
        sys.exit(f"curl_cffi rejected impersonate='{cfg.IMPERSONATE}': {exc}\n"
                 "Pick a supported target, e.g. INTUI_IMPERSONATE=chrome (or chrome124/chrome131).")
    for name, value in _parse_cookie_header(cfg.SESSION_COOKIE).items():
        session.cookies.set(name, value, domain=".intui.travel")
    # Only pin the UA if the user set one explicitly; otherwise keep curl_cffi's
    # impersonation UA so UA + client hints + JA3 all describe the same browser.
    if os.getenv("INTUI_USER_AGENT"):
        session.headers["User-Agent"] = cfg.USER_AGENT
    session.headers["Accept-Language"] = f"{cfg.LOCALE},en;q=0.8"
    return session


def fetch(session: "cfreq.Session", url: str, params: dict | None = None) -> str:
    r = session.get(url, params=params, timeout=cfg.REQUEST_TIMEOUT, allow_redirects=True)
    text = r.text
    if r.status_code in (401, 403) or _looks_like_cf_challenge(text):
        raise RuntimeError(
            f"Cloudflare blocked the request (HTTP {r.status_code}). The session "
            "wasn't accepted. Fixes, in order:\n"
            "  1. Re-copy a FRESH cookie header (cf_clearance expires fast) into "
            "INTUI_SESSION_COOKIE.\n"
            "  2. Set INTUI_IMPERSONATE to your exact Chrome major version "
            "(chrome://version), e.g. chrome131.\n"
            "  3. Make sure you run this on the same machine/IP as that browser."
        )
    r.raise_for_status()
    if _looks_like_login_page(text):
        raise RuntimeError(
            "Portal served the login page — the PHP session isn't valid. Log in "
            "again in the browser and re-copy the cookie header."
        )
    return text


def discover(session: "cfreq.Session", pages: int) -> list[str]:
    seen: list[str] = []
    known: set[str] = set()
    for page in range(1, max(1, pages) + 1):
        params = IntuiClient._page_params(page)
        html = fetch(session, cfg.ORDERS_LIST_URL, params or None)
        found = ORDER_ID_RE.findall(html) or ORDER_CODE_RE.findall(html)
        new_on_page = 0
        for oid in found:
            key = oid.lower()
            if key not in known:
                known.add(key)
                seen.append(oid)
                new_on_page += 1
        if new_on_page == 0 and page > 1:
            break
        if page < pages:
            time.sleep(cfg.REQUEST_DELAY)
    return seen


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


def main() -> int:
    ap = argparse.ArgumentParser(description="List Intui orders in a date range (Cloudflare-aware).")
    ap.add_argument("--from", dest="date_from", required=True,
                    help="Start date (inclusive), YYYY-MM-DD or DD/MM/YYYY")
    ap.add_argument("--to", dest="date_to", required=True,
                    help="End date (inclusive), YYYY-MM-DD or DD/MM/YYYY")
    ap.add_argument("--pages", type=int, default=20, help="Order-list pages to scan")
    ap.add_argument("--field", choices=["pickup_datetime", "order_created"],
                    default="pickup_datetime", help="Which date to filter on")
    ap.add_argument("--json", action="store_true", help="Emit JSON instead of a table")
    args = ap.parse_args()

    if not cfg.SESSION_COOKIE:
        sys.exit("INTUI_SESSION_COOKIE is empty in .env — paste your cookie header (with cf_clearance).")
    if "cf_clearance" not in cfg.SESSION_COOKIE:
        print("WARNING: no cf_clearance in the cookie — Cloudflare will likely challenge.",
              file=sys.stderr)

    session = make_session()
    print(f"impersonating {cfg.IMPERSONATE}; cookies: "
          f"{list(_parse_cookie_header(cfg.SESSION_COOKIE).keys())}", file=sys.stderr)

    try:
        ids = discover(session, args.pages)
        print(f"discovered {len(ids)} order id(s); fetching detail...", file=sys.stderr)
        records = []
        for i, oid in enumerate(ids[: cfg.MAX_DETAIL_FETCH]):
            html = fetch(session, cfg.ORDER_DETAIL_URL, {"order_id": oid})
            records.append(parse_order(oid, html, f"{cfg.ORDER_DETAIL_URL}?order_id={oid}"))
            if i < len(ids) - 1:
                time.sleep(cfg.REQUEST_DELAY)
    except RuntimeError as exc:
        sys.exit(f"\nAUTH/Cloudflare error:\n{exc}")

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

    if args.json:
        payload = [{k: r.get(k) for k in REPORT_FIELDS} for r in kept]
        print(json.dumps({"count": len(kept), "field": args.field,
                          "from": args.date_from, "to": args.date_to,
                          "undated_skipped": undated, "orders": payload},
                         indent=2, default=str))
    else:
        print(f"\n{len(kept)} order(s) with {args.field} in "
              f"[{args.date_from} .. {args.date_to}]"
              + (f"  ({undated} undated skipped)" if undated else ""))
        print(_fmt_table(kept, args.field))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
