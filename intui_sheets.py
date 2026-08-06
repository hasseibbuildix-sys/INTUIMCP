"""Live Google Sheet writer.

Orders tab   : one row per order, upserted by order_id (never duplicated).
Change_Log   : append-only audit trail of confirmations, cancellations, edits.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import gspread
from google.oauth2.service_account import Credentials

import intui_config as cfg

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive.file",
]

ORDER_HEADERS = [
    "order_id", "status", "last_change_type", "last_change_at", "changed_fields",
    "pickup_datetime", "pickup_from", "dropoff_to", "direction",
    "pax_total", "pax_adults", "pax_children", "vehicle", "flight_no",
    "client_name", "client_phone", "client_email",
    "price_gross", "currency", "commission", "net_payout", "payment_method",
    "driver", "comments", "order_created",
    "first_seen", "last_seen", "order_url",
]

CHANGE_HEADERS = [
    "detected_at", "order_id", "change_type", "field",
    "old_value", "new_value", "pickup_datetime",
]


class SheetSyncError(RuntimeError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


class SheetSync:
    def __init__(self) -> None:
        if not cfg.SPREADSHEET_ID:
            raise SheetSyncError("GOOGLE_SPREADSHEET_ID is not set in .env.")
        try:
            creds = Credentials.from_service_account_file(
                cfg.GOOGLE_CREDENTIALS_FILE, scopes=SCOPES
            )
            self.gc = gspread.authorize(creds)
            self.book = self.gc.open_by_key(cfg.SPREADSHEET_ID)
        except FileNotFoundError as exc:
            raise SheetSyncError(
                f"Service account file not found: {cfg.GOOGLE_CREDENTIALS_FILE}"
            ) from exc
        except gspread.exceptions.APIError as exc:
            raise SheetSyncError(
                "Google rejected the request. Most common cause: the Sheet is not "
                "shared with the service account. Open the Sheet > Share > paste the "
                "client_email from your service_account.json > Editor. "
                f"Raw error: {exc}"
            ) from exc

    # ------------------------------------------------------------------ setup
    def _tab(self, title: str, headers: list[str]) -> gspread.Worksheet:
        try:
            ws = self.book.worksheet(title)
        except gspread.exceptions.WorksheetNotFound:
            ws = self.book.add_worksheet(title=title, rows=1000, cols=max(len(headers), 26))
            ws.update("A1", [headers])
            ws.freeze(rows=1)
            return ws

        current = ws.row_values(1)
        if current[: len(headers)] != headers:
            ws.update("A1", [headers])
            ws.freeze(rows=1)
        return ws

    def ensure_tabs(self) -> dict[str, str]:
        self._tab(cfg.ORDERS_TAB, ORDER_HEADERS)
        if cfg.WRITE_CHANGELOG:
            self._tab(cfg.CHANGELOG_TAB, CHANGE_HEADERS)
        return {
            "spreadsheet": self.book.title,
            "url": self.book.url,
            "orders_tab": cfg.ORDERS_TAB,
            "changelog_tab": cfg.CHANGELOG_TAB if cfg.WRITE_CHANGELOG else "(disabled)",
        }

    # ------------------------------------------------------------------ read
    @staticmethod
    def _existing_id_index(ws: gspread.Worksheet) -> dict[str, int]:
        """Map order_id (lowercased) -> its 1-based row number in the sheet.

        Reads only column A (``A2:A``) in a single values call. gspread's
        ``col_values(1)`` transfers the entire used range — every column, all
        ~28 of them — just to return one; for large order sets (>500 rows) that
        is the dominant cost. A one-column batch read moves a fraction of the
        data while giving the exact same index. Google truncates trailing empty
        rows, so only populated cells come back.
        """
        try:
            col = ws.get_values("A2:A")  # -> [["int-1"], ["int-2"], ...]
        except gspread.exceptions.APIError:  # pragma: no cover - transient sheet error
            raise
        except Exception:  # empty sheet returns [] in some gspread builds
            col = []
        index: dict[str, int] = {}
        for offset, cell in enumerate(col):
            oid = (cell[0].strip().lower() if cell and cell[0] else "")
            if oid:
                index[oid] = offset + 2  # +1 for header, +1 for 1-based rows
        return index

    # ------------------------------------------------------------------ write
    def upsert_orders(self, rows: list[dict[str, Any]]) -> dict[str, int]:
        """Insert new orders, update existing ones in place. One row per order_id."""
        if not rows:
            return {"inserted": 0, "updated": 0}

        ws = self._tab(cfg.ORDERS_TAB, ORDER_HEADERS)
        index = self._existing_id_index(ws)

        updates: list[dict[str, Any]] = []
        appends: list[list[Any]] = []

        for row in rows:
            values = [_cell(row.get(h)) for h in ORDER_HEADERS]
            key = str(row.get("order_id", "")).strip().lower()
            target = index.get(key)
            if target:
                updates.append({
                    "range": f"A{target}:{_col(len(ORDER_HEADERS))}{target}",
                    "values": [values],
                })
            else:
                appends.append(values)

        if updates:
            ws.batch_update(updates, value_input_option="USER_ENTERED")
        if appends:
            ws.append_rows(appends, value_input_option="USER_ENTERED",
                           insert_data_option="INSERT_ROWS", table_range="A1")

        return {"inserted": len(appends), "updated": len(updates)}

    def append_changes(self, events: list[dict[str, Any]]) -> int:
        if not events or not cfg.WRITE_CHANGELOG:
            return 0
        ws = self._tab(cfg.CHANGELOG_TAB, CHANGE_HEADERS)
        payload = [[_cell(ev.get(h)) for h in CHANGE_HEADERS] for ev in events]
        ws.append_rows(payload, value_input_option="USER_ENTERED",
                       insert_data_option="INSERT_ROWS", table_range="A1")
        return len(payload)


def build_order_row(record: dict[str, Any], events: list[dict[str, Any]],
                    first_seen: str, last_seen: str) -> dict[str, Any]:
    """Flatten a parsed order + its change events into a sheet row."""
    changed_fields = sorted({e["field"] for e in events if e.get("field")})
    last_type = events[0]["change_type"] if events else ""
    row = {h: record.get(h) for h in ORDER_HEADERS}
    row["order_id"] = record.get("order_id")
    row["first_seen"] = first_seen or _now()
    row["last_seen"] = last_seen or _now()
    row["last_change_type"] = last_type
    row["last_change_at"] = events[0]["detected_at"] if events else ""
    row["changed_fields"] = ", ".join(changed_fields)
    row["order_url"] = record.get("order_url", "")
    return row


def _cell(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, (int, float, str)):
        return value
    return str(value)


def _col(n: int) -> str:
    """1-indexed column number -> spreadsheet letter."""
    out = ""
    while n:
        n, rem = divmod(n - 1, 26)
        out = chr(65 + rem) + out
    return out
