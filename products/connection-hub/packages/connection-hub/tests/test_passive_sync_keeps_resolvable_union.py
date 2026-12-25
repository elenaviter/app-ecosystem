"""A passive sync keeps the Card's union minus only what no longer resolves.

A sync never narrows what was consented. When one kept resource no longer
resolves, only that resource is dropped (and logged for the Card); the rest of
the kept union stays.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from connection_hub.delegated_credentials import agent_capability_sync as sync
from connection_hub.delegated_credentials.automation_access import ResolvedCardAuthority
from connection_hub.delegated_credentials.cards.model import NamedServiceSelection

ALIGNED = "urn:aligned"
KEPT = "urn:kept"
GONE = "urn:gone"


def _aligned() -> ResolvedCardAuthority:
    return ResolvedCardAuthority(resource_grants={ALIGNED: ["a:read"]}, resource_operations={ALIGNED: ["call"]},
                                 named_service_operations=NamedServiceSelection.exact({}))


def _existing():
    return SimpleNamespace(access_id="agent-card-1", resource_grants={KEPT: ("k:read",), GONE: ("g:read",)},
                           resource_operations={KEPT: ("call",), GONE: ("call",)})


@pytest.fixture
def resolver(monkeypatch):
    calls = []

    async def resolve(service, *, resource_grants, resource_operations, named_service_operations, **kwargs):
        calls.append(set(resource_grants))
        if GONE in resource_grants:
            return ResolvedCardAuthority(error={"ok": False, "error": "delegated_resource_unknown"})
        return ResolvedCardAuthority(resource_grants={k: list(v) for k, v in resource_grants.items()},
                                     resource_operations={k: list(v) for k, v in resource_operations.items()})

    monkeypatch.setattr(sync, "resolve_agent_card_standard_authority", resolve)
    return calls


async def _keep():
    return await sync._keep_resolvable_union(None, active=None, owner_subject="owner", aligned=_aligned(),
                                             existing=_existing(), named_union={}, properties={}, account_scope={})


@pytest.mark.asyncio
async def test_one_unresolvable_resource_is_dropped_and_the_rest_of_the_union_kept(resolver, caplog):
    caplog.set_level(logging.WARNING, logger=sync.__name__)
    kept = await _keep()
    assert kept is not None
    assert set(kept.resource_grants) == {ALIGNED, KEPT}
    dropped = [r.getMessage() for r in caplog.records if "drops a kept resource" in r.getMessage()]
    assert dropped and "access_id=agent-card-1" in dropped[0] and f"resource={GONE}" in dropped[0]
    assert "delegated_resource_unknown" in dropped[0]


@pytest.mark.asyncio
async def test_a_union_that_resolves_is_kept_whole(monkeypatch):
    async def resolve(service, *, resource_grants, resource_operations, **kwargs):
        return ResolvedCardAuthority(resource_grants={k: list(v) for k, v in resource_grants.items()})

    monkeypatch.setattr(sync, "resolve_agent_card_standard_authority", resolve)
    kept = await _keep()
    assert set(kept.resource_grants) == {ALIGNED, KEPT, GONE}
