# app/session.py
"""The live studio sessions, in memory only: a restart starts clean, because the poster
file is the archive. Values are copied in and out, so editing what `get` returned
changes nothing until it goes back through `update`."""
from __future__ import annotations

import copy
import threading
import uuid
from typing import Any, TypedDict, Unpack

from app.ingest import Track
from app.spec import CompositionSpec


class SessionFields(TypedDict, total=False):
    spec: CompositionSpec | None        # stamped by a clean proof; None means proof again
    sources: list[dict[str, Any]]       # the source files' hashes, for the manifest
    edition: int
    lineage: list[dict[str, Any]]
    order_dir: str                      # set when an order was opened in the studio
    order_view: CompositionSpec         # what the photo panel measures before a proof
    order_photo: dict[str, Any]         # the photo fields every proof of the order paints


class NewSession(SessionFields):
    region_id: str
    tracks: list[Track]
    hotspots: list[dict[str, Any]]


class SessionPatch(SessionFields, total=False):
    region_id: str
    tracks: list[Track]
    hotspots: list[dict[str, Any]]


_sessions: dict[str, NewSession] = {}
_lock = threading.Lock()


def create(data: NewSession) -> str:
    sid = uuid.uuid4().hex
    with _lock:
        _sessions[sid] = copy.deepcopy(data)
    return sid


def has(sid: str | None) -> bool:
    return sid in _sessions


def get(sid: str) -> NewSession:
    """A copy of the session. KeyError when there is none."""
    with _lock:
        return copy.deepcopy(_sessions[sid])


def update(sid: str, **changes: Unpack[SessionPatch]) -> None:
    with _lock:
        _sessions[sid].update(copy.deepcopy(changes))


def ids() -> list[str]:
    with _lock:
        return list(_sessions)
