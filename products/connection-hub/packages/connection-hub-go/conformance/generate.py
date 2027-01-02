# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter
"""Write the Go caller's conformance fixtures from the Python caller itself.

Every expected value in ../testdata/*.json is computed here by the Python
code the Go package ports, so a Go test that matches a fixture matches the
Python caller. Rerun after the Python caller changes; a diff in testdata is a
behaviour change the Go port must follow.

Regenerate with ./regenerate.sh, which pins the environment: the
python:3.11-slim image by digest (Python 3.11.18), the versions in
constraints.txt, and the Python packages from this checkout. This script
fixes every environment variable a fixture depends on (each path case runs in
a child process with only the case's HOME, XDG_* and CONNECTION_HUB_STATE_DIR),
so two runs in that environment give identical files. Another Python patch
level can differ: 3.12.3 says ::ffff:127.0.0.1 is not loopback, 3.11.18 and
3.12.4+ say it is.

    conformance/regenerate.sh [output directory]   # default: ../testdata

The sign-in fixtures (signin.json, signin_flows.json) are written by
signin_fixtures.py, and the profile operation fixtures
(profile_operations.json) by profile_fixtures.py, beside this script.

No fixture holds a real credential: every token below is made up here.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit

import httpx2
from keyring.backend import KeyringBackend
from keyring.errors import PasswordDeleteError

from app_foundation.mcp.client import _retry_after_seconds as mcp_retry_after
from app_foundation.mcp.client import _safe_connection_error
from connection_hub.caller.authorization import discovery as oauth_discovery
from connection_hub.caller.authorization.client import OAuthClient
from connection_hub.caller.authorization.models import (
    AuthorizationServerMetadata,
    OAuthClientRegistration,
    OAuthTokenSet,
    ProtectedResourceMetadata,
    authorization_server_metadata_urls,
    validate_resource_identifier,
    validate_web_url,
)
from connection_hub.caller.authorization.session import (
    OAUTH_PROFILE_KEYRING_SERVICE,
    NativeOAuthProfileCredentialStore,
)
from connection_hub.caller.credentials import NativeCredentialStore, normalize_bearer
from connection_hub.caller.errors import ConnectionHubClientError
from connection_hub.caller.native_store import SECURITY_TOOL_SERVICE_SUFFIX
from connection_hub.caller.models import (
    CallerProfile,
    validate_access_id,
    validate_endpoint,
    validate_name,
)
from connection_hub.caller.remote_mcp import _connection_hub_error
from connection_hub.caller.state import ProfileStore
from mcp.client.auth.oauth2 import (
    build_protected_resource_metadata_discovery_urls,
    check_resource_allowed,
    resource_url_from_server_url,
)

import profile_fixtures  # noqa: E402 - beside this script
import signin_fixtures  # noqa: E402 - beside this script

HERE = Path(__file__).resolve().parent
TESTDATA = HERE.parent / "testdata"


def outcome(call, *args, **kwargs):
    """{"value": result} or {"error": code}: the shape every Go case reads."""

    try:
        return {"value": call(*args, **kwargs)}
    except ConnectionHubClientError as exc:
        return {"error": exc.code}
    except ValueError:
        return {"error": "ValueError"}


class MemoryKeyring(KeyringBackend):
    """A fake keyring that records (service, account) -> value, as both sides address it."""

    priority = 1

    def __init__(self) -> None:
        super().__init__()
        self.values: dict[tuple[str, str], str] = {}

    def get_password(self, service, username):
        return self.values.get((service, username))

    def set_password(self, service, username, password):
        self.values[(service, username)] = password

    def delete_password(self, service, username):
        if (service, username) not in self.values:
            raise PasswordDeleteError("missing")
        del self.values[(service, username)]


URLS = [
    "https://hub.example/mcp", "https://HUB.example:8443/a/b?x=1#frag", "http://127.0.0.1:5000/mcp",
    "http://localhost/mcp", "http://[::1]:9000/mcp", "https://[::1]/", "https://[v1.fe]/", "https://[vz.x]/",
    "https://[127.0.0.1]/", "https://user:pw@hub.example/", "https://user@hub.example/", "https://hub.example:99999/",
    "https://hub.example:/", "https://hub.example:abc/", "hub.example/mcp", "//hub.example/mcp", "", "   https://a.b/ ",
    "https://a.b/p;params?q", "HTTPS://A.B/", "https://a.b:0/", "https://a.b:65535/", "https://a.b:65536/",
    "mailto:x@y", "urn:ietf:x", "https://[::1", "https://a]b/", "https://xn--fsq.example/", "https://a.b/%20x",
    "https://a.b?x", "https://a.b#x", "file:///etc/passwd", "https://a.b:٣/", "\x00https://a.b/", "https://a b/",
    "https://localhost./", "http://sub.localhost:1/", "http://127.1.2.3/", "http://[::ffff:127.0.0.1]/",
    "http://0177.0.0.1/", "http://2130706433/", "https://[fe80::1%25eth0]/",
]


def split_case(url: str) -> dict:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return {"url": url, "error": "ValueError"}
    try:
        port = parsed.port
        port_error = False
    except ValueError:
        port, port_error = None, True
    return {
        "url": url,
        "scheme": parsed.scheme, "netloc": parsed.netloc, "path": parsed.path,
        "query": parsed.query, "fragment": parsed.fragment,
        "hostname": parsed.hostname, "port": port, "port_error": port_error,
        "has_userinfo": parsed.username is not None,
    }


# The platforms the path cases are generated for. platformdirs chooses its
# implementation from sys.platform when it is imported, so importing it with
# sys.platform set (and restored before anything else is imported) drives
# its macOS code as on a Mac. Windows is not generated: its implementation
# reads the shell folder through ctypes, which a Linux run can't drive, and
# the Go caller doesn't support Windows yet.
PATH_PLATFORMS = {"linux": "linux", "darwin": "darwin"}


def paths_cases() -> list[dict]:
    """StatePaths.default() and the credential lock dir, per platform and environment.

    Each case runs in a child process whose whole environment is the case's
    (plus PATH and PYTHONPATH), so the host's HOME and XDG variables never
    reach a fixture.
    """

    script = (
        "import json,sys;"
        "real=sys.platform;sys.platform=sys.argv[1];"
        "import platformdirs;"
        "sys.platform=real;"
        "from connection_hub.caller.paths import StatePaths;"
        "from connection_hub.caller.authorization.profile_session import default_credential_lock_dir;"
        "p=StatePaths.default();"
        "print(json.dumps({'root':str(p.root),'profiles':str(p.profiles),"
        "'installations':str(p.installations),'host':str(p.host),"
        "'oauth_sessions':str(p.oauth_sessions),'credential_locks':str(default_credential_lock_dir())}))"
    )
    environments = [
        {"HOME": "/home/u"},
        {"HOME": "/home/u", "XDG_CONFIG_HOME": "/x/config", "XDG_CACHE_HOME": "/x/cache"},
        {"HOME": "/home/u", "XDG_CONFIG_HOME": "relative", "XDG_CACHE_HOME": "  "},
        {"HOME": "/home/u", "XDG_CONFIG_HOME": " /padded/config "},
        {"HOME": "/home/u", "CONNECTION_HUB_STATE_DIR": "/state/here"},
        {"HOME": "/home/u", "CONNECTION_HUB_STATE_DIR": "  ~/hub-state  "},
        {"HOME": "/home/u", "CONNECTION_HUB_STATE_DIR": "   "},
        {"HOME": "/home/u", "CONNECTION_HUB_STATE_DIR": "rel/state"},
    ]
    cases = []
    for goos, python_platform in PATH_PLATFORMS.items():
        for environment in environments:
            env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": os.environ.get("PYTHONPATH", ""), **environment}
            output = subprocess.run([sys.executable, "-c", script, python_platform],
                                    env=env, capture_output=True, text=True, check=True, cwd="/")
            cases.append({"platform": goos, "env": environment, "expected": json.loads(output.stdout)})
    return cases


AGENT_OAUTH = {
    "issuer": "https://hub.example", "token_endpoint": "https://hub.example/oauth/token",
    "revocation_endpoint": "https://hub.example/oauth/revoke", "client_id": "https://hub.example/client.json",
    "client_source": "cimd", "client_metadata_url": "https://hub.example/client.json",
    "scope": "mcp:tools", "card_kind": "agent",
}
CONNECTOR_OAUTH = {
    **AGENT_OAUTH, "card_kind": "connector", "revocation_endpoint": None, "client_source": "dcr",
    "client_metadata_url": None, "client_id": "client-123",
    "protected_resource_metadata_url": "https://hub.example/.well-known/oauth-protected-resource/mcp",
    "resource": "https://hub.example/mcp",
}
BASE_PROFILE = {
    "name": "relay", "endpoint": "https://hub.example/mcp", "credential_ref": "0123456789abcdef0123456789abcdef",
    "access_id": None, "auth_type": "static_bearer", "oauth": None, "record_version": 3,
    "created_at": "2026-12-11T10:00:00+00:00", "updated_at": "2026-12-11T10:00:00+00:00",
}


def profile_records() -> list[dict]:
    oauth_profile = {**BASE_PROFILE, "name": "card.agent", "access_id": "acc_42", "auth_type": "oauth", "oauth": AGENT_OAUTH}
    connector = {**BASE_PROFILE, "name": "conn-1", "access_id": "acc_7", "auth_type": "oauth", "oauth": CONNECTOR_OAUTH}
    records = [
        BASE_PROFILE, oauth_profile, connector,
        {**BASE_PROFILE, "auth_type": None},
        {**BASE_PROFILE, "auth_type": ""},
        {**BASE_PROFILE, "record_version": 1, "extra": "kept?"},
        {**BASE_PROFILE, "name": "  padded  "},
        {**BASE_PROFILE, "name": "-bad"},
        {**BASE_PROFILE, "name": "x" * 65},
        {**BASE_PROFILE, "name": 12345},
        {**BASE_PROFILE, "endpoint": "http://hub.example/mcp"},
        {**BASE_PROFILE, "endpoint": "http://127.0.0.1:9/mcp"},
        {**BASE_PROFILE, "endpoint": "https://hub.example/mcp?x=1"},
        {**BASE_PROFILE, "endpoint": "https://u:p@hub.example/mcp"},
        {**BASE_PROFILE, "endpoint": "ftp://hub.example/"},
        {**BASE_PROFILE, "endpoint": "https://hub.example:70000/"},
        {**BASE_PROFILE, "credential_ref": "ABCDEF0123456789abcdef0123456789"},
        {**BASE_PROFILE, "credential_ref": "short"},
        {**BASE_PROFILE, "access_id": "has space"},
        {**BASE_PROFILE, "access_id": ""},
        {**BASE_PROFILE, "access_id": 77},
        {**BASE_PROFILE, "auth_type": "oauth"},
        {**BASE_PROFILE, "auth_type": "magic"},
        {**BASE_PROFILE, "oauth": AGENT_OAUTH},
        {**oauth_profile, "access_id": None},
        {**oauth_profile, "oauth": {**AGENT_OAUTH, "resource": "https://hub.example/mcp"}},
        {**oauth_profile, "oauth": {**AGENT_OAUTH, "card_kind": "robot"}},
        {**oauth_profile, "oauth": {**AGENT_OAUTH, "client_source": "magic"}},
        {**oauth_profile, "oauth": {**AGENT_OAUTH, "issuer": "http://hub.example"}},
        {**oauth_profile, "oauth": {**AGENT_OAUTH, "scope": "badé"}},
        {**oauth_profile, "oauth": {**AGENT_OAUTH, "scope": None}},
        {**oauth_profile, "oauth": {**AGENT_OAUTH, "revocation_endpoint": ""}},
        {**connector, "oauth": {**CONNECTOR_OAUTH, "resource": None}},
        {k: v for k, v in BASE_PROFILE.items() if k != "updated_at"},
        {k: v for k, v in BASE_PROFILE.items() if k != "name"},
    ]
    cases = []
    for record in records:
        try:
            profile = CallerProfile.from_dict(record)
            cases.append({"record": record, "value": profile.to_dict()})
        except ConnectionHubClientError as exc:
            cases.append({"record": record, "error": exc.code})
        except Exception as exc:  # noqa: BLE001
            cases.append({"record": record, "error": type(exc).__name__})
    return cases


def store_bytes_case() -> dict:
    """The exact bytes ProfileStore writes for a set of profiles, after add, update and remove."""

    with tempfile.TemporaryDirectory() as directory:
        store = ProfileStore(Path(directory) / "profiles.json")
        oauth_profile = CallerProfile.from_dict(
            {**BASE_PROFILE, "name": "card.agent", "access_id": "acc_42", "auth_type": "oauth", "oauth": AGENT_OAUTH}
        )
        unicode_profile = CallerProfile.from_dict({**BASE_PROFILE, "name": "zeta", "access_id": "id-é中\U0001f600"})
        static = CallerProfile.from_dict(BASE_PROFILE)
        removed = CallerProfile.from_dict({**BASE_PROFILE, "name": "gone"})
        steps = []
        for profile in (static, oauth_profile, unicode_profile, removed):
            store.add(profile)
        store.update(replace(static, endpoint="https://hub.example/other", updated_at="2026-12-11T11:00:00+00:00"))
        store.remove("gone")
        steps = [
            {"op": "add", "record": static.to_dict()},
            {"op": "add", "record": oauth_profile.to_dict()},
            {"op": "add", "record": unicode_profile.to_dict()},
            {"op": "add", "record": removed.to_dict()},
            {"op": "update", "record": replace(static, endpoint="https://hub.example/other",
                                               updated_at="2026-12-11T11:00:00+00:00").to_dict()},
            {"op": "remove", "name": "gone"},
        ]
        return {"steps": steps, "bytes": (Path(directory) / "profiles.json").read_text(encoding="utf-8")}


def token_cases() -> dict:
    secret_json = [
        {"schema": "connection_hub_cli.oauth_token.v1", "access_token": "at-1", "refresh_token": "rt-1",
         "token_type": "Bearer", "expires_at": 1900000000, "scope": "mcp:tools", "access_id": "acc_42", "card_kind": "agent"},
        {"schema": "connection_hub_cli.oauth_token.v1", "access_token": "at-1", "refresh_token": "",
         "token_type": "bearer", "expires_at": 0, "scope": "", "access_id": None, "card_kind": None},
        {"schema": "connection_hub_cli.oauth_token.v1", "access_token": "at-1", "refresh_token": "rt",
         "token_type": "Bearer", "expires_at": 5, "scope": "s", "access_id": "a", "card_kind": "connector",
         "refresh_attempt": "A" * 43},
        {"schema": "connection_hub_cli.oauth_token.v1", "access_token": "at-1", "refresh_token": "rt",
         "token_type": "Bearer", "expires_at": 5, "scope": "s", "access_id": "a", "card_kind": "agent",
         "refresh_attempt": "short"},
        {"schema": "connection_hub_cli.oauth_token.v1", "access_token": "at 1", "token_type": "Bearer"},
        {"schema": "connection_hub_cli.oauth_token.v1", "access_token": "at", "token_type": "mac"},
        {"schema": "connection_hub_cli.oauth_token.v1", "access_token": "at", "expires_at": -1},
        {"schema": "connection_hub_cli.oauth_token.v1", "access_token": "at", "expires_at": "12"},
        {"schema": "connection_hub_cli.oauth_token.v1", "access_token": "at", "expires_at": 12.9},
        {"schema": "connection_hub_cli.oauth_token.v1", "access_token": "at", "card_kind": "robot"},
        {"schema": "connection_hub_cli.oauth_token.v1", "access_token": "at", "access_id": "a b"},
        {"schema": "connection_hub_cli.oauth_token.v1", "access_token": "at", "scope": "é"},
        {"schema": "other", "access_token": "at"},
        {"schema": "connection_hub_cli.oauth_token.v1", "access_token": "at", "refresh_token": "r t"},
    ]
    from_secret = []
    for payload in secret_json:
        text = json.dumps(payload)
        try:
            token = OAuthTokenSet.from_secret_json(text)
            from_secret.append({"input": text, "value": token.to_secret_json(),
                                "expires_at": token.expires_at, "scope": token.scope})
        except ConnectionHubClientError as exc:
            from_secret.append({"input": text, "error": exc.code})
    mappings = [
        ({"access_token": "new-at", "refresh_token": "new-rt", "token_type": "Bearer", "expires_in": 3600,
          "scope": "mcp:tools", "access_id": "acc_42", "card_kind": "agent"}, "", "old-rt"),
        ({"access_token": "new-at", "token_type": "bearer", "expires_in": "60"}, "default:scope", "old-rt"),
        ({"access_token": "new-at", "expires_in": 0}, "", ""),
        ({"access_token": "new-at", "expires_in": -5}, "", ""),
        ({"access_token": "new-at", "expires_in": 12.7}, "", ""),
        ({"access_token": "new-at", "token_type": "DPoP"}, "", ""),
        ({"access_token": "", "token_type": "Bearer"}, "", ""),
        ({"access_token": "new-at", "refresh_token": "bad token"}, "", ""),
        ({"access_token": "new-at", "card_kind": "robot"}, "", ""),
        ({"access_token": "new-at", "expires_in": "soon"}, "", ""),
    ]
    from_mapping = []
    for payload, default_scope, previous in mappings:
        try:
            token = OAuthTokenSet.from_mapping(payload, default_scope=default_scope,
                                               previous_refresh_token=previous, now=1_800_000_000)
            from_mapping.append({"input": payload, "default_scope": default_scope, "previous": previous,
                                 "value": token.to_secret_json()})
        except ConnectionHubClientError as exc:
            from_mapping.append({"input": payload, "default_scope": default_scope, "previous": previous,
                                 "error": exc.code})
    return {"from_secret_json": from_secret, "from_mapping": from_mapping}


def keyring_case() -> dict:
    """What the Python stores write into a keyring, with a fake backend that records the address."""

    backend = MemoryKeyring()
    static = NativeCredentialStore(backend=backend, platform_name="Linux", enforce_native_backend=False)
    oauth = NativeOAuthProfileCredentialStore(backend=backend, platform_name="Linux", enforce_native_backend=False)
    static.put("0123456789abcdef0123456789abcdef", "Bearer static-token-value")
    token = OAuthTokenSet(access_token="oauth-access", refresh_token="oauth-refresh", token_type="Bearer",
                          expires_at=1900000000, scope="mcp:tools", access_id="acc_42", card_kind="agent")
    oauth.put("fedcba9876543210fedcba9876543210", token)
    return {
        "records": [{"service": s, "account": a, "value": v} for (s, a), v in sorted(backend.values.items())],
        "static_get": static.get("0123456789abcdef0123456789abcdef"),
        "oauth_get": oauth.get("fedcba9876543210fedcba9876543210").to_secret_json(),
    }


class SecurityToolRunner:
    """A fake /usr/bin/security for the Python store's security-tool backend: it keeps what each line stores."""

    def __init__(self) -> None:
        self.values: dict[tuple[str, str], str] = {}

    @staticmethod
    def _words(line: str) -> list[str]:
        words, index = [], 0
        while index < len(line):
            if line[index] == " ":
                index += 1
            elif line[index] == "'":
                index, word = index + 1, []
                while line[index] != "'":
                    index += line[index] == "\\"
                    word.append(line[index])
                    index += 1
                words.append("".join(word))
                index += 1
            else:
                end = line.find(" ", index)
                end = len(line) if end < 0 else end
                words.append(line[index:end])
                index = end
        return words

    def __call__(self, argv, **kwargs):
        if argv[1] == "-i":
            words = self._words(kwargs["input"].rstrip("\n"))
            options = dict(zip(words[2::2], words[3::2]))
            self.values[(options["-s"], options["-a"])] = options["-w"]
            return subprocess.CompletedProcess(argv, 0, "", "")
        options = dict(zip(argv[2::2], argv[3::2]))
        key = (options["-s"], options["-a"])
        found = key in self.values
        if argv[1] == "find-generic-password":
            return subprocess.CompletedProcess(argv, 0 if found else 44, self.values.get(key, "") + "\n", "")
        self.values.pop(key, None)
        return subprocess.CompletedProcess(argv, 0 if found else 44, "", "")


