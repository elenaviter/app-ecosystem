"""The listener for withdrawn access ends with the load that started it.

It keeps one connection of the process's database pool for as long as it runs. Left behind at
a reload, it holds that connection for good, and the program of before stays at work: after a
few reloads the pool is empty and nothing in the process gets an answer.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from kdcube_ai_app.apps.chat.sdk.runtime.dynamic_module_loader import load_dynamic_module_for_path
from kdcube_ai_app.infra.plugin import bundle_loader


class _Connection:
    def __init__(self) -> None:
        self.listeners: list = []

    async def add_listener(self, _channel, callback) -> None:
        self.listeners.append(callback)

    async def remove_listener(self, _channel, callback) -> None:
        self.listeners.remove(callback)

    def add_termination_listener(self, _callback) -> None: ...

    def remove_termination_listener(self, _callback) -> None: ...

    def is_closed(self) -> bool:
        return False

    async def fetch(self, *_args) -> list:
        return []


class _Pool:
    def __init__(self) -> None:
        self.out: list[_Connection] = []

    @asynccontextmanager
    async def acquire(self):
        connection = _Connection()
        self.out.append(connection)
        try:
            yield connection
        finally:
            assert connection.listeners == []
            self.out.remove(connection)


async def _nothing(*_args, **_kwargs):
    return None


@pytest.fixture
def module(monkeypatch):
    loaded = load_dynamic_module_for_path(Path(__file__).resolve().parents[1] / "entrypoint.py")[1]
    monkeypatch.setattr(loaded.BaseEntrypoint, "on_bundle_load", _nothing)
    store = SimpleNamespace(ensure_schema=_nothing)
    for name in ("launch_consent_store", "card_succession_store", "_project_account_switch", "_project_server_loans",
                 "_service_names", "_mail_recipients", "_waiting_calls", "_upload_acts", "_lent_app_store",
                 "_server_traffic_receipts"):
        monkeypatch.setattr(loaded, name, lambda *_args, **_kwargs: store)
    monkeypatch.setattr(loaded, "_project_account_stores", lambda _self: ())
    monkeypatch.setattr(loaded, "_runtime_tenant_project", lambda _self: ("t1", "p1"))
    monkeypatch.setattr(loaded, "_project_accounts_config", lambda _self: SimpleNamespace(mail_settings_incomplete=False))
    monkeypatch.setattr(loaded, "_project_servers_config", lambda _self: SimpleNamespace(
        reusable_access=None, all_calls_from_here=False, empty_rights_outcome_wait=60))
    monkeypatch.setattr(loaded, "_project_account_authority", lambda _self: ("board@1-0", None))
    monkeypatch.setattr(loaded, "_application_rights_core", lambda _self: (SimpleNamespace(), SimpleNamespace))
    monkeypatch.setattr(loaded, "_delegated_authority_config", lambda _self: SimpleNamespace(backend="", generation_id=""))
    for name in ("_recover_connector_rights_changes", "_activate_card_rows", "_ensure_request_authenticators",
                 "_repair_legacy_project_bindings"):
        monkeypatch.setattr(loaded, name, _nothing)
    rights = loaded.application_rights.PostgresApplicationRights
    monkeypatch.setattr(rights, "ensure_schema", _nothing)
    monkeypatch.setattr(rights, "set_issuance", _nothing)
    bundle_loader.clear_bundle_loader_caches()
    yield loaded
    bundle_loader.clear_bundle_loader_caches()


@pytest.mark.asyncio
async def test_each_reload_gives_the_listeners_connection_back(module, tmp_path) -> None:
    pool = _Pool()
    spec = bundle_loader.BundleSpec(id="connection-hub@1-0", path=str(tmp_path / "hub"), module="entrypoint")
    context = SimpleNamespace(actor=SimpleNamespace(tenant_id="t1", project_id="p1"), meta=None)

    class Hub(module.ConnectionHubEntrypoint):
        bundle_props: dict = {}

        def __init__(self) -> None:
            self.pg_pool = pool

    for _load in range(3):
        await bundle_loader._run_bundle_on_load_hook(
            instance=Hub(), mod=SimpleNamespace(), spec=spec, comm_context=context, pg_pool=pool, redis=None,
            config=SimpleNamespace(ai_bundle_spec=SimpleNamespace(id=spec.id), log_level="INFO"))
        for _ in range(50):
            await asyncio.sleep(0)
        assert len(pool.out) == 1 and len(pool.out[0].listeners) == 1  # this load's own, and no other

        bundle_loader.evict_bundle_scope(spec, drop_sys_modules=False)  # what a reload does
        for _ in range(50):
            await asyncio.sleep(0)
        assert pool.out == []


@pytest.mark.asyncio
async def test_what_the_start_accepted_holds_for_every_later_object_and_ends_with_a_refusal(module, monkeypatch) -> None:
    """The platform makes a new entrypoint for each request: the setting may not stay on the one that started."""
    asked = module.application_rights.IssuanceSettings(1, True, False)
    monkeypatch.setattr(module, "_project_servers_config", lambda _self: SimpleNamespace(
        reusable_access=asked, all_calls_from_here=False, empty_rights_outcome_wait=60))
    monkeypatch.setattr(module, "_application_rights_core", lambda _self: None)
    accepted = True

    async def set_issuance(_self, *, application, settings):
        assert (application, settings) == ("board@1-0", asked)
        return accepted

    monkeypatch.setattr(module.application_rights.PostgresApplicationRights, "set_issuance", set_issuance)

    class Hub(module.ConnectionHubEntrypoint):
        bundle_props: dict = {}

        def __init__(self) -> None:
            self.pg_pool = _Pool()

    await Hub().on_bundle_load()
    assert module._ACCEPTED_ISSUANCE == {("t1", "p1"): asked}
    accepted = False   # another process holds a newer setting: nothing is kept any more
    await Hub().on_bundle_load()
    assert module._ACCEPTED_ISSUANCE == {}
