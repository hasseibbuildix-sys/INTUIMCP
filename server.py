"""Intui Fleet MCP server.

Reads supplier orders from fleet.intui.travel, detects confirmations,
cancellations and modifications, and mirrors everything into a live Google Sheet.

Run locally:   python server.py
Inspect:       npx @modelcontextprotocol/inspector python server.py
"""
from __future__ import annotations

import json
from enum import Enum
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field

import intui_config as cfg
from intui_client import IntuiAuthError, IntuiClient, IntuiFetchError
from intui_parsers import (
    CANONICAL_FIELDS,
    harvest_pairs,
    in_date_range,
    map_fields,
    parse_order,
)
from intui_sheets import SheetSync, SheetSyncError, build_order_row
from intui_store import Store

# --------------------------------------------------------------------------- #
# SDK compatibility: MCP Python SDK 2.x renamed FastMCP -> MCPServer and moved
# tool annotations to snake_case. This shim keeps the server working on both.
# --------------------------------------------------------------------------- #
try:  # SDK >= 2.0
    from mcp.server.mcpserver import MCPServer as _ServerCls
    from mcp.types import ToolAnnotations

    _SDK2 = True
except ImportError:  # SDK 1.x
    from mcp.server.fastmcp import FastMCP as _ServerCls  # type: ignore[assignment]

    _SDK2 = False


def _ann(title: str, read_only: bool, destructive: bool = False,
         idempotent: bool = True, open_world: bool = True) -> Any:
    if _SDK2:
        return ToolAnnotations(
            title=title, read_only_hint=read_only, destructive_hint=destructive,
            idempotent_hint=idempotent, open_world_hint=open_world,
        )
    return {"title": title, "readOnlyHint": read_only, "destructiveHint": destructive,
            "idempotentHint": idempotent, "openWorldHint": open_world}


mcp = _ServerCls("intui_fleet_mcp")


# --------------------------------------------------------------------------- #
# Shared helpers
# --------------------------------------------------------------------------- #
class ResponseFormat(str, Enum):
    MARKDOWN = "markdown"
    JSON = "json"


def _error(exc: Exception) -> str:
    if isinstance(exc, IntuiAuthError):
        return (
            f"Error (auth): {exc}\n\n"
            "Fix: log in at https://fleet.intui.travel/en/auth/ in your browser, copy the "
            "session cookie from DevTools > Application > Cookies, and paste it into "
            "INTUI_SESSION_COOKIE in .env."
        )
    if isinstance(exc, IntuiFetchError):
        return f"Error (network): {exc}\nFix: check connectivity and retry."
    if isinstance(exc, SheetSyncError):
        return f"Error (Google Sheets): {exc}"
    return f"Error ({type(exc).__name__}): {exc}"


async def _collect(order_ids: Optional[list[str]], pages: int) -> list[dict[str, Any]]:
    """Fetch and parse orders, either an explicit list or everything on N pages."""
    async with IntuiClient() as client:
        ids = order_ids or await client.discover_order_ids(pages=pages)
        raws = await client.fetch_orders(ids)
    return [parse_order(r.order_id, r.html, r.url) for r in raws]


def _filter_dates(records: list[dict[str, Any]], date_from: Optional[str],
                  date_to: Optional[str], field: str = "pickup_datetime") -> list[dict[str, Any]]:
    """Keep only records whose ``field`` date is within [date_from, date_to]."""
    if not date_from and not date_to:
        return records
    return [r for r in records if in_date_range(r.get(field), date_from, date_to)]


def _fmt_order(rec: dict[str, Any]) -> str:
    lines = [f"### {rec.get('order_id')} — {rec.get('status')}"]
    for key in ("pickup_datetime", "pickup_from", "dropoff_to", "pax_total",
                "vehicle", "flight_no", "client_name", "client_phone",
                "price_gross", "currency", "net_payout", "driver", "comments"):
        val = rec.get(key)
        if val not in (None, "", []):
            lines.append(f"- **{key}**: {val}")
    if rec.get("order_url"):
        lines.append(f"- **link**: {rec['order_url']}")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Tools
# --------------------------------------------------------------------------- #
class HealthInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


