from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from kdcube_ai_app.apps.chat.sdk.runtime.dynamic_module_loader import (
    load_dynamic_module_for_path,
)


def _entrypoint_module():
    bundle_root = Path(__file__).resolve().parents[1]
    _name, module = load_dynamic_module_for_path(bundle_root / "entrypoint.py")
    return module


class _Access:
    def __init__(self):
        self.create_calls = []
        self.revoke_calls = []

    async def list_access(self, _user):
        return {
            "ok": True,
            "platform_user_id": "user-1",
            "items": [
                {
                    "access_id": "access-1",
                    "resource_operations": {
                        "urn:example:service": ["records.read", "records.delete"]
                    },
                    "account_scope": {
                        "slack": {"account-1": ["files:write"]}
                    },
                }
            ],
            "resources": [],
            "grant_options": [],
        }

    async def create_access(self, user, **kwargs):
        self.create_calls.append((user, kwargs))
        return {
            "ok": True,
            "access": {
                "access_id": "aut-secret-1",
                "resource_operations": kwargs.get("resource_operations") or {},
            },
            "access_token": "not-returned-until-policies-exist",
        }

    async def revoke_access(self, user, *, access_id, expected_access_id=None, expected_card_revision=None):
        self.revoke_calls.append((user, access_id))
        return {"ok": True, "removed": True}


class _Policy:
    def __init__(self, authority, mode="once", revision=1):
        self.authority = authority
        self.mode = mode
        self.revision = revision

    def to_public_dict(self):
        return {
            "policy_id": "invpol-demo",
            "authority": self.authority.to_dict(),
            "mode": self.mode,
            "revision": self.revision,
            "state": "available",
            "remaining": 1 if self.mode == "once" else None,
        }


class _Policies:
    def __init__(self):
        self.set_calls = []
        self.policy = None

    async def set_policy(self, **kwargs):
        self.set_calls.append(kwargs)
        self.policy = _Policy(kwargs["authority"], kwargs["mode"])
        return self.policy

    async def list_for_card(self, **_kwargs):
        return [self.policy] if self.policy is not None else []

    async def list_for_cards(self, *, access_ids, **_kwargs):
        return {
            access_id: [self.policy] if self.policy is not None else []
            for access_id in access_ids
        }


@pytest.fixture()
def entrypoint(monkeypatch):
    module = _entrypoint_module()
    access = _Access()
    policies = _Policies()
    monkeypatch.setattr(module, "_platform_user_payload", lambda *_args, **_kwargs: {"sub": "user-1"})

    async def _access_service(*_args):
        return access

    monkeypatch.setattr(module, "_automation_access_service", _access_service)
    monkeypatch.setattr(module, "_invocation_policy_service", lambda *_args: policies)
    instance = module.ConnectionHubEntrypoint.__new__(module.ConnectionHubEntrypoint)
    return SimpleNamespace(
        module=module,
        instance=instance,
        access=access,
        policies=policies,
    )


@pytest.mark.asyncio
async def test_revoke_forwards_only_exact_target_preconditions_not_browser_issuer_inputs(entrypoint):
    entrypoint.access.revoke_access = AsyncMock(return_value={"ok": True, "removed": True})
    await entrypoint.module.ConnectionHubEntrypoint.delegated_access_revoke(
        entrypoint.instance, data={"access_id": "access-1", "expected_access_id": "access-1",
            "expected_card_revision": 3, "request_id": "browser-request",
            "_issuer_request_id": "browser-private-request", "_issuer_context_ref": "browser-context",
            "_issuer_decision": {"allowed": True}, "service_proof": "browser-proof"})
    entrypoint.access.revoke_access.assert_awaited_once_with(
        {"sub": "user-1"}, access_id="access-1", expected_access_id="access-1",
        expected_card_revision=3)


