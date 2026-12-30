# SPDX-License-Identifier: MIT
"""When the last account leaves a limit, the limit allows no account: never "any account".

Through the real removal of an account, the real combining of a Card with its limit, and the broker that decides at the call.
The person has a second account of the same service all along; the agent was refused there before and is refused after.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from connection_hub.agent_account_scope import account_claim_scope_for, bind_agent_account_scope
from connection_hub.delegated_credentials.admission import AdmissionAccount, authorize_account_scope
from connection_hub.delegated_credentials.controls.effective import effective_card_authority
from connection_hub.delegated_credentials.credential_view import DelegatedCredentialView
from connection_hub.delegated_to_kdcube.broker import DelegatedToKdcubeBroker
from connection_hub.delegated_to_kdcube.models import (
    REASON_AGENT_GRANT_REQUIRED, STATUS_CONNECTED, ConnectedAccount, ConnectorApp, DelegatedToKdcubeConfig, IntegrationProvider,
    ProviderClaim,
)
from test_card_service import SUBJECT_HASH
from test_disconnect_group import ACCOUNT, PROVIDER, _current, _limited, _world

OTHER, READ = "acct-2", "mail.read"
NAMED = {PROVIDER: {ACCOUNT: (READ,)}}
BOTH = {PROVIDER: {ACCOUNT: (READ,), OTHER: (READ,)}}


async def _second_account(accounts):
    await accounts.upsert_account(ConnectedAccount(account_id=OTHER, provider_id=PROVIDER, connector_app_id="app", claims=(READ,),
                                                   status=STATUS_CONNECTED, credential_id="cred-2"))
    for credential in ("cred-2", (await accounts.get_account(ACCOUNT)).credential_id):
        await accounts.set_credential(credential, {"access_token": "made-up"})
    return DelegatedToKdcubeBroker(store=accounts, config=DelegatedToKdcubeConfig(enabled=True, providers={
        PROVIDER: IntegrationProvider(provider_id=PROVIDER, label="Mail", claims={READ: ProviderClaim(READ, label="Read")},
                                      connector_apps={"app": ConnectorApp(connector_app_id="app", provider_id=PROVIDER)})}))


async def _may(broker, scope, account_id):
    """Both gates, each with the named account; the broker also without one, when an agent leaves the choice open."""
    asked = AdmissionAccount(provider_id=PROVIDER, account_id=account_id, claims=(READ,))
    door = authorize_account_scope(DelegatedCredentialView(client_id="agent", account_scope=scope, present=True), asked).allowed
    with bind_agent_account_scope(scope, client_id="agent"):
        bound = account_claim_scope_for(PROVIDER)
    assert bound is not None, "None would mean: no limit at all"
    named = await broker.ensure_claim(provider_id=PROVIDER, claim=READ, account_id=account_id, account_claim_scope=bound)
    unnamed = await broker.ensure_claim(provider_id=PROVIDER, claim=READ, account_claim_scope=bound)
    for one in (named, unnamed):
        assert one.ok or one.error == REASON_AGENT_GRANT_REQUIRED, "refused for the limit, not for another reason"
    return door, named.ok and named.account_id == account_id, unnamed.ok and unnamed.account_id == account_id


REFUSED = (False, False, False)


async def _removed(host, names):
    result = await host.disconnect_account_in_transaction(**names, uses=(await host.account_uses(**names))["uses"])
    assert result["removed"] is True


@pytest.mark.asyncio
async def test_the_persons_own_limit(tmp_path):
    host, store, _, accounts, card, control, names = await _limited(tmp_path)
    broker = await _second_account(accounts)
    wide = replace(card, account_scope=BOTH, card_revision=card.card_revision + 1)   # the Card names both, the limit only one
    await host._persistence.card_service.commit(wide, subject_hash=SUBJECT_HASH, expected_revision=card.card_revision)
    before = effective_card_authority(wide, control).account_scope
    assert set(before[PROVIDER]) == {ACCOUNT} and await _may(broker, before, OTHER) == REFUSED
    await _removed(host, names)
    card, control = await _current(store, wide), await _current(store, control)
    assert control.account_scope == {} and set(card.account_scope[PROVIDER]) == {OTHER}
    after = effective_card_authority(card, control).account_scope
    assert after == {} and await _may(broker, after, OTHER) == REFUSED


@pytest.mark.asyncio
async def test_a_projects_limit(tmp_path):
    host, store, _, accounts, card, control, names = await _limited(tmp_path, managed=True, ref="work:project:one")
    broker = await _second_account(accounts)
    service = host._persistence.card_service
    wide = replace(card, account_scope=BOTH, card_revision=card.card_revision + 1)
    await service.commit(wide, subject_hash=SUBJECT_HASH, expected_revision=card.card_revision)
    refused = await host.disconnect_account_in_transaction(**names, uses=(await host.account_uses(**names))["uses"])
    assert refused["removed"] is False and await _current(store, control) == control, "the person can't empty it"
    emptied = replace(control, account_scope={}, card_revision=control.card_revision + 1)   # the project lets go of its last one
    await service.commit(emptied, subject_hash=SUBJECT_HASH, expected_revision=control.card_revision)
    await _removed(host, names)
    after = effective_card_authority(await _current(store, wide), await _current(store, control)).account_scope
    assert after == {} and await _may(broker, after, OTHER) == REFUSED


@pytest.mark.asyncio
async def test_an_agents_own_card(tmp_path):
    host, store, _, accounts, card, _, grantor = await _world(tmp_path)
    broker = await _second_account(accounts)
    assert await _may(broker, card.account_scope, OTHER) == REFUSED
    await _removed(host, {"grantor_subject": grantor, "provider_id": PROVIDER, "account_id": ACCOUNT})
    after = (await _current(store, card)).account_scope
    assert after == {} and await _may(broker, after, OTHER) == REFUSED


@pytest.mark.asyncio
async def test_a_limit_never_set_and_one_that_was_emptied_are_the_same(tmp_path):
    _, _, _, accounts, card, control, _ = await _limited(tmp_path, scope={})
    broker = await _second_account(accounts)
    for nothing in ({}, {PROVIDER: {}}, {PROVIDER: []}):
        scope = effective_card_authority(replace(card, account_scope=BOTH), replace(control, account_scope=nothing)).account_scope
        assert scope == {} and await _may(broker, scope, OTHER) == REFUSED
    assert await _may(broker, {}, OTHER) == REFUSED


@pytest.mark.asyncio
async def test_what_was_allowed_stays_so_and_the_gates_can_say_yes(tmp_path):
    host, store, _, accounts, card, control, names = await _limited(tmp_path, scope=BOTH)
    broker = await _second_account(accounts)
    wide = replace(card, account_scope=BOTH, card_revision=card.card_revision + 1)
    await host._persistence.card_service.commit(wide, subject_hash=SUBJECT_HASH, expected_revision=card.card_revision)
    await _removed(host, names)
    after = effective_card_authority(await _current(store, wide), await _current(store, control)).account_scope
    assert set(after[PROVIDER]) == {OTHER} and await _may(broker, after, OTHER) == (True, True, True)