def native_chunked_case() -> dict:
    """What the Python store writes through the security tool for a value too long for one line.

    The generation is fixed, so the Go store, given the same generation, must write the same items.
    """

    from app_foundation.secrets import MacOSSecurityToolBackend, NativeSecretValueStore
    from app_foundation.secrets import native as native_module

    service = OAUTH_PROFILE_KEYRING_SERVICE + SECURITY_TOOL_SERVICE_SUFFIX
    account = "fedcba9876543210fedcba9876543210"
    generation = "0123456789abcdef0123456789abcdef"
    cases = []
    for name, value in (
        ("fits-one-line", '{"access_token":"' + "a" * 2900 + '","token_type":"Bearer"}'),
        ("oauth-profile-size", '{"access_token":"' + "a" * 5338 + '","token_type":"Bearer"}'),
        ("not-ascii", '{"name":"Zo\u00eb"}'),
    ):
        runner = SecurityToolRunner()
        store = NativeSecretValueStore(service=service, backend=MacOSSecurityToolBackend(runner=runner),
                                       platform_name="Darwin")
        original = native_module.secrets.token_hex
        native_module.secrets.token_hex = lambda _n: generation
        try:
            store.replace(account, value)
        finally:
            native_module.secrets.token_hex = original
        cases.append({
            "name": name, "value": value, "items": store.items_for(account, value),
            "records": [{"service": s, "account": a, "value": v} for (s, a), v in sorted(runner.values.items())],
        })
    return {"service": service, "account": account, "generation": generation, "cases": cases}


