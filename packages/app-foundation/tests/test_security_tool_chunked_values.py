"""A value the security tool can't take on one line is stored as the native store's chunked manifest.

The security tool reads one line of at most 4096 bytes, and an OAuth profile's token set is longer (5379 bytes on a
Mac in December 2026). The store then writes the same ``app-foundation.native-secret.v1`` manifest and base64
chunks its Windows path writes, which both callers already read. Every test drives a fake ``security`` that parses
the lines the backend sends, so the line limit applies as on a Mac; nothing touches a Keychain.
"""

from __future__ import annotations

import json
import subprocess

import pytest
from app_foundation.secrets import MacOSSecurityToolBackend, NativeSecretError, NativeSecretValueStore
from app_foundation.secrets.macos_security import MAX_SECURITY_COMMAND_BYTES, SECURITY_NOT_FOUND, SECURITY_TOOL

SERVICE = "tech.kdcube.connection-hub.oauth-profile.macos-security-tool"
ACCOUNT = "0123456789abcdef0123456789abcdef"
MANIFEST_PREFIX = "app-foundation.native-secret.v1:"


def _unquote_words(line: str) -> list[str]:
    """Split one ``security -i`` line: bare words, or single-quoted words where a backslash escapes."""

    words, index = [], 0
    while index < len(line):
        if line[index] == " ":
            index += 1
            continue
        if line[index] == "'":
            index += 1
            word = []
            while line[index] != "'":
                if line[index] == "\\":
                    index += 1
                word.append(line[index])
                index += 1
            index += 1
            words.append("".join(word))
        else:
            end = line.find(" ", index)
            end = len(line) if end < 0 else end
            words.append(line[index:end])
            index = end
    return words


class FakeSecurity:
    """The three commands the backend sends, against a dictionary, with the tool's one-line limit."""

    def __init__(self) -> None:
        self.items: dict[tuple[str, str], str] = {}
        self.longest_line = 0

    def __call__(self, argv, **kwargs):
        assert argv[0] == SECURITY_TOOL
        command = argv[1]
        if command == "-i":
            line = kwargs["input"]
            assert line.endswith("\n") and line.count("\n") == 1
            assert len(line.encode("utf-8")) <= MAX_SECURITY_COMMAND_BYTES
            self.longest_line = max(self.longest_line, len(line.encode("utf-8")))
            words = _unquote_words(line[:-1])
            assert words[:2] == ["add-generic-password", "-U"]
            options = dict(zip(words[2::2], words[3::2]))
            self.items[(options["-s"], options["-a"])] = options["-w"]
            return subprocess.CompletedProcess(argv, 0, "", "")
        options = dict(zip(argv[2::2], argv[3::2]))
        key = (options["-s"], options["-a"])
        if command == "find-generic-password":
            if key not in self.items:
                return subprocess.CompletedProcess(argv, SECURITY_NOT_FOUND, "", "")
            return subprocess.CompletedProcess(argv, 0, self.items[key] + "\n", "")
        if command == "delete-generic-password":
            if self.items.pop(key, None) is None:
                return subprocess.CompletedProcess(argv, SECURITY_NOT_FOUND, "", "")
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError(f"unexpected security command {command}")


def _store(tool: FakeSecurity) -> NativeSecretValueStore:
    return NativeSecretValueStore(service=SERVICE, backend=MacOSSecurityToolBackend(runner=tool), platform_name="Darwin")


def _token_set(size: int) -> str:
    """A JSON value of exactly ``size`` bytes, shaped like an OAuth token set."""

    head = '{"access_token":"'
    tail = '","token_type":"Bearer"}'
    return head + "a" * (size - len(head) - len(tail)) + tail


def test_a_value_that_fits_one_line_is_stored_raw_as_one_item():
    tool = FakeSecurity()
    store = _store(tool)
    value = _token_set(2959)                     # an OAuth session's size on a Mac
    assert store.items_for(ACCOUNT, value) == 1
    store.replace(ACCOUNT, value)
    assert tool.items == {(SERVICE, ACCOUNT): value}
    assert store.get(ACCOUNT) == value


def test_a_token_set_longer_than_one_line_is_stored_as_a_manifest_and_chunks_and_reads_back():
    tool = FakeSecurity()
    store = _store(tool)
    value = _token_set(5379)                     # an OAuth profile's size on a Mac
    assert store.items_for(ACCOUNT, value) == 4  # three 2048-byte chunks and the manifest
    store.replace(ACCOUNT, value)
    head = tool.items[(SERVICE, ACCOUNT)]
    assert head.startswith(MANIFEST_PREFIX)
    manifest = json.loads(head[len(MANIFEST_PREFIX):])
    assert manifest["chunks"] == 3 and manifest["utf8_bytes"] == 5379
    assert len(tool.items) == 4
    assert all(value not in stored for stored in tool.items.values())
    assert tool.longest_line < MAX_SECURITY_COMMAND_BYTES
    assert store.get(ACCOUNT) == value


@pytest.mark.parametrize("first, second", [(5379, 9000), (5379, 300), (300, 5379)])
def test_replacing_a_value_leaves_no_item_of_the_one_before(first, second):
    tool = FakeSecurity()
    store = _store(tool)
    store.replace(ACCOUNT, _token_set(first))
    store.replace(ACCOUNT, _token_set(second))
    assert store.get(ACCOUNT) == _token_set(second)
    assert len(tool.items) == store.items_for(ACCOUNT, _token_set(second))


def test_removing_a_chunked_value_removes_its_chunks_too():
    tool = FakeSecurity()
    store = _store(tool)
    store.replace(ACCOUNT, _token_set(5379))
    assert store.remove(ACCOUNT) is True
    assert tool.items == {}
    assert store.get(ACCOUNT) is None
    assert store.remove(ACCOUNT) is False


def test_a_value_the_tool_would_read_back_changed_goes_as_chunks_instead_of_being_refused():
    tool = FakeSecurity()
    store = _store(tool)
    value = '{"name":"Zoë"}'
    store.replace(ACCOUNT, value)
    assert tool.items[(SERVICE, ACCOUNT)].startswith(MANIFEST_PREFIX)
    assert store.get(ACCOUNT) == value


def test_a_missing_chunk_is_reported_as_incomplete_never_as_part_of_a_value():
    tool = FakeSecurity()
    store = _store(tool)
    store.replace(ACCOUNT, _token_set(5379))
    chunk = next(key for key in tool.items if key[1] != ACCOUNT)
    del tool.items[chunk]
    with pytest.raises(NativeSecretError) as refused:
        store.get(ACCOUNT)
    assert refused.value.code == "native_secret_corrupt"
    assert "incomplete" in refused.value.message


def test_the_line_measure_matches_the_line_and_never_refuses():
    backend = MacOSSecurityToolBackend(runner=FakeSecurity())
    assert backend.command_bytes("svc", "acct", "v") == len(backend.add_line("svc", "acct", "v").encode("utf-8"))
    assert backend.command_bytes("svc", "acct", "x" * 5000) > MAX_SECURITY_COMMAND_BYTES
