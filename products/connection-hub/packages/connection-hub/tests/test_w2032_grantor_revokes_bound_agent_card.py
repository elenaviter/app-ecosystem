"""W2032: retiring an agent revokes its Card, bound to a project or not, asked by its grantor alone.

The operator, 18 Dec 2026 20:27Z: "the only what this operation must require is the logged in user", and 20:33Z:
"its revoke the agent card". W578 refuses a direct revoke of any Card bound under a Control while Card transactions
are on; an agent or automation Card's own grantor, acting as themselves, now passes that guard. A person's My Card,
another bound Card, a hosted resident Card and a host acting for another person keep W578's refusal. A transaction
that has the Card prepared still fences the revoke in the store (``assert_pointer_replaceable``,
``card_transaction_unresolved``, pinned by the W578 store tests).
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from connection_hub.delegated_credentials import automation_access as module
from connection_hub.delegated_credentials.automation_access import AutomationAccessService
from connection_hub.delegated_credentials.cards.identity import CARD_KIND_AGENT, CARD_KIND_AUTOMATION

USER = {"user_id": "platform-user-1"}


class _PastTheGuard(Exception):
    pass


def _service(record) -> AutomationAccessService:
    service = AutomationAccessService.__new__(AutomationAccessService)

    async def load(access_id, *, grantor_subject):
        return record, module.CARD_STATE_ACTIVE

    def issuer_managed(_record):
        raise _PastTheGuard()

    service._load_record_any_state = load
    service._issuer_managed = issuer_managed
    service.bind_card_coordinator(object(), intents=object(), decisions=object())
    return service


def _record(*, card_kind=CARD_KIND_AGENT, source="oauth", issuer_kind="application", grantor=None):
    return SimpleNamespace(grantor_subject=grantor or module._subject_from_user(USER), card_kind=card_kind,
                           source=source, control_card=SimpleNamespace(issuer_kind=issuer_kind, issuer_ref="p"),
                           issuer_kind="")


@pytest.fixture(autouse=True)
def _plain_authority(monkeypatch):
    from connection_hub.delegated_credentials import managed_card_edit_forward

    monkeypatch.setattr(module, "card_authority_from_record", lambda record: record)
    monkeypatch.setattr(managed_card_edit_forward, "managed_my_card_owner", lambda authority: None)


@pytest.mark.asyncio
@pytest.mark.parametrize("card_kind,source", [(CARD_KIND_AGENT, "oauth"), (CARD_KIND_AGENT, "agent"),
                                              (CARD_KIND_AUTOMATION, "oauth")])
async def test_the_grantor_ends_their_own_bound_agent_card(card_kind, source):
    with pytest.raises(_PastTheGuard):  # past W578's guard, on to the ordinary revoke and its store fence
        await _service(_record(card_kind=card_kind, source=source)).revoke_access(USER, access_id="card-1")


@pytest.mark.asyncio
async def test_a_host_acting_for_another_person_is_still_refused():
    service = _service(_record())
    service._issuer_actor_subject_bound, service._issuer_actor_subject = True, "platform-user-2"
    result = await service.revoke_access(USER, access_id="card-1")
    assert result["error"] == "card_transactions_direct_write_refused" and result["status"] == 409


@pytest.mark.asyncio
async def test_a_persons_my_card_is_still_refused(monkeypatch):
    from connection_hub.delegated_credentials import managed_card_edit_forward

    monkeypatch.setattr(managed_card_edit_forward, "managed_my_card_owner",
                        lambda authority: ("work:project:p", "platform-user-1"))
    result = await _service(_record(card_kind="person", source="")).revoke_access(USER, access_id="card-1")
    assert result["error"] == "card_transactions_direct_write_refused"
    assert result["reason"] == "managed_card_revoke_requires_project_removal"


@pytest.mark.asyncio
async def test_another_bound_card_is_still_refused():
    result = await _service(_record(card_kind="person", source="")).revoke_access(USER, access_id="card-1")
    assert result["error"] == "card_transactions_direct_write_refused"
    assert result["reason"] == "managed_card_revoke_requires_project"


@pytest.mark.asyncio
async def test_a_hosted_resident_card_is_still_refused():
    record = _record(issuer_kind=module.AGENT_DESCRIPTOR_ISSUER_KIND)
    result = await _service(record).revoke_access(USER, access_id="card-1")
    assert result["error"] == "card_transactions_direct_write_refused"
