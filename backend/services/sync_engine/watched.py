"""Whether local changes the watcher saw still need a two-way sync.

The watcher also sees what a sync itself wrote, so every download was
followed by a second sync of the whole folder. A changed path needs none
when it is as bisync's own listing of the last successful run has it, or
when the profile's filters exclude it. Skipping is safe: the interval's sync
still compares everything, so it can only delay a change, never lose one.
"""

from __future__ import annotations

import asyncio
import calendar
import json
import os
import re
import stat
import time

from backend.services.sync_engine.base import EngineBase
from backend.services.sync_engine.filters import profile_filters

# A line of a bisync listing: flags, size, hash, id, time, Go-quoted name.
_LINE_RE = re.compile(r'^(\S+) +(-?\d+) \S+ \S+ (\S+) (".*")$')
_TIME_RE = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?([+-]\d{4})$")
# Remotes keep modification times to the millisecond at best.
_SAME_TIME_NS = 1_000_000


def _time_ns(text: str) -> int:
    match = _TIME_RE.match(text)
    if match is None:
        raise ValueError(f"not a listing time: {text}")
    zone = match.group(3)
    offset = (int(zone[1:3]) * 60 + int(zone[3:5])) * 60 * (-1 if zone[0] == "-" else 1)
    seconds = calendar.timegm(time.strptime(match.group(1), "%Y-%m-%dT%H:%M:%S")) - offset
    return seconds * 1_000_000_000 + int((match.group(2) or "0").ljust(9, "0"))


def read_listing(path: str) -> dict[str, tuple[int, int] | None]:
    """Name -> (size, modification time in ns), None for a folder. ValueError if a line cannot be read."""
    out: dict[str, tuple[int, int] | None] = {}
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.rstrip("\n")
            if not line or line.startswith("#"):
                continue
            match = _LINE_RE.match(line)
            if match is None:
                raise ValueError("unknown line in a bisync listing")
            flags, size, when, quoted = match.groups()
            # Go's quoting is JSON's but for rare escapes, which json refuses (a ValueError).
            name = json.loads(quoted)
            out[name] = None if flags.startswith("d") else (int(size), _time_ns(when))
    return out


def changed_since(listing: dict[str, tuple[int, int] | None], root: str, paths: set[str]) -> list[dict] | None:
    """The files among ``paths`` that differ from ``listing``, as lsjson entries; None if more than files differ."""
    files: list[dict] = []
    for path in paths:
        rel = os.path.relpath(path, root)
        if rel == ".":
            continue
        if rel.startswith(".."):
            return None
        try:
            info = os.lstat(path)
        except (FileNotFoundError, NotADirectoryError):
            if rel in listing:
                return None  # deleted since
            continue
        if rel in listing:
            known = listing[rel]
            if stat.S_ISDIR(info.st_mode) and known is None:
                continue
            if stat.S_ISREG(info.st_mode) and known is not None and known[0] == info.st_size \
                    and abs(known[1] - info.st_mtime_ns) < _SAME_TIME_NS:
                continue
            # A synced file or folder that changed: no filter hides it.
            return None
        if not stat.S_ISREG(info.st_mode):
            return None
        files.append({"Path": rel, "Size": info.st_size, "IsDir": False,
                      "ModTime": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(info.st_mtime))})
    return files


class WatchedMixin(EngineBase):
    """Decides whether what the watcher saw needs a two-way sync."""

    async def _unsynced(self, paths: set[str]) -> bool:
        """Whether a two-way sync has something to do for these changed local paths."""
        from backend.services.sync_engine.two_way import filter_flags  # as in reporting.py

        listings = self._workdir_files("*.path1.lst")
        if len(listings) != 1:
            return True

        def compare() -> list[dict] | None:
            return changed_since(read_listing(listings[0]), self._profile.local_dir, paths)

        files = await asyncio.to_thread(compare)
        if files is None:
            return True
        if not files:
            return False
        filters = profile_filters(self._profile.rclone_filter, filter_flags(self._profile.rclone_args))
        if not (filters.rules or filters.other_args):
            return True
        return bool(await self._rclone.visible_files(files, filters.rules, filters.other_args))
