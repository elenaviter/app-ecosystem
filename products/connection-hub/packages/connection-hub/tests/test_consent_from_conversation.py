"""A hosted agent's consent joins the slice of the conversation its demand was raised in.

The approval names the conversation by id (from the demand's link). The Hub
checks it in KDCube's registry (the Card grantor's, of the agent's
application; no live turn is needed, the user may approve after the turn),
seeds its slice if missing, and adds exactly what was granted to it in the same
Card transaction. A conversation that no longer exists (deleted, or created
again under the same id) leaves the grant on the Card only and says so; one of
another application refuses the whole consent and writes nothing.
"""

from __future__ import annotations

import pytest

from connection_hub.delegated_credentials.slices.store import BundleStorageConversationSliceStore
from connection_hub.delegated_credentials.slices.turns import RegisteredConversation, TurnTokens
from test_agent_capability_control_sync import APPLICATION, OWNER
from test_descriptor_agent_consent import POST, READ, _consent_world
from test_turn_token import Registry

TURN = {"conversation_id": "c1", "turn_id": "t1"}


class _EpochRegistry(Registry):
    def __init__(self, *, epoch: int, **kwargs) -> None:
        super().__init__(**kwargs)
        self.epoch = epoch

    async def conversation(self, *, owner_subject, conversation_id):
        found = await super().conversation(owner_subject=owner_subject, conversation_id=conversation_id)
        return None if found is None else RegisteredConversation(owner_subject=found.owner_subject,
                                                                 application=found.application, epoch=self.epoch)


async def _world(tmp_path, registry=None):
    from connection_hub.delegated_credentials.cards.effect_targets import compose_card_effects

    service, store, _decisions, resident, _, card_service, _ = await _consent_world(tmp_path)
    slices = BundleStorageConversationSliceStore(store._root)
    service.bind_conversation_slices(slices, TurnTokens(b"g" * 32))
    # The production composition (cards/composition.py) passes the same store.
    compose_card_effects(card_service=card_service, card_store=store, grant_store=service._store,
                         policies=None, slices=slices)
    service.bind_conversation_registry(registry or Registry(owner=OWNER, application=APPLICATION))
    return service, resident, slices


async def _check(service, resident, operation, **turn):
    return await service.agent_namespace_grant_state(grantor_subject=OWNER, client_id=resident.client_id,
                                                     namespace="slack", operation=operation, **turn)


async def _approve(service, resident, **conversation):
    from connection_hub.delegated_credentials.slices.store import SELECTION_CATEGORIES  # noqa: F401
    from test_agent_capability_control_sync import NAMED_RESOURCE

    loaded = await service._load_record_any_state(resident.access_id, grantor_subject=OWNER)
    return await service.create_access(
        {"user_id": OWNER, "roles": ["kdcube:role:super-admin"]}, label="Consent", client_id=resident.client_id,
        merge_existing=True, expected_card_revision=loaded[0].card_revision,
        resource_grants={NAMED_RESOURCE: ["named_services:use", "slack:post"]},
        resource_operations={NAMED_RESOURCE: []},
        named_service_operations={NAMED_RESOURCE: {"slack": [POST]}},
        request_id=f"consent-{loaded[0].card_revision}", **conversation)


@pytest.mark.asyncio
async def test_the_consent_reaches_the_conversation_that_asked(tmp_path) -> None:
    service, resident, slices = await _world(tmp_path)
    assert (await _check(service, resident, POST, **TURN))["granted"] is False
    assert (await _check(service, resident, POST, conversation_id="c0", turn_id="t0"))["granted"] is False
    answer = await _approve(service, resident, conversation_id="c1")
    assert answer["ok"], answer
    assert answer["conversation_slice"] == {"conversation_id": "c1", "updated": True}
    assert (await _check(service, resident, POST, **TURN))["granted"] is True
    assert (await _check(service, resident, READ, **TURN))["granted"] is True
    # The bridge the operation is called through joined the conversation too.
    from test_agent_capability_control_sync import NAMED_RESOURCE

    slice_ = await slices.read(grantor_subject=OWNER, card_access_id=resident.access_id, conversation_id="c1")
    assert "named_services_call" in slice_.selection["resource_operations"][NAMED_RESOURCE]
    # Another conversation already seeded before the consent keeps its own choice.
    assert (await _check(service, resident, POST, conversation_id="c0", turn_id="t0"))["granted"] is False


@pytest.mark.asyncio
async def test_a_slice_never_seeded_is_seeded_and_then_updated(tmp_path) -> None:
    service, resident, slices = await _world(tmp_path)
    assert await slices.read(grantor_subject=OWNER, card_access_id=resident.access_id, conversation_id="c1") is None
    answer = await _approve(service, resident, conversation_id="c1")
    assert answer["ok"] and answer["conversation_slice"]["updated"] is True
    assert (await _check(service, resident, POST, **TURN))["granted"] is True


