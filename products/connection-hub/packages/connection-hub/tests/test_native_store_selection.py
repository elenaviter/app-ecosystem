"""A caller state root selects its native store; absent keeps the default, nothing invalid falls back.

The macOS security-tool selection moves every service into its own namespace, so a root that selects it can never
address an item the default store wrote (a Keychain lookup is not scoped by state root). Nothing here touches a
real credential store.
"""

from __future__ import annotations

import json
import platform

import pytest
from app_foundation.secrets import MacOSSecurityToolBackend

from connection_hub.caller import services as services_module
from connection_hub.caller.authorization.session import (
    OAUTH_PROFILE_KEYRING_SERVICE,
    OAUTH_SESSION_KEYRING_SERVICE,
)
from connection_hub.caller.credentials import KEYRING_SERVICE, UnavailableCredentialStore
from connection_hub.caller.errors import CredentialError
from connection_hub.caller.native_store import (
    NATIVE_STORE_FILE,
    SECURITY_TOOL_SERVICE_SUFFIX,
    NativeStoreSelection,
    read_native_store_selection,
)
from connection_hub.caller.paths import StatePaths

DEFAULT_SERVICES = (KEYRING_SERVICE, OAUTH_SESSION_KEYRING_SERVICE, OAUTH_PROFILE_KEYRING_SERVICE)
SELECTED = {"format": "connection_hub.native_store.v1", "backend": "macos-security-tool"}


def _write(root, document):
    (root / NATIVE_STORE_FILE).write_text(document if isinstance(document, str) else json.dumps(document))


def test_no_file_is_the_default(tmp_path):
    selection = read_native_store_selection(tmp_path, platform_name="Darwin")
    assert selection.is_default and selection.native_backend() is None
    assert [selection.service(name) for name in DEFAULT_SERVICES] == list(DEFAULT_SERVICES)


def test_default_written_down_is_the_default(tmp_path):
    _write(tmp_path, {"format": "connection_hub.native_store.v1", "backend": "default"})
    assert read_native_store_selection(tmp_path, platform_name="Linux") == NativeStoreSelection()


def test_the_security_tool_selection_on_macos(tmp_path):
    _write(tmp_path, SELECTED)
    selection = read_native_store_selection(tmp_path, platform_name="Darwin")
    assert isinstance(selection.native_backend(), MacOSSecurityToolBackend)
    assert selection.service(KEYRING_SERVICE) == KEYRING_SERVICE + SECURITY_TOOL_SERVICE_SUFFIX


def test_the_selected_namespace_cannot_collide_with_any_default_service():
    selection = NativeStoreSelection(backend="macos-security-tool")
    selected = [selection.service(name) for name in DEFAULT_SERVICES]
    # Distinct from one another, and none is a service the default store writes.
    assert len(set(selected)) == len(selected)
    assert not set(selected) & set(DEFAULT_SERVICES)
    assert all(name.endswith(SECURITY_TOOL_SERVICE_SUFFIX) for name in selected)


@pytest.mark.parametrize(
    "document, reason",
    [
        ("not json", "not JSON"),
        ("[]", "exactly"),
        ({"format": "connection_hub.native_store.v1"}, "exactly"),
        ({**SELECTED, "extra": 1}, "exactly"),
        ({**SELECTED, "format": "connection_hub.native_store.v2"}, "format"),
        ({**SELECTED, "backend": "keyring"}, "backend"),
        ({**SELECTED, "backend": None}, "backend"),
        ("x" * 5000, "too large"),
    ],
)
def test_an_invalid_selection_is_refused(tmp_path, document, reason):
    _write(tmp_path, document)
    with pytest.raises(CredentialError) as refused:
        read_native_store_selection(tmp_path, platform_name="Darwin")
    assert refused.value.code == "native_store_selection_invalid"
    assert reason in refused.value.message


@pytest.mark.parametrize("other", ["Linux", "Windows"])
def test_the_security_tool_off_macos_is_unsupported(tmp_path, other):
    _write(tmp_path, SELECTED)
    with pytest.raises(CredentialError) as refused:
        read_native_store_selection(tmp_path, platform_name=other)
    assert refused.value.code == "native_store_selection_unsupported"


def test_build_caller_services_uses_the_selection_for_all_three_stores(tmp_path, monkeypatch):
    _write(tmp_path, SELECTED)
    monkeypatch.setattr(platform, "system", lambda: "Darwin")
    services = services_module.build_caller_services(paths=StatePaths(tmp_path))
    stores = (
        services.credentials._values,
        services.oauth_repository._credentials._values,
        services.oauth_profile_sessions._credentials._values,
    )
    assert [store._service for store in stores] == [name + SECURITY_TOOL_SERVICE_SUFFIX for name in DEFAULT_SERVICES]
    assert all(isinstance(store.native_backend, MacOSSecurityToolBackend) for store in stores)


def test_an_invalid_selection_leaves_the_stores_unavailable_without_falling_back(tmp_path, monkeypatch):
    _write(tmp_path, {**SELECTED, "backend": "keyring"})
    built = []
    monkeypatch.setattr(services_module, "NativeCredentialStore", lambda **kwargs: built.append(kwargs))
    services = services_module.build_caller_services(paths=StatePaths(tmp_path))
    assert built == []
    assert isinstance(services.credentials, UnavailableCredentialStore)