class RecordingTransport:
    def __init__(self) -> None:
        self.forms: list[tuple[str, dict]] = []

    async def post_form(self, url, payload):
        self.forms.append((url, dict(payload)))
        return {"access_token": "new-at", "refresh_token": "new-rt", "token_type": "Bearer", "expires_in": 3600,
                "access_id": "acc_42", "card_kind": "agent"}


def refresh_form_cases() -> list[dict]:
    server = AuthorizationServerMetadata(
        issuer="https://hub.example", authorization_endpoint="https://hub.example/authorize",
        token_endpoint="https://hub.example/oauth/token", registration_endpoint=None, revocation_endpoint=None,
        scopes_supported=(), supports_refresh=True, authorization_response_issuer_required=False,
    )
    cases = []
    for client_id, resource, refresh_token, scope, attempt in [
        ("client-1", None, "rt-1", "mcp:tools", ""),
        ("client-1", "https://hub.example/mcp", " rt-2 ", "  ", "B" * 43),
        ("client-1", "urn:example:thing", "rt-3", "a b", "bad"),
        ("client-1", None, "", "", ""),
        ("client-1", None, "rté", "", ""),
    ]:
        transport = RecordingTransport()
        client = OAuthClient(transport=transport)
        try:
            asyncio.run(client.refresh(
                metadata=server,
                client=OAuthClientRegistration(client_id=client_id, redirect_uris=(), source="dcr",
                                               client_metadata_url=None),
                resource=resource, refresh_token=refresh_token, scope=scope, refresh_attempt=attempt, now=1))
            cases.append({"client_id": client_id, "resource": resource or "", "refresh_token": refresh_token,
                          "scope": scope, "attempt": attempt, "form": transport.forms[0][1]})
        except ConnectionHubClientError as exc:
            cases.append({"client_id": client_id, "resource": resource or "", "refresh_token": refresh_token,
                          "scope": scope, "attempt": attempt, "error": exc.code})
    return cases


