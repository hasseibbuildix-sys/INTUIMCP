"""Unit tests for intui_parsers: the pure text/HTML normalisation layer."""
from __future__ import annotations

import pytest

from intui_parsers import (
    content_hash,
    harvest_pairs,
    in_date_range,
    map_fields,
    normalize_status,
    parse_date,
    parse_datetime,
    parse_money,
    parse_order,
)


# --------------------------------------------------------------------------- #
# parse_money
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "text, amount, currency",
    [
        ("8.32 EUR", 8.32, "EUR"),
        ("EUR 10.50", 10.50, "EUR"),
        ("€ 1 234,50", 1234.50, "EUR"),   # euro symbol, space thousands, comma decimal
        ("£1,234.56", 1234.56, "GBP"),    # pound symbol, US grouping
        ("$10", 10.0, "USD"),
        ("1.234,50", 1234.50, None),           # EU grouping, no currency token
        ("1,50", 1.50, None),                  # bare comma decimal
        ("1,500", 1500.0, None),               # bare comma thousands
        ("", None, None),
        (None, None, None),
        ("no digits here", None, None),
    ],
)
def test_parse_money(text, amount, currency):
    got_amount, got_ccy = parse_money(text)
    assert got_amount == pytest.approx(amount) if amount is not None else got_amount is None
    assert got_ccy == currency


# --------------------------------------------------------------------------- #
# parse_datetime
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "text, expected",
    [
        ("2026-08-02 14:10", "2026-08-02 14:10"),
        ("2026-08-02 14:10:59", "2026-08-02 14:10"),
        ("02.08.2026 14:10", "2026-08-02 14:10"),
        ("02/08/2026", "2026-08-02 00:00"),
        ("on 2026-08-02 at 09:30", "2026-08-02 09:30"),
        ("2026-08-02", "2026-08-02 00:00"),
        ("not a date", None),
        ("", None),
        (None, None),
    ],
)
def test_parse_datetime(text, expected):
    assert parse_datetime(text) == expected


# --------------------------------------------------------------------------- #
# normalize_status
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "text, expected",
    [
        ("Confirmed", "CONFIRMED"),
        ("accepted", "CONFIRMED"),
        ("Cancelled by client", "CANCELLED"),
        ("Declined", "DECLINED"),
        ("Completed", "COMPLETED"),
        ("New request", "PENDING"),
        ("awaiting confirmation", "CONFIRMED"),  # 'confirm' wins over 'await' by rule order
        ("", "UNKNOWN"),
        (None, "UNKNOWN"),
        ("Some weird state", "SOME WEIRD STATE"),
    ],
)
def test_normalize_status(text, expected):
    assert normalize_status(text) == expected


# --------------------------------------------------------------------------- #
# harvest_pairs + map_fields
# --------------------------------------------------------------------------- #
SAMPLE_HTML = """
<html><body>
  <table>
    <tr><td>Status</td><td>Confirmed</td></tr>
    <tr><td>Price</td><td>8.32 EUR</td></tr>
    <tr><td>Client name</td><td>John Doe</td></tr>
    <tr><td>Pick up address</td><td>Hurghada Airport</td></tr>
    <tr><td>Some Unknown Label</td><td>mystery value</td></tr>
  </table>
</body></html>
"""


def test_harvest_pairs_finds_table_rows():
    pairs = harvest_pairs(SAMPLE_HTML)
    assert pairs["Status"] == "Confirmed"
    assert pairs["Price"] == "8.32 EUR"
    assert pairs["Client name"] == "John Doe"


def test_map_fields_splits_known_and_unknown():
    pairs = harvest_pairs(SAMPLE_HTML)
    mapped, leftovers = map_fields(pairs)
    assert mapped["status"] == "Confirmed"
    assert mapped["price_gross"] == "8.32 EUR"
    assert mapped["client_name"] == "John Doe"
    assert mapped["pickup_from"] == "Hurghada Airport"
    # Unknown label is preserved, not silently dropped.
    assert leftovers.get("Some Unknown Label") == "mystery value"


def test_parse_order_end_to_end():
    rec = parse_order("int-999", SAMPLE_HTML, "http://example/int-999")
    assert rec["order_id"] == "int-999"
    assert rec["status"] == "CONFIRMED"
    assert rec["price_gross"] == pytest.approx(8.32)
    assert rec["currency"] == "EUR"
    assert rec["client_name"] == "John Doe"
    assert rec["order_url"] == "http://example/int-999"
    assert "Some Unknown Label" in rec["raw_fields"]
    assert len(rec["content_hash"]) == 16


# --------------------------------------------------------------------------- #
# content_hash
# --------------------------------------------------------------------------- #
def _rec(**over):
    from intui_parsers import CANONICAL_FIELDS

    rec = {f: None for f in CANONICAL_FIELDS}
    rec["order_id"] = "int-1"
    rec.update(over)
    return rec


def test_content_hash_ignores_untracked_fields():
    a = _rec(status="CONFIRMED", fetched_at="2026-08-01 10:00:00")
    b = _rec(status="CONFIRMED", fetched_at="2026-08-02 23:59:59")
    # fetched_at is not a tracked field -> hash is stable across re-fetches.
    assert content_hash(a) == content_hash(b)


def test_content_hash_changes_with_tracked_field():
    a = _rec(status="CONFIRMED", price_gross=8.32)
    b = _rec(status="CONFIRMED", price_gross=10.50)
    assert content_hash(a) != content_hash(b)


# --------------------------------------------------------------------------- #
# parse_date / in_date_range  (date-range filtering)
# --------------------------------------------------------------------------- #
import datetime as _dt


@pytest.mark.parametrize(
    "text, expected",
    [
        ("2026-07-15 09:30", _dt.date(2026, 7, 15)),
        ("15/07/2026", _dt.date(2026, 7, 15)),
        ("15.07.2026 14:10", _dt.date(2026, 7, 15)),
        ("2026-07-01", _dt.date(2026, 7, 1)),
        ("not a date", None),
        (None, None),
    ],
)
def test_parse_date(text, expected):
    assert parse_date(text) == expected


@pytest.mark.parametrize(
    "value, lo, hi, expected",
    [
        ("2026-07-15 09:30", "2026-07-01", "2026-07-31", True),
        ("2026-07-01 00:00", "2026-07-01", "2026-07-31", True),   # lower bound inclusive
        ("2026-07-31 23:59", "2026-07-01", "2026-07-31", True),   # upper bound inclusive
        ("2026-06-30 10:00", "2026-07-01", "2026-07-31", False),  # day before
        ("2026-08-01 10:00", "2026-07-01", "2026-07-31", False),  # day after
        ("2026-07-15", "01/07/2026", "31/07/2026", True),         # DD/MM/YYYY bounds
        ("2026-07-15", None, "2026-07-31", True),                 # open lower bound
        ("2026-07-15", "2026-07-01", None, True),                 # open upper bound
        ("garbage", "2026-07-01", "2026-07-31", False),           # undated -> excluded
        (None, "2026-07-01", "2026-07-31", False),
    ],
)
def test_in_date_range(value, lo, hi, expected):
    assert in_date_range(value, lo, hi) is expected


def test_content_hash_stable_for_order_created_change():
    # order_created is canonical but NOT tracked -> must not affect the hash.
    a = _rec(status="CONFIRMED", order_created="2026-08-01 10:00")
    b = _rec(status="CONFIRMED", order_created="2026-07-15 08:00")
    assert content_hash(a) == content_hash(b)
