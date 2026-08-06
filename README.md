# INTUIMCP
MCP server for Intui.travel fleet carriers — reads orders, tracks confirmations, cancellations &amp; modifications, and syncs live to Google Sheets.
INTUIMCP is a Model Context Protocol server built for transfer companies operating on the Intui.travel fleet platform. It automates order monitoring by reading order lists and full order detail pages from the supplier portal, detecting field-level changes between syncs, and mirroring everything into a live Google Sheet — one row per order, plus an append-only change log.

What it tracks

Every sync compares each order against the previous snapshot and classifies the change as NEW, CONFIRMED, CANCELLED, DECLINED, COMPLETED, or MODIFIED. Modifications are field-level — you see exactly what changed, for example pickup_datetime: 09:30 → 11:45 or price_gross: 8.32 → 10.50.

Key features

Reads order lists from /en/orders/ and full detail from /en/orders_info/?order_id=…
Label-map parser that survives portal redesigns and maps to canonical order fields
SQLite-backed snapshot store for reliable offline diffing between syncs
Live Google Sheet sync — upsert on Orders tab, append-only Change_Log tab
Two auth backends: portal session cookie (works today) and official Fleet API (ready to wire in when credentials are issued)
Standalone watch.py poller for cron/Task Scheduler continuous sync
6 MCP tools: intui_health_check, intui_list_orders, intui_get_order, intui_sync_orders, intui_get_change_log, intui_probe_portal

Built with: Python · FastMCP / MCP SDK 2.x · httpx · BeautifulSoup4 · gspread · SQLite

Date-range report

To pull orders for a specific date range without touching Google Sheets, use the standalone report (needs only an authenticated session in .env):

    python orders_report.py --from 2026-07-01 --to 2026-07-31 --pages 10
    python orders_report.py --from 01/07/2026 --to 31/07/2026 --json > july.json

Dates are inclusive; accepts YYYY-MM-DD or DD/MM/YYYY. Filters on pickup_datetime by default (use --field order_created for the booking date). The same date_from / date_to filters are also available on the intui_list_orders and intui_sync_orders MCP tools.

Cloudflare note

fleet.intui.travel is behind Cloudflare, which fingerprints the TLS handshake. A plain httpx client (orders_report.py, the MCP tools, watch.py) gets the "Just a moment..." challenge even with a valid cf_clearance cookie. For those cases use orders_cf.py, which impersonates a real Chrome handshake via curl_cffi so the cookie is accepted:

    pip install curl_cffi
    # .env: INTUI_SESSION_COOKIE (fresh, incl. cf_clearance),
    #       INTUI_IMPERSONATE=chrome131  (match your Chrome; see chrome://version)
    #       leave INTUI_USER_AGENT blank
    python orders_cf.py --from 2026-07-01 --to 2026-07-31 --pages 20

Run it on the same machine/IP as the browser that produced the cookie — cf_clearance is bound to IP + browser fingerprint.

If Cloudflare still returns 403 even through curl_cffi (strict bot protection can reject transplanted cookies), use the browser-driven fallback, which needs no cookie at all — you log in once in a real Chrome window and it reads the pages from that authenticated session:

    pip install playwright
    python orders_browser.py --from 2026-07-01 --to 2026-07-31 --pages 20

Uses your installed Chrome via channel="chrome" (no browser download). Pass --channel chromium after `playwright install chromium` if you don't have Google Chrome.

Tests

Unit tests cover the parser, the change-detection store, the sheet row builder, and portal pagination:

    pip install -r requirements.txt -r requirements-dev.txt
    pytest

The tests make no live portal or Google Sheets calls, so they run offline.