def mcp_error_cases() -> list[dict]:
    request = httpx2.Request("POST", "https://hub.example/mcp")
    cases = []
    for status, retry_after in [(401, None), (403, None), (429, "30"), (429, None), (429, "9999999999"),
                                (503, "5"), (503, None), (500, None), (404, None), (429, " 12 "), (429, "1e3")]:
        headers = {"Retry-After": retry_after} if retry_after is not None else {}
        response = httpx2.Response(status, headers=headers, request=request)
        error = httpx2.HTTPStatusError("refused", request=request, response=response)
        mapped = _safe_connection_error(error)
        wrapped = _connection_hub_error(mapped)
        cases.append({"status": status, "retry_after": retry_after, "code": wrapped.code,
                      "message": str(wrapped), "details": getattr(wrapped, "details", {}) or {}})
    return cases


def retry_after_cases() -> dict:
    oauth_values = ["30", " 30 ", "2.5", "-4", "100000", "", "soon", "inf", "nan", "Thu, 01 Jan 1970 00:00:00 GMT"]
    body_values = [b'{"retry_after": 3600}', b'{"retry_after": "3600"}', b'{"retry_after": true}', b"not json",
                   b'{"retry_after": 1.9}', b'{"retry_after": 1e1000}',
                   b'{"retry_after": ' + b'9' * 400 + b'}', b'{"retry_after": -' + b'9' * 400 + b'}']
    oauth = [{"header": value, "body": "", "value": oauth_discovery._retry_after_seconds({"retry-after": value}, b"")}
             for value in oauth_values]
    oauth += [{"header": "", "body": body.decode(), "value": oauth_discovery._retry_after_seconds({}, body)}
              for body in body_values]
    mcp_values = ["30", " 30 ", "123456789", "1234567890", "604800", "604801", "2.5", "-1", "", "x",
                  "Thu, 01 Jan 1970 00:00:00 GMT", "٣"]
    mcp = [{"header": value, "value": mcp_retry_after(value)} for value in mcp_values]
    return {"oauth": oauth, "mcp": mcp}


