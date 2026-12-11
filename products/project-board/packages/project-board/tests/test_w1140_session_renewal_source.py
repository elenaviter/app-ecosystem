"""W1140: the relay's credential names when its bearer lapses, and a renewal mints a new bearer.

The Data Bus gateway refuses a socket once the bearer it was admitted with
lapses, although the Card is active (4 and 5 Dec 2026: every agent's channel
parked about half an hour after a relay restart). The client renews its
session shortly before, if the credential says when; the relay's source says
it, and on a renewal handshake re-mints through the card, because the clock's
bearer is still the one about to lapse.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

from project_board.client import relay_admission


def _attempt(generation: int, attempt: int = 1, *, renewal: bool = False, refusal: dict[str, Any] | None = None):
    return SimpleNamespace(
        connection_generation=generation, attempt=attempt, previous_refusal=refusal, renewal=renewal
    )


def _source(*, refresh: bool = True, expiry_error: bool = False):
    calls: list[str] = []
    times = {"clock-1": 1_000, "clock-3": 3_000, "minted-2": 2_000, "minted-3": 3_000}

    async def resolve_bearer() -> str:
        calls.append("resolve")
        return f"clock-{len(calls)}"

    async def refresh_bearer() -> str:
        calls.append("refresh")
        return f"minted-{len(calls)}"

    async def bearer_expiry(bearer: str) -> int:
        if expiry_error:
            raise RuntimeError("store unavailable")
        return times.get(bearer, 0)

    source = relay_admission.reconnect_credential_source(
        resolve_bearer=resolve_bearer,
        refresh_bearer=refresh_bearer if refresh else None,
        credential=lambda bearer, session_expires_at=0: {"bearer": bearer, "lapses": session_expires_at},
        profile="problem-board-codex-one",
        bearer_expiry=bearer_expiry,
    )
    return source, calls


def test_every_credential_names_when_its_bearer_lapses():
    source, calls = _source()

    assert asyncio.run(source(_attempt(1))) == {"bearer": "clock-1", "lapses": 1_000}
    assert calls == ["resolve"]


def test_a_renewal_mints_a_new_bearer_once_per_renewal():
    source, calls = _source()

    async def scenario():
        first = await source(_attempt(1, 1, renewal=True))
        # The same renewal's next handshake (the first one's transport failed) does not mint again.
        second = await source(_attempt(1, 2, renewal=True))
        return first, second

    first, second = asyncio.run(scenario())

    assert first == {"bearer": "minted-1", "lapses": 0}
    assert second["bearer"] == "clock-2"
    assert calls == ["refresh", "resolve"]


def test_the_next_renewal_mints_again():
    source, calls = _source()

    async def scenario():
        await source(_attempt(1, renewal=True))
        await source(_attempt(2, renewal=True))

    asyncio.run(scenario())

    assert calls == ["refresh", "refresh"]


def test_a_refusal_after_a_renewal_still_earns_its_one_refresh():
    source, calls = _source()
    refused = {"code": "invalid_bearer", "status": 401, "message": "token_expired"}

    async def scenario():
        await source(_attempt(1, 1, renewal=True))
        await source(_attempt(1, 2, renewal=True, refusal=refused))

    asyncio.run(scenario())

    assert calls == ["refresh", "refresh"]


def test_a_static_bearer_profile_never_mints_for_a_renewal():
    source, calls = _source(refresh=False)

    assert asyncio.run(source(_attempt(1, renewal=True)))["bearer"] == "clock-1"
    assert calls == ["resolve"]


def test_an_unknown_lapse_time_is_zero_and_the_bearer_is_still_presented(caplog):
    source, _ = _source(expiry_error=True)

    with caplog.at_level("WARNING", logger="problem_board.relay.admission"):
        credential = asyncio.run(source(_attempt(1)))

    assert credential == {"bearer": "clock-1", "lapses": 0}
    assert "bearer expiry unknown" in caplog.text
    assert "clock-1" not in caplog.text


def test_without_an_expiry_reader_the_credential_is_built_as_before():
    async def resolve_bearer() -> str:
        return "clock"

    source = relay_admission.reconnect_credential_source(
        resolve_bearer=resolve_bearer,
        refresh_bearer=None,
        credential=lambda bearer: {"bearer": bearer},
        profile="p",
    )

    assert asyncio.run(source(_attempt(1))) == {"bearer": "clock"}



def test_a_renewal_whose_mint_failed_mints_on_the_next_ask():
    # The client now mints before it drops the socket and asks again, at least 30 s apart, when that failed; the
    # failed ask must not use up the renewal.
    calls: list[str] = []

    async def refresh_bearer() -> str:
        calls.append("refresh")
        if len(calls) == 1:
            raise ConnectionError("hub down")
        return "minted"

    async def resolve_bearer() -> str:
        calls.append("resolve")
        return "clock"

    source = relay_admission.reconnect_credential_source(
        resolve_bearer=resolve_bearer,
        refresh_bearer=refresh_bearer,
        credential=lambda bearer, session_expires_at=0: {"bearer": bearer},
        profile="problem-board-codex-one",
    )

    async def run():
        try:
            await source(_attempt(1, 0, renewal=True))
        except ConnectionError:
            pass
        else:
            raise AssertionError("the failed mint was not raised")
        return await source(_attempt(1, 0, renewal=True))

    assert asyncio.run(run()) == {"bearer": "minted"}
    assert calls == ["refresh", "refresh"]
