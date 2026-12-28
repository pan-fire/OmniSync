"""An ended sign-in (OAuth invalid_grant) slows automatic syncs down; a reconnect starts them again.

Without this a two-way profile whose Google sign-in expired failed on every
interval, for weeks, and after a reconnect waited for the next interval.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

from backend.api.routes import wizard
from backend.exceptions import RcloneAuthError
from backend.main import app
from backend.services import remote_auth
from backend.services.sync_engine_manager import SyncEngineManager
from backend.services.wizard_sessions import WizardSessionManager
from backend.tests import test_profiles
from backend.tests.auth import AUTH_HEADERS
from backend.tests.test_engine_notifications import RecordingDispatcher, _engine, _profile_row

env = test_profiles.env

ENDED = "rclone authentication error: couldn't fetch token: invalid_grant: maybe token expired?"
REFUSED = "rclone authentication error: 403 Forbidden"


@pytest.fixture(autouse=True)
def clean_state(tmp_path, monkeypatch):
    monkeypatch.setattr("backend.services.sync_engine.two_way.BISYNC_DIR", str(tmp_path / "bisync"))
    remote_auth.reset()
    yield
    remote_auth.reset()


async def _failing_engine(tmp_path, env, error: str, **config):
    await _profile_row(env, tmp_path)
    rclone = AsyncMock()
    rclone.list_top_level = AsyncMock(side_effect=RcloneAuthError(error))
    dispatcher = RecordingDispatcher()
    return _engine(tmp_path, rclone, env.factory, dispatcher, **config), rclone, dispatcher


def _age_hold(name: str, by: timedelta) -> None:
    remote_auth._ended[name] = datetime.now(timezone.utc) - by


async def test_an_ended_sign_in_is_not_tried_on_every_interval(tmp_path, env):
    engine, _, dispatcher = await _failing_engine(tmp_path, env, ENDED, sync_mode="two_way")

    assert await engine._scheduled_sync() is not None
    for _ in range(3):
        assert await engine._scheduled_sync() is None
        assert await engine._auto_sync() is None
    assert len(dispatcher.events) == 1  # one job, one notification
    assert engine._state.last_error and "invalid_grant" in engine._state.last_error
    assert remote_auth.auth_failed("gdrive")  # the UI offers to reconnect

    # Tried again once the wait is over, and then held again.
    _age_hold("gdrive", remote_auth.AUTH_RETRY_INTERVAL)
    assert await engine._scheduled_sync() is not None
    assert await engine._scheduled_sync() is None


async def test_a_sync_the_user_starts_is_never_held(tmp_path, env):
    engine, _, _ = await _failing_engine(tmp_path, env, ENDED, sync_mode="two_way")
    assert await engine._scheduled_sync() is not None
    assert await engine.two_way_sync() is not None


async def test_other_refusals_keep_the_interval(tmp_path, env):
    """A 401 or 403 may pass by itself: every interval still tries."""
    engine, _, dispatcher = await _failing_engine(tmp_path, env, REFUSED, sync_mode="two_way")
    assert await engine._scheduled_sync() is not None
    assert await engine._scheduled_sync() is not None
    assert len(dispatcher.events) == 2


async def test_a_mirror_still_tries_to_push_local_changes(tmp_path, env):
    """Only the push carries a mirror's local change, so it is not skipped; the pull is."""
    engine, _, _ = await _failing_engine(tmp_path, env, ENDED, sync_mode="mirror")
    remote_auth.mark_sign_in_ended("gdrive")
    engine.push = AsyncMock(return_value=7)
    engine.pull = AsyncMock(return_value=8)
    assert await engine._auto_sync() == 7
    assert await engine._scheduled_sync() is None
    engine.pull.assert_not_awaited()


def test_a_working_remote_and_a_reconnect_end_the_hold():
    remote_auth.mark_sign_in_ended("gdrive")
    remote_auth.mark_sign_in_ended("vault")
    remote_auth.clear_auth_failed("gdrive")
    assert not remote_auth.hold_automatic_sync("gdrive")
    assert remote_auth.release_holds() == {"vault"}
    assert not remote_auth.hold_automatic_sync("vault")
    assert remote_auth.auth_failed("vault")  # still marked until it works


@pytest.mark.parametrize(("config", "paused", "starts"), [
    ({"sync_mode": "two_way"}, False, True),
    ({"sync_mode": "two_way"}, True, False),
    ({"sync_mode": "mirror"}, False, False),
])
async def test_sync_soon_respects_pauses_and_mirrors(tmp_path, env, config, paused, starts):
    """Never lifts a pause, and never pulls over a mirror's unpushed local changes."""
    engine, _, _ = await _failing_engine(tmp_path, env, ENDED, **config)
    job = MagicMock()
    engine._scheduler = MagicMock()
    engine._scheduler.get_job.return_value = job
    if paused:
        engine._state.set_paused()
    assert engine.sync_soon() is starts
    assert job.modify.called is starts


async def test_reconnect_syncs_the_waiting_profiles(tmp_path, env, monkeypatch):
    """POST /wizard/reconnect starts the remote's own profiles and those held on a remote that wraps it."""
    manager = MagicMock(spec=SyncEngineManager)
    manager.sync_after_reconnect.return_value = ["docs"]
    rclone = AsyncMock()
    sessions = WizardSessionManager()
    monkeypatch.setattr(wizard, "_rclone_service", rclone)
    monkeypatch.setattr(wizard, "_session_manager", sessions)
    monkeypatch.setattr(wizard, "_manager", manager)
    session = await sessions.create_session("drive")
    session.status, session.token = "completed", json.dumps({"access_token": "fake"})
    session.client_id, session.remote_name = "own-app", "gdrive"
    remote_auth.mark_sign_in_ended("vault")  # a crypt remote on gdrive

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers=AUTH_HEADERS) as c:
        resp = await c.post("/wizard/reconnect", json={"name": "gdrive", "session_id": session.session_id})

    assert resp.status_code == 200, resp.text
    manager.sync_after_reconnect.assert_called_once_with({"gdrive", "vault"})
    assert not remote_auth.hold_automatic_sync("vault")


def test_manager_picks_the_profiles_of_the_remotes():
    manager = SyncEngineManager(MagicMock(), None, MagicMock())
    for i, (slug, remote, soon) in enumerate([("a", "gdrive", True), ("b", "gdrive", False), ("c", "box", True)]):
        engine = MagicMock()
        engine.profile.slug, engine.remote_name = slug, remote
        engine.sync_soon.return_value = soon
        manager._engines[i] = engine
    assert manager.sync_after_reconnect({"gdrive"}) == ["a"]
    manager._engines[2].sync_soon.assert_not_called()


def test_drive_guide_says_to_publish_the_app():
    from backend.services.provider_registry import get_provider
    provider = get_provider("drive")
    assert provider is not None
    assert "Publish app" in provider.setup_guide and "7 days" in provider.setup_guide
    assert "test user" not in provider.setup_guide
