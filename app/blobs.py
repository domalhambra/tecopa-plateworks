# app/blobs.py
"""Rendered files on disk, under keys such as "<session>/<name>.png", and the one rule
that evicts old files: finals here, and uploaded photos in app.main."""
from __future__ import annotations

import logging
import shutil
import threading
import time
from collections.abc import Callable
from pathlib import Path

log = logging.getLogger("tecopa.blobs")
_evicting = threading.Lock()


def evict(root: Path, ttl_seconds: float, keep: Callable[[str], bool] = lambda _: False) -> int:
    """Delete each folder of files whose newest file is older than the TTL (0: none).
    `keep` spares everything under a top-level folder, by its name."""
    if not ttl_seconds or not root.is_dir():
        return 0
    cutoff, removed = time.time() - ttl_seconds, 0
    with _evicting:
        for folder in [d for d in root.rglob("*") if d.is_dir()]:
            inside = list(folder.iterdir())
            newest = max((p.stat().st_mtime for p in inside), default=folder.stat().st_mtime)
            if (newest < cutoff and not any(p.is_dir() for p in inside)
                    and not keep(folder.relative_to(root).parts[0])):
                shutil.rmtree(folder, ignore_errors=True)
                removed += 1
    if removed:
        log.info("event=blobs.sweep root=%s removed=%d ttl_s=%s", root.name, removed, ttl_seconds)
    return removed


class LocalBlobs:
    def __init__(self, root: str = "blobs", ttl_seconds: float = 0) -> None:
        self.root = Path(root).resolve()
        self.ttl_seconds = ttl_seconds
        self.root.mkdir(parents=True, exist_ok=True)

    def path(self, key: str) -> str:
        path = (self.root / key).resolve()
        if not path.is_relative_to(self.root):
            raise ValueError("blob key escapes store root")
        return str(path)

    def put(self, key: str, data: bytes) -> str:
        evict(self.root, self.ttl_seconds)
        path = Path(self.path(key))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return str(path)

    def exists(self, key: str) -> bool:
        return Path(self.path(key)).exists()
