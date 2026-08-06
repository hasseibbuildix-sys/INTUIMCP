"""Unit tests for intui_client pagination: discover_order_ids over mock HTML
and the page->query translation for both ?page= and ?offset= schemes.
"""
from __future__ import annotations

import asyncio

import intui_config as cfg
from intui_client import IntuiClient


def _list_html(*order_ids: str) -> str:
    """Minimal orders-list HTML with detail links the discoverer scans for."""
    links = "".join(
        f'<a href="/en/orders_info/?order_id={oid}">{oid}</a>' for oid in order_ids
    )
    return f"<html><body><table>{links}</table></body></html>"


# --------------------------------------------------------------------------- #
# _page_params — the pagination-scheme translation
# --------------------------------------------------------------------------- #
def test_page_params_page_scheme(monkeypatch):
    monkeypatch.setattr(cfg, "PAGINATION_PARAM", "page")
    assert IntuiClient._page_params(1) == {}          # first page: no param
    assert IntuiClient._page_params(2) == {"page": 2}
    assert IntuiClient._page_params(5) == {"page": 5}


def test_page_params_offset_scheme(monkeypatch):
    monkeypatch.setattr(cfg, "PAGINATION_PARAM", "offset")
    monkeypatch.setattr(cfg, "PAGE_SIZE", 20)
    assert IntuiClient._page_params(1) == {}              # offset 0 omitted
    assert IntuiClient._page_params(2) == {"offset": 20}
    assert IntuiClient._page_params(3) == {"offset": 40}


# --------------------------------------------------------------------------- #
# discover_order_ids — multi-page walk + exhaustion
# --------------------------------------------------------------------------- #
def _run_discover(pages_by_num, requested_pages, monkeypatch):
    monkeypatch.setattr(cfg, "REQUEST_DELAY", 0)  # keep the test fast
    seen_pages: list[int] = []

    async def fake_fetch(self, page=1, extra=None):
        seen_pages.append(page)
        return pages_by_num.get(page, "")

    monkeypatch.setattr(IntuiClient, "fetch_orders_page", fake_fetch)
    client = IntuiClient()
    ids = asyncio.run(client.discover_order_ids(pages=requested_pages))
    return ids, seen_pages


def test_discover_collects_ids_across_pages(monkeypatch):
    pages = {
        1: _list_html("int-1", "int-2"),
        2: _list_html("int-3"),
        3: _list_html("int-4"),
    }
    ids, _ = _run_discover(pages, requested_pages=3, monkeypatch=monkeypatch)
    assert ids == ["int-1", "int-2", "int-3", "int-4"]


def test_discover_dedupes_ids(monkeypatch):
    pages = {
        1: _list_html("int-1", "int-2"),
        2: _list_html("int-2", "int-3"),  # int-2 repeats
    }
    ids, _ = _run_discover(pages, requested_pages=2, monkeypatch=monkeypatch)
    assert ids == ["int-1", "int-2", "int-3"]


def test_discover_stops_when_page_adds_nothing(monkeypatch):
    # Page 2 returns only ids already seen -> pagination is exhausted, so the
    # walk stops early and never fetches page 3, even though 5 were requested.
    pages = {
        1: _list_html("int-1", "int-2"),
        2: _list_html("int-1", "int-2"),  # nothing new
        3: _list_html("int-9"),           # must never be reached
    }
    ids, seen = _run_discover(pages, requested_pages=5, monkeypatch=monkeypatch)
    assert ids == ["int-1", "int-2"]
    assert 3 not in seen


def test_discover_empty_first_page(monkeypatch):
    ids, _ = _run_discover({1: "<html></html>"}, requested_pages=3, monkeypatch=monkeypatch)
    assert ids == []
