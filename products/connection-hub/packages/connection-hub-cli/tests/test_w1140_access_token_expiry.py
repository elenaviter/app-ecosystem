"""W1140: the time a presented bearer lapses, for the owner of a session admitted with it.

The Data Bus gateway refuses a socket once the bearer it was admitted with
lapses, although the Card is active, so the relay renews the session shortly
before. It asks the profile session when the bearer it presented lapses.
"""

from __future__ import annotations

import pytest

from test_oauth_profiles import _profile, _service, _token


def _setup(tmp_path, *, access: str = "access-secret", expires_at: int = 2_000_000_000):
    service, profiles, credentials = _service(tmp_path)
    profile = _profile()
    profiles.add(profile)
    credentials.put(profile.credential_ref, _token(access, expires_at=expires_at))
    return service, profile, credentials


@pytest.mark.asyncio
async def test_the_stored_bearer_answers_its_expiry(tmp_path) -> None:
    service, profile, _ = _setup(tmp_path, expires_at=1_900_000_123)

    assert await service.access_token_expiry(profile.name, "access-secret") == 1_900_000_123


@pytest.mark.asyncio
async def test_a_bearer_that_is_not_the_stored_one_answers_unknown(tmp_path) -> None:
    # Another process refreshed meanwhile: the stored time is the newer bearer's, not this one's.
    service, profile, credentials = _setup(tmp_path)
    credentials.put(profile.credential_ref, _token("newer-access", expires_at=2_100_000_000))

    assert await service.access_token_expiry(profile.name, "access-secret") == 0
    assert await service.access_token_expiry(profile.name, "") == 0


@pytest.mark.asyncio
async def test_a_token_with_no_published_expiry_answers_unknown(tmp_path) -> None:
    service, profile, _ = _setup(tmp_path, expires_at=0)

    assert await service.access_token_expiry(profile.name, "access-secret") == 0
