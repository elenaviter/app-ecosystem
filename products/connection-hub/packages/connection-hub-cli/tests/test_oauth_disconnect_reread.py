"""A disconnect never revokes or removes a record that replaced the one it read.

Disconnect reads the profile, then takes the lock of that record's
credential. If another process forgets the profile and signs in again under
the same name in between, the new record names a new credential and so holds
a different lock. Under the lock the record is read again: a record that is
gone or names another credential is refused (profile_changed) before
anything is revoked, and the record read under the lock is the one revoked
and removed, so a refresh commit in between is no reason to refuse. The
local removal (retire_local, 'profile remove') reads the record again the
same way.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest

from connection_hub_cli.errors import ProfileError
from connection_hub_cli.models import ProbeResult
from connection_hub_cli.profiles import ProfileService
from connection_hub_cli.state import InstallationStore
from test_oauth_profiles import ENDPOINT, _OAuth, _service

NEW_REF = "b" * 32


async def _signed_in(tmp_path):
    oauth = _OAuth()
    service, profiles, credentials = _service(tmp_path, oauth=oauth)
    await service.authorize(name="agent-a", endpoint=ENDPOINT)
    return service, profiles, credentials, oauth


def _replace_by_sign_in(profiles, credentials, read):
    """What another process does when it forgets the profile and signs in again under the same name."""

    token = credentials.get(read.credential_ref)
    credentials.remove(read.credential_ref)
    profiles.remove(read.name)
    replacement = replace(read, credential_ref=NEW_REF, access_id="aut_replacement")
    credentials.put(NEW_REF, token)
    profiles.add(replacement)
    return replacement, token


async def _probe(**_kwargs):
    return ProbeResult(tool_count=0)


async def _hold(service, profile, holding, release):
    async with service._credential_lock(profile.name, profile.credential_ref, operation="test_hold"):
        holding.set()
        await release.wait()


@pytest.mark.asyncio
async def test_a_record_replaced_before_the_lock_is_refused_and_nothing_is_revoked(tmp_path):
    service, profiles, credentials, oauth = await _signed_in(tmp_path)
    read = profiles.require("agent-a")
    replacement, token = _replace_by_sign_in(profiles, credentials, read)
    with pytest.raises(ProfileError) as refused:
        await service.revoke_and_retire(read)
    assert refused.value.code == "profile_changed"
    assert refused.value.message == (
        "Caller profile 'agent-a' changed while it was being disconnected; nothing was revoked or removed."
    )
    assert oauth.events == []
    assert profiles.get("agent-a") == replacement
    assert credentials.get(NEW_REF) == token


@pytest.mark.asyncio
async def test_a_disconnect_waiting_for_the_lock_refuses_a_concurrent_replacement(tmp_path):
    service, profiles, credentials, oauth = await _signed_in(tmp_path)
    read = profiles.require("agent-a")
    profile_service = ProfileService(
        profiles=profiles,
        installations=InstallationStore(tmp_path / "installations.json"),
        credentials=credentials,
        probe=_probe,
        oauth_sessions=service,
    )
    holding, release = asyncio.Event(), asyncio.Event()
    holder = asyncio.create_task(_hold(service, read, holding, release))
    await holding.wait()
    disconnecting = asyncio.create_task(profile_service.disconnect("agent-a"))
    await asyncio.sleep(0.3)
    assert not disconnecting.done(), "the disconnect read the record and waits for its credential lock"
    replacement, token = _replace_by_sign_in(profiles, credentials, read)
    release.set()
    await holder
    with pytest.raises(ProfileError) as refused:
        await disconnecting
    assert refused.value.code == "profile_changed"
    assert oauth.events == []
    assert profiles.get("agent-a") == replacement
    assert credentials.get(NEW_REF) == token


@pytest.mark.asyncio
async def test_a_refresh_commit_before_the_lock_still_disconnects(tmp_path):
    service, profiles, credentials, oauth = await _signed_in(tmp_path)
    read = profiles.require("agent-a")
    refreshed = replace(
        read,
        oauth=replace(read.oauth, scope="mcp:tools offline_access"),
        updated_at="2026-12-12T09:31:00+00:00",
    )
    profiles.update(refreshed)
    stored = profiles.require("agent-a")
    assert stored != read and stored.credential_ref == read.credential_ref
    removed = await service.revoke_and_retire(read)
    assert removed == stored
    assert oauth.events == ["server.revoke"]
    assert profiles.get("agent-a") is None
    assert credentials.get(read.credential_ref) is None


@pytest.mark.asyncio
async def test_the_local_removal_never_removes_a_replacement(tmp_path):
    service, profiles, credentials, _ = await _signed_in(tmp_path)
    read = profiles.require("agent-a")
    replacement, token = _replace_by_sign_in(profiles, credentials, read)
    with pytest.raises(ProfileError) as refused:
        await asyncio.to_thread(service.retire_local, read)
    assert refused.value.code == "profile_changed"
    assert refused.value.message == (
        "Caller profile 'agent-a' changed while it was being removed; nothing was removed."
    )
    assert profiles.get("agent-a") == replacement
    assert credentials.get(NEW_REF) == token


@pytest.mark.asyncio
async def test_the_local_removal_after_a_refresh_commit_removes_the_refreshed_record(tmp_path):
    service, profiles, credentials, _ = await _signed_in(tmp_path)
    read = profiles.require("agent-a")
    refreshed = replace(read, updated_at="2026-12-12T09:31:00+00:00")
    profiles.update(refreshed)
    removed = await asyncio.to_thread(service.retire_local, read)
    assert removed.updated_at == "2026-12-12T09:31:00+00:00"
    assert profiles.get("agent-a") is None
    assert credentials.get(read.credential_ref) is None
