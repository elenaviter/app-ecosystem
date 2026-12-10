"""Before an administrator opens or saves an agent's shared descriptor Control, its application publishes first.

The Hub asks the platform's publisher (bound only for requests routed to the
Hub) to publish the agent's current descriptor. It never asks while this task
holds a Card key, it does not ask again for the same agent right after a
current answer (a Save always asks), and any other answer leaves the stored
Control as it is. The agent comes from the stored Control, never from the
request.
"""

from __future__ import annotations

import pathlib
from contextlib import asynccontextmanager

import pytest

from connection_hub.delegated_credentials.cards.locks import row_fenced_lock
from connection_hub.delegated_credentials.cards.store import CardStorageError
from connection_hub.delegated_credentials.controls.descriptor_publication import (
    DESCRIPTOR_CONTROL_CHANGED,
    DescriptorControlPublication,
    DescriptorPublication,
    card_key_held,
    descriptor_control_changed_refusal,
)
from test_agent_capability_control_sync import APPLICATION, HOLDER, OWNER, PROJECT, TENANT, _service
from test_shared_descriptor_control import ADMIN, POST, READ, _publish


class _Publisher:
    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    async def __call__(self, application: str, agent: str) -> str:
        self.calls.append((application, agent))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


async def _ask(publication, publisher, *, debounce=True):
    return await publication.publish_first(publisher, tenant=TENANT, project=PROJECT, application=APPLICATION,
                                           agent="worker", debounce=debounce)


@pytest.mark.asyncio
async def test_the_agent_comes_from_the_stored_control_for_an_administrator_only() -> None:
    service, _persistence = await _published_service()
    control_id = (await _publish(service, READ))["control_card"]["access_id"]

    target = await service.descriptor_control_target(ADMIN, control_id=control_id, holder_subject=HOLDER)
    assert (target.tenant, target.project, target.application, target.agent) == (
        TENANT, PROJECT, APPLICATION, "worker")
    assert await service.descriptor_control_target({"user_id": OWNER}, control_id=control_id,
                                                   holder_subject=HOLDER) is None
    assert await service.descriptor_control_target(ADMIN, control_id=control_id, holder_subject="") is None
    assert await service.descriptor_control_target(
        ADMIN, control_id=control_id, holder_subject="application-authority:" + "0" * 64) is None


async def _published_service():
    return _service(named_services=True)


@pytest.mark.asyncio
async def test_an_unbound_publisher_publishes_nothing_and_the_stored_control_stands() -> None:
    publication = await _ask(DescriptorControlPublication(), None)
    assert publication.state == "not_bound" and not publication.current and not publication.changed


@pytest.mark.asyncio
async def test_a_current_answer_is_not_asked_again_right_away_but_a_save_always_asks() -> None:
    now = {"t": 100.0}
    publication = DescriptorControlPublication(debounce_seconds=10.0, clock=lambda: now["t"])
    publisher = _Publisher("published", "unchanged", "unchanged")

    assert (await _ask(publication, publisher)).changed
    assert (await _ask(publication, publisher)).state == "recent"
    assert (await _ask(publication, publisher, debounce=False)).state == "unchanged"
    now["t"] += 10.0
    assert (await _ask(publication, publisher)).state == "unchanged"
    assert publisher.calls == [(APPLICATION, "worker")] * 3


@pytest.mark.asyncio
async def test_any_other_answer_is_asked_again_and_leaves_the_control_as_it_is() -> None:
    publication = DescriptorControlPublication(debounce_seconds=60.0)
    publisher = _Publisher("busy", RuntimeError("down"), "refused:agent_not_declared", "something-else", "unavailable")
    states = [(await _ask(publication, publisher)).state for _ in range(5)]
    assert states == ["busy", "failed", "refused:agent_not_declared", "failed", "unavailable"]
    assert len(publisher.calls) == 5


@pytest.mark.asyncio
async def test_it_is_never_asked_while_a_card_key_is_held(tmp_path: pathlib.Path) -> None:
    @asynccontextmanager
    async def base(*, lock_path, resource_id, operation, wait_seconds):
        yield None

    lock = row_fenced_lock(base)
    publisher = _Publisher("published")
    assert not card_key_held()
    async with lock(lock_path=tmp_path / "card.lock", resource_id="card:x", operation="test", wait_seconds=1.0):
        assert card_key_held()
        with pytest.raises(CardStorageError, match="card_lock_order_violation"):
            await _ask(DescriptorControlPublication(), publisher)
    assert publisher.calls == [] and not card_key_held()


def test_a_save_under_a_changed_descriptor_is_refused_with_what_to_do() -> None:
    refusal = descriptor_control_changed_refusal(DescriptorPublication("published"),
                                                 {"card_revision": 4, "updated_at": "2026-11-28T20:00:00Z"})
    assert refusal["ok"] is False and refusal["error"] == DESCRIPTOR_CONTROL_CHANGED and refusal["status"] == 409
    assert refusal["message"] == "The agent's descriptor changed; review the new Control."
    assert refusal["descriptor_publication"] == {"state": "published", "current": True, "control_changed": True,
                                                 "published_revision": 4,
                                                 "published_at": "2026-11-28T20:00:00Z"}


@pytest.mark.asyncio
async def test_the_revision_time_is_the_current_pointers() -> None:
    from types import SimpleNamespace

    from connection_hub.delegated_credentials.cards.persistence import DurableCardPersistence

    class _Store:
        async def read_current_authority(self, *, subject_hash, access_id):
            if access_id == "missing":
                return None
            return SimpleNamespace(updated_at="2026-11-28T20:00:00Z"), object()

    persistence = DurableCardPersistence.__new__(DurableCardPersistence)
    persistence._store = _Store()
    assert await persistence.current_revision_time("control-1", subject_hash="h") == "2026-11-28T20:00:00Z"
    assert await persistence.current_revision_time("missing", subject_hash="h") == ""


@pytest.mark.asyncio
async def test_a_catalog_move_asks_again_inside_the_debounce_window() -> None:
    now = {"t": 100.0}
    publication = DescriptorControlPublication(debounce_seconds=10.0, clock=lambda: now["t"])
    publisher = _Publisher("published", "published")

    async def ask(version: str):
        return await publication.publish_first(publisher, tenant=TENANT, project=PROJECT, application=APPLICATION,
                                               agent="worker", catalog_version=version)

    assert (await ask("catalog-1")).changed
    assert (await ask("catalog-1")).state == "recent"
    now["t"] += 1.0
    assert (await ask("catalog-2")).changed  # another app's reload moved the catalog
    assert len(publisher.calls) == 2


@pytest.mark.asyncio
async def test_concurrent_asks_for_one_agent_share_one_call() -> None:
    import asyncio

    release = asyncio.Event()
    calls: list[str] = []

    async def publisher(application: str, agent: str) -> str:
        calls.append(agent)
        await release.wait()
        return "published"

    publication = DescriptorControlPublication()

    async def ask():
        return await publication.publish_first(publisher, tenant=TENANT, project=PROJECT, application=APPLICATION,
                                               agent="worker", debounce=False, catalog_version="catalog-1")

    asks = [asyncio.create_task(ask()) for _ in range(5)]
    await asyncio.sleep(0)
    release.set()
    results = await asyncio.gather(*asks)
    assert calls == ["worker"]
    assert {result.state for result in results} == {"published"}
    # The next ask after the shared call ends asks again (a Save always asks).
    release.set()
    assert (await ask()).state == "published" and calls == ["worker", "worker"]
