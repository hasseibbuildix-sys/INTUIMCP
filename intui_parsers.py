"""Turn Intui order-detail HTML into a normalized order record.

Design note: instead of hard-coding CSS selectors (which break on every portal
redesign), this parser harvests every label/value pair it can find - table rows,
definition lists, and 'Label: value' text nodes - then maps them onto canonical
field names through a synonym table. Unmapped pairs are preserved in
`raw_fields`, so nothing is ever silently lost.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime, timezone
from typing import Any

from bs4 import BeautifulSoup

# --------------------------------------------------------------------------- #
# Canonical schema
# --------------------------------------------------------------------------- #
CANONICAL_FIELDS = [
    "order_id",
    "status",
    "order_created",
    "pickup_datetime",
    "pickup_from",
    "dropoff_to",
    "direction",
    "pax_total",
    "pax_adults",
    "pax_children",
    "vehicle",
    "flight_no",
    "client_name",
    "client_phone",
    "client_email",
    "price_gross",
    "currency",
    "commission",
    "net_payout",
    "payment_method",
    "driver",
    "comments",
]

# Fields whose change is worth logging as a MODIFICATION.
TRACKED_FIELDS = [
    "status",
    "pickup_datetime",
    "pickup_from",
    "dropoff_to",
    "pax_total",
    "pax_adults",
    "pax_children",
    "vehicle",
    "flight_no",
    "client_name",
    "client_phone",
    "price_gross",
    "currency",
    "commission",
    "net_payout",
    "driver",
    "comments",
]

_WS = re.compile(r"\s+")
_PUNCT = re.compile(r"[^a-z0-9\s\-/]")


def _norm_label(text: str) -> str:
    text = text.strip().lower().rstrip(":").strip()
    text = _PUNCT.sub("", text)
    return _WS.sub(" ", text).strip()


def _clean(text: str) -> str:
    return _WS.sub(" ", text.replace("\xa0", " ")).strip()


# Label synonyms -> canonical field. Lowercased, punctuation stripped.
# Covers EN plus the most common alternates the portal uses.
LABEL_MAP: dict[str, str] = {}


def _register(field: str, *labels: str) -> None:
    for label in labels:
        LABEL_MAP[_norm_label(label)] = field


_register("order_id", "order number", "order no", "order id", "reference", "reference number",
          "booking number", "booking reference", "order")
_register("status", "status", "order status", "booking status", "state")
_register("order_created", "order date", "date of order", "created", "booking date",
          "date of booking", "ordered on")
_register("pickup_datetime", "date of transfer", "transfer date", "pick up date",
          "pick-up date", "pickup date", "date and time", "pick up date and time",
          "pick-up time", "pickup time", "departure date", "date/time")
_register("pickup_from", "from", "pick up", "pick-up", "pickup", "pick up address",
          "pick-up address", "departure point", "start point", "pick up point",
          "pick-up location", "origin")
_register("dropoff_to", "to", "drop off", "drop-off", "dropoff", "destination",
          "drop off address", "drop-off address", "arrival point", "end point",
          "drop-off location")
_register("direction", "direction", "transfer type", "route type", "trip type")
_register("pax_total", "passengers", "number of passengers", "pax", "total passengers",
          "quantity of passengers")
_register("pax_adults", "adults", "adult", "number of adults")
_register("pax_children", "children", "child", "kids", "number of children", "infants")
_register("vehicle", "vehicle", "car", "car class", "vehicle class", "car type",
          "vehicle type", "transport")
_register("flight_no", "flight", "flight number", "flight no", "flight details",
          "arrival flight", "departure flight")
_register("client_name", "client", "client name", "customer", "customer name",
          "passenger name", "lead passenger", "name")
_register("client_phone", "phone", "telephone", "mobile", "client phone",
          "contact phone", "phone number", "contact number")
_register("client_email", "email", "e-mail", "client email", "customer email")
_register("price_gross", "price", "total", "total price", "amount", "order amount",
          "cost", "gross", "total cost", "sum")
_register("currency", "currency")
_register("commission", "commission", "intui commission", "service fee", "fee")
_register("net_payout", "net", "net price", "your income", "income", "payout",
          "to be paid", "carrier price", "supplier price", "net amount")
_register("payment_method", "payment", "payment method", "payment type", "paid by")
_register("driver", "driver", "driver name", "assigned driver", "chauffeur")
_register("comments", "comments", "comment", "notes", "note", "additional information",
          "remarks", "special requests", "client comments")

# --------------------------------------------------------------------------- #
# Status normalization
# --------------------------------------------------------------------------- #
STATUS_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("CANCELLED", ("cancel", "annul", "refund", "voided")),
    ("DECLINED", ("declin", "reject", "denied")),
    ("COMPLETED", ("complet", "finish", "done", "executed", "performed")),
    ("CONFIRMED", ("confirm", "accept", "approved", "ok")),
    ("MODIFIED", ("modif", "amend", "chang", "updat")),
    ("PENDING", ("pending", "new", "await", "wait", "unconfirm", "request", "processing")),
]


def normalize_status(value: str | None) -> str:
    if not value:
        return "UNKNOWN"
    lowered = value.strip().lower()
    for canonical, needles in STATUS_RULES:
        if any(n in lowered for n in needles):
            return canonical
    return value.strip().upper()[:32] or "UNKNOWN"


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
_NUM_RE = re.compile(r"-?\d[\d\s,.']*")
_CURRENCY_RE = re.compile(r"\b(EUR|USD|GBP|EGP|RUB|AED|SAR|PLN|TRY|CHF)\b|([€$£])", re.I)
_SYMBOL_CCY = {"€": "EUR", "$": "USD", "£": "GBP"}


def parse_money(value: str | None) -> tuple[float | None, str | None]:
    """Return (amount, currency) from strings like '8.32 EUR', '€ 1 234,50'."""
    if not value:
        return None, None
    ccy = None
    m = _CURRENCY_RE.search(value)
    if m:
        ccy = (m.group(1) or _SYMBOL_CCY.get(m.group(2) or "", "")).upper() or None
    num = _NUM_RE.search(value.replace(" ", " "))
    if not num:
        return None, ccy
    raw = num.group(0).replace(" ", "").replace("'", "").strip()
    if "," in raw and "." in raw:
        raw = raw.replace(",", "") if raw.rfind(".") > raw.rfind(",") else raw.replace(".", "").replace(",", ".")
    elif "," in raw:
        raw = raw.replace(",", ".") if len(raw.split(",")[-1]) in (1, 2) else raw.replace(",", "")
    try:
        return float(raw), ccy
    except ValueError:
        return None, ccy


def parse_int(value: str | None) -> int | None:
    if value is None:
        return None
    m = re.search(r"\d+", str(value))
    return int(m.group(0)) if m else None


_DATE_FORMATS = [
    "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d",
    "%d.%m.%Y %H:%M:%S", "%d.%m.%Y %H:%M", "%d.%m.%Y",
    "%d/%m/%Y %H:%M", "%d/%m/%Y", "%d-%m-%Y %H:%M", "%d-%m-%Y",
    "%d %b %Y %H:%M", "%d %B %Y %H:%M", "%d %b %Y", "%d %B %Y",
]


def parse_datetime(value: str | None) -> str | None:
    """Best-effort normalization to 'YYYY-MM-DD HH:MM'. Returns None if unparseable."""
    if not value:
        return None
    text = _clean(value)
    text = re.sub(r"\b(at|on|,)\b", " ", text, flags=re.I)
    text = _WS.sub(" ", text).strip()
    candidate = re.search(
        r"\d{1,4}[./\- ]\d{1,2}[./\- ]\d{2,4}(\s+\d{1,2}:\d{2}(:\d{2})?)?", text
    )
    probe = candidate.group(0) if candidate else text
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(probe.strip(), fmt).strftime("%Y-%m-%d %H:%M")
        except ValueError:
            continue
    return None


def parse_date(value: str | None) -> "date | None":
    """Parse a value down to a calendar date, ignoring any time component.

    Accepts everything parse_datetime does ('2026-07-01', '01/07/2026',
    '01.07.2026 14:10', ...). Returns a datetime.date or None if unparseable.
    """
    norm = parse_datetime(value)
    if not norm:
        return None
    return datetime.strptime(norm, "%Y-%m-%d %H:%M").date()


def in_date_range(value: str | None, date_from: str | None = None,
                  date_to: str | None = None) -> bool:
    """True if ``value``'s date falls within [date_from, date_to], inclusive.

    Bounds are date-only and either may be omitted for an open-ended range.
    An unparseable ``value`` returns False — it can't be confirmed in range —
    so callers that care about undated orders should count them separately.
    """
    d = parse_date(value)
    if d is None:
        return False
    lo = parse_date(date_from) if date_from else None
    hi = parse_date(date_to) if date_to else None
    if lo and d < lo:
        return False
    if hi and d > hi:
        return False
    return True


# --------------------------------------------------------------------------- #
# Extraction
# --------------------------------------------------------------------------- #
def harvest_pairs(html: str) -> dict[str, str]:
    """Pull every label -> value pair we can find on the page."""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()

    pairs: dict[str, str] = {}

    def put(label: str, value: str) -> None:
        label, value = _clean(label), _clean(value)
        if not label or not value or len(label) > 60:
            return
        # A real label always contains words. This rejects noise such as a
        # timestamp "02.08.2026 14:10" being split at its colon into "…14"/"10".
        if len(re.findall(r"[A-Za-z]", label)) < 2:
            return
        pairs.setdefault(label.rstrip(":").strip(), value)

    # 1. Two-cell table rows
    for row in soup.find_all("tr"):
        cells = row.find_all(["td", "th"], recursive=False) or row.find_all(["td", "th"])
        if len(cells) == 2:
            put(cells[0].get_text(" ", strip=True), cells[1].get_text(" ", strip=True))

    # 2. Definition lists
    for dl in soup.find_all("dl"):
        terms = dl.find_all("dt")
        defs = dl.find_all("dd")
        for dt, dd in zip(terms, defs):
            put(dt.get_text(" ", strip=True), dd.get_text(" ", strip=True))

    # 3. class-based label/value siblings
    for node in soup.find_all(attrs={"class": True}):
        classes = " ".join(node.get("class", [])).lower()
        if "label" in classes or "title" in classes or "name" in classes:
            sib = node.find_next_sibling()
            if sib is not None:
                put(node.get_text(" ", strip=True), sib.get_text(" ", strip=True))

    # 4. "Label: value" inside single text blocks
    for node in soup.find_all(["li", "p", "div", "span", "td"]):
        if node.find(["li", "p", "div", "table"]):
            continue
        text = node.get_text(" ", strip=True)
        if 3 < len(text) < 160 and ":" in text:
            label, _, value = text.partition(":")
            if label.strip() and value.strip():
                put(label, value)

    return pairs


def map_fields(pairs: dict[str, str]) -> tuple[dict[str, Any], dict[str, str]]:
    """Split harvested pairs into canonical fields and leftovers."""
    mapped: dict[str, Any] = {}
    leftovers: dict[str, str] = {}
    for label, value in pairs.items():
        field = LABEL_MAP.get(_norm_label(label))
        if field and field not in mapped:
            mapped[field] = value
        elif not field:
            leftovers[label] = value
    return mapped, leftovers


def parse_order(order_id: str, html: str, url: str = "") -> dict[str, Any]:
    """Parse one order detail page into a normalized record."""
    pairs = harvest_pairs(html)
    mapped, leftovers = map_fields(pairs)

    record: dict[str, Any] = {f: None for f in CANONICAL_FIELDS}
    record.update({k: v for k, v in mapped.items() if k in record})
    record["order_id"] = order_id

    # Typed coercions
    record["status_raw"] = mapped.get("status")
    record["status"] = normalize_status(mapped.get("status"))

    record["pickup_datetime"] = parse_datetime(mapped.get("pickup_datetime")) or mapped.get("pickup_datetime")
    record["order_created"] = parse_datetime(mapped.get("order_created")) or mapped.get("order_created")

    for key in ("pax_total", "pax_adults", "pax_children"):
        record[key] = parse_int(mapped.get(key))
    if record["pax_total"] is None:
        parts = [record["pax_adults"], record["pax_children"]]
        if any(p is not None for p in parts):
            record["pax_total"] = sum(p or 0 for p in parts)

    for key in ("price_gross", "commission", "net_payout"):
        amount, ccy = parse_money(mapped.get(key))
        record[key] = amount
        if ccy and not record.get("currency"):
            record["currency"] = ccy
    if isinstance(record.get("currency"), str):
        record["currency"] = record["currency"].strip().upper()[:8] or None

    # Status fallback: scan the page for status keywords if no label matched
    if record["status"] == "UNKNOWN":
        text = BeautifulSoup(html, "html.parser").get_text(" ", strip=True).lower()
        for canonical, needles in STATUS_RULES:
            if any(n in text for n in needles):
                record["status"] = canonical
                record["status_raw"] = f"(inferred from page text: {canonical.lower()})"
                break

    record["order_url"] = url
    record["raw_fields"] = leftovers
    record["fetched_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    record["content_hash"] = content_hash(record)
    return record


def content_hash(record: dict[str, Any]) -> str:
    """Stable hash over tracked fields only - ignores fetch timestamps."""
    payload = {f: record.get(f) for f in TRACKED_FIELDS}
    blob = json.dumps(payload, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]
