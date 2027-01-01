# app/orderemail.py
"""The preview email draft (`out/preview/email.txt`): one Payment Link for each offered
size and the digital poster, each ending with `?client_reference_id=<order number>`.
Nothing sends it."""
from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from typing import Any

from app.order import Order
from app.sizes import DIGITAL

FILE = "email.txt"
SUBJECT = "Your Tecopa Plateworks poster, order {number}"
WASH_PARAGRAPH = (
    "The page for each size shows your map twice, side by side: as it is, and with your "
    "pins and the ground they can see. Ground out of their sight is toned down. It's line "
    "of sight over bare ground, so it ignores trees and buildings. Reply and tell me which "
    "one you'd like.")
WASH_PHOTOS_TOO = (
    "Your photos count as pins too. They only get their places when the proof is made, so "
    "it can show more ground in sight than these pages do.")
WASH_PHOTOS_PROOF = (
    "Your photos mark places on the map, and the proof will tone down the ground that "
    "can't be seen from them. It's line of sight over bare ground, so it ignores trees and "
    "buildings. If you'd rather have the plain map, just say so.")

_COLS = {
    (False, False): ("price", "link"), (True, False): ("next_price", "next_link"),
    (False, True): ("price", "member_link"), (True, True): ("next_price", "member_next_link"),
}
_CLOSING = (
    "Once you've paid, I make the full proof of your poster and send it to you. You can ask "
    "for a full refund any time until you approve the proof. Nothing prints before you "
    "approve it, and one round of changes is free.",
    "The links ship to US addresses. If you're outside the US, reply and I'll send you an "
    "invoice instead.",
    "Thanks,\nDom\nTecopa Plateworks",
)


def _needed(entries: Sequence[Mapping[str, Any]]) -> list[str]:
    return [str(e["key"]) for e in entries if e["offered"]] + [DIGITAL]


def missing(order: Order, entries: Sequence[Mapping[str, Any]],
            rows: Mapping[str, Mapping[str, str]]) -> list[str]:
    """What config/sizes.toml lacks for this order's email, as '<name> (<field>)'."""
    out: list[str] = []
    for key in _needed(entries):
        row = rows.get(key)
        if row is None:
            out.append("the digital poster (no row)" if key == DIGITAL else f"{key} (no row)")
            continue
        price_f, link_f = _COLS[order.returning, order.member and key != DIGITAL]
        req = (price_f, link_f) if key == DIGITAL or order.member else (price_f, "shipping", link_f)
        out += [f"{row['name']} ({f})" for f in req if not row[f]]
    return out


def email_text(order: Order, entries: Sequence[Mapping[str, Any]],
               rows: Mapping[str, Mapping[str, str]]) -> str:
    """The email draft. Callers check `missing` first."""
    first = order.client.split()[0] if order.client.split() else ""
    has_wash = any(e["offered"] and e.get("wash_image") for e in entries)
    has_photos = bool(order.viewshed > 0 and order.photo_files())
    has_set = any(e["offered"] and int(e.get("panels", 1)) > 1 for e in entries)

    def size_line(key: str) -> str:
        row = rows[key]
        price_f, link_f = _COLS[order.returning, order.member and key != DIGITAL]
        detail = (", nothing to ship" if key == DIGITAL else
                  ", shipping included" if order.member else f" plus {row['shipping']} shipping")
        url = f"{row[link_f]}?client_reference_id={order.order_number}"
        return f"- {row['name']}, {row[price_f]}{detail}: {url}"

    # One paragraph per line: HEY wraps paragraphs itself.
    extra = [p for cond, p in (
        (has_wash, WASH_PARAGRAPH),
        (has_wash and has_photos, WASH_PHOTOS_TOO),
        (not has_wash and has_photos, WASH_PHOTOS_PROOF),
        (order.returning, "Good to see your tracks again. Since this isn't your first "
                          "poster, these are the next-year prices."),
        (order.member, "As a member at plateworks.org, your shipping is on me: the print "
                       "links below have none."),
    ) if cond]
    set_note = [("A set is shown with a 2 in gap between the panels. It can also hang with no "
                 "gap, or with a 4 in gap. Reply and tell me which you'd like.")] * has_set
    paragraphs = [
        f"{f'To: {order.email}'.rstrip()}\nSubject: {SUBJECT.format(number=order.order_number)}",
        f"Hi {first}," if first else "Hi,",
        "Here's your map at each size it suits. The PDF attached shows them all on one wall "
        "first, so you can see how big each one is, then a page for each size.",
        *extra, "When you've picked one, pay with its link:",
        "\n".join(size_line(k) for k in _needed(entries)), *set_note, *_CLOSING,
    ]
    return "\n\n".join(paragraphs) + "\n"


def write(order: Order, entries: Sequence[Mapping[str, Any]],
          rows: Mapping[str, Mapping[str, str]], out_dir: str) -> dict[str, Any]:
    """Write out_dir/email.txt, or remove an old one when this order can have none."""
    path = os.path.join(out_dir, FILE)
    why = ("" if order.order_number else
           "order.toml has no order_number: an order made before the intake. "
           "A link must name its order.")
    lacking = [] if why else missing(order, entries, rows)
    if why or lacking:
        if os.path.lexists(path):
            os.remove(path)
        return {"path": None, "missing": lacking, "why": why}
    os.makedirs(out_dir, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(email_text(order, entries, rows))
    os.replace(tmp, path)
    return {"path": path, "missing": [], "why": ""}


def report_line(result: Mapping[str, Any], *, member: bool = False) -> str:
    if result["path"]:
        tail = (", with the member links (no shipping). Check Stripe for an active Plateworks "
                "Member subscription on the client's email before it goes out." if member else "")
        return f"Email: {result['path']}{tail}"
    why = result["why"] or ("config/sizes.toml has no "
                            + ", ".join(result["missing"]) + " for this order.")
    return f"Email: not written. {why}"
