# app/sizes.py
"""The names, prices, shipping and Payment Links of the sizes, read strictly from
config/sizes.toml before a preview builds anything."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Literal

from app.order import SIZE_KEYS, OrderError
from app.tables import load_table, require

NO_PRICE, DIGITAL, _FILE = "Price on request", "digital", "config/sizes.toml"
RowKey = Literal["11x17", "17x22", "two", "three", "digital"]
ROW_KEYS = SIZE_KEYS + (DIGITAL,)
TEXT_FIELDS = ("name", "price", "next_price", "shipping")
LINK_FIELDS = ("link", "next_link", "member_link", "member_next_link")
MEMBER_FIELDS = ("member_link", "member_next_link")
NAME_MAX_CHARS, PRICE_MAX_CHARS = 40, 24
_LIMITS = {"name": NAME_MAX_CHARS, "price": PRICE_MAX_CHARS,
           "next_price": PRICE_MAX_CHARS, "shipping": PRICE_MAX_CHARS}
PAYMENT_LINK = re.compile(r"https://buy\.stripe\.com/[A-Za-z0-9_]{1,64}")


@dataclass(frozen=True, slots=True)
class SizeRow:
    key: RowKey
    name: str = ""
    price: str = ""
    next_price: str = ""
    shipping: str = ""
    link: object = ""
    next_link: object = ""
    member_link: object = ""
    member_next_link: object = ""


def default_path() -> str:
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "config", "sizes.toml")


def _clean_row(r: SizeRow) -> dict[str, str]:
    require(not (r.key == DIGITAL and r.shipping),
            f'{_FILE}: size "{r.key}" ships nothing, so it has no shipping field', OrderError)
    require(not (r.key == DIGITAL and (r.member_link or r.member_next_link)),
            f'{_FILE}: size "{r.key}" ships nothing, so it has no member links', OrderError)
    out = {f: " ".join(getattr(r, f).split()) for f in TEXT_FIELDS}
    for f, text in out.items():
        require(len(text) <= _LIMITS[f], f'{_FILE}: size "{r.key}": {f} has {len(text)} '
                f"characters, and the page holds at most {_LIMITS[f]}", OrderError)
    require(out["name"], f"{_FILE}: {r.key!r} needs a name", OrderError)
    for f in LINK_FIELDS:
        val = getattr(r, f)
        ok = val == "" or (isinstance(val, str) and bool(PAYMENT_LINK.fullmatch(val)))
        shown = repr(val) if isinstance(val, str) else val
        require(ok, f'{_FILE}: size "{r.key}": {f} must be a Payment Link, '
                f"https://buy.stripe.com/ and its id, not {shown}", OrderError)
        out[f] = str(val)
    return out


def table(path: str | os.PathLike[str] | None = None) -> dict[str, dict[str, str]]:
    """{key: {name, price, next_price, shipping, links}} in menu order, then `digital`."""
    rows = {r.key: _clean_row(r) for r in load_table(
        path or default_path(), "size", SizeRow, OrderError)}
    missing = [k for k in SIZE_KEYS if k not in rows]
    require(not missing, f"{_FILE} has no row for {', '.join(missing)}", OrderError)
    return {k: rows[k] for k in ROW_KEYS if k in rows}


def load(path: str | os.PathLike[str] | None = None, *,
         returning: bool = False) -> dict[str, dict[str, str]]:
    """{key: {"name", "price"}} of the four sheet sizes in menu order."""
    rows, field = table(path), "next_price" if returning else "price"
    return {k: {"name": rows[k]["name"], "price": rows[k][field] or NO_PRICE} for k in SIZE_KEYS}
