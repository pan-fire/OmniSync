"""Which remotes the provider last refused to sign in to.

A connection test (POST /remotes/{name}/test, /wizard/test), a remote
health check (GET /health/remotes) or a sync that ends in an rclone
authentication error marks its remote; the next success, and a reconnect
or a credential change, clears it. The web UI and the TUI then offer to
reconnect (OAuth) or edit the credentials of that remote.

The state lives in memory: after a restart it is rebuilt by the next test,
health check or sync. That is enough for a hint, and needs no database
column.

A sign-in the provider has ended (``invalid_grant``: expired or revoked)
does not come back by itself, so automatic syncs of that remote then run
only every AUTH_RETRY_INTERVAL instead of on every interval, until one
works or the user reconnects. The occasional try covers a refusal that was
temporary after all (e.g. a wrong clock).
"""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone

AUTH_RETRY_INTERVAL = timedelta(hours=1)

_failed: dict[str, datetime] = {}
# Remotes whose sign-in has ended, and when a sync last found it so.
_ended: dict[str, datetime] = {}
_lock = threading.Lock()


def mark_auth_failed(name: str) -> None:
    """Record that the provider refused the credentials of remote ``name``."""
    with _lock:
        _failed[name] = datetime.now(timezone.utc)


def clear_auth_failed(name: str) -> None:
    """Forget an auth failure of ``name`` (it worked again, or was reconnected)."""
    with _lock:
        _failed.pop(name, None)
        _ended.pop(name, None)


def sign_in_ended(error: str) -> bool:
    """Whether a failed run's text says the sign-in itself is over (OAuth ``invalid_grant``).

    Other refusals (a 401 or 403) can be about one request or pass by
    themselves, so they never slow automatic syncing down.
    """
    return "invalid_grant" in error.lower()


def mark_sign_in_ended(name: str) -> None:
    """Record that a sync of remote ``name`` found its sign-in ended."""
    now = datetime.now(timezone.utc)
    with _lock:
        _failed[name] = now
        _ended[name] = now


def hold_automatic_sync(name: str) -> bool:
    """Whether an automatic sync of remote ``name`` should wait: its sign-in
    ended and was tried less than AUTH_RETRY_INTERVAL ago."""
    with _lock:
        since = _ended.get(name)
    return since is not None and datetime.now(timezone.utc) - since < AUTH_RETRY_INTERVAL


def release_holds() -> set[str]:
    """Let every remote sync automatically again; returns those that were held.

    For a reconnect or a credential change. All of them, since a remote may
    sign in through another one (a crypt remote through the Google Drive
    remote it wraps) and its own name is then not the one reconnected. One
    that still fails is held again by its next run.
    """
    with _lock:
        held = set(_ended)
        _ended.clear()
    return held


def auth_failed(name: str) -> bool:
    """Whether the last sign-in of remote ``name`` was refused."""
    with _lock:
        return name in _failed


def reset() -> None:
    """Forget every failure (tests)."""
    with _lock:
        _failed.clear()
        _ended.clear()
