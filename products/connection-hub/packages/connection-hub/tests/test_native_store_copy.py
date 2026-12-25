"""Copying a caller state root's credentials into the security-tool store, then selecting it.

Nothing here touches a real credential store: both stores are in-memory fakes, the platform is given.
"""

from __future__ import annotations

import json
import threading

import pytest

from connection_hub.caller import native_store_copy as copy_module
from connection_hub.caller.authorization.session import OAUTH_PROFILE_KEYRING_SERVICE
from connection_hub.caller.credentials import KEYRING_SERVICE
from connection_hub.caller.errors import CredentialError
from connection_hub.caller.models import CallerProfile
from connection_hub.caller.native_store import NATIVE_STORE_FILE, SECURITY_TOOL_SERVICE_SUFFIX
from connection_hub.caller.native_store_copy import CopyTarget, copy_to_security_tool
from connection_hub.caller.paths import StatePaths
from connection_hub.caller.state import ProfileStore

SECRET = "never-printed-" + "x" * 40


def R(index):
    return f"{index + 1:032x}"


class Store:
    priority = 1

    def __init__(self, items=None, *, corrupt=False, hang=None):
        self.items = dict(items or {})
        self.corrupt = corrupt
        self.hang = hang
        self.calls = 0

    def get_password(self, service, username):
        self.calls += 1
        if self.hang is not None:
            self.hang.wait(5)
        value = self.items.get((service, username))
        if value is not None and self.corrupt:
            return value + "!"
        return value

    def set_password(self, service, username, password):
        self.items[(service, username)] = password

    def delete_password(self, service, username):
        self.items.pop((service, username), None)


def _source_with(paths, refs):
    """A default store that holds each ref's value, written as the Python caller writes it."""

    from app_foundation.secrets import NativeSecretValueStore

    backend = Store()
    for service, ref in refs:
        NativeSecretValueStore(service=service, backend=backend, platform_name="Darwin",
                               enforce_native_backend=False).replace(ref, SECRET + ref)
    return backend


def _paths(tmp_path, *names):
    paths = StatePaths(tmp_path)
    store = ProfileStore(paths.profiles)
    profiles = [CallerProfile.create(name=name, endpoint="https://hub.invalid/api", credential_ref=R(i))
                for i, name in enumerate(names)]
    for profile in profiles:
        store.add(profile)
    return paths, profiles


def _run(paths, source, target, **kwargs):
    return copy_to_security_tool(paths, source_backend=source, target_backend=target, platform_name="Darwin",
                                 credential_lock_dir=paths.root / "locks", enforce_native_backend=False, **kwargs)


def test_without_apply_it_only_reads_and_writes_nothing(tmp_path):
    paths, _ = _paths(tmp_path, "a", "b")
    source = _source_with(paths, [(KEYRING_SERVICE, R(0))])
    target = Store()
    report = _run(paths, source, target)
    assert [item.outcome for item in report.items] == ["present", "missing"]
    assert target.items == {} and not (tmp_path / NATIVE_STORE_FILE).exists()


def test_apply_copies_under_the_namespaced_service_reads_back_and_selects(tmp_path):
    paths, _ = _paths(tmp_path, "a", "b")
    source = _source_with(paths, [(KEYRING_SERVICE, R(0)), (KEYRING_SERVICE, R(1))])
    before = dict(source.items)
    target = Store()
    report = _run(paths, source, target, apply=True)
    assert report.counts() == {"copied": 2} and report.selection_written
    assert source.items == before                                   # the originals are untouched
    assert {service for service, _ in target.items} == {KEYRING_SERVICE + SECURITY_TOOL_SERVICE_SUFFIX}
    selection = json.loads((tmp_path / NATIVE_STORE_FILE).read_text())
    assert selection == {"format": "connection_hub.native_store.v1", "backend": "macos-security-tool"}
    assert (tmp_path / NATIVE_STORE_FILE).stat().st_mode & 0o777 == 0o600


