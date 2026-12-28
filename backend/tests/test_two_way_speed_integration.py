"""One listing per two-way sync, and none for changes that need no sync, against the real rclone.

The delete limit used to be checked with a dry run before every sync. It is
now bisync's own guard, so these tests prove that nothing more can be
deleted than before, and that skipping a sync never skips a change.
"""

from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

from backend.services.rclone import SENTINEL_FILE
from backend.services.sync_engine.watched import read_listing
from backend.tests import test_two_way_sync_integration as two_way
from backend.tests.test_two_way_sync_integration import files_under, synced, trash_of, write

pytestmark = two_way.pytestmark
env = two_way.env


def count_runs(engine) -> list[dict]:
    """Records the keyword arguments of every bisync run of the engine."""
    runs: list[dict] = []
    real = engine._rclone.bisync

    async def bisync(*args, **kwargs):
        runs.append(kwargs)
        return await real(*args, **kwargs)

    engine._rclone.bisync = bisync
    return runs


def tree(count: int, per_folder: int = 5) -> dict[str, str]:
    return {f"d{i // per_folder}/f{i}.txt": f"content {i}" for i in range(count)}


async def test_a_sync_lists_once(env, monkeypatch):
    monkeypatch.setattr("backend.services.sync_engine.safety.DEFAULT_MAX_DELETE", 3)
    engine = await synced(env, tree(40))
    runs = count_runs(engine)

    await engine.two_way_sync()
    write(env.local, "d0/f0.txt", "edited locally")
    write(env.remote, "new.txt", "from the cloud")
    await engine.two_way_sync()

    assert [bool(r.get("dry_run")) for r in runs] == [False, False]
    assert (await env.last_job()).status == "completed"
    assert files_under(env.remote)["d0/f0.txt"] == "edited locally"
    assert files_under(env.local) == files_under(env.remote)


@pytest.mark.parametrize("side", ["local", "remote"])
async def test_more_deletions_than_the_limit_change_nothing(env, monkeypatch, side):
    """One file over the limit, together with other changes: the guard ends the run before any of them."""
    monkeypatch.setattr("backend.services.sync_engine.safety.DEFAULT_MAX_DELETE", 3)
    engine = await synced(env, tree(40))
    here, there = (env.local, env.remote) if side == "local" else (env.remote, env.local)
    for i in range(4):
        (here / f"d{i}/f{i * 5}.txt").unlink()
    write(here, "new.txt", "new")
    before = files_under(there)
    runs = count_runs(engine)

    await engine.two_way_sync()

    assert files_under(there) == before and trash_of(there) == {}
    assert [bool(r.get("dry_run")) for r in runs] == [False, True]
    job = await env.last_job()
    assert job.status == "failed" and engine._state.intervals_paused
    assert "4 file(s)" in (engine._state.last_error or "") and "limit of 3" in engine._state.last_error
    assert not engine._state.resync_required  # the records are intact


async def test_deletions_at_the_limit_go_through(env, monkeypatch):
    """The guard is stricter than the limit (it rounds down); an exact count then lets the sync run."""
    monkeypatch.setattr("backend.services.sync_engine.safety.DEFAULT_MAX_DELETE", 3)
    engine = await synced(env, tree(200, per_folder=20))
    for i in range(3):
        (env.local / f"d0/f{i}.txt").unlink()
    runs = count_runs(engine)

    await engine.two_way_sync()

    assert [r.get("max_delete_percent") for r in runs if not r.get("dry_run")] == [1, 100]
    job = await env.last_job()
    assert job.status == "completed" and job.files_changed == 3
    assert not any(f"d0/f{i}.txt" in files_under(env.remote) for i in range(3))
    assert len(trash_of(env.remote)) == 3


async def test_a_limit_of_zero_stops_every_deletion(env):
    engine = await synced(env, tree(10))
    engine = env.engine(rclone_args=["--max-delete", "0"])
    (env.local / "d0/f0.txt").unlink()
    await engine.two_way_sync()
    assert "d0/f0.txt" in files_under(env.remote)
    assert (await env.last_job()).status == "failed"


