#!/usr/bin/env python3
"""cod-money-check - find the cash on delivery an Egyptian online store is losing.

Most online orders in Egypt are paid cash on delivery, so the money sits with
the courier and the only proof of what you are owed is the courier's own
statement. This tool reads two files a seller already has:

    the courier's settlement statement   (CSV)
    the store's order export             (CSV)

and writes a report with two numbers: what the courier still owes you, and
what refused orders are costing you.

Standard library only, no account, no internet. Run:

    python3 cod_money_check.py demo
    python3 cod_money_check.py check --orders orders.csv --statement bosta.csv --rates rates.json

Tested with Python 3.9 and newer.
"""

import argparse
import csv
import html
import io
import json
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Optional

__version__ = "0.1.0"


# ==============================================================================
# READING MESSY SPREADSHEETS
# ==============================================================================

_ARABIC_DIGITS = str.maketrans(
    "\u0660\u0661\u0662\u0663\u0664\u0665\u0666\u0667\u0668\u0669\u066b\u066c",
    "0123456789.,")
# Tashkeel, tatweel and Quranic marks are decoration in a header cell.
_DIACRITICS = re.compile(r"[\u0610-\u061A\u064B-\u065F\u0670\u06D6-\u06ED\u0640]")
_CURRENCY_WORDS = re.compile(r"(egp|le\b|l\.e\.?|\u062c\.?\s?\u0645\.?|\u062c\u0646\u064a\u0647)", re.I)


def norm_key(value):
    """Fold a header or status value so spelling differences still match.

    >>> norm_key("  Shipping_Fee ")
    'shipping fee'
    >>> norm_key("\u062d\u0627\u0644\u0629 \u0627\u0644\u0634\u062d\u0646\u0629")
    '\u062d\u0627\u0644\u0647 \u0627\u0644\u0634\u062d\u0646\u0647'
    """
    if value is None:
        return ""
    text = str(value).translate(_ARABIC_DIGITS)
    text = _DIACRITICS.sub("", text)
    for source, target in (("\u0623", "\u0627"), ("\u0625", "\u0627"), ("\u0622", "\u0627"),
                           ("\u0649", "\u064a"), ("\u0629", "\u0647")):
        text = text.replace(source, target)
    text = text.replace("_", " ").replace("-", " ").replace(".", " ")
    text = re.sub(r"\s+", " ", text)
    return text.strip().lower()


def to_number(value):
    """Read a money cell into a float, or None when the cell is empty.

    Handles '1,234.50', 'EGP 97', '\u0661\u0662\u0663\u0664', '(50)' for negatives and
    stray spaces. Returns None rather than guessing on unreadable input.
    """
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).translate(_ARABIC_DIGITS).strip()
    if not text:
        return None
    negative = text.startswith("(") and text.endswith(")")
    text = text.strip("()")
    text = _CURRENCY_WORDS.sub("", text)
    text = text.replace(",", "").replace("\u00a0", " ").replace(" ", "")
    text = re.sub(r"[^\d.\-]", "", text)
    if text in ("", "-", ".", "-."):
        return None
    try:
        number = float(text)
    except ValueError:
        return None
    return -number if negative else number


# Day-first is the Egyptian convention, so 05/03/2026 is 5 March, not 3 May.
_DATE_FORMATS = (
    "%Y-%m-%d", "%Y/%m/%d", "%d/%m/%Y", "%d-%m-%Y", "%d/%m/%y",
    "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%SZ",
    "%d %b %Y", "%d %B %Y", "%d-%b-%Y",
)