def test_the_report_never_holds_a_value(tmp_path):
    paths, _ = _paths(tmp_path, "a")
    source = _source_with(paths, [(KEYRING_SERVICE, R(0))])
    report = _run(paths, source, Store(), apply=True)
    assert SECRET not in json.dumps(report.to_dict())


def test_a_read_back_that_differs_writes_no_selection(tmp_path):
    paths, _ = _paths(tmp_path, "a")
    source = _source_with(paths, [(KEYRING_SERVICE, R(0))])
    report = _run(paths, source, Store(corrupt=True), apply=True)
    assert report.items[0].outcome == "mismatch" and not report.selection_written
    assert not (tmp_path / NATIVE_STORE_FILE).exists()


def test_a_missing_original_is_reported_by_owner_and_does_not_block_the_selection(tmp_path):
    paths, _ = _paths(tmp_path, "live", "stale")
    source = _source_with(paths, [(KEYRING_SERVICE, R(0))])
    report = _run(paths, source, Store(), apply=True)
    rows = {row["owner"]: row["outcome"] for row in report.to_dict()["items"]}
    assert rows == {"profile:live": "copied", "profile:stale": "missing"} and report.selection_written


def test_a_call_that_does_not_return_stops_the_copy_at_once(tmp_path):
    paths, _ = _paths(tmp_path, "a", "b")
    release = threading.Event()
    source = Store(hang=release)
    try:
        report = _run(paths, source, Store(), apply=True, call_timeout=0.2)
    finally:
        release.set()
    assert report.stopped == "native_store_copy_call_timeout"
    assert report.items[0].code == "native_store_copy_call_timeout" and report.items[1].outcome == "pending"
    assert source.calls == 1 and not report.selection_written      # no second call waits for another dialog


def test_an_oauth_profile_credential_is_copied_under_its_credential_lock(tmp_path, monkeypatch):
    paths, _ = _paths(tmp_path)
    target_ref = "cafe" * 8
    monkeypatch.setattr(copy_module, "copy_targets",
                        lambda _paths: [CopyTarget(OAUTH_PROFILE_KEYRING_SERVICE, target_ref, "profile:o", True)])
    source = _source_with(paths, [(OAUTH_PROFILE_KEYRING_SERVICE, target_ref)])
    seen = []
    real = copy_module.FileLock

    class Spy(real):
        def acquire(self, *args, **kwargs):
            seen.append(self.lock_file)
            return super().acquire(*args, **kwargs)

    monkeypatch.setattr(copy_module, "FileLock", Spy)
    report = _run(paths, source, Store(), apply=True)
    assert report.counts() == {"copied": 1}
    assert seen == [str(copy_module.credential_lock_path(paths.root / "locks", target_ref))]


def test_an_existing_selection_only_confirms_the_copies(tmp_path):
    paths, _ = _paths(tmp_path, "a")
    source = _source_with(paths, [(KEYRING_SERVICE, R(0))])
    target = Store()
    assert _run(paths, source, target, apply=True).selection_written
    calls = source.calls
    again = _run(paths, source, target, apply=True)
    assert again.already_selected and again.counts() == {"copied": 1} and source.calls == calls


def test_off_macos_there_is_nothing_to_copy(tmp_path):
    with pytest.raises(CredentialError) as refused:
        copy_to_security_tool(StatePaths(tmp_path), platform_name="Linux")
    assert refused.value.code == "native_store_copy_unsupported"


