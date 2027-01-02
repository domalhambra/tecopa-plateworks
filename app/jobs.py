# app/jobs.py
"""Slow work off the request thread. A job is exactly one of four states, and each state
holds only what is true in it: a `Done` has a result, a `Failed` has an error."""
from __future__ import annotations

import logging
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

log = logging.getLogger("tecopa.jobs")


@dataclass(frozen=True, slots=True)
class Queued:
    created: float
    state: Literal["queued"] = "queued"


@dataclass(frozen=True, slots=True)
class Running:
    created: float
    started: float
    state: Literal["running"] = "running"


@dataclass(frozen=True, slots=True)
class Done[T]:
    created: float
    started: float
    finished: float
    result: T
    state: Literal["done"] = "done"


@dataclass(frozen=True, slots=True)
class Failed:
    created: float
    started: float
    finished: float
    error: str
    state: Literal["error"] = "error"


type Job[T] = Queued | Running | Done[T] | Failed


class ThreadJobQueue[T]:
    """At most `max_concurrency` jobs run at once; the rest wait as `Queued`. A finished
    job is forgotten `ttl_seconds` after it ends (0 keeps it)."""

    def __init__(self, ttl_seconds: float = 0, max_concurrency: int = 1) -> None:
        self.ttl_seconds = ttl_seconds
        self.max_concurrency = max(1, max_concurrency)
        self._slots = threading.Semaphore(self.max_concurrency)
        self._lock = threading.Lock()
        self._jobs: dict[str, Job[T]] = {}
        self._progress: dict[str, str] = {}

    def submit(self, fn: Callable[..., T], *args: Any, **kwargs: Any) -> str:
        jid, created = uuid.uuid4().hex, time.time()
        with self._lock:
            self._forget_expired()
            self._jobs[jid] = Queued(created)
        log.info("event=job.submit jid=%s", jid)
        threading.Thread(target=self._run, args=(jid, created, lambda: fn(*args, **kwargs)),
                         daemon=True).start()
        return jid

    def _run(self, jid: str, created: float, work: Callable[[], T]) -> None:
        with self._slots:
            started = time.time()
            self._set(jid, Running(created, started))
            try:
                result = work()
            except Exception as ex:         # a failed job is a state, not a crash
                log.exception("event=job.error jid=%s", jid)
                self._set(jid, Failed(created, started, time.time(), f"{type(ex).__name__}: {ex}"))
                return
            self._set(jid, Done(created, started, time.time(), result))
            log.info("event=job.done jid=%s ms=%d", jid, (time.time() - started) * 1000)

    def _set(self, jid: str, job: Job[T]) -> None:
        with self._lock:
            self._jobs[jid] = job

    def _forget_expired(self) -> None:
        if not self.ttl_seconds:
            return
        cutoff = time.time() - self.ttl_seconds
        for jid, job in list(self._jobs.items()):
            if isinstance(job, Done | Failed) and job.finished < cutoff:
                del self._jobs[jid]
                self._progress.pop(jid, None)

    def set_progress(self, jid: str, text: str) -> None:
        with self._lock:
            if jid in self._jobs:
                self._progress[jid] = text

    def progress(self, jid: str) -> str | None:
        return self._progress.get(jid)

    def status(self, jid: str) -> Job[T]:
        """The job now. KeyError when it is unknown or forgotten."""
        with self._lock:
            return self._jobs[jid]

    def snapshot(self) -> list[dict[str, Any]]:
        """Every job, newest first, without its result: that can be any object."""
        with self._lock:
            jobs = sorted(self._jobs.items(), key=lambda row: row[1].created, reverse=True)
            return [{"jid": jid, "state": job.state, "created": job.created,
                     "started": getattr(job, "started", None),
                     "finished": getattr(job, "finished", None),
                     "error": getattr(job, "error", None),
                     "progress": self._progress.get(jid)} for jid, job in jobs]
