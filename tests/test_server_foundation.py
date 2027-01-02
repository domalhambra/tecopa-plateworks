# tests/test_server_foundation.py
"""Sessions, blobs, the job queue and the spec's JSON: no DEM, so a fresh clone runs them."""
import os
import threading
import time

import numpy as np
import pytest

from app import blobs, jobs, serialize, session
from app.ingest import Track
from app.spec import CompositionSpec

CAMP = {"x": 2500.0, "y": 4000.0, "weight": 3, "label": "Camp"}
LONG_AGO = time.time() - 100_000


def _spec(**over):
    return CompositionSpec(region_id="lassen_ca", crs="EPSG:32610",
                           crop=(1000.0, 2000.0, 4000.0, 6000.0), print_w_in=9, print_h_in=12,
                           native_resolution_m=10, hotspots=[dict(CAMP)], title_text="LASSEN",
                           tracks=[np.array([[1100.0, 2100.0], [3900.0, 5900.0]])], **over)


def _session():
    return {"region_id": "lassen_ca", "hotspots": [dict(CAMP)], "spec": _spec(),
            "tracks": [Track("t-0", np.array([[1100.0, 2100.0], [3900.0, 5900.0]]), "2024-06-01")]}


def _finished(q, jid, seconds=5.0):
    """The job once it has ended, or as it stands after `seconds`."""
    deadline = time.time() + seconds
    while not isinstance(q.status(jid), jobs.Done | jobs.Failed) and time.time() < deadline:
        time.sleep(0.01)
    return q.status(jid)


# ---- the spec as JSON ----

def test_the_spec_round_trips_and_an_unknown_field_is_dropped():
    # invariant 7: a file from an older build holds a field that is gone, and still opens
    d = serialize.spec_to_json(_spec(track_days=["2024-06-01"]))
    back = serialize.spec_from_json({**d, "track_color": [1, 2, 3]})
    assert back.crop == (1000.0, 2000.0, 4000.0, 6000.0) and back.title_text == "LASSEN"
    assert back.track_days == ["2024-06-01"]
    assert np.array_equal(back.tracks[0], _spec().tracks[0])


# ---- sessions ----

def test_a_session_is_created_read_and_updated():
    sid = session.create(_session())
    assert session.has(sid) and sid in session.ids()
    session.update(sid, hotspots=[], order_dir="/orders/x")
    assert session.get(sid)["hotspots"] == [] and session.get(sid)["order_dir"] == "/orders/x"
    assert not session.has("nope") and not session.has(None)
    with pytest.raises(KeyError):
        session.get("nope")


def test_a_session_never_shares_state_with_its_caller():
    # an edit to a nested hotspot once leaked into the store outside the lock
    given = _session()
    sid = session.create(given)
    given["hotspots"][0]["label"] = session.get(sid)["hotspots"][0]["label"] = "MUTATED"
    assert session.get(sid)["hotspots"][0]["label"] == "Camp"
    spots = [{"label": "B"}]
    session.update(sid, hotspots=spots)
    spots[0]["label"] = "MUTATED"
    assert session.get(sid)["hotspots"][0]["label"] == "B"


# ---- blobs ----

def test_a_blob_is_stored_under_its_key(tmp_path):
    b = blobs.LocalBlobs(str(tmp_path / "blobs"))
    b.put("sess/final.png", b"PNGDATA")
    assert b.exists("sess/final.png") and not b.exists("sess/other.png")
    with open(b.path("sess/final.png"), "rb") as f:
        assert f.read() == b"PNGDATA"


@pytest.mark.parametrize("key", ["../escape.png", "../blobs-evil/x", "/etc/hosts"])
def test_a_blob_key_cannot_leave_the_root(tmp_path, key):
    with pytest.raises(ValueError):
        blobs.LocalBlobs(str(tmp_path / "blobs")).path(key)


@pytest.mark.parametrize("ttl,removed", [(3600, 1), (0, 0)])
def test_eviction_takes_a_whole_old_folder_and_a_ttl_of_0_takes_nothing(tmp_path, ttl, removed):
    b = blobs.LocalBlobs(str(tmp_path / "blobs"))
    os.utime(b.put("old/final.png", b"X"), (LONG_AGO, LONG_AGO))
    os.utime(b.put("mixed/first.png", b"X"), (LONG_AGO, LONG_AGO))
    b.put("mixed/second.png", b"Y")
    assert blobs.evict(b.root, ttl) == removed
    assert (b.root / "old").exists() is not bool(removed)
    assert b.exists("mixed/first.png") and b.exists("mixed/second.png")


def test_eviction_spares_what_it_is_told_to_keep(tmp_path):
    b = blobs.LocalBlobs(str(tmp_path / "blobs"))
    os.utime(b.put("live/photo.jpg", b"X"), (LONG_AGO, LONG_AGO))
    assert blobs.evict(b.root, 3600, keep=lambda name: name == "live") == 0
    assert b.exists("live/photo.jpg")


# ---- jobs ----

def test_a_job_ends_as_done_with_its_result():
    q = jobs.ThreadJobQueue()
    job = _finished(q, q.submit(lambda a, b: a + b, 2, b=3))
    assert isinstance(job, jobs.Done) and job.result == 5
    assert job.created <= job.started <= job.finished


def test_a_job_that_raises_ends_as_failed_with_the_reason():
    q = jobs.ThreadJobQueue()
    job = _finished(q, q.submit(int, "nope"))
    assert isinstance(job, jobs.Failed) and job.error.startswith("ValueError: ")


@pytest.mark.parametrize("ttl,forgotten", [(3600, True), (0, False)])
def test_a_finished_job_is_forgotten_after_the_ttl(ttl, forgotten):
    q = jobs.ThreadJobQueue(ttl_seconds=ttl)
    jid = q.submit(lambda: 1)
    _finished(q, jid)
    q._jobs[jid] = jobs.Done(LONG_AGO, LONG_AGO, LONG_AGO, 1)
    q.submit(lambda: 2)                         # a submit is what forgets
    assert (jid not in q._jobs) is forgotten


def test_one_slot_runs_one_job_at_a_time():
    q, lock, running, peak = jobs.ThreadJobQueue(max_concurrency=1), threading.Lock(), [], []

    def work():
        with lock:
            running.append(1)
            peak.append(len(running))
        time.sleep(0.15)
        with lock:
            running.pop()

    ended = [_finished(q, jid) for jid in [q.submit(work) for _ in range(3)]]
    assert all(isinstance(job, jobs.Done) for job in ended) and max(peak) == 1
    assert jobs.ThreadJobQueue(max_concurrency=0).max_concurrency == 1


def test_progress_is_kept_for_a_known_job_only():
    q, release = jobs.ThreadJobQueue(), threading.Event()
    jid = q.submit(release.wait, 5)
    q.set_progress(jid, "fetching slice 1/3")
    q.set_progress("nonexistent", "ignored")
    assert q.progress(jid) == "fetching slice 1/3" and q.progress("nonexistent") is None
    release.set()
    assert isinstance(_finished(q, jid), jobs.Done)


def test_a_snapshot_is_newest_first_and_never_carries_a_result():
    q = jobs.ThreadJobQueue()
    first = q.submit(lambda: "big-result")
    time.sleep(0.01)
    second = q.submit(int, "nope")
    _finished(q, first), _finished(q, second)
    rows = q.snapshot()
    assert [(r["jid"], r["state"]) for r in rows] == [(second, "error"), (first, "done")]
    assert all("result" not in r for r in rows) and rows[1]["error"] is None
