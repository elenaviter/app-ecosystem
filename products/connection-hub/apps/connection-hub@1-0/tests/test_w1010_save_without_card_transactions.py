"""A changed Save of a Card by hand works on every install (W1010).

The host's own factory and whole Save over the Card and policy fixture of
``test_local_whole_save``; only the decision store is a stand-in. Three
installs: as shipped (credentials still in Redis, Card transactions off),
credentials in PostgreSQL with them off, and with them on.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

PACKAGE_TESTS = Path(__file__).resolve().parents[3] / "packages" / "connection-hub" / "tests"
if str(PACKAGE_TESTS) not in sys.path:
    sys.path.insert(0, str(PACKAGE_TESTS))


@pytest.mark.asyncio
@pytest.mark.parametrize(("enabled", "backend", "database"), [
    (False, "redis-migration-source", True), (False, "postgresql", True), (True, "postgresql", True),
    (False, "redis-migration-source", False),
], ids=["shipped-default", "postgresql", "card-transactions-on", "no-database"])
async def test_a_changed_save_by_hand_commits_card_and_policies_together(tmp_path, monkeypatch, enabled, backend, database):
    from kdcube_ai_app.apps.chat.sdk.runtime.dynamic_module_loader import load_dynamic_module_for_path
    from test_local_whole_save import CHOICES, _save, _screen, _world

    module = load_dynamic_module_for_path(Path(__file__).resolve().parents[1] / "entrypoint.py")[1]
    fixture, store, decisions, before, after, policies, _ = await _world(tmp_path)
    persistence = fixture._persistence
    persistence.card_store = store
    persistence.card_service = fixture._card_coordinator[0].participants["connection-hub.card"]._service
    config = {"card_transactions": {"enabled": True}} if enabled else {}
    if backend == "postgresql":
        config["delegated_credentials"] = {"authority": {"backend": backend, "generation_id": "made-up"}}
    authority = module.DelegatedAuthorityConfig.from_connections(config)
    assert authority.backend == backend and module.card_transactions_enabled(config) is enabled

    def gives(value):
        async def answer(*args, **kwargs):
            return value
        return answer

    for name, value in {
        "_delegated_card_persistence": gives(persistence), "_oauth_grant_store": gives(object()),
        "_project_authorization_port": gives(None), "_project_invitation_binding_resolver": gives(None),
        "_bundle_secret_value": gives(""), "_card_decision_store": gives(decisions),
        "_card_participant_callers": gives(SimpleNamespace(authorities={})),
        "_managed_card_edit_forwarders": gives({}),
        "_connections_config": lambda _: config, "_delegated_authority_config": lambda _: authority,
        "_runtime_tenant_project": lambda _: ("synthetic", "synthetic"),
        "_delegated_catalog_resolver": lambda *_: object(), "_delegated_catalog_store": lambda _: None,
        "_invocation_policy_service": lambda _: policies, "_platform_user_id": lambda _: before.grantor_subject,
        "_protected_lifecycle_read_context": lambda _: (before.grantor_subject, "person", "synthetic", "synthetic"),
        "_durable_authority": lambda _: SimpleNamespace(oauth=object()),
    }.items():
        monkeypatch.setattr(module, name, value)
    service = await module._automation_access_service_for(SimpleNamespace(
        redis=object(), pg_pool=object() if database else None, bundle_storage_root=lambda: tmp_path), config=object())
    assert (service._managed_direct_write_refused() is not None) is enabled   # only the mode guards other writers
    _screen(service, before)
    answer = await _save(service, before, after)
    if not database:
        assert (answer["error"], answer["reason"]) == ("whole_card_save_transaction_unavailable", "postgresql_required")
        assert decisions.decisions == [] and persistence.direct == []
        return
    assert answer["ok"] is True, answer
    assert decisions.decisions == ["committed"] and persistence.direct == []
    kept = await policies.list_for_card(owner_subject=before.grantor_subject, access_id=before.access_id)
    assert {policy.authority.operation: policy.mode for policy in kept} == CHOICES
