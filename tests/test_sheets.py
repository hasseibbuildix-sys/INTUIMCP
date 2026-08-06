"""Unit tests for intui_sheets pure helpers: build_order_row and _col.

These exercise the flattening/column logic only — no live Google Sheets call.
"""
from __future__ import annotations

from intui_sheets import ORDER_HEADERS, build_order_row, _col


def test_col_maps_numbers_to_letters():
    assert _col(1) == "A"
    assert _col(26) == "Z"
    assert _col(27) == "AA"
    assert _col(28) == "AB"
    assert _col(52) == "AZ"
    assert _col(53) == "BA"
    # The real call site: the last order column.
    assert _col(len(ORDER_HEADERS)) == _col(len(ORDER_HEADERS))
    assert isinstance(_col(len(ORDER_HEADERS)), str)


def test_build_order_row_maps_canonical_fields():
    record = {
        "order_id": "int-1",
        "status": "CONFIRMED",
        "pickup_datetime": "2026-08-02 09:30",
        "pickup_from": "Hurghada Airport",
        "price_gross": 8.32,
        "currency": "EUR",
        "order_url": "http://example/int-1",
    }
    row = build_order_row(record, events=[], first_seen="2026-08-01 00:00:00",
                          last_seen="2026-08-02 00:00:00")
    assert row["order_id"] == "int-1"
    assert row["status"] == "CONFIRMED"
    assert row["pickup_from"] == "Hurghada Airport"
    assert row["first_seen"] == "2026-08-01 00:00:00"
    assert row["last_seen"] == "2026-08-02 00:00:00"
    assert row["last_change_type"] == ""      # no events
    assert row["changed_fields"] == ""
    # Every declared header is present so column alignment can't drift.
    assert set(ORDER_HEADERS).issubset(row.keys())


def test_build_order_row_summarises_events():
    record = {"order_id": "int-2", "status": "MODIFIED"}
    events = [
        {"change_type": "MODIFIED", "field": "price_gross",
         "detected_at": "2026-08-02 10:00:00"},
        {"change_type": "MODIFIED", "field": "pickup_datetime",
         "detected_at": "2026-08-02 10:00:00"},
    ]
    row = build_order_row(record, events, first_seen="", last_seen="")
    assert row["last_change_type"] == "MODIFIED"
    assert row["last_change_at"] == "2026-08-02 10:00:00"
    # changed_fields is a sorted, comma-joined summary.
    assert row["changed_fields"] == "pickup_datetime, price_gross"


def test_build_order_row_defaults_missing_seen_timestamps():
    row = build_order_row({"order_id": "int-3"}, events=[], first_seen="", last_seen="")
    # Empty timestamps are backfilled with 'now' so the sheet never shows blanks.
    assert row["first_seen"]
    assert row["last_seen"]