@pytest.mark.asyncio
@pytest.mark.parametrize("revision", [True, 1.1, "1"])
async def test_revoke_does_not_coerce_malformed_revision_into_valid_int(entrypoint, revision):
    entrypoint.access.revoke_access = AsyncMock(return_value={"ok": False})
    await entrypoint.module.ConnectionHubEntrypoint.delegated_access_revoke(
        entrypoint.instance, data={"access_id": "access-1", "expected_access_id": "access-1",
            "expected_card_revision": revision})
    forwarded = entrypoint.access.revoke_access.call_args.kwargs["expected_card_revision"]
    assert type(forwarded) is type(revision) and forwarded == revision


@pytest.mark.asyncio
async def test_card_operation_policy_is_owner_scoped_and_returned_in_listing(entrypoint):
    response = await entrypoint.module.ConnectionHubEntrypoint.delegated_invocation_policy_set(
        entrypoint.instance,
        data={
            "access_id": "access-1",
            "resource": "urn:example:service",
            "operation": "records.delete",
            "mode": "once",
            "expected_revision": 0,
        },
    )
    listing = await entrypoint.module.ConnectionHubEntrypoint.delegated_access_list(
        entrypoint.instance
    )

    assert response["ok"] is True
    call = entrypoint.policies.set_calls[0]
    assert call["owner_subject"] == "user-1"
    assert call["authority"].to_dict() == {
        "access_id": "access-1",
        "resource": "urn:example:service",
        "surface": "outer",
        "operation": "records.delete",
    }
    assert call["expected_revision"] == 0
    assert listing["items"][0]["invocation_policies"][0]["mode"] == "once"


@pytest.mark.asyncio
async def test_policy_cannot_be_attached_to_an_operation_absent_from_the_card(entrypoint):
    response = await entrypoint.module.ConnectionHubEntrypoint.delegated_invocation_policy_set(
        entrypoint.instance,
        data={
            "access_id": "access-1",
            "resource": "urn:example:service",
            "operation": "records.publish",
            "mode": "once",
        },
    )

    assert response == {
        "ok": False,
        "error": "invocation_policy_operation_not_granted",
        "status": 409,
    }
    assert entrypoint.policies.set_calls == []


@pytest.mark.asyncio
async def test_account_specific_policy_requires_that_exact_card_binding(entrypoint):
    response = await entrypoint.module.ConnectionHubEntrypoint.delegated_invocation_policy_set(
        entrypoint.instance,
        data={
            "access_id": "access-1",
            "resource": "urn:example:service",
            "operation": "records.delete",
            "mode": "always",
            "account": {
                "provider_id": "slack",
                "account_id": "account-2",
            },
        },
    )

    assert response["error"] == "invocation_policy_account_not_granted"
    assert entrypoint.policies.set_calls == []


@pytest.mark.asyncio
async def test_manual_secret_card_sets_every_policy_before_returning_bearer(entrypoint):
    resource = (
        "urn:kdcube:management:secret:tenant-a:project-a:"
        "platform:_:platform.services.brave.api_key"
    )
    response = await entrypoint.module.ConnectionHubEntrypoint.delegated_access_create(
        entrypoint.instance,
        data={
            "label": "Secret operator",
            "resource_grants": {resource: ["kdcube.management.secret.value.write"]},
            "resource_operations": {
                resource: [
                    "kdcube.management.secret.metadata.read",
                    "kdcube.management.secret.value.write",
                ]
            },
            "invocation_policies": {
                resource: {
                    "kdcube.management.secret.metadata.read": "once",
                    "kdcube.management.secret.value.write": "always",
                }
            },
        },
    )

    assert response["ok"] is True
    assert response["access_token"] == "not-returned-until-policies-exist"
    assert [call["mode"] for call in entrypoint.policies.set_calls] == [
        "once",
        "always",
    ]
    assert all(call["authority"].access_id == "aut-secret-1" for call in entrypoint.policies.set_calls)
    assert response["access"]["invocation_policies"]


