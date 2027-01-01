# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter
"""The profile operation fixtures the client calls, from the Python caller.

generate.py writes them as ../testdata/profile_operations.json:

- ``operations``: probe_profile, disconnect, revoke_and_retire (with the
  record changed between its read and the credential lock), retire_revoked,
  credential_present_bounded and remove_matching, each run by the Python
  ProfileService against a state that a sign-in (signin_fixtures'
  fake authorization server) and a static profile left. Each case records
  the state before (profiles.json, client-installations.json, the
  credential-store records), the outcome, the requests the operation sent,
  and the state after.
- ``installations``: the installation store's records read and written.

No fixture holds a real credential: every token here is made up. Nothing
here reaches a network beyond this machine's loopback.
"""

from __future__ import annotations

import asyncio
import json
import re
import tempfile
import types
import uuid
from pathlib import Path

from connection_hub.caller import models as caller_models
from connection_hub.caller.authorization import discovery as oauth_discovery
from connection_hub.caller.authorization import models as auth_models
from connection_hub.caller.credentials import NativeCredentialStore
from connection_hub.caller.errors import ConnectionHubClientError
from connection_hub.caller.models import CallerProfile, HelperLaunch, ManagedInstallation
from connection_hub.caller.profiles import ProfileService
from connection_hub.caller.state import InstallationStore, ProfileStore

from signin_fixtures import (  # noqa: E402 - beside this script
    BASE,
    FIXED_NOW,
    FIXED_TIMESTAMP,
    FIXED_UUIDS,
    ITEM_RE,
    TOKEN_RESPONSE,
    FakeAuthorizationServer,
    MemoryKeyring,
    browser_opener_for,
    build_service,
    fake_probe,
    normalized,
)

STATIC_REF = "2b3c4d5e6f7a48190a1b2c3d4e5f6a7b"
INSTALLATION_ID = "3c4d5e6f7a8b49201b2c3d4e5f6a7b8c"
OAUTH_SERVICE = "tech.kdcube.connection-hub.oauth-profile"

