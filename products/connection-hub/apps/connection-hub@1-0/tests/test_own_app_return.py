"""The address an own app was registered with stays with the app, through every renewal, and goes along when it is lent."""
import json

import pytest

from test_remote_mcp_entrypoint import _entrypoint_module

SHORT = "https://hub.example.test/sites/connect/callback"
REF = "remote_mcp.mcp_one.sign_in." + "a" * 32
NEW_REF = "remote_mcp.mcp_one.sign_in." + "b" * 32
APP = {"client_source": "provisioned", "client_id": "made-there", "client_secret": "kept", "access_token": "one"}


class Store(dict):
    away = False

    async def set(self, *, owner_subject, secret_ref, value):
        self[owner_subject, secret_ref] = value

    async def get(self, *, owner_subject, secret_ref):
        if self.away:
            raise ConnectionError("secrets.example")
        return self.get_now(owner_subject, secret_ref)

    def get_now(self, *which):
        return dict.get(self, which)

    async def delete(self, *, owner_subject, secret_ref):
        self.pop((owner_subject, secret_ref), None)


@pytest.fixture(scope="module")
def kept_return_store():
    return _entrypoint_module().ReturnKept


async def write(store, value, ref=REF, owner="ana"):
    await store.set(owner_subject=owner, secret_ref=ref, value=json.dumps(value) if isinstance(value, dict) else value)


def read(store, ref=REF, owner="ana"):
    return json.loads(store.get_now(owner, ref))


@pytest.mark.asyncio
async def test_an_app_is_kept_with_the_address_and_a_renewed_access_carries_it_on(kept_return_store):
    store = Store()
    await write(kept_return_store(store, SHORT), APP)
    assert read(store) == {**APP, "callback_url": SHORT}
    await write(kept_return_store(store), {**APP, "access_token": "two"})   # the renewal knows nothing of it
    assert read(store) == {**APP, "access_token": "two", "callback_url": SHORT}


@pytest.mark.asyncio
async def test_an_app_from_before_has_none_and_gets_none(kept_return_store):
    store = Store()
    await write(kept_return_store(store), APP)
    await write(kept_return_store(store), {**APP, "access_token": "two"})
    assert read(store) == {**APP, "access_token": "two"}


@pytest.mark.asyncio
@pytest.mark.parametrize("other", [{"client_id": "another"}, {"client_source": "dcr"}, {"client_source": ""}])
async def test_another_app_in_its_place_does_not_take_the_address(kept_return_store, other):
    store = Store()
    await write(kept_return_store(store, SHORT), APP)
    await write(kept_return_store(store), {**APP, **other})
    assert read(store) == {**APP, **other}


@pytest.mark.asyncio
@pytest.mark.parametrize("ref, value", [
    (REF, {**APP, "client_source": "dcr"}), (REF, "a-plain-key"), (REF, "[1]"), (REF, ""),
    ("remote_mcp.oauth_state." + "a" * 32, APP), ("remote_mcp.mcp_one.key." + "a" * 32, APP)])
async def test_everything_else_is_written_as_it_is(kept_return_store, ref, value):
    store = Store()
    await write(kept_return_store(store, SHORT), value, ref)
    assert store.get_now("ana", ref) == (json.dumps(value) if isinstance(value, dict) else value)


@pytest.mark.asyncio
async def test_a_renewed_access_is_kept_even_when_the_one_before_can_not_be_read(kept_return_store, caplog):
    store = Store()
    await write(kept_return_store(store, SHORT), APP)
    store.away = True
    await write(kept_return_store(store), {**APP, "access_token": "two"})
    assert read(store)["access_token"] == "two"
    assert "wasn't carried on: ConnectionError" in caplog.text and "kept" not in caplog.text


@pytest.mark.asyncio
async def test_one_persons_app_says_nothing_about_anothers(kept_return_store):
    store = Store()
    await write(kept_return_store(store, SHORT), APP)
    await write(kept_return_store(store), APP, owner="ben")
    await write(kept_return_store(store), APP, ref=NEW_REF)
    assert "callback_url" not in read(store, owner="ben") and "callback_url" not in read(store, NEW_REF)