def test_the_default_security_tool_times_out_before_the_copys_guard(tmp_path, monkeypatch):
    """The tool's own subprocess timeout kills a blocked ``security`` child; the copy's guard waits longer, so the
    kill comes first and no child outlives the run."""

    built = {}

    class Tool(Store):     # the in-memory store, so no real Keychain is touched
        def __init__(self, *, timeout_seconds):
            super().__init__()
            built["timeout"] = timeout_seconds

    monkeypatch.setattr(copy_module, "MacOSSecurityToolBackend", Tool)
    seen = []
    monkeypatch.setattr(copy_module, "_with_deadline", lambda call, seconds: seen.append(seconds) or call())
    paths, _ = _paths(tmp_path, "a")
    source = _source_with(paths, [(KEYRING_SERVICE, R(0))])
    report = copy_module.copy_to_security_tool(paths, apply=False, source_backend=source, platform_name="Darwin",
                                               credential_lock_dir=paths.root / "locks", enforce_native_backend=False,
                                               call_timeout=7.0)
    assert built["timeout"] == 7.0
    assert [item.outcome for item in report.items] == ["present"]
    assert seen and all(seconds == 7.0 + copy_module.DEADLINE_MARGIN_SECONDS for seconds in seen)


class _Security:
    """A fake /usr/bin/security for the real security-tool backend: one line of at most 4096 bytes per write."""

    def __init__(self):
        self.items = {}

    @staticmethod
    def _words(line):
        words, i = [], 0
        while i < len(line):
            if line[i] == " ":
                i += 1
            elif line[i] == "'":
                i, word = i + 1, []
                while line[i] != "'":
                    i += line[i] == "\\"
                    word.append(line[i])
                    i += 1
                words.append("".join(word))
                i += 1
            else:
                end = line.find(" ", i)
                end = len(line) if end < 0 else end
                words.append(line[i:end])
                i = end
        return words

    def __call__(self, argv, **kwargs):
        import subprocess

        if argv[1] == "-i":
            assert len(kwargs["input"].encode()) <= 4096
            words = self._words(kwargs["input"].rstrip("\n"))
            options = dict(zip(words[2::2], words[3::2]))
            self.items[(options["-s"], options["-a"])] = options["-w"]
            return subprocess.CompletedProcess(argv, 0, "", "")
        options = dict(zip(argv[2::2], argv[3::2]))
        key = (options["-s"], options["-a"])
        if argv[1] == "find-generic-password":
            found = key in self.items
            return subprocess.CompletedProcess(argv, 0 if found else 44, self.items.get(key, "") + "\n", "")
        found = self.items.pop(key, None) is not None
        return subprocess.CompletedProcess(argv, 0 if found else 44, "", "")


def _long_source(paths, size):
    from app_foundation.secrets import NativeSecretValueStore

    backend = Store()
    value = '{"access_token":"' + "a" * (size - 41) + '","token_type":"Bearer"}'
    assert len(value) == size
    NativeSecretValueStore(service=KEYRING_SERVICE, backend=backend, platform_name="Darwin",
                           enforce_native_backend=False).replace(R(0), value)
    return backend, value


def test_the_dry_run_reports_each_credentials_size_and_store_items_and_never_its_value(tmp_path):
    from app_foundation.secrets import MacOSSecurityToolBackend

    paths, _ = _paths(tmp_path, "a")
    source, value = _long_source(paths, 5379)          # an OAuth profile's size on a Mac, December 2026
    tool = _Security()
    report = _run(paths, source, MacOSSecurityToolBackend(runner=tool))
    [row] = report.to_dict()["items"]
    assert row["outcome"] == "present" and row["value_bytes"] == 5379 and row["store_items"] == 4
    assert tool.items == {} and value not in json.dumps(report.to_dict())


def test_a_credential_longer_than_one_line_is_copied_as_chunks_and_read_back_equal(tmp_path):
    from app_foundation.secrets import MacOSSecurityToolBackend, NativeSecretValueStore

    paths, _ = _paths(tmp_path, "a")
    source, value = _long_source(paths, 5379)
    tool = _Security()
    report = _run(paths, source, MacOSSecurityToolBackend(runner=tool), apply=True)
    assert report.counts() == {"copied": 1} and report.selection_written
    assert len(tool.items) == 4
    copy = NativeSecretValueStore(service=KEYRING_SERVICE + SECURITY_TOOL_SERVICE_SUFFIX,
                                  backend=MacOSSecurityToolBackend(runner=tool), platform_name="Darwin")
    assert copy.get(R(0)) == value