@pytest.mark.parametrize("registry", [
    Registry(owner=None, application=APPLICATION),
    _EpochRegistry(owner=OWNER, application=APPLICATION, epoch=5),
])
@pytest.mark.asyncio
async def test_a_conversation_that_no_longer_exists_leaves_the_grant_on_the_card(tmp_path, registry) -> None:
    service, resident, _slices = await _world(tmp_path, registry=registry)
    answer = await _approve(service, resident, conversation_id="c1", conversation_epoch=0)
    assert answer["ok"], answer
    assert answer["conversation_slice"] == {"conversation_id": "c1", "updated": False,
                                            "reason": "consent_conversation_gone"}
    service.bind_conversation_registry(Registry(owner=OWNER, application=APPLICATION))
    # The Card holds it: a conversation seeded from now on gets it.
    assert (await _check(service, resident, POST, conversation_id="c9", turn_id="t9"))["granted"] is True


@pytest.mark.asyncio
async def test_a_conversation_of_another_application_refuses_and_writes_nothing(tmp_path) -> None:
    service, resident, _slices = await _world(tmp_path, registry=Registry(owner=OWNER, application="other@1-0"))
    before = await service._load_record_any_state(resident.access_id, grantor_subject=OWNER)
    answer = await _approve(service, resident, conversation_id="c1")
    assert answer["ok"] is False and answer["error"] == "consent_conversation_mismatch"
    after = await service._load_record_any_state(resident.access_id, grantor_subject=OWNER)
    assert after[0].card_revision == before[0].card_revision


@pytest.mark.asyncio
async def test_a_consent_without_a_conversation_changes_the_card_only(tmp_path) -> None:
    service, resident, _slices = await _world(tmp_path)
    await _check(service, resident, READ, **TURN)
    answer = await _approve(service, resident)
    assert answer["ok"] and "conversation_slice" not in answer
    assert (await _check(service, resident, POST, **TURN))["granted"] is False


def test_the_link_names_the_conversation_and_its_epoch() -> None:
    from urllib.parse import parse_qs, urlsplit

    from connection_hub.delegated_credentials.consent_denial import connection_hub_grant_url

    url = connection_hub_grant_url(tenant="t", project="p", client_id="kdcube-agent:app@1-0:main", resource="r",
                                   claims=["slack:post"], agent_card_consent=True, conversation_id="c1",
                                   conversation_epoch=3)
    query = parse_qs(urlsplit(url).query)
    assert query["conversation_id"] == ["c1"] and query["conversation_epoch"] == ["3"]
    plain = parse_qs(urlsplit(connection_hub_grant_url(tenant="t", project="p", client_id="kdcube-agent:app@1-0:main",
                                                       resource="r", claims=[])).query)
    assert "conversation_id" not in plain and "conversation_epoch" not in plain


@pytest.mark.asyncio
async def test_the_composed_slice_store_is_used_when_none_is_bound(tmp_path) -> None:
    """As in production: only the registry is bound; the slice store is composed beside the Card store."""
    service, store, _decisions, resident, _, card_service, _ = await _consent_world(tmp_path)
    # The production persistence exposes the Card store and service it writes through.
    service._persistence.card_store, service._persistence.card_service = store, card_service
    service.bind_conversation_registry(Registry(owner=OWNER, application=APPLICATION))
    assert getattr(service, "_conversation_slices", None) is None
    assert service._conversation_slice_parts()[0] is not None
    assert (await _check(service, resident, READ, **TURN))["granted"] is True
    assert (await _check(service, resident, POST, **TURN))["granted"] is False


@pytest.mark.asyncio
async def test_a_consent_uses_the_composed_slice_store_when_none_is_bound(tmp_path) -> None:
    """As in production: a consent from c1 reaches c1's slice with only the registry bound."""
    from connection_hub.delegated_credentials.cards.effect_targets import compose_card_effects

    service, store, _decisions, resident, _, card_service, _ = await _consent_world(tmp_path)
    service._persistence.card_store, service._persistence.card_service = store, card_service
    service.bind_conversation_registry(Registry(owner=OWNER, application=APPLICATION))
    # The composition binds the slice effect with the store the service composes.
    compose_card_effects(card_service=card_service, card_store=store, grant_store=service._store,
                         policies=None, slices=service._conversation_slice_parts()[0])
    assert getattr(service, "_conversation_slices", None) is None
    assert (await _check(service, resident, POST, **TURN))["granted"] is False
    answer = await _approve(service, resident, conversation_id="c1")
    assert answer["ok"] and answer["conversation_slice"]["updated"] is True, answer
    assert (await _check(service, resident, POST, **TURN))["granted"] is True
