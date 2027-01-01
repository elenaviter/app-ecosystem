# SPDX-License-Identifier: MIT
"""What an app needs to offer "Connect" for any provider stands in the catalog's answer."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from connection_hub.delegated_to_kdcube import providers as _providers  # noqa: F401 - registers the adapters
from connection_hub.delegated_to_kdcube.models import DelegatedToKdcubeConfig, ProviderClaim
from connection_hub.delegated_to_kdcube.operations import DelegatedToKdcubeOperations

TEMPLATE = Path(__file__).resolve().parents[3] / "apps/connection-hub@1-0/config/bundles.template.yaml"


async def catalog(providers):
    async def none(**_kwargs):
        return []

    operations = object.__new__(DelegatedToKdcubeOperations)
    operations.config = DelegatedToKdcubeConfig.from_config({"enabled": True, "providers": providers})
    operations.store = SimpleNamespace(user_id="ana", list_accounts=none)
    return (await operations.catalog())["providers"]


async def test_a_provider_nobody_built_anything_for_says_how_it_is_connected():
    said = await catalog({
        "shelf": {"label": "Made-up shelf", "adapter": "oauth2.generic", "claims": {
            "shelf:read": {"provider_scopes": ["read"], "first_sign_in": True}, "shelf:write": {"provider_scopes": ["write"]}}},
        "attic": {"label": "Attic", "adapter": "email.imap_smtp_app_password", "claims": {"attic:read": {"opens_mailbox": True}}},
        "gone": {"label": "Gone", "adapter": "nobody.knows"},
    })
    assert [(one["label"], one["position"], one["sign_in"]) for one in sorted(said.values(), key=lambda one: one["position"])] == [
        ("Made-up shelf", 0, "window"), ("Attic", 1, "password"), ("Gone", 2, "")]
    assert {key: one["first_sign_in"] for key, one in said["shelf"]["claims"].items()} == {"shelf:read": True, "shelf:write": False}
    assert said["attic"]["claims"]["attic:read"]["opens_mailbox"] is True


@pytest.mark.parametrize("value", [None, False, "true", "yes", 1])
def test_only_a_plain_true_marks_a_right(value):
    for claim in (ProviderClaim.from_config("a", {"first_sign_in": value, "opens_mailbox": value}),
                  ProviderClaim.from_dict({"claim_id": "a", "first_sign_in": value, "opens_mailbox": value})):
        assert (claim.first_sign_in, claim.opens_mailbox) == (False, False)


def test_every_provider_we_ship_asks_a_first_account_for_reading_only():
    [connections] = [one["config"]["connections"] for one in yaml.safe_load(TEMPLATE.read_text())["bundles"]["items"]
                     if "delegated_to_kdcube" in one.get("config", {}).get("connections", {})]
    config = DelegatedToKdcubeConfig.from_config(connections["delegated_to_kdcube"])
    assert config.providers
    for provider in config.providers.values():
        first = [claim for claim in provider.claims.values() if claim.first_sign_in]
        assert first, f"{provider.provider_id} can't be connected: no right is marked for a first account"
        for claim in first:
            words = f"{claim.claim_id} {claim.label} {claim.description}".lower().replace(":", " ").split()
            assert not {"write", "send", "post", "publish", "edit", "create", "comment", "delete"} & set(words), claim.claim_id