def to_date(value):
    """Parse a date cell, or return None. Time parts are dropped."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).translate(_ARABIC_DIGITS).strip()
    if not text:
        return None
    text = text.replace("\u00a0", " ")
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    # Last try: an ISO string with a timezone or fractional seconds.
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError:
        return None


def money(value, currency="EGP"):
    """Format an amount the way the report shows it: 1,234.50 EGP."""
    if value is None:
        return "-"
    return "{:,.2f} {}".format(value, currency)


# ==============================================================================
# THE RECORDS
# ==============================================================================

# Canonical order states. Everything a file says is folded into one of these.
DELIVERED = "delivered"
RTO = "rto"              # refused on the doorstep / returned to origin
RETURNED = "returned"    # customer took it, then sent it back
IN_TRANSIT = "in_transit"
CANCELLED = "cancelled"
UNKNOWN = "unknown"

# Orders in these states should appear on a courier statement.
SETTLED_STATES = (DELIVERED, RTO, RETURNED)


@dataclass
class Order:
    order_id: str = ""
    tracking: str = ""
    status: str = UNKNOWN
    status_raw: str = ""
    cod_amount: Optional[float] = None
    governorate: str = ""
    order_date: Optional[date] = None
    phone: str = ""
    product: str = ""
    courier: str = ""
    row_number: int = 0


@dataclass
class StatementLine:
    tracking: str = ""
    status: str = UNKNOWN
    status_raw: str = ""
    collected: Optional[float] = None
    shipping_fee: Optional[float] = None
    cod_fee: Optional[float] = None
    return_fee: Optional[float] = None
    net_transfer: Optional[float] = None
    payout_date: Optional[date] = None
    payout_ref: str = ""
    row_number: int = 0


@dataclass
class Finding:
    """One thing that is wrong, with the money attached to it."""
    reason: str
    tracking: str = ""
    order_id: str = ""
    expected: Optional[float] = None
    actual: Optional[float] = None
    difference: Optional[float] = None
    days: Optional[int] = None
    note: str = ""
    claimable: bool = True
    extra: dict = field(default_factory=dict)


# ==============================================================================
# GUESSING WHICH COLUMN IS WHICH
# ==============================================================================

# Header names for the store's order export.
ORDER_ALIASES = {
    "order_id": ["order id", "order number", "order no", "order code", "reference",
                 "\u0631\u0642\u0645 \u0627\u0644\u0637\u0644\u0628", "\u0631\u0642\u0645 \u0627\u0644\u0623\u0648\u0631\u062f\u0631",
                 "\u0631\u0642\u0645 \u0627\u0644\u0627\u0648\u0631\u062f\u0631", "\u0643\u0648\u062f \u0627\u0644\u0637\u0644\u0628",
                 "\u0631\u0642\u0645 \u0627\u0644\u0623\u0648\u0631\u062f\u0631"],
    "tracking": ["tracking number", "tracking no", "tracking", "awb", "waybill",
                 "shipment number", "air waybill",
                 "\u0631\u0642\u0645 \u0627\u0644\u0634\u062d\u0646\u0629", "\u0631\u0642\u0645 \u0627\u0644\u0628\u0648\u0644\u064a\u0635\u0629",
                 "\u0627\u0644\u0628\u0648\u0644\u064a\u0635\u0629", "\u0631\u0642\u0645 \u0627\u0644\u062a\u062a\u0628\u0639"],
    "status": ["order status", "status", "state", "shipment status",
               "\u062d\u0627\u0644\u0629 \u0627\u0644\u0637\u0644\u0628", "\u062d\u0627\u0644\u0629 \u0627\u0644\u0634\u062d\u0646\u0629",
               "\u0627\u0644\u062d\u0627\u0644\u0629", "\u062d\u0627\u0644\u0629 \u0627\u0644\u0627\u0648\u0631\u062f\u0631"],
    "cod_amount": ["cod amount", "cod", "order total", "total amount", "total",
                   "grand total", "\u0645\u0628\u0644\u063a \u0627\u0644\u062a\u062d\u0635\u064a\u0644", "\u0642\u064a\u0645\u0629 \u0627\u0644\u0637\u0644\u0628",
                   "\u0627\u0644\u0625\u062c\u0645\u0627\u0644\u064a", "\u0627\u0644\u0627\u062c\u0645\u0627\u0644\u064a", "\u0627\u0644\u0645\u0628\u0644\u063a",
                   "\u0625\u062c\u0645\u0627\u0644\u064a \u0627\u0644\u0637\u0644\u0628"],
    "governorate": ["governorate", "city", "province", "state/region", "shipping city",
                    "\u0627\u0644\u0645\u062d\u0627\u0641\u0638\u0629", "\u0627\u0644\u0645\u062f\u064a\u0646\u0629",
                    "\u0645\u062d\u0627\u0641\u0638\u0629 \u0627\u0644\u0634\u062d\u0646", "\u0627\u0644\u0645\u0646\u0637\u0642\u0629"],
    "order_date": ["order date", "date", "created at", "order created", "created",
                   "\u062a\u0627\u0631\u064a\u062e \u0627\u0644\u0637\u0644\u0628", "\u0627\u0644\u062a\u0627\u0631\u064a\u062e",
                   "\u062a\u0627\u0631\u064a\u062e \u0627\u0644\u0627\u0648\u0631\u062f\u0631"],
    "phone": ["customer phone", "phone", "mobile", "phone number", "customer mobile",
              "\u0631\u0642\u0645 \u0627\u0644\u0645\u0648\u0628\u0627\u064a\u0644", "\u0627\u0644\u0645\u0648\u0628\u0627\u064a\u0644",
              "\u0631\u0642\u0645 \u0627\u0644\u0647\u0627\u062a\u0641", "\u0627\u0644\u0647\u0627\u062a\u0641", "\u062a\u0644\u064a\u0641\u0648\u0646 \u0627\u0644\u0639\u0645\u064a\u0644"],
    "product": ["product", "product name", "item", "items", "sku",
                "\u0627\u0644\u0645\u0646\u062a\u062c", "\u0627\u0644\u0635\u0646\u0641", "\u0627\u0633\u0645 \u0627\u0644\u0645\u0646\u062a\u062c"],
    "courier": ["courier", "carrier", "shipping company", "shipping provider",
                "\u0634\u0631\u0643\u0629 \u0627\u0644\u0634\u062d\u0646", "\u0627\u0644\u0634\u0631\u0643\u0629"],
}

# Header names on the courier's settlement statement.
STATEMENT_ALIASES = {
    "tracking": ORDER_ALIASES["tracking"] + ["consignment", "consignment number"],
    "status": ORDER_ALIASES["status"] + ["delivery status", "collection status",
                                        "\u062d\u0627\u0644\u0629 \u0627\u0644\u062a\u062d\u0635\u064a\u0644"],
    "collected": ["collected amount", "cash collected", "collected", "amount collected",
                  "cod collected", "cash on delivery amount", "total collected",
                  "\u0627\u0644\u0645\u0628\u0644\u063a \u0627\u0644\u0645\u062d\u0635\u0644", "\u0627\u0644\u0645\u062d\u0635\u0644",
                  "\u0645\u0628\u0644\u063a \u0627\u0644\u062a\u062d\u0635\u064a\u0644", "\u0627\u0644\u062a\u062d\u0635\u064a\u0644",
                  "\u0627\u0644\u0645\u0628\u0644\u063a \u0627\u0644\u0645\u062a\u062d\u0635\u0644"],
    "shipping_fee": ["shipping fee", "delivery fee", "shipping cost", "delivery cost",
                     "shipping charges", "freight", "\u0631\u0633\u0648\u0645 \u0627\u0644\u0634\u062d\u0646",
                     "\u0633\u0639\u0631 \u0627\u0644\u0634\u062d\u0646", "\u0627\u0644\u0634\u062d\u0646",
                     "\u0645\u0635\u0627\u0631\u064a\u0641 \u0627\u0644\u0634\u062d\u0646", "\u0631\u0633\u0648\u0645 \u0627\u0644\u062a\u0648\u0635\u064a\u0644"],
    "cod_fee": ["cod fee", "collection fee", "cash collection fee", "cod charges",
                "\u0639\u0645\u0648\u0644\u0629 \u0627\u0644\u062a\u062d\u0635\u064a\u0644", "\u0631\u0633\u0648\u0645 \u0627\u0644\u062a\u062d\u0635\u064a\u0644",
                "\u0639\u0645\u0648\u0644\u0629 \u0627\u0644\u062f\u0641\u0639 \u0639\u0646\u062f \u0627\u0644\u0627\u0633\u062a\u0644\u0627\u0645"],
    "return_fee": ["return fee", "rto fee", "returns fee", "return charges", "rejection fee",
                   "\u0631\u0633\u0648\u0645 \u0627\u0644\u0625\u0631\u062c\u0627\u0639", "\u0631\u0633\u0648\u0645 \u0627\u0644\u0627\u0631\u062c\u0627\u0639",
                   "\u0631\u0633\u0648\u0645 \u0627\u0644\u0631\u0641\u0636", "\u0631\u0633\u0648\u0645 \u0627\u0644\u0645\u0631\u062a\u062c\u0639",
                   "\u0631\u0633\u0648\u0645 \u0627\u0644\u0631\u062c\u0648\u0639"],
    "net_transfer": ["net amount", "net", "net transfer", "transfer amount", "payout amount",
                     "\u0627\u0644\u0635\u0627\u0641\u064a", "\u0635\u0627\u0641\u064a \u0627\u0644\u062a\u062d\u0648\u064a\u0644",
                     "\u0627\u0644\u0645\u0628\u0644\u063a \u0627\u0644\u0645\u062d\u0648\u0644", "\u0627\u0644\u0645\u062d\u0648\u0644"],
    "payout_date": ["payout date", "transfer date", "settlement date", "cashout date",
                    "collected date", "delivery date", "\u062a\u0627\u0631\u064a\u062e \u0627\u0644\u062a\u062d\u0648\u064a\u0644",
                    "\u062a\u0627\u0631\u064a\u062e \u0627\u0644\u062a\u0633\u0648\u064a\u0629", "\u062a\u0627\u0631\u064a\u062e \u0627\u0644\u062a\u062d\u0635\u064a\u0644",
                    "\u062a\u0627\u0631\u064a\u062e \u0627\u0644\u062a\u0633\u0644\u064a\u0645"],
    "payout_ref": ["transfer reference", "payout reference", "reference", "transaction id",
                   "cashout id", "\u0631\u0642\u0645 \u0627\u0644\u062a\u062d\u0648\u064a\u0644",
                   "\u0645\u0631\u062c\u0639 \u0627\u0644\u062a\u062d\u0648\u064a\u0644"],
}

# Courier and store files often spell the same state in different words.
STATUS_ALIASES = [
    ("rto", ["returned to origin", "return to origin", "rto", "refused", "refused by customer",
             "rejected", "rejection", "\u0631\u0641\u0636 \u0627\u0644\u0627\u0633\u062a\u0644\u0627\u0645",
             "\u0645\u0631\u0641\u0648\u0636", "\u0645\u0631\u062a\u062c\u0639 \u0644\u0644\u0645\u0631\u0633\u0644",
             "\u0627\u0631\u062c\u0627\u0639 \u0644\u0644\u0645\u0631\u0633\u0644", "\u0631\u062c\u0648\u0639 \u0644\u0644\u0645\u0631\u0633\u0644",
             "\u0631\u0641\u0636", "\u062a\u0645 \u0627\u0644\u0631\u0641\u0636",
             "failed delivery", "delivery failed", "undelivered", "not delivered",
             "\u062a\u0639\u0630\u0631 \u0627\u0644\u062a\u0633\u0644\u064a\u0645", "\u0641\u0634\u0644 \u0627\u0644\u062a\u0633\u0644\u064a\u0645",
             "\u0644\u0645 \u064a\u062a\u0645 \u0627\u0644\u062a\u0633\u0644\u064a\u0645", "\u062a\u0645 \u0627\u0631\u062c\u0627\u0639 \u0627\u0644\u0634\u062d\u0646\u0629"]),
    ("returned", ["returned", "customer return", "return", "exchange & returned",
                  "\u0645\u0631\u062a\u062c\u0639", "\u0645\u0631\u062a\u062c\u0639 \u0645\u0646 \u0627\u0644\u0639\u0645\u064a\u0644",
                  "\u0627\u0633\u062a\u0631\u062c\u0627\u0639", "\u062a\u0645 \u0627\u0644\u0627\u0633\u062a\u0631\u062c\u0627\u0639"]),
    ("delivered", ["delivered", "delivery successful", "successfully delivered", "collected",
                   "\u062a\u0645 \u0627\u0644\u062a\u0633\u0644\u064a\u0645", "\u0645\u0633\u0644\u0645\u0629", "\u062a\u0633\u0644\u064a\u0645 \u0646\u0627\u062c\u062d",
                   "\u062a\u0645 \u0627\u0644\u062a\u062d\u0635\u064a\u0644", "\u062a\u0645 \u0627\u0644\u062a\u0648\u0635\u064a\u0644"]),
    ("cancelled", ["cancelled", "canceled", "cancel", "\u0645\u0644\u063a\u064a", "\u0645\u0644\u063a\u0649",
                   "\u062a\u0645 \u0627\u0644\u0627\u0644\u063a\u0627\u0621", "\u0627\u0644\u063a\u0627\u0621"]),
    ("in_transit", ["in transit", "out for delivery", "shipped", "picked up", "on hold",
                    "attempted", "\u062c\u0627\u0631\u064a \u0627\u0644\u062a\u0648\u0635\u064a\u0644",
                    "\u0642\u064a\u062f \u0627\u0644\u062a\u0648\u0635\u064a\u0644", "\u0641\u064a \u0627\u0644\u0637\u0631\u064a\u0642",
                    "\u0645\u0639 \u0627\u0644\u0645\u0646\u062f\u0648\u0628", "\u0642\u064a\u062f \u0627\u0644\u0634\u062d\u0646",
                    "\u062c\u0627\u0631\u064a \u0627\u0644\u0634\u062d\u0646", "\u062a\u0645 \u0627\u0644\u0627\u0633\u062a\u0644\u0627\u0645"]),
]


def detect_mapping(headers, aliases):
    """Return (mapping, unmatched_headers).

    mapping goes canonical field -> the header text found in the file.
    Exact matches win over partial ones, and longer aliases win over shorter,
    so "order date" is not mistaken for "date" on a statement that has both.
    """
    cleaned = {header: norm_key(header) for header in headers}
    pairs = []
    for field, names in aliases.items():
        for name in names:
            pairs.append((len(norm_key(name)), field, norm_key(name)))
    pairs.sort(key=lambda item: item[0], reverse=True)

    mapping = {}
    used = set()

    for _, field, alias in pairs:
        if field in mapping:
            continue
        for header, cleaned_header in cleaned.items():
            if header in used:
                continue
            if cleaned_header == alias:
                mapping[field] = header
                used.add(header)
                break

    for _, field, alias in pairs:
        if field in mapping or len(alias) < 4:
            continue
        for header, cleaned_header in cleaned.items():
            if header in used:
                continue
            if alias in cleaned_header:
                mapping[field] = header
                used.add(header)
                break

    unmatched = [header for header in headers if header not in used]
    return mapping, unmatched


def normalize_status(raw):
    """Fold any spelling of a shipment state into one canonical value."""
    key = norm_key(raw)
    if not key:
        return "unknown"
    for canonical, names in STATUS_ALIASES:
        for name in names:
            if key == norm_key(name):
                return canonical
    for canonical, names in STATUS_ALIASES:
        for name in names:
            if len(norm_key(name)) >= 4 and norm_key(name) in key:
                return canonical
    return "unknown"


# ==============================================================================
# READING THE TWO FILES
# ==============================================================================

class InputError(Exception):
    """The file cannot be used, with a message a seller can act on."""


# Egyptian CSV exports come out of Windows tools in either of these.
_ENCODINGS = ("utf-8-sig", "utf-8", "cp1256", "latin-1")


# A statement often opens with a title row ("كشف حساب من 1/11 إلى 30/11"), so the
# header is not always the first line. Look a little way down for the row that
# reads like column names.
_HEADER_SCAN_LINES = 12


def _header_keys():
    keys = set()
    for aliases in (ORDER_ALIASES, STATEMENT_ALIASES):
        for names in aliases.values():
            for name in names:
                keys.add(norm_key(name))
    return keys


_HEADER_KEYS = _header_keys()


def _find_header_line(lines, delimiter):
    """Return the index of the line that looks most like a header row."""
    best_index, best_score = 0, 0
    for index, line in enumerate(lines[:_HEADER_SCAN_LINES]):
        try:
            cells = next(csv.reader([line], delimiter=delimiter))
        except (csv.Error, StopIteration):
            continue
        score = 0
        for cell in cells:
            key = norm_key(cell)
            if not key:
                continue
            if key in _HEADER_KEYS or any(len(k) >= 4 and k in key for k in _HEADER_KEYS):
                score += 1
        if score > best_score:
            best_index, best_score = index, score
    return best_index if best_score >= 2 else 0


def read_table(path):
    """Read a CSV into (headers, rows). Falls back to ';' when ',' finds nothing."""
    path = Path(path)
    if not path.exists():
        raise InputError("File not found: {}".format(path))
    raw = path.read_bytes()
    text = None
    for encoding in _ENCODINGS:
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise InputError("Could not read {} as text".format(path.name))

    lines = text.splitlines()
    for delimiter in (",", ";", "\t"):
        start = _find_header_line(lines, delimiter)
        reader = csv.DictReader(io.StringIO("\n".join(lines[start:])), delimiter=delimiter)
        headers = [header.strip() for header in (reader.fieldnames or [])]
        if len(headers) < 2:
            continue
        rows = []
        for index, row in enumerate(reader, start=start + 2):
            cleaned = {}
            for key, value in row.items():
                if key is None:
                    continue
                cleaned[key.strip()] = (value or "").strip()
            if any(cleaned.values()):
                cleaned["__row__"] = index
                rows.append(cleaned)
        if rows:
            return headers, rows
    raise InputError("No rows found in {}".format(path.name))


def _pick(row, mapping, field, default=""):
    header = mapping.get(field)
    if not header:
        return default
    return row.get(header, default) or default


# Statements usually end with a totals row ("الإجمالي", "Total"). It is not a shipment.
_TOTAL_WORDS = ("اجمالي", "الاجمالي", "المجموع", "مجموع", "جملة", "الجملة",
                "total", "grand total", "subtotal", "sum")


def _is_total_row(row, mapping):
    """True when the row is a totals or summary line rather than a shipment."""
    for field in ("tracking", "order_id", "payout_ref"):
        header = mapping.get(field)
        if not header:
            continue
        key = norm_key(row.get(header, ""))
        if key and any(word in key for word in _TOTAL_WORDS):
            return True
    return False


def _is_blank_or_total(row, mapping):
    """Totals rows, and padding rows with no shipment and no money, are skipped."""
    if _is_total_row(row, mapping):
        return True
    if str(_pick(row, mapping, "tracking")).strip():
        return False
    collected = to_number(_pick(row, mapping, "collected", None))
    net = to_number(_pick(row, mapping, "net_transfer", None))
    return not collected and not net


def _merge_mapping(detected, override):
    merged = dict(detected)
    for field, header in (override or {}).items():
        merged[field] = header
    return merged


def load_orders(path, override=None, stats=None):
    """Return (orders, mapping, unmatched_headers).

    stats, when given a dict, gets "skipped": rows with no order and no tracking.
    """
    headers, rows = read_table(path)
    detected, unmatched = detect_mapping(headers, ORDER_ALIASES)
    mapping = _merge_mapping(detected, override)

    if "tracking" not in mapping and "order_id" not in mapping:
        raise InputError(
            "Could not find a tracking-number or order-number column in {}. "
            "Headers seen: {}. Point at the right column with --map.".format(
                Path(path).name, ", ".join(headers)))
    if "status" not in mapping:
        raise InputError(
            "Could not find a status column in {}. Headers seen: {}. "
            "Point at it with --map.".format(Path(path).name, ", ".join(headers)))

    orders = []
    skipped = 0
    for row in rows:
        if not str(_pick(row, mapping, "tracking")).strip() and \
                not str(_pick(row, mapping, "order_id")).strip():
            skipped += 1
            continue
        order = Order(
            order_id=str(_pick(row, mapping, "order_id")).strip(),
            tracking=str(_pick(row, mapping, "tracking")).strip(),
            status_raw=str(_pick(row, mapping, "status")),
            cod_amount=to_number(_pick(row, mapping, "cod_amount", None)),
            governorate=str(_pick(row, mapping, "governorate")).strip(),
            order_date=to_date(_pick(row, mapping, "order_date", None)),
            phone=str(_pick(row, mapping, "phone")).strip(),
            product=str(_pick(row, mapping, "product")).strip(),
            courier=str(_pick(row, mapping, "courier")).strip(),
            row_number=row.get("__row__", 0),
        )
        order.status = normalize_status(order.status_raw)
        if not order.tracking:
            order.tracking = order.order_id
        orders.append(order)
    if stats is not None:
        stats["skipped"] = skipped
    return orders, mapping, unmatched


def load_statement(path, override=None, stats=None):
    """Return (lines, mapping, unmatched_headers).

    stats, when given a dict, gets "skipped": totals rows and empty padding rows.
    """
    headers, rows = read_table(path)
    detected, unmatched = detect_mapping(headers, STATEMENT_ALIASES)
    mapping = _merge_mapping(detected, override)

    if "tracking" not in mapping:
        raise InputError(
            "Could not find a tracking-number column in {}. Headers seen: {}. "
            "Point at it with --map.".format(Path(path).name, ", ".join(headers)))
    if "collected" not in mapping and "net_transfer" not in mapping:
        raise InputError(
            "Could not find a collected-amount column in {}. Headers seen: {}. "
            "Point at it with --map.".format(Path(path).name, ", ".join(headers)))

    lines = []
    skipped = 0
    for row in rows:
        if _is_blank_or_total(row, mapping):
            skipped += 1
            continue
        line = StatementLine(
            tracking=str(_pick(row, mapping, "tracking")).strip(),
            status_raw=str(_pick(row, mapping, "status")),
            collected=to_number(_pick(row, mapping, "collected", None)),
            shipping_fee=to_number(_pick(row, mapping, "shipping_fee", None)),
            cod_fee=to_number(_pick(row, mapping, "cod_fee", None)),
            return_fee=to_number(_pick(row, mapping, "return_fee", None)),
            net_transfer=to_number(_pick(row, mapping, "net_transfer", None)),
            payout_date=to_date(_pick(row, mapping, "payout_date", None)),
            payout_ref=str(_pick(row, mapping, "payout_ref")).strip(),
            row_number=row.get("__row__", 0),
        )
        line.status = normalize_status(line.status_raw)
        lines.append(line)
    if stats is not None:
        stats["skipped"] = skipped
    return lines, mapping, unmatched


# ==============================================================================
# YOUR AGREED RATES
# ==============================================================================

class Rates:
    def __init__(self, data=None):
        data = data or {}
        self.currency = data.get("currency", "EGP")
        self.tolerance = float(data.get("tolerance_egp", 1.0))
        self.rto_fee = data.get("rto_fee")
        self.cod_fee_percent = data.get("cod_fee_percent")
        self.delivery_fee_default = data.get("delivery_fee_default")
        self.delivery_fee_by_governorate = data.get("delivery_fee_by_governorate", {}) or {}
        self.count_delivery_fee_on_refusal = bool(data.get("count_delivery_fee_on_refusal", False))

    @classmethod
    def from_file(cls, path):
        if not path:
            return cls({})
        path = Path(path)
        if not path.exists():
            raise FileNotFoundError(path)
        return cls(json.loads(path.read_text(encoding="utf-8")))

    def expected_shipping_fee(self, governorate):
        """The fee you agreed for this governorate, or the flat default."""
        if not self.delivery_fee_by_governorate:
            return self.delivery_fee_default
        wanted = norm_key(governorate)
        if wanted:
            for name, fee in self.delivery_fee_by_governorate.items():
                if norm_key(name) == wanted:
                    return float(fee)
            # "القاهرة الجديدة" should still match "القاهرة".
            for name, fee in self.delivery_fee_by_governorate.items():
                key = norm_key(name)
                if key and (key in wanted or wanted in key):
                    return float(fee)
        return self.delivery_fee_default

    def refusal_fee(self):
        return float(self.rto_fee) if self.rto_fee is not None else 0.0


# ==============================================================================
# THE SETTLEMENT CHECKS
# ==============================================================================

# Reason code -> (English label, Arabic label, does it mean money is owed to you)
REASONS = {
    "MISSING_FROM_STATEMENT": ("Delivered, but not on the statement", "اتسلم ومش موجود في كشف الشحن", True),
    "DELIVERED_NOT_PAID": ("Delivered, but no cash recorded", "اتسلم ومفيش مبلغ محصل", True),
    "SHORT_PAYMENT": ("Collected less than the order value", "المحصل أقل من قيمة الطلب", True),
    "FEE_ABOVE_RATE": ("Shipping fee above your agreed rate", "سعر الشحن أعلى من المتفق عليه", True),
    "COD_FEE_ABOVE_RATE": ("COD fee above your agreed rate", "عمولة التحصيل أعلى من المتفق عليه", True),
    "RETURN_FEE_ON_DELIVERED": ("Return fee on a delivered order", "رسوم إرجاع على أوردر اتسلم", True),
    "PAID_FOR_UNKNOWN_ORDER": ("Statement line with no matching order", "سطر في الكشف من غير أوردر عندك", False),
    "DUPLICATE_LINE": ("Same shipment appears more than once", "نفس الشحنة متكررة في الكشف", False),
}

CLAIM_REASONS = [code for code, info in REASONS.items() if info[2]]


def _days(start, end):
    if start is None or end is None:
        return None
    return (end - start).days


def run_checks(orders, lines, rates, today=None):
    """Return the list of findings, biggest money first."""
    today = today or date.today()
    tolerance = rates.tolerance
    findings = []

    by_tracking = {}
    for line in lines:
        if line.tracking:
            by_tracking.setdefault(line.tracking, []).append(line)

    order_by_tracking = {}
    for order in orders:
        if order.tracking:
            order_by_tracking.setdefault(order.tracking, order)

    # 1. The same shipment paid twice on the statement. Not money you are owed,
    #    but it hides what is really outstanding.
    for tracking, group in by_tracking.items():
        paid = [line for line in group if (line.collected or 0) > tolerance]
        if len(group) > 1 and len(paid) > 1:
            order = order_by_tracking.get(tracking)
            findings.append(Finding(
                reason="DUPLICATE_LINE",
                tracking=tracking,
                order_id=order.order_id if order else "",
                actual=sum(line.collected or 0 for line in paid),
                note="{} lines for this shipment, {} of them with cash".format(len(group), len(paid)),
                claimable=False,
            ))

    # 2. Walk the orders. Only orders that reached a final state should be
    #    on a statement at all.
    for order in orders:
        if order.status not in SETTLED_STATES:
            continue
        matching = by_tracking.get(order.tracking, [])

        if not matching:
            findings.append(Finding(
                reason="MISSING_FROM_STATEMENT",
                tracking=order.tracking,
                order_id=order.order_id,
                expected=order.cod_amount,
                actual=0.0,
                difference=order.cod_amount,
                days=_days(order.order_date, today),
                note="Not one line for this shipment on the statement",
                claimable=order.status == DELIVERED,
            ))
            continue

        collected = sum(line.collected or 0 for line in matching)
        return_fees = sum(line.return_fee or 0 for line in matching)
        payout_date = max((line.payout_date for line in matching if line.payout_date), default=None)

        if order.status == DELIVERED:
            if collected <= tolerance:
                findings.append(Finding(
                    reason="DELIVERED_NOT_PAID",
                    tracking=order.tracking,
                    order_id=order.order_id,
                    expected=order.cod_amount,
                    actual=collected,
                    difference=order.cod_amount,
                    days=_days(order.order_date, payout_date or today),
                    note="On the statement, but nothing was collected for it",
                ))
            elif order.cod_amount is not None and collected + tolerance < order.cod_amount:
                findings.append(Finding(
                    reason="SHORT_PAYMENT",
                    tracking=order.tracking,
                    order_id=order.order_id,
                    expected=order.cod_amount,
                    actual=collected,
                    difference=order.cod_amount - collected,
                    days=_days(order.order_date, payout_date or today),
                ))
            if return_fees > tolerance:
                findings.append(Finding(
                    reason="RETURN_FEE_ON_DELIVERED",
                    tracking=order.tracking,
                    order_id=order.order_id,
                    expected=0.0,
                    actual=return_fees,
                    difference=return_fees,
                    note="Your order says delivered; the statement charges a return",
                ))

        # 3. Fees. The agreed rate comes from your contract, not from the courier.
        expected_fee = rates.expected_shipping_fee(order.governorate)
        for line in matching:
            if expected_fee is not None and line.shipping_fee is not None:
                if line.shipping_fee > expected_fee + tolerance:
                    findings.append(Finding(
                        reason="FEE_ABOVE_RATE",
                        tracking=order.tracking,
                        order_id=order.order_id,
                        expected=expected_fee,
                        actual=line.shipping_fee,
                        difference=line.shipping_fee - expected_fee,
                        note="Agreed {}, charged {} ({})".format(
                            expected_fee, line.shipping_fee, order.governorate or "no governorate"),
                    ))
            if rates.cod_fee_percent and line.cod_fee is not None and (line.collected or 0) > 0:
                expected_cod_fee = (line.collected or 0) * float(rates.cod_fee_percent) / 100.0
                if line.cod_fee > expected_cod_fee + tolerance:
                    findings.append(Finding(
                        reason="COD_FEE_ABOVE_RATE",
                        tracking=order.tracking,
                        order_id=order.order_id,
                        expected=expected_cod_fee,
                        actual=line.cod_fee,
                        difference=line.cod_fee - expected_cod_fee,
                    ))

    # 4. Statement lines you cannot place. Usually a typo, sometimes another
    #    seller's shipment that landed on your account.
    for line in lines:
        if not line.tracking or line.tracking in order_by_tracking:
            continue
        findings.append(Finding(
            reason="PAID_FOR_UNKNOWN_ORDER",
            tracking=line.tracking,
            expected=None,
            actual=line.collected,
            difference=line.collected,
            note="Not in your order export",
            claimable=False,
        ))

    findings.sort(key=lambda finding: (finding.claimable, finding.difference or 0), reverse=True)
    return findings


def totals(findings):
    """Sum the money, split into what you can claim and what you should check."""
    claimable = sum(f.difference or 0 for f in findings if f.claimable)
    to_check = sum(f.difference or 0 for f in findings if not f.claimable)
    counts = {}
    for finding in findings:
        counts[finding.reason] = counts.get(finding.reason, 0) + 1
    return {"claimable": claimable, "to_check": to_check, "counts": counts, "total": len(findings)}


# ==============================================================================
# WHAT REFUSED ORDERS COST
# ==============================================================================

def analyze_losses(orders, rates):
    counts = Counter(order.status for order in orders)
    attempted = counts[DELIVERED] + counts[RTO] + counts[RETURNED]
    refused = counts[RTO]

    refusal_rate = (refused / attempted) if attempted else 0.0
    return_fee = rates.refusal_fee()
    rto_cost = refused * return_fee

    delivery_cost = 0.0
    if rates.count_delivery_fee_on_refusal:
        for order in orders:
            if order.status == RTO:
                delivery_cost += rates.expected_shipping_fee(order.governorate) or 0.0

    lost_revenue = sum(order.cod_amount or 0.0 for order in orders if order.status == RTO)

    by_governorate = defaultdict(lambda: {"orders": 0, "delivered": 0, "refused": 0, "returned": 0})
    for order in orders:
        key = order.governorate or "غير محدد"
        bucket = by_governorate[key]
        bucket["orders"] += 1
        if order.status == DELIVERED:
            bucket["delivered"] += 1
        elif order.status == RTO:
            bucket["refused"] += 1
        elif order.status == RETURNED:
            bucket["returned"] += 1

    governorates = []
    for name, bucket in by_governorate.items():
        tried = bucket["delivered"] + bucket["refused"] + bucket["returned"]
        governorates.append({
            "name": name,
            "orders": bucket["orders"],
            "delivered": bucket["delivered"],
            "refused": bucket["refused"],
            "returned": bucket["returned"],
            "refusal_rate": (bucket["refused"] / tried) if tried else 0.0,
            "cost": bucket["refused"] * return_fee,
        })
    governorates.sort(key=lambda row: (row["cost"], row["refused"]), reverse=True)

    refusals_by_phone = defaultdict(lambda: {"count": 0, "value": 0.0})
    for order in orders:
        if order.status == RTO and order.phone:
            entry = refusals_by_phone[order.phone]
            entry["count"] += 1
            entry["value"] += order.cod_amount or 0.0
    repeat_refusers = [
        {"phone": phone, "count": data["count"], "value": data["value"]}
        for phone, data in refusals_by_phone.items() if data["count"] > 1
    ]
    repeat_refusers.sort(key=lambda row: (row["count"], row["value"]), reverse=True)

    return {
        "orders": len(orders),
        "counts": dict(counts),
        "attempted": attempted,
        "refused": refused,
        "refusal_rate": refusal_rate,
        "return_fee_each": return_fee,
        "rto_cost": rto_cost,
        "delivery_cost": delivery_cost,
        "lost_revenue": lost_revenue,
        "total_failure_cost": rto_cost + delivery_cost,
        "governorates": governorates,
        "repeat_refusers": repeat_refusers,
    }


# ==============================================================================
# THE REPORT
# ==============================================================================

CSS = """
:root { --ink:#16181d; --muted:#6b7280; --line:#e5e7eb; --bg:#fbfaf7;
        --good:#0f766e; --bad:#b42318; --warn:#b45309; --card:#ffffff; }
* { box-sizing: border-box; }
body { margin:0; background:var(--bg); color:var(--ink);
       font:15px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",Tahoma,Arial,sans-serif; }
.wrap { max-width:1000px; margin:0 auto; padding:32px 20px 64px; }
header h1 { font-size:26px; margin:0 0 4px; letter-spacing:-0.2px; }
header p { margin:0; color:var(--muted); }
.cards { display:grid; grid-template-columns:repeat(auto-fit,minmax(190px,1fr));
         gap:12px; margin:24px 0 8px; }
.card { background:var(--card); border:1px solid var(--line); border-radius:12px; padding:14px 16px; }
.card .label { font-size:12px; color:var(--muted); text-transform:uppercase; letter-spacing:0.04em; }
.card .value { font-size:22px; font-weight:600; margin-top:6px; }
.card .ar { font-size:12px; color:var(--muted); margin-top:2px; direction:rtl; }
.value.bad { color:var(--bad); } .value.warn { color:var(--warn); } .value.good { color:var(--good); }
section { margin-top:34px; }
h2 { font-size:17px; margin:0 0 10px; }
h2 .ar { font-weight:400; color:var(--muted); font-size:14px; margin-left:6px; }
table { width:100%; border-collapse:collapse; background:var(--card);
        border:1px solid var(--line); border-radius:12px; overflow:hidden; }
th, td { text-align:left; padding:9px 11px; border-bottom:1px solid var(--line); vertical-align:top; }
th { font-size:12px; text-transform:uppercase; letter-spacing:0.04em; color:var(--muted);
     background:#f6f5f1; font-weight:600; }
tr:last-child td { border-bottom:none; }
td.num { text-align:right; font-variant-numeric:tabular-nums; white-space:nowrap; }
td.ar, td .ar { direction:rtl; unicode-bidi:plaintext; }
.claim { color:var(--bad); font-weight:600; }
.check { color:var(--warn); }
.tag { display:inline-block; font-size:12px; padding:2px 8px; border-radius:999px;
       background:#f1efe9; color:#4b5563; }
ul.limits { background:var(--card); border:1px solid var(--line); border-radius:12px;
            padding:14px 18px 14px 34px; margin:0; }
ul.limits li { margin:4px 0; }
footer { margin-top:36px; color:var(--muted); font-size:13px; }
@media print { body { background:#fff; } .card, table, ul.limits { break-inside:avoid; } }
"""

LIMITS = [
    "It only knows the two files you gave it. An order that is missing from your export cannot be found.",
    "A statement line with no order number is matched by tracking number only.",
    "Fees are compared with the rates in your rates file. If that file is empty, fee checks are skipped.",
    "It does not file a claim with the courier. The claim list is a CSV you send to your account manager.",
    "It is not accounting software and does not calculate tax.",
]


def _escape(value):
    return html.escape("" if value is None else str(value))


def _amount(value, currency):
    if value is None:
        return "-"
    return money(value, currency)


def write_claims_csv(findings, path, currency="EGP"):
    """The list you send to the courier: one row per claimable finding."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [finding for finding in findings if finding.claimable]
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["reason", "reason_ar", "order_id", "tracking", "expected",
                         "actual", "difference", "days_outstanding", "note"])
        for finding in rows:
            label, label_ar, _ = REASONS[finding.reason]
            writer.writerow([label, label_ar, finding.order_id, finding.tracking,
                             finding.expected, finding.actual, finding.difference,
                             finding.days if finding.days is not None else "", finding.note])
    return path


def _findings_table(findings, currency):
    if not findings:
        return '<p class="tag">Nothing found. Every delivered order on the statement was paid in full.</p>'
    parts = ['<table><thead><tr><th>What is wrong</th><th>Order</th><th>Tracking</th>'
             '<th>Should be</th><th>Statement says</th><th>Difference</th>'
             '<th>Days</th><th>Note</th></tr></thead><tbody>']
    for finding in findings:
        label, label_ar, claimable = REASONS[finding.reason]
        parts.append(
            '<tr>'
            '<td><span class="tag">{}</span><div class="ar">{}</div></td>'
            '<td>{}</td><td dir="ltr">{}</td>'
            '<td class="num">{}</td><td class="num">{}</td>'
            '<td class="num {}">{}</td>'
            '<td class="num">{}</td>'
            '<td dir="auto">{}</td>'
            '</tr>'.format(
                _escape(label), _escape(label_ar),
                _escape(finding.order_id), _escape(finding.tracking),
                _amount(finding.expected, currency), _amount(finding.actual, currency),
                "claim" if claimable else "check",
                _amount(finding.difference, currency),
                "" if finding.days is None else finding.days,
                _escape(finding.note),
            ))
    parts.append("</tbody></table>")
    return "".join(parts)


def _governorate_table(rows, currency):
    if not rows:
        return ""
    parts = ['<table><thead><tr><th>Governorate</th><th>Orders</th><th>Delivered</th>'
             '<th>Refused</th><th>Returned</th><th>Refusal rate</th><th>Return fees paid</th>'
             '</tr></thead><tbody>']
    for row in rows:
        parts.append(
            '<tr><td class="ar">{}</td><td class="num">{}</td><td class="num">{}</td>'
            '<td class="num">{}</td><td class="num">{}</td><td class="num">{:.0%}</td>'
            '<td class="num">{}</td></tr>'.format(
                _escape(row["name"]), row["orders"], row["delivered"], row["refused"],
                row["returned"], row["refusal_rate"], _amount(row["cost"], currency)))
    parts.append("</tbody></table>")
    return "".join(parts)


def _refuser_table(rows, currency):
    if not rows:
        return ""
    parts = ['<table><thead><tr><th>Phone</th><th>Refused orders</th>'
             '<th>Order value refused</th></tr></thead><tbody>']
    for row in rows:
        parts.append('<tr><td dir="ltr">{}</td><td class="num">{}</td>'
                     '<td class="num">{}</td></tr>'.format(
                         _escape(row["phone"]), row["count"], _amount(row["value"], currency)))
    parts.append("</tbody></table>")
    return "".join(parts)


def render_html(summary, findings, losses, rates, meta):
    """One self-contained page: no fonts, no scripts, opens offline."""
    currency = rates.currency
    claimable = summary["claimable"]
    checkable = summary["to_check"]
    loss_cost = losses["total_failure_cost"] if losses else 0.0
    refusal_rate = losses["refusal_rate"] if losses else 0.0

    governorate_html = _governorate_table(losses["governorates"] if losses else [], currency)
    refuser_html = _refuser_table(losses["repeat_refusers"] if losses else [], currency)

    return """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>COD money check - {date}</title><style>{css}</style></head>
<body><div class="wrap">
<header>
  <h1>COD money check</h1>
  <p>Where the cash on delivery went &middot; فلوس الدفع عند الاستلام راحت فين</p>
  <p style="margin-top:8px">Statement: {statement} &middot; Orders: {orders} &middot; Generated {date}</p>
</header>

<div class="cards">
  <div class="card"><div class="label">Money to claim</div>
    <div class="value bad">{claimable}</div><div class="ar">فلوس المفروض تطالب بيها</div></div>
  <div class="card"><div class="label">Needs a look</div>
    <div class="value warn">{checkable}</div><div class="ar">سطور محتاجة مراجعة</div></div>
  <div class="card"><div class="label">Refused orders cost</div>
    <div class="value">{loss_cost}</div><div class="ar">تكلفة الطلبات المرفوضة</div></div>
  <div class="card"><div class="label">Refusal rate</div>
    <div class="value">{refusal_rate:.0%}</div><div class="ar">نسبة الرفض</div></div>
</div>

<section>
  <h2>What is wrong, order by order<span class="ar">إيه الغلط، أوردر أوردر</span></h2>
  {findings_table}
</section>

{governorate_section}
{refuser_section}

<section>
  <h2>What this report does not do<span class="ar">اللي التقرير مش بيعمله</span></h2>
  <ul class="limits">{limits}</ul>
</section>

<footer>Made with cod-money-check. Amounts in {currency}, before tax unless your files say otherwise.</footer>
</div></body></html>""".format(
        date=meta.get("date", date.today().isoformat()),
        css=CSS,
        statement=_escape(meta.get("statement", "-")),
        orders=_escape(meta.get("orders", "-")),
        claimable=_amount(claimable, currency),
        checkable=_amount(checkable, currency),
        loss_cost=_amount(loss_cost, currency),
        refusal_rate=refusal_rate,
        findings_table=_findings_table(findings, currency),
        governorate_section=(
            '<section><h2>Refusals by governorate<span class="ar">الرفض حسب المحافظة</span></h2>'
            + governorate_html + "</section>") if governorate_html else "",
        refuser_section=(
            '<section><h2>Customers who refused more than once'
            '<span class="ar">عملاء رفضوا أكتر من مرة</span></h2>' + refuser_html + "</section>")
        if refuser_html else "",
        limits="".join("<li>{}</li>".format(_escape(item)) for item in LIMITS),
        currency=currency,
    )


def write_html(path, content):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def print_summary(summary, findings, losses, rates, out_dir):
    """The short version, for the terminal."""
    currency = rates.currency
    print("")
    print("  COD money check")
    print("  " + "-" * 46)
    print("  Money to claim        {:>14}".format(money(summary["claimable"], currency)))
    print("  Needs a look          {:>14}".format(money(summary["to_check"], currency)))
    if losses:
        print("  Refused orders        {:>14}".format("{:.0f} of {} ({:.0%})".format(
            losses["refused"], losses["attempted"], losses["refusal_rate"])))
        print("  Cost of refusals      {:>14}".format(money(losses["total_failure_cost"], currency)))
    print("  " + "-" * 46)
    if findings:
        print("  Found {} problems:".format(len(findings)))
        for reason, count in sorted(summary["counts"].items(), key=lambda item: -item[1]):
            label = REASONS[reason][0]
            print("    {:<42} x{}".format(label, count))
    else:
        print("  Nothing wrong found.")
    print("")
    print("  Report: {}".format(out_dir))
    print("")


# ==============================================================================
# COMMAND LINE
# ==============================================================================

HERE = Path(__file__).resolve().parent


def _load_map(path):
    if not path:
        return {}
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return {"orders": data.get("orders", {}), "statement": data.get("statement", {})}


def _parse_today(value):
    if not value:
        return date.today()
    return date.fromisoformat(value)


def cmd_check(args):
    overrides = _load_map(args.map)
    load_stats = {}
    try:
        orders, order_map, order_unmatched = load_orders(
            args.orders, overrides.get("orders"), stats=load_stats.setdefault("orders", {}))
        lines = []
        statement_map = {}
        statement_unmatched = []
        if args.statement:
            lines, statement_map, statement_unmatched = load_statement(
                args.statement, overrides.get("statement"),
                stats=load_stats.setdefault("statement", {}))
        rates = Rates.from_file(args.rates) if args.rates else Rates({})
    except InputError as error:
        print("Error: {}".format(error), file=sys.stderr)
        return 2

    today = _parse_today(args.today)
    findings = run_checks(orders, lines, rates, today=today) if lines else []
    summary = totals(findings)
    loss_numbers = analyze_losses(orders, rates)

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    if args.statement:
        write_claims_csv(findings, out_dir / "claims.csv", rates.currency)

    html = render_html(
        summary, findings, loss_numbers, rates,
        meta={
            "date": today.isoformat(),
            "statement": Path(args.statement).name if args.statement else "not given",
            "orders": Path(args.orders).name,
        })
    write_html(out_dir / "report.html", html)
    print_summary(summary, findings, loss_numbers, rates, out_dir)

    if order_unmatched:
        print("  Columns ignored in the order file: {}".format(", ".join(order_unmatched)))
    if statement_unmatched:
        print("  Columns ignored in the statement: {}".format(", ".join(statement_unmatched)))
    for label, key in (("order file", "orders"), ("statement", "statement")):
        skipped = load_stats.get(key, {}).get("skipped", 0)
        if skipped:
            print("  Skipped {} totals or empty row(s) in the {}.".format(skipped, label))

    if args.verbose:
        print("  Order columns used:     {}".format(order_map))
        if statement_map:
            print("  Statement columns used: {}".format(statement_map))

    return 1 if findings else 0


def cmd_inspect(args):
    try:
        headers, rows = read_table(args.file)
    except InputError as error:
        print("Error: {}".format(error), file=sys.stderr)
        return 2
    aliases = ORDER_ALIASES if args.kind == "orders" else STATEMENT_ALIASES
    mapping, unmatched = detect_mapping(headers, aliases)
    print("File: {} ({} rows)".format(args.file, len(rows)))
    print("Read as: {}".format(args.kind))
    print("")
    for field in sorted(aliases):
        print("  {:<16} {}".format(field, mapping.get(field, "-- not found --")))
    if unmatched:
        print("")
        print("  Ignored columns: {}".format(", ".join(unmatched)))
    print("")
    print("If a column is wrong, write a map file and pass --map:")
    print(json.dumps({args.kind: {field: header for field, header in mapping.items()}}, ensure_ascii=False, indent=2))
    return 0


def cmd_demo(args):
    samples = HERE / "samples"
    args.orders = str(HERE / "sample_orders.csv")
    args.statement = str(HERE / "sample_statement.csv")
    args.rates = str(HERE / "sample_rates.json")
    args.map = None
    args.today = args.today or "2026-12-07"
    args.verbose = False
    print("Running on the sample files that ship with the tool.")
    return cmd_check(args)


def build_parser():
    parser = argparse.ArgumentParser(
        prog="cod_money_check.py",
        description="Find the cash on delivery an Egyptian online store is losing.")
    sub = parser.add_subparsers(dest="command")

    check = sub.add_parser("check", help="check a courier statement against your orders")
    check.add_argument("--orders", required=True, help="your store's order export (CSV)")
    check.add_argument("--statement", help="the courier's settlement statement (CSV)")
    check.add_argument("--rates", help="your agreed rates (JSON)")
    check.add_argument("--map", help="JSON file that pins column names")
    check.add_argument("--out", default="report", help="folder for the report (default: report)")
    check.add_argument("--today", help="treat this date as today (YYYY-MM-DD)")
    check.add_argument("--verbose", action="store_true", help="show which columns were used")
    check.set_defaults(func=cmd_check)

    inspect = sub.add_parser("inspect", help="show how a file's columns were read")
    inspect.add_argument("--file", required=True)
    inspect.add_argument("--kind", choices=["orders", "statement"], default="statement")
    inspect.set_defaults(func=cmd_inspect)

    demo = sub.add_parser("demo", help="run on the bundled sample files")
    demo.add_argument("--out", default="demo-report")
    demo.add_argument("--today", help="treat this date as today (YYYY-MM-DD)")
    demo.set_defaults(func=cmd_demo)

    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 0
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