# Each scenario: the state to build, an optional change to it, the operation.
#   oauth: sign in "relay" (token: the token response; absent: no OAuth profile)
#   static: add the static profile "static"
#   installed: [(client, profile)] bridge installations
#   drop_credential: the profile whose credential is removed before the operation
#   record: fields of relay's stored oauth record replaced before the operation
#   no_oauth: the service is built without OAuth sessions
#   revoke_status, probe: the fake server's revocation answer and the probe's
OPERATION_SCENARIOS = [
    {"name": "probe_oauth", "op": ["probe", "relay"]},
    {"name": "probe_oauth_rejected", "op": ["probe", "relay"], "probe": "reject"},
    {"name": "probe_oauth_unavailable", "op": ["probe", "relay"], "no_oauth": True},
    {"name": "probe_static", "op": ["probe", "static"], "static": True},
    {"name": "probe_static_missing", "op": ["probe", "static"], "static": True, "drop_credential": "static"},
    {"name": "probe_not_found", "op": ["probe", "ghost"]},
    {"name": "disconnect", "op": ["disconnect", "relay", False]},
    {"name": "disconnect_access_token_only", "op": ["disconnect", "relay", False],
     "token": {k: v for k, v in TOKEN_RESPONSE.items() if k != "refresh_token"}},
    {"name": "disconnect_in_use", "op": ["disconnect", "relay", False],
     "installed": [["codex", "relay"], ["claude-code", "relay"]]},
    {"name": "disconnect_force", "op": ["disconnect", "relay", True], "installed": [["codex", "relay"]]},
    {"name": "disconnect_static", "op": ["disconnect", "static", False], "static": True},
    {"name": "disconnect_credential_missing", "op": ["disconnect", "relay", False], "drop_credential": "relay"},
    {"name": "disconnect_revocation_refused", "op": ["disconnect", "relay", False], "revoke_status": 500},
    {"name": "disconnect_revocation_moved", "op": ["disconnect", "relay", False],
     "record": {"revocation_endpoint": BASE + "/oauth/revoke-elsewhere"}},
    {"name": "disconnect_revocation_unrecorded", "op": ["disconnect", "relay", False],
     "record": {"revocation_endpoint": None}},
    {"name": "disconnect_unavailable", "op": ["disconnect", "relay", False], "no_oauth": True},
    {"name": "disconnect_not_found", "op": ["disconnect", "ghost", False]},
    {"name": "retire_revoked", "op": ["retire_revoked", "relay", "acc_42"], "drop_credential": "relay"},
    {"name": "retire_revoked_installed_elsewhere", "op": ["retire_revoked", "relay", "acc_42"],
     "drop_credential": "relay", "static": True, "installed": [["codex", "static"]]},
    {"name": "retire_revoked_wrong_access_id", "op": ["retire_revoked", "relay", "acc_41"], "drop_credential": "relay"},
    {"name": "retire_revoked_empty_access_id", "op": ["retire_revoked", "relay", ""], "drop_credential": "relay"},
    {"name": "retire_revoked_credential_present", "op": ["retire_revoked", "relay", "acc_42"]},
    {"name": "retire_revoked_in_use", "op": ["retire_revoked", "relay", "acc_42"], "drop_credential": "relay",
     "installed": [["hermes", "relay"]]},
    {"name": "retire_revoked_static", "op": ["retire_revoked", "static", "acc_42"], "static": True},
    {"name": "retire_revoked_unavailable", "op": ["retire_revoked", "relay", "acc_42"], "no_oauth": True},
    {"name": "retire_revoked_not_found", "op": ["retire_revoked", "ghost", "acc_42"]},
    {"name": "credential_present", "op": ["credential_present", "relay"]},
    {"name": "credential_absent", "op": ["credential_present", "relay"], "drop_credential": "relay"},
    {"name": "credential_present_static", "op": ["credential_present", "static"], "static": True},
    # json.loads refuses anything after the document but whitespace.
    {"name": "profiles_trailing_brace", "op": ["probe", "relay"], "append_profiles": "}"},
    {"name": "profiles_trailing_bracket", "op": ["disconnect", "relay", False], "append_profiles": "]"},
    {"name": "profiles_trailing_whitespace", "op": ["probe", "relay"], "append_profiles": " \n\t "},
    # revoke_and_retire with relay as read before a change made in the window
    # between that read and the credential lock: "replaced" forgets relay and
    # signs it in again under the same name (a new credential), a dict
    # changes those fields of the stored record (as a refresh commit does).
    {"name": "revoke_and_retire_replaced", "op": ["revoke_and_retire", "relay", "replaced"]},
    {"name": "revoke_and_retire_refreshed",
     "op": ["revoke_and_retire", "relay", {"updated_at": "2026-12-12T09:31:00+00:00"}]},
    {"name": "remove_matching", "op": ["remove_matching", "relay", {}]},
    {"name": "remove_matching_changed", "op": ["remove_matching", "relay", {"updated_at": "2026-12-12T09:31:00+00:00"}]},
    {"name": "remove_matching_not_found", "op": ["remove_matching", "static", {}], "static": True,
     "drop_profile": "static"},
]


def _state(directory: Path, backend: MemoryKeyring) -> dict:
    def text(name: str) -> str:
        path = directory / name
        return path.read_text(encoding="utf-8") if path.exists() else ""

    return {"profiles_json": text("profiles.json"), "installations_json": text("client-installations.json"),
            "keyring": [{"service": s, "account": a, "value": v} for (s, a), v in sorted(backend.values.items())]}


# A refused request's message names its random request id; the fixture masks it.
REQUEST_ID_RE = re.compile(r"request_id [0-9a-f]+")


def _outcome(call) -> dict:
    try:
        return {"value": call()}
    except ConnectionHubClientError as exc:
        return {"error": exc.code, "message": REQUEST_ID_RE.sub("request_id <id>", ITEM_RE.sub("", exc.message))}


def _removal(removal) -> dict:
    return {"profile": removal.profile.to_dict(), "dangling_installations": removal.dangling_installations}


REPLACEMENT_REF = "4d5e6f7a8b9c40312a1b2c3d4e5f6a7b"


def _change_after_read(directory: Path, profiles: ProfileStore, backend: MemoryKeyring,
                       read: CallerProfile, change) -> None:
    """Change relay's stored state after it was read, before the operation takes its lock."""

    document = json.loads((directory / "profiles.json").read_text(encoding="utf-8"))
    record = document["profiles"][read.name]
    if change == "replaced":
        # Forgotten and signed in again under the same name: the old
        # credential is gone, and the new record names a new one.
        for key in [key for key in backend.values if key[0] == OAUTH_SERVICE and key[1].startswith(read.credential_ref)]:
            value = backend.values.pop(key)
            backend.values[(key[0], REPLACEMENT_REF + key[1][len(read.credential_ref):])] = value
        record["credential_ref"] = REPLACEMENT_REF
    else:
        record.update(change)
    profiles.document.mutate(lambda value: value["profiles"].update(document["profiles"]))