@mcp.tool(name="intui_health_check", annotations=_ann("Check Intui + Sheets setup", True))
async def intui_health_check(params: HealthInput) -> str:
    """Verify configuration, portal session, and Google Sheet access before syncing.

    Returns a markdown report covering: .env validation, whether the portal
    session is live, how many orders are visible, and whether the target
    spreadsheet is reachable and has the right tabs.
    """
    report = [f"**Backend**: `{cfg.BACKEND}`", f"**Portal**: {cfg.PORTAL_ROOT}"]

    issues = cfg.validate()
    if issues:
        report.append("\n**Configuration problems:**")
        report += [f"- [{i.level}] {i.message}" for i in issues]
    else:
        report.append("\n**Configuration**: OK")

    try:
        async with IntuiClient() as client:
            ids = await client.discover_order_ids(pages=1)
        report.append(f"**Portal session**: OK — {len(ids)} order(s) visible on page 1")
        if ids:
            report.append(f"**Sample ids**: {', '.join(ids[:5])}")
    except Exception as exc:  # noqa: BLE001 - surfaced to the agent as text
        report.append(f"**Portal session**: FAILED — {_error(exc)}")

    try:
        info = SheetSync().ensure_tabs()
        report.append(
            f"**Google Sheet**: OK — '{info['spreadsheet']}' "
            f"(tabs: {info['orders_tab']}, {info['changelog_tab']})\n{info['url']}"
        )
    except Exception as exc:  # noqa: BLE001
        report.append(f"**Google Sheet**: FAILED — {_error(exc)}")

    stats = Store().stats()
    report.append(f"**Local state**: {stats['orders_tracked']} orders tracked, "
                  f"{stats['changes_logged']} changes logged")
    return "\n".join(report)


class ListOrdersInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    pages: int = Field(default=1, ge=1, le=20,
                       description="How many pages of the orders list to scan (e.g. 3)")
    status: Optional[str] = Field(default=None,
                                  description="Filter to one status: CONFIRMED, CANCELLED, "
                                              "PENDING, COMPLETED, DECLINED, MODIFIED")
    date_from: Optional[str] = Field(default=None,
                                     description="Only orders with pickup on/after this date, "
                                                 "inclusive. YYYY-MM-DD or DD/MM/YYYY. "
                                                 "Requires detail=true.")
    date_to: Optional[str] = Field(default=None,
                                   description="Only orders with pickup on/before this date, "
                                               "inclusive. YYYY-MM-DD or DD/MM/YYYY. "
                                               "Requires detail=true.")
    date_field: str = Field(default="pickup_datetime",
                            description="Which date the range filters on: 'pickup_datetime' "
                                        "(transfer date) or 'order_created' (booking date).")
    limit: int = Field(default=25, ge=1, le=150, description="Max orders to return")
    detail: bool = Field(default=True,
                         description="If true, open each order's detail page for full data. "
                                     "Set false for a fast id-only listing.")
    response_format: ResponseFormat = Field(default=ResponseFormat.MARKDOWN,
                                            description="'markdown' to read, 'json' to process")


@mcp.tool(name="intui_list_orders", annotations=_ann("List Intui orders", True))
async def intui_list_orders(params: ListOrdersInput) -> str:
    """List orders from the Intui fleet portal, optionally with full detail.

    Args:
        params: pages, status filter, limit, detail flag, response_format.

    Returns:
        Markdown summary or JSON list of order records. Each record contains the
        canonical fields: order_id, status, pickup_datetime, pickup_from,
        dropoff_to, pax_total, vehicle, flight_no, client_name, client_phone,
        price_gross, currency, commission, net_payout, driver, comments,
        order_url, plus raw_fields for anything unmapped.
    """
    if (params.date_from or params.date_to) and not params.detail:
        return ("Date filtering needs the detail pages (that's where pickup dates live). "
                "Re-run with detail=true.")
    try:
        if not params.detail:
            async with IntuiClient() as client:
                ids = await client.discover_order_ids(pages=params.pages)
            ids = ids[: params.limit]
            if params.response_format is ResponseFormat.JSON:
                return json.dumps({"count": len(ids), "order_ids": ids}, indent=2)
            return f"Found {len(ids)} order id(s):\n" + "\n".join(f"- {i}" for i in ids)

        records = await _collect(None, params.pages)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)

    if params.status:
        wanted = params.status.strip().upper()
        records = [r for r in records if (r.get("status") or "").upper() == wanted]
    records = _filter_dates(records, params.date_from, params.date_to, params.date_field)
    records = records[: params.limit]

    if params.response_format is ResponseFormat.JSON:
        return json.dumps({"count": len(records), "orders": records}, indent=2, default=str)

    if not records:
        return "No orders matched. Try raising `pages` or clearing the `status` filter."
    header = f"**{len(records)} order(s)**" + (f" with status {params.status.upper()}" if params.status else "")
    return header + "\n\n" + "\n\n".join(_fmt_order(r) for r in records)


class GetOrderInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    order_id: str = Field(..., min_length=3, max_length=64,
                          description="Intui order id, e.g. 'int-3605383'")
    include_raw: bool = Field(default=False,
                              description="Include unmapped label/value pairs from the page")
    response_format: ResponseFormat = Field(default=ResponseFormat.MARKDOWN,
                                            description="'markdown' or 'json'")


@mcp.tool(name="intui_get_order", annotations=_ann("Get one Intui order", True))
async def intui_get_order(params: GetOrderInput) -> str:
    """Read the full detail page of a single Intui order.

    Args:
        params: order_id (e.g. 'int-3605383'), include_raw, response_format.

    Returns:
        Markdown or JSON record with all canonical fields plus, when
        include_raw is true, every label/value pair found on the page.
    """
    try:
        async with IntuiClient() as client:
            raw = await client.fetch_order(params.order_id)
        record = parse_order(raw.order_id, raw.html, raw.url)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)

    if not params.include_raw:
        record.pop("raw_fields", None)

    if params.response_format is ResponseFormat.JSON:
        return json.dumps(record, indent=2, default=str)

    out = _fmt_order(record)
    if params.include_raw and record.get("raw_fields"):
        out += "\n\n**Unmapped fields on page:**\n" + "\n".join(
            f"- {k}: {v}" for k, v in record["raw_fields"].items()
        )
    return out


class SyncInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    pages: int = Field(default=2, ge=1, le=20,
                       description="Pages of the orders list to scan each run")
    order_ids: Optional[list[str]] = Field(default=None, max_length=150,
                                           description="Sync only these ids instead of scanning")
    date_from: Optional[str] = Field(default=None,
                                     description="Only sync orders with pickup on/after this "
                                                 "date, inclusive. YYYY-MM-DD or DD/MM/YYYY.")
    date_to: Optional[str] = Field(default=None,
                                   description="Only sync orders with pickup on/before this "
                                               "date, inclusive. YYYY-MM-DD or DD/MM/YYYY.")
    dry_run: bool = Field(default=False,
                          description="Detect changes and report them without writing "
                                      "to the Google Sheet or saving the snapshot")


@mcp.tool(name="intui_sync_orders", annotations=_ann("Sync Intui orders to Google Sheet", False))
async def intui_sync_orders(params: SyncInput) -> str:
    """Fetch orders, diff against the last snapshot, and update the live Google Sheet.

    This is the main workflow tool. For each order it: reads the detail page,
    compares every tracked field against the stored snapshot, classifies the
    result as NEW / CONFIRMED / CANCELLED / DECLINED / COMPLETED / MODIFIED,
    upserts one row per order into the Orders tab, and appends every change to
    the Change_Log tab.

    Args:
        params: pages, optional explicit order_ids, dry_run flag.

    Returns:
        Markdown report: counts of orders scanned, rows inserted/updated, and a
        list of every detected change with field-level before/after values.
    """
    try:
        records = await _collect(params.order_ids, params.pages)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)

    records = _filter_dates(records, params.date_from, params.date_to)

    if not records:
        return ("No orders found. If you expect some: run `intui_health_check`, and if the "
                "portal session is fine, run `intui_probe_portal` so the parser can be tuned.")

    store = Store()
    all_events: list[dict[str, Any]] = []
    sheet_rows: list[dict[str, Any]] = []

    for record in records:
        events = store.diff(record)
        first_seen, last_seen = store.meta(record["order_id"])
        if not params.dry_run:
            store.upsert(record, events)
            first_seen, last_seen = store.meta(record["order_id"])
        all_events.extend(events)
        sheet_rows.append(build_order_row(record, events, first_seen, last_seen))

    lines = [f"**Scanned**: {len(records)} order(s)"]

    if params.dry_run:
        lines.append("**Dry run** — nothing written to the Sheet or the local snapshot.")
    else:
        try:
            sync = SheetSync()
            sync.ensure_tabs()
            counts = sync.upsert_orders(sheet_rows)
            logged = sync.append_changes(all_events)
            lines.append(f"**Sheet**: {counts['inserted']} row(s) inserted, "
                         f"{counts['updated']} updated, {logged} change(s) logged")
        except Exception as exc:  # noqa: BLE001
            lines.append(f"**Sheet write FAILED** — {_error(exc)}")
            lines.append("(Local snapshot was still saved, so no changes are lost. "
                         "Fix the Sheet access and re-run.)")

    if not all_events:
        lines.append("\n**No changes** since the last sync.")
        return "\n".join(lines)

    buckets: dict[str, list[dict[str, Any]]] = {}
    for ev in all_events:
        buckets.setdefault(ev["change_type"], []).append(ev)

    lines.append(f"\n**{len(all_events)} change(s) detected:**")
    for change_type in sorted(buckets):
        lines.append(f"\n_{change_type} ({len(buckets[change_type])})_")
        for ev in buckets[change_type][:25]:
            if change_type in ("NEW",):
                lines.append(f"- {ev['order_id']} — pickup {ev.get('pickup_datetime') or 'n/a'}")
            else:
                lines.append(
                    f"- {ev['order_id']} · {ev.get('field')}: "
                    f"`{ev.get('old_value')}` → `{ev.get('new_value')}`"
                )
    return "\n".join(lines)


class ChangeLogInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    limit: int = Field(default=30, ge=1, le=200, description="Max change events to return")
    order_id: Optional[str] = Field(default=None, description="Filter to one order id")
    change_type: Optional[str] = Field(default=None,
                                       description="NEW, CONFIRMED, CANCELLED, DECLINED, "
                                                   "COMPLETED, MODIFIED or STATUS_CHANGE")
    response_format: ResponseFormat = Field(default=ResponseFormat.MARKDOWN,
                                            description="'markdown' or 'json'")


@mcp.tool(name="intui_get_change_log", annotations=_ann("Read tracked order changes", True))
async def intui_get_change_log(params: ChangeLogInput) -> str:
    """Read the local change history without touching the portal.

    Args:
        params: limit, optional order_id, optional change_type, response_format.

    Returns:
        Markdown table or JSON list of change events, newest first. Each event has
        detected_at, order_id, change_type, field, old_value, new_value, pickup_datetime.
    """
    rows = Store().recent_changes(limit=params.limit, order_id=params.order_id,
                                 change_type=params.change_type)
    if params.response_format is ResponseFormat.JSON:
        return json.dumps({"count": len(rows), "changes": rows}, indent=2, default=str)
    if not rows:
        return "No changes recorded yet. Run `intui_sync_orders` at least twice to build history."
    out = ["| detected_at | order_id | type | field | old | new |",
           "|---|---|---|---|---|---|"]
    for r in rows:
        out.append(f"| {r['detected_at']} | {r['order_id']} | {r['change_type']} | "
                   f"{r.get('field') or ''} | {r.get('old_value') or ''} | {r.get('new_value') or ''} |")
    return "\n".join(out)


class ProbeInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    order_id: Optional[str] = Field(default=None,
                                    description="Order id to inspect. Defaults to the first "
                                                "order found on the list page.")


@mcp.tool(name="intui_probe_portal", annotations=_ann("Inspect portal page structure", True))
async def intui_probe_portal(params: ProbeInput) -> str:
    """Dump every label/value pair found on an order page, showing which mapped and which did not.

    Use this once after setup, or whenever Intui redesigns the portal. Paste the
    output back into a chat to have the field mapping in intui_parsers.py extended.

    Args:
        params: optional order_id.

    Returns:
        Markdown listing: mapped canonical fields, unmapped labels, and which
        canonical fields are still missing.
    """
    try:
        async with IntuiClient() as client:
            order_id = params.order_id
            if not order_id:
                ids = await client.discover_order_ids(pages=1)
                if not ids:
                    return ("No order ids found on the list page. Either the account has no "
                            "orders, or the session is not authenticated — run `intui_health_check`.")
                order_id = ids[0]
            raw = await client.fetch_order(order_id)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)

    pairs = harvest_pairs(raw.html)
    mapped, leftovers = map_fields(pairs)
    missing = [f for f in CANONICAL_FIELDS if f not in mapped and f != "order_id"]

    out = [f"**Probed order**: {order_id}", f"**Pairs found on page**: {len(pairs)}", "",
           f"**Mapped ({len(mapped)}):**"]
    out += [f"- `{k}` = {v}" for k, v in sorted(mapped.items())]
    out += ["", f"**Unmapped labels ({len(leftovers)}):**"]
    out += [f"- \"{k}\" = {v}" for k, v in list(leftovers.items())[:60]]
    out += ["", f"**Canonical fields still missing ({len(missing)}):** " + ", ".join(missing)]
    out += ["", "Paste this output into chat to have the synonym table in "
                "`intui_parsers.py` extended so the missing fields map correctly."]
    return "\n".join(out)


if __name__ == "__main__":
    mcp.run()