def token_error_cases() -> list[dict]:
    submitted = {"grant_type": "refresh_token", "refresh_token": "SecretRefreshValue123", "client_id": "client-xyz-1"}
    bodies = [
        {"error": "invalid_grant", "error_description": "The refresh token was revoked."},
        {"error": "invalid_grant", "error_description": "token SecretRefreshValue123 is bad"},
        {"error": "invalid_grant", "error_description": "partial secretre echoed"},
        {"error": "invalid_grant", "error_description": "percent Secret%52efresh"},
        {"error": "invalid_grant", "error_description": "aaaaaaaaaaaaaaaaaaaa run"},
        {"error": "invalid_grant", "error_description": "x" * 241},
        {"error": "invalid_grant", "error_description": "café"},
        {"error": "invalid_grant", "error_description": "   "},
        {"error": "made_up", "error_description": "fine words"},
        {"error": "slow_down"},
        "not json",
    ]
    cases = []
    for body in bodies:
        raw = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        cases.append({"body": raw.decode(), "code": oauth_discovery._token_error_code(raw),
                      "description": oauth_discovery._token_error_description(raw, submitted)})
    return {"submitted": submitted, "cases": cases}


def url_validation_cases() -> dict:
    web = []
    for url in URLS + ["https://a.b", "https://a.b/x?y=1", "HTTPS://A.B/x"]:
        for allow_query in (True, False):
            for loopback_only in (False, True):
                case = outcome(validate_web_url, url, code="c", allow_query=allow_query, loopback_only=loopback_only)
                web.append({"url": url, "allow_query": allow_query, "loopback_only": loopback_only, **case})
    resources = [{"input": url, **outcome(validate_resource_identifier, url)}
                 for url in URLS + ["urn:ietf:params:x", "urn:", "urn://x", "urn:a b", "URN:Thing", "https://a.b"]]
    issuers = [{"issuer": url, **outcome(lambda u: list(authorization_server_metadata_urls(u)), url)}
               for url in ["https://hub.example", "https://hub.example/", "https://hub.example/tenant/x/",
                           "https://hub.example/a?b", "http://localhost:9/x", "http://hub.example"]]
    discovery = [
        {"challenge": challenge, "server": server,
         "value": build_protected_resource_metadata_discovery_urls(challenge or None, server)}
        for challenge, server in [
            ("", "https://hub.example/mcp"), ("https://meta.example/prm", "https://hub.example/a/b/"),
            ("", "https://hub.example"), ("", "https://hub.example/"), ("", "https://hub.example/a/../b/./c"),
            ("", "https://hub.example/x;p=1"), ("", "https://hub.example/a/.."),
        ]
    ]
    allowed = [
        {"requested": requested, "configured": configured,
         "value": check_resource_allowed(requested_resource=requested, configured_resource=configured)}
        for requested, configured in [
            ("https://hub.example/mcp", "https://hub.example/mcp"), ("https://hub.example/mcp/x", "https://hub.example/mcp"),
            ("https://hub.example/mcp", "https://hub.example/mcp/"), ("https://hub.example/mcp2", "https://hub.example/mcp"),
            ("https://HUB.example/mcp", "https://hub.example/"), ("http://hub.example/mcp", "https://hub.example/mcp"),
            ("https://hub.example:443/mcp", "https://hub.example/mcp"),
        ]
    ]
    resource_urls = [{"url": url, "value": resource_url_from_server_url(url)}
                     for url in ["HTTPS://Hub.Example/MCP#frag", "https://hub.example/a?b=C", "https://hub.example"]]
    return {"web": web, "resources": resources, "issuers": issuers, "prm_discovery": discovery,
            "check_resource_allowed": allowed, "resource_url": resource_urls}


