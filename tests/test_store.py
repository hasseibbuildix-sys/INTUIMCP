"""Unit tests for intui_store: change detection and idempotent upsert."""
from __future__ import annotations

import pytest

from intui_parsers import CANONICAL_FIELDS, content_hash
from intui_store import Store


def make_record(order_id: str = "int-1", **over):
    rec = {f: None for f in CANONICAL_FIELDS}
    rec["order_id"] = order_id
    rec.update(over)
    rec["content_hash"] = content_hash(rec)
    return rec


@pytest.fixture()
def store(tmp_path):
    s = Store(path=str(tmp_path / "orders.sqlite3"))
    yield s
    s.close()


def test_first_sighting_emits_new(store):
    events = store.diff(make_record(status="PENDING"))
    assert len(events) == 1
    assert events[0]["change_type"] == "NEW"
    assert events[0]["new_value"] == "PENDING"


def test_no_change_when_identical(store):
    rec = make_record(status="PENDING")
    store.upsert(rec, store.diff(rec))
    # Same content on the next poll -> no events (content_hash matches).
    assert store.diff(rec) == []


def test_status_transition_classified(store):
    r1 = make_record(status="PENDING")
    store.upsert(r1, store.diff(r1))

    r2 = make_record(status="CONFIRMED")
    events = store.diff(r2)
    types = {e["change_type"] for e in events}
    assert "CONFIRMED" in types
    status_ev = next(e for e in events if e["field"] == "status")
    assert status_ev["old_value"] == "PENDING"
    assert status_ev["new_value"] == "CONFIRMED"


def test_cancellation_classified(store):
    r1 = make_record(status="CONFIRMED")
    store.upsert(r1, store.diff(r1))
    events = store.diff(make_record(status="CANCELLED"))
    assert any(e["change_type"] == "CANCELLED" for e in events)


def test_field_modification_emits_modified(store):
    r1 = make_record(status="CONFIRMED", price_gross=8.32)
    store.upsert(r1, store.diff(r1))

    r2 = make_record(status="CONFIRMED", price_gross=10.50)
    events = store.diff(r2)
    assert len(events) == 1
    ev = events[0]
    assert ev["change_type"] == "MODIFIED"
    assert ev["field"] == "price_gross"
    assert ev["old_value"] == "8.32"
    assert ev["new_value"] == "10.5"


def test_upsert_is_idempotent(store):
    rec = make_record(status="PENDING")
    store.upsert(rec, store.diff(rec))
    store.upsert(rec, store.diff(rec))  # second write must not duplicate the row
    assert store.stats()["orders_tracked"] == 1
    assert store.all_order_ids() == ["int-1"]


def test_first_seen_is_preserved_across_updates(store):
    r1 = make_record(status="PENDING")
    store.upsert(r1, store.diff(r1))
    first_seen_1, _ = store.meta("int-1")

    r2 = make_record(status="CONFIRMED")
    store.upsert(r2, store.diff(r2))
    first_seen_2, _ = store.meta("int-1")

    assert first_seen_1 == first_seen_2  # first_seen is sticky


def test_changes_are_logged_and_filterable(store):
    r1 = make_record(status="PENDING")
    store.upsert(r1, store.diff(r1))
    r2 = make_record(status="CONFIRMED")
    store.upsert(r2, store.diff(r2))

    confirmed = store.recent_changes(change_type="CONFIRMED")
    assert confirmed and all(c["change_type"] == "CONFIRMED" for c in confirmed)

    for_order = store.recent_changes(order_id="int-1")
    assert for_order and all(c["order_id"] == "int-1" for c in for_order)