def run_operation(scenario: dict) -> dict:
    uuids = iter(FIXED_UUIDS + [STATIC_REF])
    with tempfile.TemporaryDirectory() as raw:
        directory = Path(raw)
        backend = MemoryKeyring()
        original_uuid4 = caller_models.uuid.uuid4
        caller_models.uuid.uuid4 = lambda: uuid.UUID(next(uuids))
        original_now = caller_models.utc_now
        caller_models.utc_now = lambda: FIXED_TIMESTAMP
        original_time = auth_models.time
        auth_models.time = types.SimpleNamespace(time=lambda: FIXED_NOW)
        oauth_discovery.clear_discovery_cache()
        try:
            setup = build_service(directory, backend, FakeAuthorizationServer(
                {"token": scenario.get("token", TOKEN_RESPONSE)}), fake_probe({}), [])
            asyncio.run(setup.authorize(name="relay", endpoint=f"{BASE}/mcp", whole_card=True,
                                        browser_opener=browser_opener_for({}, [])))
            profiles = ProfileStore(directory / "profiles.json")
            installations = InstallationStore(directory / "client-installations.json")
            credentials = NativeCredentialStore(backend=backend, platform_name="Linux", enforce_native_backend=False)
            if scenario.get("static"):
                static = CallerProfile.create(name="static", endpoint=f"{BASE}/mcp")
                credentials.put(static.credential_ref, "static-bearer-1")
                profiles.add(static)
            for client, profile in scenario.get("installed", []):
                installations.add(ManagedInstallation.create_bridge(
                    client=client, profile=profile, server_name="connection-hub",
                    launch=HelperLaunch(command="connection-hub"), installation_id=INSTALLATION_ID,
                    now=FIXED_TIMESTAMP))
            if scenario.get("record"):
                document = json.loads((directory / "profiles.json").read_text(encoding="utf-8"))
                document["profiles"]["relay"]["oauth"].update(scenario["record"])
                profiles.document.mutate(lambda value: value["profiles"].update(document["profiles"]))
            dropped = scenario.get("drop_credential")
            if dropped:
                ref = profiles.require(dropped).credential_ref
                service = OAUTH_SERVICE if dropped == "relay" else "tech.kdcube.connection-hub.delegated-caller"
                for key in [key for key in backend.values if key[0] == service and key[1].startswith(ref)]:
                    del backend.values[key]
            expected = None
            if scenario["op"][0] in ("remove_matching", "revoke_and_retire"):
                expected = profiles.require(scenario["op"][1])
            if scenario["op"][0] == "revoke_and_retire":
                _change_after_read(directory, profiles, backend, expected, scenario["op"][2])
            if scenario.get("drop_profile"):
                profiles.remove(scenario["drop_profile"])
            if scenario.get("append_profiles"):
                with open(directory / "profiles.json", "a", encoding="utf-8") as handle:
                    handle.write(scenario["append_profiles"])
            before = _state(directory, backend)
            oauth_discovery.clear_discovery_cache()
            server = FakeAuthorizationServer(scenario)
            oauth = None if scenario.get("no_oauth") else build_service(
                directory, backend, server, fake_probe(scenario), [])
            service = ProfileService(profiles=profiles, installations=installations, credentials=credentials,
                                     probe=fake_probe(scenario), oauth_sessions=oauth)
            op, *args = scenario["op"]
            if op == "probe":
                outcome = _outcome(lambda: asyncio.run(service.probe_profile(args[0])).to_dict())
            elif op == "disconnect":
                outcome = _outcome(lambda: _removal(asyncio.run(service.disconnect(args[0], force=args[1]))))
            elif op == "retire_revoked":
                outcome = _outcome(lambda: _removal(asyncio.run(service.retire_revoked(args[0], access_id=args[1]))))
            elif op == "credential_present":
                outcome = _outcome(lambda: asyncio.run(
                    setup.credential_present_bounded(profiles.require(args[0]))))
            elif op == "revoke_and_retire":
                read = expected
                expected = read.to_dict()
                outcome = _outcome(lambda: asyncio.run(oauth.revoke_and_retire(read)).to_dict())
            elif op == "remove_matching":
                changed = CallerProfile.from_dict({**expected.to_dict(), **args[1]})
                expected = changed.to_dict()
                outcome = _outcome(lambda: profiles.remove_matching(args[0], changed).to_dict())
            else:
                raise AssertionError(op)
            if "message" in outcome:
                # The state folder is a temporary path; both sides mask it.
                outcome["message"] = outcome["message"].replace(str(directory), "<state>")
        finally:
            caller_models.uuid.uuid4 = original_uuid4
            caller_models.utc_now = original_now
            auth_models.time = original_time
            oauth_discovery.clear_discovery_cache()
        after = _state(directory, backend)
        case = {"name": scenario["name"], "scenario": {k: v for k, v in scenario.items() if k != "name"},
                "before": before, "outcome": normalized(outcome), "requests": server.requests, "after": after}
        if scenario["op"][0] in ("remove_matching", "revoke_and_retire"):
            case["expected"] = expected
        return case