def metadata_cases() -> dict:
    prm = [
        ({"resource": "https://hub.example/mcp", "authorization_servers": ["https://hub.example/"],
          "scopes_supported": ["a", "b"]}, "https://hub.example/mcp"),
        ({"resource": "https://hub.example/mcp", "authorization_servers": []}, "https://hub.example/mcp"),
        ({"resource": "https://hub.example/mcp", "authorization_servers": ["https://a", "https://b"]}, "https://hub.example/mcp"),
        ({"resource": "https://hub.example/other", "authorization_servers": ["https://a"]}, "https://hub.example/mcp"),
        ({"resource": "https://hub.example/mcp", "authorization_servers": ["http://hub.example"]}, "https://hub.example/mcp"),
    ]
    prm_cases = []
    for payload, expected in prm:
        try:
            value = ProtectedResourceMetadata.from_mapping(payload, expected_resource=expected)
            prm_cases.append({"payload": payload, "expected": expected,
                              "value": {"resource": value.resource, "authorization_server": value.authorization_server,
                                        "scopes_supported": list(value.scopes_supported)}})
        except ConnectionHubClientError as exc:
            prm_cases.append({"payload": payload, "expected": expected, "error": exc.code})
    good = {"issuer": "https://hub.example/", "authorization_endpoint": "https://hub.example/authorize",
            "token_endpoint": "https://hub.example/oauth/token", "revocation_endpoint": "https://hub.example/oauth/revoke",
            "grant_types_supported": ["authorization_code", "refresh_token"], "response_types_supported": ["code"],
            "code_challenge_methods_supported": ["S256"], "token_endpoint_auth_methods_supported": ["none"]}
    server = [
        good,
        {**good, "grant_types_supported": ["authorization_code"]},
        {**good, "issuer": "https://other.example"},
        {**good, "code_challenge_methods_supported": ["plain"]},
        {**good, "token_endpoint_auth_methods_supported": ["client_secret_basic"]},
        {**good, "grant_types_supported": ["authorization_code", "urn:ietf:params:oauth:grant-type:device_code"]},
        {**good, "token_endpoint": "http://hub.example/token"},
        {**good, "response_types_supported": ["token"]},
    ]
    server_cases = []
    for payload in server:
        try:
            value = AuthorizationServerMetadata.from_mapping(payload, expected_issuer="https://hub.example")
            server_cases.append({"payload": payload, "value": {
                "issuer": value.issuer, "token_endpoint": value.token_endpoint,
                "revocation_endpoint": value.revocation_endpoint or "", "supports_refresh": value.supports_refresh}})
        except ConnectionHubClientError as exc:
            server_cases.append({"payload": payload, "error": exc.code})
    return {"protected_resource": prm_cases, "authorization_server": server_cases}