async def test_the_guard_is_never_above_the_limit(env):
    engine = await synced(env, tree(60))
    entries = max(len(read_listing(p)) for p in engine._workdir_files("*.path?.lst"))
    for limit in (0, 1, 5, 7, 59):
        percent = env.engine(rclone_args=["--max-delete", str(limit)])._delete_guard_percent()
        assert percent * entries / 100 <= limit
    assert env.engine(rclone_args=["--max-delete=-1"])._delete_guard_percent() == 100


# --- what the watcher saw ---


def seen(engine, *paths) -> None:
    """The watcher reports these paths (without starting its timer)."""
    engine.timer_factory = lambda *_: SimpleNamespace(start=lambda: None, cancel=lambda: None)
    for path in paths:
        engine._on_file_change(SimpleNamespace(src_path=str(path), dest_path="", event_type="modified"))


async def test_a_download_starts_no_second_sync(env):
    engine = await synced(env, {"a.txt": "a", "gone.txt": "x", "sub/ü \"q\".txt": "quoted"})
    write(env.remote, "new/from cloud.txt", "cloud")
    write(env.remote, "a.txt", "edited in the cloud")
    (env.remote / "gone.txt").unlink()
    await engine.two_way_sync()
    jobs = len(await env.jobs())

    seen(engine, env.local / "new", env.local / "new/from cloud.txt", env.local / "a.txt", env.local / "gone.txt",
         env.local / "sub/ü \"q\".txt", env.local)
    assert await engine._auto_sync() is None
    assert len(await env.jobs()) == jobs


@pytest.mark.parametrize("change", ["edit", "same size", "new", "delete", "new folder", "rename"])
async def test_a_local_change_is_always_synced(env, change):
    """Also when it comes together with files that need no sync."""
    engine = await synced(env, {"a.txt": "aaaa", "b.txt": "bbbb"})
    target = env.local / "a.txt"
    paths = [env.local / "b.txt", target]
    if change == "edit":
        target.write_text("edited, longer")
    elif change == "same size":
        target.write_text("AAAA")
        os.utime(target, (1_700_000_000, 1_700_000_000))
    elif change == "new":
        write(env.local, "c.txt", "new")
        paths = [env.local / "c.txt"]
    elif change == "delete":
        target.unlink()
    elif change == "new folder":
        (env.local / "empty").mkdir()
        paths = [env.local / "empty"]
    else:
        target.rename(env.local / "renamed.txt")
        paths = [target, env.local / "renamed.txt"]

    seen(engine, *paths)
    assert await engine._auto_sync() is not None
    assert (await env.last_job()).status == "completed"
    assert files_under(env.local) == files_under(env.remote)
    assert (env.remote / "empty").is_dir() == (change == "new folder")


async def test_an_excluded_file_starts_no_sync(env):
    rules = ["- .obsidian/workspace*.json"]
    write(env.local, ".obsidian/workspace.json", "{}")
    engine = await synced(env, {"note.md": "text"})
    engine = env.engine(rclone_filter=rules)
    await engine.two_way_sync()
    jobs = len(await env.jobs())
    assert SENTINEL_FILE in files_under(env.remote)

    write(env.local, "deep/.obsidian/workspace-mobile.json", "{1}")
    seen(engine, env.local / "deep/.obsidian/workspace-mobile.json")
    assert await engine._auto_sync() is None
    assert len(await env.jobs()) == jobs

    write(env.local, "note.md", "edited")
    seen(engine, env.local / "deep/.obsidian/workspace-mobile.json", env.local / "note.md")
    assert await engine._auto_sync() is not None
    assert files_under(env.remote)["note.md"] == "edited"


async def test_unreadable_records_and_unknown_changes_sync(env):
    engine = await synced(env, {"a.txt": "a"})
    seen(engine, env.local / "a.txt")
    engine._arm_debounced_push()  # e.g. after the startup check: something changed
    assert await engine._auto_sync() is not None

    (listing,) = engine._workdir_files("*.path1.lst")
    with open(listing, "a", encoding="utf-8") as fh:
        fh.write("a line of a later rclone\n")
    with pytest.raises(ValueError):
        read_listing(listing)
    seen(engine, env.local / "a.txt")
    assert await engine._auto_sync() is not None
