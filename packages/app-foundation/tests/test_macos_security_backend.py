"""The macOS security-tool backend issues the Go caller's exact commands, and refuses what it cannot store safely.

Every test drives a recording runner: nothing here runs ``/usr/bin/security`` or touches a Keychain.
"""

from __future__ import annotations

import subprocess

import pytest
from app_foundation.secrets import MacOSSecurityToolBackend, NativeSecretError, NativeSecretValueStore
from app_foundation.secrets.macos_security import SECURITY_TOOL, quote_for_security
from keyring.errors import KeyringError, PasswordDeleteError


class _Runner:
    def __init__(self, *, returncode: int = 0, stdout: str = "", stderr: str = "", timeout: bool = False) -> None:
        self.calls: list[dict] = []
        self.returncode, self.stdout, self.stderr, self.timeout = returncode, stdout, stderr, timeout

    def __call__(self, argv, **kwargs):
        self.calls.append({"argv": list(argv), **kwargs})
        if self.timeout:
            raise subprocess.TimeoutExpired(argv, kwargs.get("timeout"))
        return subprocess.CompletedProcess(argv, self.returncode, self.stdout, self.stderr)


def test_quoting_matches_the_go_caller():
    # Inside single quotes the security -i reader treats a backslash as an escape (measured on macOS 14).
    assert quote_for_security("plain") == "'plain'"
    assert quote_for_security("it's") == "'it\\'s'"
    assert quote_for_security("a\\b") == "'a\\\\b'"


def test_read_uses_find_generic_password_with_no_value_in_argv():
    runner = _Runner(stdout="value-1\n")
    backend = MacOSSecurityToolBackend(runner=runner)
    assert backend.get_password("svc", "acct") == "value-1"
    [call] = runner.calls
    assert call["argv"] == [SECURITY_TOOL, "find-generic-password", "-s", "svc", "-a", "acct", "-w"]
    assert call["timeout"] == 20.0


def test_read_of_a_missing_item_is_none_and_other_failures_raise():
    assert MacOSSecurityToolBackend(runner=_Runner(returncode=44)).get_password("svc", "acct") is None
    with pytest.raises(KeyringError):
        MacOSSecurityToolBackend(runner=_Runner(returncode=51)).get_password("svc", "acct")


def test_write_sends_one_line_on_stdin_and_keeps_the_value_out_of_argv():
    runner = _Runner()
    MacOSSecurityToolBackend(runner=runner).set_password("svc", "acct", "s3cret'value")
    [call] = runner.calls
    assert call["argv"] == [SECURITY_TOOL, "-i"]
    assert call["input"] == "add-generic-password -U -s 'svc' -a 'acct' -w 's3cret\\'value'\n"
    assert all("s3cret" not in part for part in call["argv"])


def test_a_named_keychain_is_appended_to_every_command():
    runner = _Runner(stdout="v\n")
    backend = MacOSSecurityToolBackend(keychain="/tmp/throwaway.keychain-db", runner=runner)
    backend.get_password("svc", "acct")
    backend.set_password("svc", "acct", "v")
    backend.delete_password("svc", "acct")
    assert runner.calls[0]["argv"][-1] == "/tmp/throwaway.keychain-db"
    assert runner.calls[1]["input"].endswith(" '/tmp/throwaway.keychain-db'\n")
    assert runner.calls[2]["argv"][-1] == "/tmp/throwaway.keychain-db"


@pytest.mark.parametrize("field", ["service", "account", "value"])
@pytest.mark.parametrize("character", ["\n", "\r", "\x00", "\x7f"])
def test_a_control_character_in_any_field_is_refused_before_anything_runs(field, character):
    runner = _Runner()
    values = {"service": "svc", "account": "acct", "value": "v"}
    values[field] += character + "delete-keychain login.keychain"
    with pytest.raises(KeyringError, match="control character"):
        MacOSSecurityToolBackend(runner=runner).set_password(values["service"], values["account"], values["value"])
    assert runner.calls == []


def test_a_value_the_tool_would_read_back_as_hex_is_refused():
    runner = _Runner()
    with pytest.raises(KeyringError, match="printable ASCII"):
        MacOSSecurityToolBackend(runner=runner).set_password("svc", "acct", "café")
    assert runner.calls == []


def test_a_line_longer_than_the_tool_reads_is_refused():
    runner = _Runner()
    backend = MacOSSecurityToolBackend(runner=runner)
    backend.set_password("svc", "acct", "x" * 4000)
    with pytest.raises(KeyringError, match="too long"):
        backend.set_password("svc", "acct", "x" * 4100)
    assert len(runner.calls) == 1


def test_a_write_the_tool_reports_as_an_error_fails():
    with pytest.raises(KeyringError):
        MacOSSecurityToolBackend(runner=_Runner(stdout="security: SecKeychainItemCreateFromContent: error")).set_password(
            "svc", "acct", "v")


def test_delete_of_a_missing_item_is_the_keyring_not_found_error():
    with pytest.raises(PasswordDeleteError):
        MacOSSecurityToolBackend(runner=_Runner(returncode=44)).delete_password("svc", "acct")


def test_a_call_that_does_not_return_in_time_stops_with_a_dialog_hint():
    with pytest.raises(KeyringError, match="dialog"):
        MacOSSecurityToolBackend(runner=_Runner(timeout=True)).get_password("svc", "acct")


def test_the_value_store_accepts_it_on_macos_only():
    runner = _Runner(stdout="v\n")
    store = NativeSecretValueStore(service="svc", backend=MacOSSecurityToolBackend(runner=runner), platform_name="Darwin")
    store.replace("acct", "v")
    assert store.get("acct") == "v"
    for other in ("Linux", "Windows"):
        with pytest.raises(NativeSecretError) as refused:
            NativeSecretValueStore(service="svc", backend=MacOSSecurityToolBackend(runner=runner), platform_name=other)
        assert refused.value.code == "insecure_native_secret_backend"


def test_it_is_not_registered_with_keyrings_automatic_choice():
    import keyring.backend

    assert not issubclass(MacOSSecurityToolBackend, keyring.backend.KeyringBackend)