def scalar_cases() -> dict:
    return {
        "normalize_bearer": [{"input": value, **outcome(normalize_bearer, value)} for value in [
            "abc", "  Bearer abc  ", "bearer   abc", "BEARER", "bearer", "", "a b", "Bearer a b", "x" * 16384,
            "x" * 16385, "tab\tvalue", "del\x7f", "ünïcode", "Bearerabc", "Bearer\tabc"]],
        "validate_name": [{"input": value, **outcome(validate_name, value)} for value in [
            "relay", " relay ", "a" * 64, "a" * 65, "-x", "x-", "x.y_z-1", "", "é", "x\n", "x y"]],
        "validate_endpoint": [{"input": value, **outcome(validate_endpoint, value)} for value in URLS],
        "validate_access_id": [{"input": value, **outcome(validate_access_id, value)} for value in [
            "acc_1", " acc_1 ", "", "a b", "a\x01", "a" * 256, "a" * 257, "é", "a\x1c"]],
        "urlsplit": [split_case(url) for url in URLS],
    }


def main() -> None:
    output = Path(sys.argv[1]) if len(sys.argv) > 1 else TESTDATA
    output.mkdir(exist_ok=True)
    fixtures = {
        "scalars.json": scalar_cases(),
        "paths.json": paths_cases(),
        "profiles.json": {"records": profile_records(), "store": store_bytes_case()},
        "tokens.json": token_cases(),
        "keyring.json": keyring_case(),
        "native_chunked.json": native_chunked_case(),
        "refresh_form.json": refresh_form_cases(),
        "mcp_errors.json": mcp_error_cases(),
        "retry_after.json": retry_after_cases(),
        "token_errors.json": token_error_cases(),
        "urls.json": url_validation_cases(),
        "metadata.json": metadata_cases(),
        "signin.json": signin_fixtures.signin_cases(),
        "signin_flows.json": signin_fixtures.flow_cases(),
        "profile_operations.json": profile_fixtures.profile_operation_cases(),
    }
    for name, value in fixtures.items():
        (output / name).write_text(json.dumps(value, indent=1, sort_keys=True, ensure_ascii=False) + "\n",
                                     encoding="utf-8")
    print(f"wrote {len(fixtures)} fixtures to {output}")


if __name__ == "__main__":
    main()