def _store_outcome(call) -> dict:
    try:
        value = call()
    except ConnectionHubClientError as exc:
        return {"error": exc.code, "message": exc.message}
    if isinstance(value, list):
        return {"value": [item.to_dict() for item in value]}
    return {"value": value.to_dict() if value is not None else None}


def _bridge(client: str, profile: str, server_name: str = "connection-hub") -> ManagedInstallation:
    return ManagedInstallation.create_bridge(
        client=client, profile=profile, server_name=server_name,
        launch=HelperLaunch(command="/usr/local/bin/connection-hub", prefix_args=("--state", "/tmp/x")),
        installation_id=INSTALLATION_ID, now=FIXED_TIMESTAMP)


def _oauth_entry(client: str) -> ManagedInstallation:
    return ManagedInstallation.create_oauth(client=client, endpoint="https://hub.example/mcp", server_name="hub",
                                            installation_id=INSTALLATION_ID.replace("3", "4"), now=FIXED_TIMESTAMP)


GOOD_RECORD = {"installation_id": INSTALLATION_ID, "client": "codex", "mode": "bridge", "profile": "relay",
               "server_name": "connection-hub", "endpoint": None, "command": "connection-hub",
               "args": ["mcp", "serve"], "record_version": 2, "created_at": FIXED_TIMESTAMP}

# Stored records (written as the file's document) and what the store reads from them.
INSTALLATION_DOCUMENTS = [
    {"name": "good", "records": {"codex:connection-hub": GOOD_RECORD}},
    {"name": "legacy_no_mode", "records": {"codex:connection-hub": {
        k: v for k, v in GOOD_RECORD.items() if k not in ("mode", "endpoint", "record_version")}}},
    {"name": "profile_stripped", "records": {"codex:connection-hub": {**GOOD_RECORD, "profile": " relay "}}},
    {"name": "args_string", "records": {"codex:connection-hub": {**GOOD_RECORD, "args": "ab"}}},
    {"name": "args_number", "records": {"codex:connection-hub": {**GOOD_RECORD, "args": 7}}},
    {"name": "args_null", "records": {"codex:connection-hub": {**GOOD_RECORD, "args": None}}},
    {"name": "args_mixed", "records": {"codex:connection-hub": {**GOOD_RECORD, "args": ["a", 1, True, None]}}},
    {"name": "args_big_int", "records": {"codex:connection-hub": {
        **GOOD_RECORD, "args": [12345678901234567890123, -3, 0]}}},
    # Documented difference (README, "Other differences"): Go refuses a float,
    # list or object element, whose Python str it does not reproduce. Python's
    # reading is recorded; the Go test requires invalid_installation_record.
    {"name": "args_float", "records": {"codex:connection-hub": {**GOOD_RECORD, "args": ["a", 1.0]}},
     "go_refuses": True},
    {"name": "args_float_exponent", "records": {"codex:connection-hub": {**GOOD_RECORD, "args": [1e-7]}},
     "go_refuses": True},
    {"name": "args_nested_list", "records": {"codex:connection-hub": {**GOOD_RECORD, "args": [[1, 2]]}},
     "go_refuses": True},
    {"name": "args_object_element", "records": {"codex:connection-hub": {**GOOD_RECORD, "args": [{"a": 1}]}},
     "go_refuses": True},
    {"name": "unknown_client", "records": {"codex:connection-hub": {**GOOD_RECORD, "client": "vim"}}},
    {"name": "bad_marker", "records": {"codex:connection-hub": {**GOOD_RECORD, "installation_id": "XYZ"}}},
    {"name": "bridge_without_command", "records": {"codex:connection-hub": {**GOOD_RECORD, "command": ""}}},
    {"name": "bridge_with_endpoint", "records": {"codex:connection-hub": {
        **GOOD_RECORD, "endpoint": "https://hub.example/mcp"}}},
    {"name": "oauth_good", "records": {"codex:hub": {
        **GOOD_RECORD, "mode": "oauth", "profile": None, "command": None, "args": [],
        "endpoint": "https://hub.example/mcp", "server_name": "hub"}}},
    {"name": "oauth_with_args", "records": {"codex:hub": {
        **GOOD_RECORD, "mode": "oauth", "profile": None, "command": None, "args": ["x"],
        "endpoint": "https://hub.example/mcp", "server_name": "hub"}}},
    {"name": "bad_mode", "records": {"codex:connection-hub": {**GOOD_RECORD, "mode": "stdio"}}},
    {"name": "bad_server_name", "records": {"codex:connection-hub": {**GOOD_RECORD, "server_name": "../x"}}},
    {"name": "missing_created_at", "records": {"codex:connection-hub": {
        k: v for k, v in GOOD_RECORD.items() if k != "created_at"}}},
    {"name": "not_a_mapping", "records": {"codex:connection-hub": ["x"]}},
]


