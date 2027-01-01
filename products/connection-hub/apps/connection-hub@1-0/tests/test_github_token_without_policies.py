"""An agent's GitHub token is issued without reading its card's invocation policies, and to nobody else than before."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from kdcube_ai_app.apps.chat.sdk.runtime.dynamic_module_loader import load_dynamic_module_for_path

OWNER, CARD, CLIENT = "platform-user-2", "agent-card-1", "agent-client-1"
ASKED = {"project_ref": "work:project:example", "repository": "example-org/example"}


@pytest.fixture
def module():
    _name, loaded = load_dynamic_module_for_path(Path(__file__).resolve().parents[1] / "entrypoint.py")
    return loaded


class Issuer:
    """The issuer after the card check, with the project's answer as the test sets it."""

    allowed, asked = True, []

    def __init__(self, *, access, authorize, **_rest):
        self.access = access

    async def issue(self, **fields):
        type(self).asked.append(fields)
        if not type(self).allowed:
            return {"ok": False, "error": "project_github_not_allowed", "status": 403}
        return {"ok": True, "token": "example-token"}


def issue(module, monkeypatch, *, card, allowed=True, denial=None):
    """One call of the route as the live app serves it: the request already carries a service that knows policies."""

    built = []

    async def bind(_entrypoint, request):
        request.state.automation_access_factory = lambda: pytest.fail("the request's own service reads every policy")

    async def service_for(_entrypoint, config, *, with_policies=True):
        built.append((config, with_policies))

        async def card_for_access_id(*, grantor_subject, access_id):
            assert (grantor_subject, access_id) == (OWNER, CARD)
            return card

        return SimpleNamespace(card_for_access_id=card_for_access_id)

    async def authenticate(_request, _token):
        return denial

    Issuer.allowed, Issuer.asked = allowed, []
    view = SimpleNamespace(present=True, grantor_user_id=OWNER, registry_access_id=CARD, client_id=CLIENT)
    for name, value in {
        "_bind_delegated_client_request_config": bind, "_automation_access_service_for": service_for,
        "card_bearer": lambda _request: "bearer", "authenticate_card_bearer": authenticate,
        "forget_card_bearer": lambda _request: None, "oauth_delegated_config": lambda _request: "the request's config",
        "DelegatedCredentialView": SimpleNamespace(from_request=lambda _request: view), "AgentGitHubTokenIssuer": Issuer,
        "delegated_to_kdcube_config": lambda _props: None, "descriptor_github_authorizer": lambda *_a, **_k: None,
        "_delegated_to_kdcube_refresh_lock": lambda _entrypoint: None, "_audit_request_id": lambda _request: "request-1",
    }.items():
        assert hasattr(module, name), name
        monkeypatch.setattr(module, name, value)
    request = SimpleNamespace(state=SimpleNamespace())
    route = module.ConnectionHubEntrypoint.project_agent_github_token_issue
    answer = asyncio.run(route(SimpleNamespace(bundle_props={}), data=dict(ASKED), request=request))
    return answer, built


def test_the_route_builds_its_own_service_without_policies(module, monkeypatch):
    answer, built = issue(module, monkeypatch, card=SimpleNamespace(client_id=CLIENT))

    assert answer == {"ok": True, "token": "example-token"}
    assert built == [("the request's config", False)]
    assert Issuer.asked == [{"grantor_subject": OWNER, "access_id": CARD, "request_id": "request-1", **ASKED}]


@pytest.mark.parametrize("card", [None, SimpleNamespace(client_id="another-client")])
def test_a_withdrawn_card_and_another_client_s_card_get_no_token(module, monkeypatch, card):
    """The card read answers None for a card that was withdrawn or belongs to somebody else."""

    answer, _ = issue(module, monkeypatch, card=card)

    assert answer == {"ok": False, "error": "agent_card_not_found", "status": 403}
    assert Issuer.asked == []


def test_an_agent_whose_project_does_not_allow_it_gets_no_token(module, monkeypatch):
    answer, _ = issue(module, monkeypatch, card=SimpleNamespace(client_id=CLIENT), allowed=False)

    assert answer["ok"] is False and "token" not in answer and len(Issuer.asked) == 1


def test_a_refused_bearer_never_reaches_the_card(module, monkeypatch):
    answer, built = issue(module, monkeypatch, card=SimpleNamespace(client_id=CLIENT), denial="refused")

    assert (answer, built, Issuer.asked) == ("refused", [], [])
