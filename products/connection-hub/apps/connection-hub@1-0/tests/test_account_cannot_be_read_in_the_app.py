# SPDX-License-Identifier: MIT
"""A sign-in that can't be read just now: every way through the app says so, and asks nobody to sign in again."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from connection_hub.delegated_to_kdcube.models import ClaimResolution
from connection_hub.delegated_to_kdcube.store import CredentialUnreadable
from hub_services import hub_service
from test_github_setup import _connected, _MemoryBackend, _ops, _reach, _valid
from test_other_mailbox import EMAIL, HOST, OWNER, PASSWORD, FixtureLimits, FixtureStore
from test_project_account_mail import A, MailWorld, tools
from test_project_account_tools import World

boxes = hub_service("other_mailbox")
loans = hub_service("platform_loans")
CODE = "temporarily_unavailable"
SAID = "This account can't be read just now. Try again in a moment."
EITHER = pytest.mark.parametrize("retryable", [True, False], ids=["passes", "refused"])


def _unreadable(retryable):
    async def ensure_claim(**_):
        return ClaimResolution(ok=False, provider_id="google", claim="any", error=CODE, message=SAID, retryable=retryable)

    async def mark(_account_id):
        raise AssertionError("nothing is written on the account")
    return lambda _subject: SimpleNamespace(ensure_claim=ensure_claim, mark_account_auth_failure=mark)


@EITHER
def test_a_lent_document(retryable):
    world = World()
    world.client_of = _unreadable(retryable)
    answer = world.reads()
    assert (answer["ok"], answer["reason"], answer["message"], answer["retryable"]) == (False, CODE, SAID, retryable)
    assert world.asked == [] and world.marked == []


@EITHER
def test_a_lent_mailbox(retryable):
    world = MailWorld()
    for tool in world.gateway._tools.values():
        tool._client_of = _unreadable(retryable)
    with pytest.raises(tools.ToolRefused) as caught:
        world.invoke("search_mail", account=f"pa_{A}", query="opening")
    assert (caught.value.reason, caught.value.message, caught.value.retryable) == (CODE, SAID, retryable)


@EITHER
def test_a_mailbox_only_this_app_reads(monkeypatch, retryable):
    async def verify(*_):
        return None

    async def connects_new(*_):
        return True

    monkeypatch.setattr(boxes, "imap_call", verify)
    store = FixtureStore()
    ours = boxes.OtherMailboxes(accounts_of=lambda _: store, policy=boxes.OutboundEndpointPolicy(), limits=FixtureLimits(),
                                connects_new=connects_new)
    saved = asyncio.run(ours.connect(OWNER, {"email": EMAIL, "host": HOST, "password": PASSWORD}))
    before = dict(store.accounts)
    there = store.get_credential

    async def unreadable(_credential_id):
        raise CredentialUnreadable(retryable=retryable)

    store.get_credential = unreadable
    with pytest.raises(boxes.MailboxRefused) as caught:
        asyncio.run(ours.reader(OWNER, saved.account_id).search("opening"))
    assert (caught.value.code, caught.value.message, caught.value.retryable) == (CODE, SAID, retryable)
    service = SimpleNamespace(_mailboxes=ours)
    answer = asyncio.run(loans.PlatformLoans._read_here(service, OWNER, saved.account_id, "search", {"query": "opening"}))
    assert answer["error"] == {"code": CODE, "message": SAID, **({"retryable": True} if retryable else {})}
    store.get_credential = there
    store.secrets.clear()
    with pytest.raises(boxes.MailboxRefused, match="lender_must_sign_in_again"):
        asyncio.run(ours.reader(OWNER, saved.account_id).search("opening"))
    assert store.accounts == before


@pytest.mark.asyncio
@EITHER
async def test_what_the_github_app_may_open(monkeypatch, retryable):
    class Backend(_MemoryBackend):
        failure = None

        async def get_secret_strict(self, key, **kwargs):
            if self.failure is not None:
                raise self.failure
            return await self.get_secret(key, **kwargs)

    backend = Backend()
    ops = _ops(monkeypatch, lambda _request: pytest.fail("GitHub isn't asked"), backend=backend)
    account_id = await _connected(ops.store, _valid())
    backend.failure = ConnectionError("synthetic")
    backend.failure.retryable = retryable
    assert await _reach(ops, account_id) == {"ok": False, "error": CODE, "message": SAID, "retryable": retryable, "status": 503}
    backend.failure = None
    backend.secrets.clear()
    assert (await _reach(ops, account_id))["error"] == "reconnect_required"