def installation_cases() -> dict:
    reads = []
    for case in INSTALLATION_DOCUMENTS:
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "client-installations.json"
            path.write_text(json.dumps({"schema": InstallationStore.SCHEMA, "installations": case["records"]}))
            store = InstallationStore(path)
            reads.append({"name": case["name"], "records": case["records"],
                          "document": path.read_text(encoding="utf-8"),
                          "go_refuses": bool(case.get("go_refuses")),
                          "list": _store_outcome(store.list),
                          "for_profile": _store_outcome(lambda: store.for_profile("relay")),
                          "get": _store_outcome(lambda: store.get(*next(iter(case["records"])).split(":", 1)))})
    with tempfile.TemporaryDirectory() as raw:
        path = Path(raw) / "client-installations.json"
        store = InstallationStore(path)
        steps = []
        for label, call in [
            ("add codex relay", lambda: store.add(_bridge("codex", "relay"))),
            ("add claude-code relay", lambda: store.add(_bridge("claude-code", "relay"))),
            ("add codex relay again", lambda: store.add(_bridge("codex", "relay"))),
            ("add hermes oauth", lambda: store.add(_oauth_entry("hermes"))),
            ("add openclaw other", lambda: store.add(_bridge("openclaw", "other", "other-hub"))),
            ("list", store.list),
            ("for_profile relay", lambda: store.for_profile("relay")),
            ("get codex connection-hub", lambda: store.get("codex", "connection-hub")),
            ("get codex nothing", lambda: store.get("codex", "nothing")),
            ("remove codex connection-hub", lambda: store.remove("codex", "connection-hub")),
            ("remove codex connection-hub again", lambda: store.remove("codex", "connection-hub")),
        ]:
            steps.append({"step": label, "outcome": _store_outcome(call),
                          "file": path.read_text(encoding="utf-8") if path.exists() else ""})
    creates = []
    for label, call in [
        ("bridge", lambda: _bridge("codex", " relay ")),
        ("bridge_unsupported_client", lambda: _bridge("vim", "relay")),
        ("bridge_bad_profile", lambda: _bridge("codex", "../x")),
        ("bridge_bad_server_name", lambda: _bridge("codex", "relay", "a b")),
        ("bridge_bad_marker", lambda: ManagedInstallation.create_bridge(
            client="codex", profile="relay", server_name="hub", launch=HelperLaunch(command="c"),
            installation_id="nope", now=FIXED_TIMESTAMP)),
        ("oauth", lambda: _oauth_entry("openclaw")),
        ("oauth_bad_endpoint", lambda: ManagedInstallation.create_oauth(
            client="codex", endpoint="http://hub.example/mcp", server_name="hub", installation_id=INSTALLATION_ID,
            now=FIXED_TIMESTAMP)),
    ]:
        creates.append({"name": label, "outcome": _store_outcome(call)})
    return {"schema": InstallationStore.SCHEMA, "installation_id": INSTALLATION_ID, "timestamp": FIXED_TIMESTAMP,
            "reads": reads, "steps": steps, "creates": creates}


def profile_operation_cases() -> dict:
    return {"base": BASE, "now": FIXED_NOW, "timestamp": FIXED_TIMESTAMP, "static_ref": STATIC_REF,
            "operations": [run_operation(s) for s in OPERATION_SCENARIOS],
            "installations": installation_cases()}