@pytest.mark.asyncio
async def test_manual_secret_card_requires_modes_and_broad_scope_rejects_once(entrypoint):
    exact = (
        "urn:kdcube:management:secret:tenant-a:project-a:"
        "platform:_:platform.services.brave.api_key"
    )
    missing = await entrypoint.module.ConnectionHubEntrypoint.delegated_access_create(
        entrypoint.instance,
        data={
            "resource_grants": {exact: ["kdcube.management.secret.value.write"]},
            "resource_operations": {
                exact: ["kdcube.management.secret.value.write"]
            },
        },
    )
    broad = exact.rsplit(".", 1)[0] + ".*"
    rejected = await entrypoint.module.ConnectionHubEntrypoint.delegated_access_create(
        entrypoint.instance,
        data={
            "resource_grants": {broad: ["kdcube.management.secret.value.write"]},
            "resource_operations": {
                broad: ["kdcube.management.secret.value.write"]
            },
            "invocation_policies": {
                broad: {"kdcube.management.secret.value.write": "once"}
            },
        },
    )

    assert missing["error"] == "invalid_delegated_access_request"
    assert "require Once or Always" in missing["message"]
    assert rejected["error"] == "invalid_delegated_access_request"
    assert "broad_secret_selector_requires_always" in rejected["message"]
    assert entrypoint.access.create_calls == []


@pytest.mark.asyncio
async def test_the_list_can_leave_the_policies_out_and_then_reads_none(entrypoint):
    entrypoint.policies.list_for_cards = AsyncMock(side_effect=AssertionError("no policy may be read"))

    listing = await entrypoint.module.ConnectionHubEntrypoint.delegated_access_list(
        entrypoint.instance, invocation_policies="omit"
    )

    assert listing["ok"] is True
    assert [item["access_id"] for item in listing["items"]] == ["access-1"]
    assert "invocation_policies" not in listing["items"][0]


@pytest.mark.asyncio
async def test_the_policies_of_named_cards_are_read_for_the_signed_in_person(entrypoint):
    policy = SimpleNamespace(to_public_dict=lambda: {"mode": "once"})
    entrypoint.policies.list_for_cards = AsyncMock(return_value={"access-1": [policy], "access-2": []})

    answer = await entrypoint.module.ConnectionHubEntrypoint.delegated_invocation_policies_read(
        entrypoint.instance,
        data={"access_ids": ["access-1", "access-2", "access-1"], "owner_subject": "somebody-else"},
    )

    assert answer == {"ok": True, "invocation_policies": {"access-1": [{"mode": "once"}], "access-2": []}}
    entrypoint.policies.list_for_cards.assert_awaited_once_with(
        owner_subject="user-1", access_ids=["access-1", "access-2"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "named, error",
    [
        (None, "access_ids_invalid"),
        ("access-1", "access_ids_invalid"),
        ([""], "access_ids_invalid"),
        ([{"access_id": "access-1"}], "access_ids_invalid"),
        ([f"access-{index}" for index in range(51)], "access_ids_too_many"),
    ],
)
async def test_the_policy_read_refuses_other_input_and_a_whole_list(entrypoint, named, error):
    entrypoint.policies.list_for_cards = AsyncMock()

    answer = await entrypoint.module.ConnectionHubEntrypoint.delegated_invocation_policies_read(
        entrypoint.instance, data={"access_ids": named}
    )

    assert (answer["ok"], answer["error"], answer["status"]) == (False, error, 400)
    entrypoint.policies.list_for_cards.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_policy_read_needs_a_signed_in_person(entrypoint, monkeypatch):
    monkeypatch.setattr(entrypoint.module, "_platform_user_payload", lambda *_args, **_kwargs: None)

    answer = await entrypoint.module.ConnectionHubEntrypoint.delegated_invocation_policies_read(
        entrypoint.instance, data={"access_ids": ["access-1"]}
    )

    assert answer == {"ok": False, "error": "delegated_access_requires_authenticated_user"}
