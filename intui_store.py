"""Local snapshot store + change detection.

Every sync writes a snapshot per order. Comparing the new snapshot against the
previous one is what turns a static order list into a confirmation /
cancellation / modification feed.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

import intui_config as cfg
from intui_parsers import TRACKED_FIELDS, content_hash

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    order_id      TEXT PRIMARY KEY,
    status        TEXT,
    content_hash  TEXT,
    payload       TEXT NOT NULL,
    first_seen    TEXT NOT NULL,
    last_seen     TEXT NOT NULL,
    last_change   TEXT
);
CREATE TABLE IF NOT EXISTS changes (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    detected_at   TEXT NOT NULL,
    order_id      TEXT NOT NULL,
    change_type   TEXT NOT NULL,
    field         TEXT,
    old_value     TEXT,
    new_value     TEXT,
    pickup_datetime TEXT
);
CREATE INDEX IF NOT EXISTS idx_changes_order ON changes(order_id);
CREATE INDEX IF NOT EXISTS idx_changes_time  ON changes(detected_at);
"""

# Change types
NEW = "NEW"
CONFIRMED = "CONFIRMED"
CANCELLED = "CANCELLED"
DECLINED = "DECLINED"
COMPLETED = "COMPLETED"
MODIFIED = "MODIFIED"
STATUS_CHANGE = "STATUS_CHANGE"

# Status -> the change type we log when an order transitions into it.
STATUS_EVENT = {
    "CONFIRMED": CONFIRMED,
    "CANCELLED": CANCELLED,
    "DECLINED": DECLINED,
    "COMPLETED": COMPLETED,
}


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


class Store:
    def __init__(self, path: str | None = None) -> None:
        self.path = Path(path or cfg.STATE_DB)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    # ----------------------------------------------------------------- reads
    def get(self, order_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM orders WHERE order_id = ?", (order_id,)
        ).fetchone()
        if not row:
            return None
        data = dict(row)
        data["payload"] = json.loads(data["payload"])
        return data

    def all_order_ids(self) -> list[str]:
        return [r[0] for r in self.conn.execute("SELECT order_id FROM orders")]

    def recent_changes(self, limit: int = 50, order_id: str | None = None,
                       change_type: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM changes WHERE 1=1"
        args: list[Any] = []
        if order_id:
            sql += " AND order_id = ?"
            args.append(order_id)
        if change_type:
            sql += " AND change_type = ?"
            args.append(change_type.upper())
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        return [dict(r) for r in self.conn.execute(sql, args)]

    def stats(self) -> dict[str, Any]:
        total = self.conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
        by_status = {
            r["status"]: r["n"]
            for r in self.conn.execute(
                "SELECT status, COUNT(*) AS n FROM orders GROUP BY status"
            )
        }
        changes = self.conn.execute("SELECT COUNT(*) FROM changes").fetchone()[0]
        return {"orders_tracked": total, "by_status": by_status, "changes_logged": changes}

    # ---------------------------------------------------------------- writes
    def diff(self, record: dict[str, Any]) -> list[dict[str, Any]]:
        """Compare an incoming record against the stored snapshot.

        Returns a list of change events (possibly empty). Does not write.
        """
        order_id = record["order_id"]
        previous = self.get(order_id)
        now = _now()
        pickup = record.get("pickup_datetime")

        if previous is None:
            return [{
                "detected_at": now, "order_id": order_id, "change_type": NEW,
                "field": "status", "old_value": None,
                "new_value": record.get("status"), "pickup_datetime": pickup,
            }]

        old = previous["payload"]
        new_hash = record.get("content_hash") or content_hash(record)
        if new_hash == previous.get("content_hash"):
            return []

        events: list[dict[str, Any]] = []
        old_status, new_status = old.get("status"), record.get("status")

        if old_status != new_status:
            events.append({
                "detected_at": now, "order_id": order_id,
                "change_type": STATUS_EVENT.get(new_status, STATUS_CHANGE),
                "field": "status", "old_value": old_status,
                "new_value": new_status, "pickup_datetime": pickup,
            })

        for field in TRACKED_FIELDS:
            if field == "status":
                continue
            before, after = old.get(field), record.get(field)
            if _differs(before, after):
                events.append({
                    "detected_at": now, "order_id": order_id, "change_type": MODIFIED,
                    "field": field, "old_value": _s(before), "new_value": _s(after),
                    "pickup_datetime": pickup,
                })
        return events

    def upsert(self, record: dict[str, Any], events: Iterable[dict[str, Any]]) -> None:
        """Persist the new snapshot and any detected change events."""
        events = list(events)
        order_id = record["order_id"]
        now = _now()
        existing = self.get(order_id)
        first_seen = existing["first_seen"] if existing else now
        last_change = now if events else (existing or {}).get("last_change")

        self.conn.execute(
            """INSERT INTO orders (order_id, status, content_hash, payload,
                                   first_seen, last_seen, last_change)
               VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(order_id) DO UPDATE SET
                   status=excluded.status,
                   content_hash=excluded.content_hash,
                   payload=excluded.payload,
                   last_seen=excluded.last_seen,
                   last_change=excluded.last_change""",
            (
                order_id,
                record.get("status"),
                record.get("content_hash") or content_hash(record),
                json.dumps(record, default=str),
                first_seen,
                now,
                last_change,
            ),
        )
        for ev in events:
            self.conn.execute(
                """INSERT INTO changes (detected_at, order_id, change_type, field,
                                        old_value, new_value, pickup_datetime)
                   VALUES (?,?,?,?,?,?,?)""",
                (ev["detected_at"], ev["order_id"], ev["change_type"], ev.get("field"),
                 ev.get("old_value"), ev.get("new_value"), ev.get("pickup_datetime")),
            )
        self.conn.commit()

    def meta(self, order_id: str) -> tuple[str, str]:
        """Return (first_seen, last_seen) for an order, or ('','')."""
        row = self.get(order_id)
        return (row["first_seen"], row["last_seen"]) if row else ("", "")


def _s(value: Any) -> str | None:
    return None if value is None else str(value)


def _differs(a: Any, b: Any) -> bool:
    if a is None and b is None:
        return False
    if isinstance(a, float) or isinstance(b, float):
        try:
            return abs(float(a or 0) - float(b or 0)) > 0.005
        except (TypeError, ValueError):
            pass
    return str(a or "").strip() != str(b or "").strip()
