"""Standalone poller — keeps the Google Sheet live without an MCP client attached.

    python watch.py --once            # single sync, ideal for cron
    python watch.py --interval 600    # loop every 10 minutes
    python watch.py --once --pages 5  # deeper scan

Reliability (configurable in .env, see intui_config):
  * Transient poll failures are retried with capped exponential backoff.
  * A dead session cookie (auth error) is not retried — retrying can't fix it —
    and fires the optional INTUI_ALERT_WEBHOOK so a human can refresh it.
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import datetime

import httpx

import intui_config as cfg
from intui_client import IntuiAuthError, IntuiClient
from intui_parsers import parse_order
from intui_sheets import SheetSync, build_order_row
from intui_store import Store


def _log(msg: str, *, err: bool = False) -> None:
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{stamp}] {msg}", file=sys.stderr if err else sys.stdout, flush=True)


def backoff_delay(attempt: int) -> float:
    """Capped exponential backoff for the Nth (1-based) consecutive failure."""
    base = cfg.WATCH_BACKOFF_BASE * (2 ** max(0, attempt - 1))
    return min(cfg.WATCH_BACKOFF_CAP, base)


async def send_alert(subject: str, body: str) -> bool:
    """Best-effort POST to INTUI_ALERT_WEBHOOK. Never raises — alerting must not
    itself take the watcher down. Returns True if an alert was delivered.

    The payload carries several common key names (`text`, `content`, `message`)
    so the same URL works for Slack, Discord/Teams, and custom endpoints without
    per-provider formatting.
    """
    if not cfg.ALERT_WEBHOOK:
        return False
    message = f"{subject}\n\n{body}"
    payload = {"text": message, "content": message, "message": message,
               "subject": subject, "body": body, "source": "intui-fleet-watch"}
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.post(cfg.ALERT_WEBHOOK, json=payload)
            resp.raise_for_status()
        _log(f"alert sent: {subject}")
        return True
    except Exception as exc:  # noqa: BLE001 - alerting is best-effort
        _log(f"alert FAILED ({type(exc).__name__}: {exc})", err=True)
        return False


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


async def sync_with_retries(pages: int, verbose: bool = True) -> int:
    """Run one sync, retrying transient failures with exponential backoff.

    Auth errors are re-raised immediately (a stale cookie won't heal by waiting)
    so the caller can alert. Any other error is retried up to WATCH_MAX_RETRIES
    times before being re-raised.
    """
    last_exc: Exception | None = None
    for attempt in range(1, max(1, cfg.WATCH_MAX_RETRIES) + 1):
        try:
            return await sync_once(pages, verbose=verbose)
        except IntuiAuthError:
            raise  # not retryable
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if attempt >= cfg.WATCH_MAX_RETRIES:
                break
            delay = backoff_delay(attempt)
            _log(f"poll attempt {attempt}/{cfg.WATCH_MAX_RETRIES} failed "
                 f"({type(exc).__name__}: {exc}); retrying in {delay:.0f}s", err=True)
            await asyncio.sleep(delay)
    assert last_exc is not None
    raise last_exc


async def run_loop(interval: int, pages: int) -> None:
    print(f"Watching Intui fleet orders every {interval}s. Ctrl-C to stop.")
    auth_alerted = False
    consecutive = 0
    while True:
        try:
            await sync_with_retries(pages)
            if consecutive:
                _log(f"recovered after {consecutive} failed cycle(s)")
            consecutive = 0
            auth_alerted = False
        except IntuiAuthError as exc:
            consecutive += 1
            _log(f"AUTH error: {exc}", err=True)
            if not auth_alerted:
                await send_alert(
                    "Intui fleet watcher: portal authentication failed",
                    f"watch.py can no longer authenticate to {cfg.PORTAL_ROOT}.\n"
                    f"Refresh INTUI_SESSION_COOKIE in .env.\n\nDetail: {exc}",
                )
                auth_alerted = True  # don't re-page every interval for the same outage
        except Exception as exc:  # noqa: BLE001 - a daemon must not die on one bad poll
            consecutive += 1
            _log(f"poll cycle failed after retries ({type(exc).__name__}: {exc})", err=True)
        await asyncio.sleep(interval)


async def main() -> int:
    ap = argparse.ArgumentParser(description="Poll Intui fleet orders into a Google Sheet.")
    ap.add_argument("--once", action="store_true", help="Run a single sync and exit")
    ap.add_argument("--interval", type=int, default=600, help="Seconds between syncs in loop mode")
    ap.add_argument("--pages", type=int, default=2, help="Order list pages to scan per run")
    args = ap.parse_args()

    if args.once:
        try:
            await sync_with_retries(args.pages)
            return 0
        except IntuiAuthError as exc:
            _log(f"AUTH error: {exc}", err=True)
            await send_alert(
                "Intui fleet watcher: portal authentication failed",
                f"watch.py --once could not authenticate to {cfg.PORTAL_ROOT}.\n"
                f"Refresh INTUI_SESSION_COOKIE in .env.\n\nDetail: {exc}",
            )
            return 2
        except Exception as exc:  # noqa: BLE001
            _log(f"sync failed after retries ({type(exc).__name__}: {exc})", err=True)
            return 1

    await run_loop(args.interval, args.pages)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
