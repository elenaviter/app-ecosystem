# SPDX-License-Identifier: MIT
"""Settings without marks for a first sign-in: the catalog's answer is what it was, with four fields beside it."""

from __future__ import annotations

from types import SimpleNamespace

from connection_hub.delegated_to_kdcube import providers as _providers  # noqa: F401 - registers the adapters
from connection_hub.delegated_to_kdcube.models import DelegatedToKdcubeConfig
from connection_hub.delegated_to_kdcube.operations import DelegatedToKdcubeOperations

CLAIM = {"claim_id": "shelf:read", "label": "Read", "description": "Reads the shelf", "provider_scopes": ["read"]}
APP = {"label": "App", "enabled": True, "client_id": "made-up", "allowed_claims": ["shelf:read"]}


def settings(adapter: str) -> dict:
    return {"label": "Shelf", "adapter": adapter, "enabled": True, "connector_apps": {"app": APP},
            "claims": {"shelf:read": {key: value for key, value in CLAIM.items() if key != "claim_id"}}}


async def answer(providers: dict) -> dict:
    async def none(**_kwargs):
        return []

    operations = object.__new__(DelegatedToKdcubeOperations)
    operations.config = DelegatedToKdcubeConfig.from_config({"enabled": True, "providers": providers})
    operations.store = SimpleNamespace(user_id="ana", list_accounts=none)
    return await operations.catalog()


async def test_only_four_fields_come_beside_what_was_there():
    said = await answer({"shelf": settings("oauth2.generic"), "attic": settings("email.imap_smtp_app_password"),
                                 "gone": settings("nobody.knows")})
    assert set(said) == {"ok", "enabled", "providers", "accounts"}
    assert [(one.pop("position"), one.pop("sign_in")) for one in (said["providers"][key] for key in ("shelf", "attic", "gone"))] == [
        (0, "window"), (1, "password"), (2, "")]
    for provider in said["providers"].values():
        [claim] = provider["claims"].values()
        assert (claim.pop("first_sign_in"), claim.pop("opens_mailbox")) == (False, False)
        assert claim == CLAIM
        assert set(provider) == {"provider_id", "label", "adapter", "enabled", "connector_apps", "claims", "adapter_config", "oauth"}
        assert provider["connector_apps"]["app"]["client_id"] == "made-up"
        assert provider["connector_apps"]["app"]["allowed_claims"] == ["shelf:read"]

