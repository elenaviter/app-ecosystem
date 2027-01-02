# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter
"""The sign-in fixtures: browser and device authorization, from the Python caller.

generate.py writes them as ../testdata/signin.json (the pure pieces: PKCE,
query parsing, authorization server metadata, client registration, the
authorization URL, the token, device and revocation forms, device prompts and
the device polling decisions) and ../testdata/signin_flows.json (the loopback
callback driven over a socket, and whole sign-ins: authorize and reconnect
against a fake authorization server, with the profiles.json bytes and the
credential-store records they leave).

No fixture holds a real credential: every token, code and secret here is
made up. Nothing here reaches a network beyond this machine's loopback.
"""

from __future__ import annotations

import asyncio
import json
import re
import socket
import tempfile
import threading
import types
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit

import httpx2
from keyring.backend import KeyringBackend
from keyring.errors import PasswordDeleteError

from connection_hub.caller import models as caller_models
from connection_hub.caller.authorization import discovery as oauth_discovery
from connection_hub.caller.authorization import models as auth_models
from connection_hub.caller.authorization.callback import LoopbackCallbackServer
from connection_hub.caller.authorization.client import OAuthClient
from connection_hub.caller.authorization.device import (
    DeviceAuthorizationFlow,
    DeviceAuthorizationPrompt,
)
from connection_hub.caller.authorization.discovery import (
    HttpxOAuthTransport,
    McpOAuthEndpointDiscovery,
    OAuthDiscovery,
    OAuthDiscoveryResult,
)
from connection_hub.caller.authorization.flow import BrowserAuthorizationFlow
from connection_hub.caller.authorization.models import (
    AuthorizationServerMetadata,
    OAuthClientRegistration,
    OAuthTokenSet,
    ProtectedResourceMetadata,
)
from connection_hub.caller.authorization.pkce import PKCEParameters, code_challenge, generate_pkce
from connection_hub.caller.authorization.profile_session import OAuthProfileSessionService
from connection_hub.caller.authorization.sign_in_wait import SignInWait
from connection_hub.caller.authorization.session import NativeOAuthProfileCredentialStore
from connection_hub.caller.errors import ConnectionHubClientError, UpstreamError
from connection_hub.caller.models import ProbeResult
from connection_hub.caller.state import ProfileStore
from connection_hub.delegated_credentials.oauth.clients import client_uses_full_card_catalog

DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"


class MemoryKeyring(KeyringBackend):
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


def error_of(exc: ConnectionHubClientError) -> dict:
    return {"error": exc.code}


# ---------------------------------------------------------------- pure pieces

def pkce_cases() -> dict:
    verifiers = ["abc", "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk", "x" * 128, "-_~."]
    generated = generate_pkce()
    return {
        "challenges": [{"verifier": v, "challenge": code_challenge(v)} for v in verifiers],
        "generated": {"verifier_length": len(generated.code_verifier), "state_length": len(generated.state),
                      "challenge_length": len(generated.code_challenge)},
    }


def query_cases() -> dict:
    qsl_inputs = ["", "a=1&b=2", "a=1&&b=2", "a", "a=", "=x", "a=1&a=2", "a+b=c+d", "a=%20%2B%zz%4", "x=%C3%A9",
                  "x=%C3", "x=%E2%82", "x=%ED%A0%80", "x=%F0%80", "x=%FF", "&", "a=1&", "x=é%C3%A9", "k=v=w",
                  "a=1;b=2"]
    qsl = []
    for qs in qsl_inputs:
        for keep_blank in (False, True):
            for strict in (False, True):
                for max_fields in (None, 2):
                    try:
                        value = [list(pair) for pair in parse_qsl(qs, keep_blank_values=keep_blank,
                                                                 strict_parsing=strict, max_num_fields=max_fields)]
                        qsl.append({"qs": qs, "keep_blank": keep_blank, "strict": strict,
                                    "max_fields": max_fields or 0, "value": value})
                    except ValueError:
                        qsl.append({"qs": qs, "keep_blank": keep_blank, "strict": strict,
                                    "max_fields": max_fields or 0, "error": "ValueError"})
    unquotes = [{"input": s, "value": unquote(s)} for s in
                ["plain", "%41%42", "%4", "%", "%%41", "a%2fb", "%e2%82%ac", "%E2%82", "x%C3%A9y", "é%41", "%C3é%A9",
                 "%F4%90%80%80", "%C0%AF", "%E0%80%AF", "%F0%9F%98%80"]]
    encodes = [{"pairs": pairs, "value": urlencode([tuple(pair) for pair in pairs])} for pairs in [
        [["a", "b c"], ["d", "e+f"]], [["x", "é/?&=#"]], [["k", "-_.~!*'()"]], [["", ""]],
    ]]
    return {"parse_qsl": qsl, "unquote": unquotes, "urlencode": encodes}


GOOD_SERVER = {
    "issuer": "https://hub.example/", "authorization_endpoint": "https://hub.example/authorize",
    "token_endpoint": "https://hub.example/oauth/token", "revocation_endpoint": "https://hub.example/oauth/revoke",
    "registration_endpoint": "https://hub.example/oauth/register",
    "grant_types_supported": ["authorization_code", "refresh_token", DEVICE_GRANT],
    "device_authorization_endpoint": "https://hub.example/oauth/device",
    "response_types_supported": ["code"], "code_challenge_methods_supported": ["S256"],
    "token_endpoint_auth_methods_supported": ["none"], "scopes_supported": ["mcp:tools", "mcp:admin"],
    "authorization_response_iss_parameter_supported": True, "client_id_metadata_document_supported": True,
}


def server_dict(server: AuthorizationServerMetadata) -> dict:
    return {
        "issuer": server.issuer, "authorization_endpoint": server.authorization_endpoint,
        "token_endpoint": server.token_endpoint, "registration_endpoint": server.registration_endpoint or "",
        "revocation_endpoint": server.revocation_endpoint or "", "scopes_supported": list(server.scopes_supported),
        "supports_refresh": server.supports_refresh,
        "authorization_response_issuer_required": server.authorization_response_issuer_required,
        "client_id_metadata_document_supported": server.client_id_metadata_document_supported,
        "device_authorization_endpoint": server.device_authorization_endpoint or "",
        "supports_device_authorization": server.supports_device_authorization,
    }


def server_metadata_cases() -> list[dict]:
    payloads = [
        GOOD_SERVER,
        {k: v for k, v in GOOD_SERVER.items() if k not in ("registration_endpoint", "revocation_endpoint",
                                                            "device_authorization_endpoint", "scopes_supported")}
        | {"grant_types_supported": ["authorization_code"]},
        {**GOOD_SERVER, "device_authorization_endpoint": ""},
        {**GOOD_SERVER, "device_authorization_endpoint": "http://hub.example/device"},
        {**GOOD_SERVER, "grant_types_supported": ["authorization_code"], "device_authorization_endpoint": "https://hub.example/d"},
        {**GOOD_SERVER, "registration_endpoint": "ftp://hub.example/r"},
        {**GOOD_SERVER, "revocation_endpoint": "http://hub.example/r"},
        {**GOOD_SERVER, "authorization_endpoint": "https://hub.example/authorize?tenant=a"},
        {**GOOD_SERVER, "authorization_endpoint": "https://hub.example/authorize#f"},
        {**GOOD_SERVER, "authorization_response_iss_parameter_supported": "yes", "client_id_metadata_document_supported": 0},
        {**GOOD_SERVER, "authorization_response_iss_parameter_supported": "", "client_id_metadata_document_supported": [1]},
        {**GOOD_SERVER, "scopes_supported": ["a", ""]},
        {**GOOD_SERVER, "token_endpoint": "https://hub.example/token?x=1"},
        {**GOOD_SERVER, "issuer": "http://localhost:9000"},
    ]
    cases = []
    for payload in payloads:
        expected = "http://localhost:9000" if payload.get("issuer") == "http://localhost:9000" else "https://hub.example"
        try:
            value = AuthorizationServerMetadata.from_mapping(payload, expected_issuer=expected)
            cases.append({"payload": payload, "expected_issuer": expected, "value": server_dict(value)})
        except ConnectionHubClientError as exc:
            cases.append({"payload": payload, "expected_issuer": expected, **error_of(exc)})
    return cases


def server_from(payload: dict) -> AuthorizationServerMetadata:
    return AuthorizationServerMetadata.from_mapping(payload, expected_issuer="https://hub.example")


def registration_dict(registration: OAuthClientRegistration) -> dict:
    return {"client_id": registration.client_id, "redirect_uris": list(registration.redirect_uris),
            "token_endpoint_auth_method": registration.token_endpoint_auth_method, "source": registration.source,
            "client_metadata_url": registration.client_metadata_url or ""}


class RecordingTransport:
    """An OAuthTransport that records each call and answers from a script."""

    def __init__(self, answer=None) -> None:
        self.calls: list[dict] = []
        self.answer = answer

    def _reply(self, kind, url, payload):
        self.calls.append({"kind": kind, "url": url, "payload": dict(payload) if payload is not None else None})
        answer = self.answer(kind, url, payload) if callable(self.answer) else self.answer
        if isinstance(answer, Exception):
            raise answer
        return answer if answer is not None else {}

    async def get_json(self, url):
        return self._reply("get_json", url, None)

    async def post_json(self, url, payload):
        return self._reply("post_json", url, payload)

    async def post_form(self, url, payload):
        return self._reply("post_form", url, payload)


def echo_registration(kind, url, payload):
    return {"client_id": "client-dcr-1", "redirect_uris": payload["redirect_uris"], "token_endpoint_auth_method": "none"}


def registration_cases() -> list[dict]:
    no_registration = {k: v for k, v in GOOD_SERVER.items() if k != "registration_endpoint"}
    no_refresh = {**GOOD_SERVER, "grant_types_supported": ["authorization_code"],
                  "device_authorization_endpoint": "https://hub.example/oauth/device"}
    no_cimd = {**GOOD_SERVER, "client_id_metadata_document_supported": False}
    specs = [
        ("dcr", GOOD_SERVER, {}, None),
        ("dcr_device", GOOD_SERVER, {"device_authorization": True}, None),
        ("dcr_no_refresh", no_refresh, {}, None),
        ("dcr_metadata", GOOD_SERVER, {"client_metadata": {"software_id": "pb", "kdcube_credential_use": "multi_resource",
                                                           "nested": {"a": [1, 2]}}}, None),
        ("dcr_metadata_overrides_name", GOOD_SERVER, {"client_metadata": {"client_name": "Other"}}, None),
        ("reserved_metadata", GOOD_SERVER, {"client_metadata": {" Redirect_URIS ": ["x"]}}, None),
        ("metadata_with_provisioned", GOOD_SERVER, {"client_metadata": {"a": 1}, "provisioned_client_id": "c"}, None),
        ("provisioned", GOOD_SERVER, {"provisioned_client_id": "  client-p  "}, None),
        ("provisioned_blank", GOOD_SERVER, {"provisioned_client_id": "   "}, None),
        ("provisioned_bad", GOOD_SERVER, {"provisioned_client_id": "clïent"}, None),
        ("cimd", GOOD_SERVER, {"client_metadata_url": "https://client.example/meta.json"}, None),
        ("cimd_unsupported_falls_to_dcr", no_cimd, {"client_metadata_url": "https://client.example/meta.json"}, None),
        ("cimd_root_path", GOOD_SERVER, {"client_metadata_url": "https://client.example/"}, None),
        ("cimd_http_loopback", GOOD_SERVER, {"client_metadata_url": "http://127.0.0.1/meta.json"}, None),
        ("cimd_params_root", GOOD_SERVER, {"client_metadata_url": "https://client.example/;p"}, None),
        ("no_registration_endpoint", no_registration, {}, None),
        ("bad_client_name", GOOD_SERVER, {"client_name": "bad\x01name"}, None),
        ("long_client_name", GOOD_SERVER, {"client_name": "n" * 161}, None),
        ("unicode_client_name", GOOD_SERVER, {"client_name": " Café agent "}, None),
        ("bad_redirect", GOOD_SERVER, {"redirect_uri": "https://hub.example/callback"}, None),
        ("response_other_redirect", GOOD_SERVER, {}, {"client_id": "c", "redirect_uris": ["http://127.0.0.1:9/other"]}),
        ("response_secret_method", GOOD_SERVER, {}, {"client_id": "c", "redirect_uris": ["http://127.0.0.1:8765/callback"],
                                                      "token_endpoint_auth_method": "client_secret_basic"}),
        ("response_no_client", GOOD_SERVER, {}, {"redirect_uris": ["http://127.0.0.1:8765/callback"]}),
        ("response_remote_redirect", GOOD_SERVER, {}, {"client_id": "c", "redirect_uris": ["https://hub.example/cb"]}),
        ("response_extra_redirects", GOOD_SERVER, {}, {"client_id": "c", "redirect_uris": [
            "http://localhost:1/x", "http://127.0.0.1:8765/callback"]}),
        ("registration_refused", GOOD_SERVER, {}, oauth_discovery._request_error(
            failure_code="oauth_client_registration_failed", method="POST",
            endpoint="https://hub.example/oauth/register", status=400, request_id="r1")),
    ]
    cases = []
    for name, payload, options, answer in specs:
        server = server_from(payload)
        transport = RecordingTransport(answer if answer is not None else echo_registration)
        client = OAuthClient(transport=transport)
        arguments = {"redirect_uri": "http://127.0.0.1:8765/callback", **options}
        try:
            value = asyncio.run(client.register_native_client(metadata=server, **arguments))
            result = {"value": registration_dict(value)}
        except ConnectionHubClientError as exc:
            result = error_of(exc)
        cases.append({"name": name, "server": payload, "options": {k: v for k, v in options.items()},
                      "redirect_uri": arguments["redirect_uri"], "calls": transport.calls, **result})
    return cases


def registration_response_cases() -> list[dict]:
    responses = [
        {"client_id": "c", "redirect_uris": ["http://127.0.0.1:8765/callback"]},
        {"client_id": " c ", "redirect_uris": ["HTTP://127.0.0.1:8765/callback"], "token_endpoint_auth_method": ""},
        {"client_id": "c", "redirect_uris": []},
        {"client_id": "c", "redirect_uris": "http://127.0.0.1:8765/callback"},
        {"client_id": 42, "redirect_uris": ["http://127.0.0.1:8765/callback"]},
        {"client_id": "c" * 4097, "redirect_uris": ["http://127.0.0.1:8765/callback"]},
        {"client_id": "c", "redirect_uris": ["http://127.0.0.1:8765/callback", ""]},
        {"client_id": "c", "redirect_uris": ["http://127.0.0.1:8765/callback"], "token_endpoint_auth_method": "none "},
    ]
    cases = []
    for response in responses:
        for expected in ("http://127.0.0.1:8765/callback", "http://hub.example/callback"):
            try:
                value = OAuthClientRegistration.from_mapping(response, expected_redirect_uri=expected)
                cases.append({"response": response, "expected": expected, "value": registration_dict(value)})
            except ConnectionHubClientError as exc:
                cases.append({"response": response, "expected": expected, **error_of(exc)})
    return cases


REGISTERED = OAuthClientRegistration(client_id="client-1", redirect_uris=("http://127.0.0.1:8765/callback",))
PKCE = PKCEParameters(code_verifier="verifier-" + "v" * 40, code_challenge="challenge-abc", state="state-xyz")


def authorization_url_cases() -> list[dict]:
    specs = [
        ("https://hub.example/authorize", "", "", None, {}),
        ("https://hub.example/authorize", "https://hub.example/mcp", "mcp:tools mcp:admin", None, {}),
        ("https://hub.example/authorize?tenant=a%20b&x=", "urn:example:r", "", None, {}),
        ("https://hub.example/authorize?state=1", "", "", None, {}),
        ("https://hub.example/authorize?" + "&".join(f"k{i}=v" for i in range(129)), "", "", None, {}),
        ("https://hub.example/authorize?a=%zz&b=%C3", "", "", None, {}),
        ("https://hub.example/authorize", "", "", None, {"prompt": "consent", "audience": "x y"}),
        ("https://hub.example/authorize", "", "", None, {"scope": "x"}),
        ("https://hub.example/authorize", "", "", None, {"bad key": "x"}),
        ("https://hub.example/authorize", "", "", "http://127.0.0.1:9999/callback", {}),
        ("https://hub.example/authorize", "ftp://x", "", None, {}),
        ("https://hub.example/authorize", "", "é", None, {}),
        ("https://hub.example/a;p?b=1", "", "  s  ", None, {}),
    ]
    cases = []
    for endpoint, resource, scope, redirect, extra in specs:
        server = AuthorizationServerMetadata(
            issuer="https://hub.example", authorization_endpoint=endpoint,
            token_endpoint="https://hub.example/oauth/token", registration_endpoint=None,
            revocation_endpoint=None, scopes_supported=(), supports_refresh=True,
            authorization_response_issuer_required=False)
        client = OAuthClient(transport=RecordingTransport())
        redirect_uri = redirect or "http://127.0.0.1:8765/callback"
        base = {"endpoint": endpoint, "resource": resource, "scope": scope, "redirect_uri": redirect_uri,
                "extra": [[k, v] for k, v in extra.items()]}
        try:
            value = client.authorization_url(metadata=server, client=REGISTERED, redirect_uri=redirect_uri,
                                             resource=resource, pkce=PKCE, scope=scope, extra_parameters=extra)
            cases.append({**base, "value": value})
        except ConnectionHubClientError as exc:
            cases.append({**base, **error_of(exc)})
    return cases


TOKEN_RESPONSE = {"access_token": "access-1", "refresh_token": "refresh-1", "token_type": "Bearer", "expires_in": 3600,
                  "access_id": "acc_42", "card_kind": "agent"}


def form_cases() -> dict:
    server = server_from(GOOD_SERVER)
    no_device = server_from({**GOOD_SERVER, "grant_types_supported": ["authorization_code"],
                             "device_authorization_endpoint": ""})
    no_revocation = server_from({k: v for k, v in GOOD_SERVER.items() if k != "revocation_endpoint"})

    def run(call):
        transport = RecordingTransport(lambda kind, url, payload: dict(TOKEN_RESPONSE) if "token" in url else {
            "device_code": "device-1", "user_code": "ABCD", "verification_uri": "https://hub.example/device",
            "expires_in": 600})
        client = OAuthClient(transport=transport)
        try:
            value = asyncio.run(call(client))
            if isinstance(value, OAuthTokenSet):
                value = value.to_secret_json()
            elif isinstance(value, DeviceAuthorizationPrompt):
                value = prompt_dict(value)
            return {"calls": transport.calls, "value": value}
        except ConnectionHubClientError as exc:
            return {"calls": transport.calls, **error_of(exc)}

    code = []
    for redirect, resource, value, verifier, scope in [
        ("http://127.0.0.1:8765/callback", "", "code-1", "verifier-1", ""),
        ("http://127.0.0.1:8765/callback", "https://hub.example/mcp", " code-2 ", "v", "default:scope"),
        ("https://hub.example/callback", "", "code", "v", ""),
        ("http://127.0.0.1:8765/callback", "", "co de\x01", "v", ""),
        ("http://127.0.0.1:8765/callback", "", "code", "", ""),
    ]:
        outcome = run(lambda client: client.exchange_code(
            metadata=server, client=REGISTERED, redirect_uri=redirect, resource=resource, code=value,
            code_verifier=verifier, scope=scope, now=1_800_000_000))
        code.append({"redirect_uri": redirect, "resource": resource, "code": value, "verifier": verifier,
                     "scope": scope, **outcome})
    device = []
    for which, resource, scope, access_id, continuity in [
        ("device", "", "", "", ""),
        ("device", "https://hub.example/mcp", " mcp:tools ", " acc_42 ", "refresh-old"),
        ("device", "", "", "a" * 257, ""),
        ("none", "", "", "", ""),
        ("device", "bad resource", "", "", ""),
    ]:
        metadata = server if which == "device" else no_device
        outcome = run(lambda client: client.request_device_authorization(
            metadata=metadata, client=REGISTERED, resource=resource, scope=scope,
            requested_access_id=access_id, continuity_refresh_token=continuity))
        device.append({"server": which, "resource": resource, "scope": scope, "access_id": access_id,
                       "continuity": continuity, **outcome})
    device_code = []
    for value, scope in [("device-1", ""), (" device-2 ", "s"), ("", ""), ("dev ice", "")]:
        outcome = run(lambda client: client.exchange_device_code(
            metadata=server, client=REGISTERED, device_code=value, scope=scope, now=1_800_000_000))
        device_code.append({"device_code": value, "scope": scope, **outcome})
    revoke = []
    for which, token, hint in [("server", "refresh-1", "refresh_token"), ("server", "access-1", "access_token"),
                               ("server", "x", "id_token"), ("none", "x", "access_token"), ("server", "", "access_token")]:
        metadata = server if which == "server" else no_revocation
        outcome = run(lambda client: client.revoke(metadata=metadata, client=REGISTERED, token=token,
                                                    token_type_hint=hint))
        revoke.append({"server": which, "token": token, "hint": hint, **outcome})
    return {"exchange_code": code, "device_authorization": device, "device_code": device_code, "revoke": revoke}


def prompt_dict(prompt: DeviceAuthorizationPrompt) -> dict:
    return {"device_code": prompt.device_code, "user_code": prompt.user_code,
            "verification_uri": prompt.verification_uri,
            "verification_uri_complete": prompt.verification_uri_complete or "",
            "expires_in": prompt.expires_in, "interval": prompt.interval}


def device_prompt_cases() -> list[dict]:
    good = {"device_code": "dev-1", "user_code": "ABCD-EFGH", "verification_uri": "https://hub.example/device",
            "verification_uri_complete": "https://hub.example/device?code=ABCD", "expires_in": 600, "interval": 7}
    payloads = [
        good,
        {k: v for k, v in good.items() if k not in ("interval", "verification_uri_complete")},
        {**good, "interval": 0}, {**good, "interval": 301}, {**good, "interval": None}, {**good, "interval": "9"},
        {**good, "interval": 2.9}, {**good, "interval": True}, {**good, "interval": "2.5"},
        {**good, "expires_in": None}, {**good, "expires_in": 86401}, {**good, "expires_in": "60"},
        {**good, "device_code": ""}, {**good, "device_code": 12345}, {**good, "device_code": "d\x7f"},
        {**good, "user_code": "u" * 129}, {**good, "user_code": None},
        {**good, "verification_uri": "http://hub.example/device"},
        {**good, "verification_uri_complete": "  "}, {**good, "verification_uri_complete": "ftp://x"},
        {**good, "user_code": " Code é "},
    ]
    cases = []
    for payload in payloads:
        try:
            cases.append({"payload": payload, "value": prompt_dict(DeviceAuthorizationPrompt.from_mapping(payload))})
        except ConnectionHubClientError as exc:
            cases.append({"payload": payload, **error_of(exc)})
    return cases


def token_refusal(oauth_error: str, status: int = 400, retry_after: int | None = None) -> ConnectionHubClientError:
    return oauth_discovery._request_error(
        failure_code="oauth_token_request_failed", method="POST", endpoint="https://hub.example/oauth/token",
        status=status, server_reason=oauth_error, oauth_error=oauth_error, retry_after_seconds=retry_after, request_id="r1")


class PollingClient:
    """The device flow's client, answering the token polls from a script."""

    def __init__(self, prompt: dict, script: list[str]) -> None:
        self.prompt = prompt
        self.script = list(script)
        self.exchanges = 0

    async def register_device_client(self, **_kwargs):
        return REGISTERED

    async def request_device_authorization(self, **_kwargs):
        return DeviceAuthorizationPrompt.from_mapping(self.prompt)

    async def exchange_device_code(self, **_kwargs):
        self.exchanges += 1
        step = self.script.pop(0) if self.script else "authorization_pending"
        if step == "ok":
            return OAuthTokenSet.from_mapping(TOKEN_RESPONSE, now=1_800_000_000)
        if step.startswith("status:"):
            _, status, *after = step.split(":")  # status:429:25 is a 429 that names a wait of 25 seconds
            raise token_refusal("", status=int(status), retry_after=int(after[0]) if after else None)
        if step == "no_answer":
            raise oauth_discovery._request_error(
                failure_code="oauth_token_request_failed", method="POST", endpoint="https://hub.example/oauth/token",
                failure_kind="ConnectError", request_id="r1")
        raise token_refusal(step)


def device_poll_cases() -> list[dict]:
    specs = [
        ("approved_first", 600, 5, None, ["ok"]),
        ("pending_then_ok", 600, 5, 300.0, ["authorization_pending", "authorization_pending", "ok"]),
        ("slow_down", 600, 5, 300.0, ["slow_down", "slow_down", "authorization_pending", "ok"]),
        ("access_denied", 600, 5, 300.0, ["authorization_pending", "access_denied"]),
        ("expired_token", 600, 5, 300.0, ["expired_token"]),
        ("replayed", 600, 5, 300.0, ["device_code_replayed"]),
        ("client_mismatch", 600, 5, 300.0, ["device_client_mismatch"]),
        ("card_mismatch", 600, 5, 300.0, ["device_card_mismatch"]),
        ("revision_conflict", 600, 5, 300.0, ["device_card_revision_conflict"]),
        ("continuity", 600, 5, 300.0, ["card_continuity_required"]),
        ("restart", 600, 5, 300.0, ["device_authorization_restart_required"]),
        ("other_refusal", 600, 5, 300.0, ["invalid_grant"]),
        ("server_error", 600, 5, 300.0, ["status:500"]),
        ("server_restarts", 600, 5, 300.0,
         ["authorization_pending", "status:502", "no_answer", "status:503", "status:504", "authorization_pending", "ok"]),
        ("too_many_requests", 600, 5, 300.0, ["authorization_pending", "status:429", "status:429", "authorization_pending", "ok"]),
        ("server_names_its_wait", 600, 5, 300.0, ["authorization_pending", "status:429:25", "status:429:2", "authorization_pending", "ok"]),
        ("too_many_requests_until_expiry", 60, 5, None, ["status:429"] * 10),
        ("refused_after_too_many_requests", 600, 5, 300.0, ["status:429", "access_denied"]),
        ("person_takes_two_minutes", 600, 5, None, ["authorization_pending"] * 18 + ["ok"]),
        ("server_stays_away", 60, 5, None, ["status:502"] * 10),
        ("slow_down_after_away", 600, 5, 300.0, ["status:502", "slow_down", "no_answer", "ok"]),
        ("prompt_expires", 12, 5, 300.0, ["authorization_pending"] * 10),
        ("timeout_bounds", 600, 5, 7.0, ["authorization_pending"] * 10),
        ("timeout_floor", 600, 5, 0.0, ["authorization_pending"] * 10),
        ("slow_down_past_deadline", 20, 5, None, ["slow_down", "slow_down", "slow_down"]),
        ("interval_beyond_expiry", 3, 10, None, ["ok"]),
    ]
    cases = []
    for name, expires_in, interval, timeout, script in specs:
        clock = [1000.0]
        sleeps: list[float] = []

        async def sleep(seconds: float) -> None:
            sleeps.append(seconds)
            clock[0] += seconds

        prompt = {"device_code": "dev-1", "user_code": "ABCD", "verification_uri": "https://hub.example/device",
                  "expires_in": expires_in, "interval": interval}
        client = PollingClient(prompt, script)
        flow = DeviceAuthorizationFlow(client=client, sleep=sleep, monotonic=lambda: clock[0])
        server = server_from(GOOD_SERVER)
        presented = []
        try:
            grant = asyncio.run(flow.authorize_discovered(
                protected_resource_metadata_url="https://hub.example/.well-known/oauth-protected-resource/mcp",
                discovered=OAuthDiscoveryResult(protected_resource=ProtectedResourceMetadata(
                    resource="https://hub.example/mcp", authorization_server="https://hub.example"),
                    authorization_server=server),
                resource="", presenter=presented.append, timeout_seconds=timeout))
            result = {"value": grant.token.to_secret_json()}
        except ConnectionHubClientError as exc:
            result = error_of(exc)
        cases.append({"name": name, "expires_in": expires_in, "interval": interval,
                      "timeout": -1 if timeout is None else timeout, "script": script,
                      "sleeps": sleeps, "exchanges": client.exchanges, "presented": len(presented), **result})
    return cases


def token_response_cases() -> list[dict]:
    payloads = [
        ({"access_token": "a", "access_id": "acc 1"}, ""),
        ({"access_token": "a", "access_id": "a" * 257}, ""),
        ({"access_token": "a", "access_id": ""}, ""),
        ({"access_token": "a", "card_kind": " connector "}, ""),
        ({"access_token": "a", "card_kind": "control"}, ""),
        ({"access_token": "a", "scope": 5}, ""),
        ({"access_token": "a", "scope": ""}, "fallback"),
        ({"access_token": "a", "expires_in": True}, ""),
        ({"access_token": "a", "refresh_token": None}, ""),
        ({"access_token": "a", "refresh_token": 7}, ""),
        ({"access_token": " a "}, ""),
        ({"access_token": "a", "token_type": None}, ""),
        ([], ""),
    ]
    cases = []
    for payload, default_scope in payloads:
        try:
            token = OAuthTokenSet.from_mapping(payload, default_scope=default_scope, now=1_800_000_000)
            cases.append({"input": payload, "default_scope": default_scope, "value": token.to_secret_json()})
        except ConnectionHubClientError as exc:
            cases.append({"input": payload, "default_scope": default_scope, **error_of(exc)})
        except AttributeError:
            cases.append({"input": payload, "default_scope": default_scope, "error": "AttributeError"})
    return cases


def full_card_cases() -> list[dict]:
    values = [None, {}, {"kdcube_credential_use": "multi_resource"}, {"kdcube_credential_use": " Multi_Resource "},
              {"kdcube_credential_use": "single"}, {"client_metadata": {"kdcube_credential_use": "multi_resource"}},
              {"client_metadata": "x", "kdcube_credential_use": "multi_resource"},
              {"client_metadata": {}, "kdcube_credential_use": "multi_resource"}, {"kdcube_credential_use": True}]
    return [{"input": value, "value": client_uses_full_card_catalog(value)} for value in values]


def signin_cases() -> dict:
    return {
        "pkce": pkce_cases(),
        "query": query_cases(),
        "server_metadata": server_metadata_cases(),
        "registration": registration_cases(),
        "registration_responses": registration_response_cases(),
        "authorization_urls": authorization_url_cases(),
        "forms": form_cases(),
        "device_prompts": device_prompt_cases(),
        "device_polls": device_poll_cases(),
        "token_responses": token_response_cases(),
        "full_card": full_card_cases(),
    }


# ------------------------------------------------------------------- callback

CALLBACK_STATE = "state-123"
CALLBACK_ISSUER = "https://hub.example"


def raw_get(port: int, target: str) -> dict:
    """One GET with the request target sent as is; the status and body, or no response."""

    with socket.create_connection(("127.0.0.1", port), timeout=5) as connection:
        connection.sendall(f"GET {target} HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n".encode("latin-1"))
        chunks = []
        while True:
            try:
                chunk = connection.recv(65536)
            except ConnectionResetError:
                break
            if not chunk:
                break
            chunks.append(chunk)
    data = b"".join(chunks)
    if not data:
        return {"status": 0, "body": ""}
    head, _, body = data.partition(b"\r\n\r\n")
    status = int(head.split(b"\r\n", 1)[0].split(b" ")[1])
    return {"status": status, "body": body.decode("utf-8")}


def callback_cases() -> list[dict]:
    q = f"state={CALLBACK_STATE}"
    specs = [
        ("accepted_then_conflict", False, [f"/callback?{q}&code=abc", f"/callback?{q}&code=other"]),
        ("wrong_state", False, ["/callback?state=wrong&code=abc", "/callback?code=abc",
                                f"/callback?{q}&{q}&code=abc", "/callback"]),
        ("code_shapes", False, [f"/callback?{q}&code=", f"/callback?{q}&code=a&code=b", f"/callback?{q}",
                                f"/callback?state=state%2D123&code=a+b%2Fc"]),
        ("provider_error", False, [f"/callback?{q}&error=a&error=b", f"/callback?{q}&error=access_denied&code=x",
                                   f"/callback?{q}&code=abc"]),
        ("issuer_match", False, [f"/callback?{q}&code=abc&iss=https://hub.example/"]),
        ("issuer_mismatch", False, [f"/callback?{q}&code=abc&iss=https://evil.example",
                                    f"/callback?{q}&code=abc&iss=a&iss=b", f"/callback?{q}&code=abc&iss="]),
        ("issuer_required", True, [f"/callback?{q}&code=abc", f"/callback?{q}&code=abc&iss=",
                                   f"/callback?{q}&code=abc&iss=https%3A%2F%2Fhub.example"]),
        ("paths", False, ["/other?" + q + "&code=abc", "/callback/?" + q + "&code=abc", "/Callback?" + q,
                          "//elsewhere/callback?" + q + "&code=abc"]),
        ("strict_query", False, ["/callback?" + "a=1&" * 16 + q, f"/callback?{q}&code=abc&flag",
                                 f"/callback?{q}&&code=abc", f"/callback?{q}&code=abc;x=1"]),
        ("non_ascii", False, ["/callback?state=st%C3%A9&code=abc", f"/callback?{q}&code=abc&iss=https://h%C3%A9",
                              "/callback?state=st\xe9&code=abc"]),
        ("too_long", False, ["/callback?" + q + "&code=" + "c" * 8200]),
        ("bad_netloc", False, ["//[/callback?" + q]),
        ("nothing", False, []),
    ]
    cases = []
    for name, issuer_required, targets in specs:
        server = LoopbackCallbackServer(expected_state=CALLBACK_STATE, expected_issuer=CALLBACK_ISSUER,
                                        issuer_required=issuer_required)
        server._server.handle_error = lambda *args: None  # the generator's output stays quiet
        port = int(server._server.server_address[1])
        responses = [raw_get(port, target) for target in targets]
        server.close()
        try:
            callback = server.wait(timeout_seconds=1)
            outcome = {"code": callback.code, "issuer": callback.issuer or ""}
        except ConnectionHubClientError as exc:
            outcome = error_of(exc)
        cases.append({"name": name, "issuer_required": issuer_required, "targets": targets,
                      "responses": responses, "outcome": outcome})
    configuration = []
    for state, issuer, port in [("", CALLBACK_ISSUER, 0), ("s", "http://hub.example", 0), ("s", "https://hub.example?x", 0),
                                ("s", CALLBACK_ISSUER, -1), ("s", CALLBACK_ISSUER, 65536), ("s", "", 0)]:
        try:
            LoopbackCallbackServer(expected_state=state, expected_issuer=issuer, issuer_required=False, port=port).close()
            configuration.append({"state": state, "issuer": issuer, "port": port, "error": ""})
        except ConnectionHubClientError as exc:
            configuration.append({"state": state, "issuer": issuer, "port": port, "error": exc.code,
                                  "message": exc.message})
    return {"cases": cases, "configuration": configuration}


# ------------------------------------------------------------ whole sign-ins

BASE = "http://hub.localhost:8000"
FIXED_NOW = 1_800_000_000
FIXED_TIMESTAMP = "2026-12-12T09:30:00+00:00"
FIXED_UUIDS = ["0f1e2d3c4b5a49788796a5b4c3d2e1f0", "1a2b3c4d5e6f40718293a4b5c6d7e8f9"]
PORT_RE = re.compile(r"http://127\.0\.0\.1:\d+/callback")
# A Python message may name an internal work item ("the <item> Card ..."); the
# Go port's messages name none, so the fixture leaves it out.
ITEM_RE = re.compile(r"\bW\d{2,} ")


def normalized(value):
    """Request bodies with the random parts masked: the callback port and the PKCE verifier."""

    if isinstance(value, str):
        return PORT_RE.sub("http://127.0.0.1:PORT/callback", value)
    if isinstance(value, list):
        return [normalized(item) for item in value]
    if isinstance(value, dict):
        return {key: ("<verifier>" if key == "code_verifier" else normalized(item)) for key, item in value.items()}
    return value


class FakeAuthorizationServer:
    """The authorization server and MCP endpoint of a scenario, as an httpx2 handler."""

    def __init__(self, scenario: dict) -> None:
        self.scenario = scenario
        self.requests: list[dict] = []
        self.device_script = list(scenario.get("device_script", ["ok"]))
        self.away = {path: list(answers) for path, answers in scenario.get("away", {}).items()}
        self.tokens_issued = 0

    def token_body(self) -> dict:
        body = dict(self.scenario.get("token", TOKEN_RESPONSE))
        return body

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        record = {"method": request.method, "path": path}
        if request.method == "POST" and path != "/mcp":
            content = request.content.decode()
            if request.headers.get("content-type", "").startswith("application/json"):
                record["json"] = normalized(json.loads(content))
            else:
                record["form"] = normalized(dict(parse_qsl(content, keep_blank_values=True)))
        self.requests.append(record)
        if self.away.get(path):
            status, _, after = self.away[path].pop(0).partition(":")  # "503:2" names a wait of two seconds
            return httpx2.Response(int(status), headers={"Retry-After": after} if after else {}, json={})
        if path == "/mcp":
            return httpx2.Response(401, headers={"WWW-Authenticate": (
                f'Bearer resource_metadata="{BASE}/.well-known/oauth-protected-resource/mcp", scope="mcp:tools"')})
        if path == "/.well-known/oauth-protected-resource/mcp":
            return httpx2.Response(200, json={"resource": f"{BASE}/mcp", "authorization_servers": [BASE],
                                              "scopes_supported": ["mcp:tools", "mcp:admin"]})
        if path == "/.well-known/oauth-authorization-server":
            return httpx2.Response(200, json={
                "issuer": BASE, "authorization_endpoint": f"{BASE}/authorize",
                "token_endpoint": f"{BASE}/oauth/token", "registration_endpoint": f"{BASE}/oauth/register",
                "revocation_endpoint": f"{BASE}/oauth/revoke", "device_authorization_endpoint": f"{BASE}/oauth/device",
                "grant_types_supported": ["authorization_code", "refresh_token", DEVICE_GRANT],
                "response_types_supported": ["code"], "code_challenge_methods_supported": ["S256"],
                "token_endpoint_auth_methods_supported": ["none"], "scopes_supported": ["mcp:tools", "mcp:admin"],
                "authorization_response_iss_parameter_supported": True})
        if path == "/oauth/register":
            payload = json.loads(request.content)
            return httpx2.Response(201, json={"client_id": "client-dcr-1", "redirect_uris": payload["redirect_uris"],
                                              "token_endpoint_auth_method": "none"})
        if path == "/oauth/device":
            refusal = self.scenario.get("device_refusal")
            if refusal:
                return httpx2.Response(400, json={"error": refusal})
            return httpx2.Response(200, json={
                "device_code": "device-code-1", "user_code": "ABCD-EFGH", "verification_uri": f"{BASE}/device",
                "verification_uri_complete": f"{BASE}/device?user_code=ABCD-EFGH", "expires_in": 600, "interval": 5})
        if path == "/oauth/token":
            form = dict(parse_qsl(request.content.decode()))
            if form.get("grant_type") == DEVICE_GRANT:
                step = self.device_script.pop(0) if self.device_script else "authorization_pending"
                if step != "ok":
                    return httpx2.Response(400, json={"error": step})
            return httpx2.Response(200, json=self.token_body())
        if path == "/oauth/revoke":
            status = self.scenario.get("revoke_status", 200)
            return httpx2.Response(status, json={})
        return httpx2.Response(404, json={"error": "not_found"})


def browser_opener_for(scenario: dict, seen: list[str]):
    def opener(url: str) -> bool:
        parts = urlsplit(url)
        query = dict(parse_qsl(parts.query))
        seen.append(url)
        answer = scenario.get("callback", "code")
        if answer == "error":
            response = f"state={query['state']}&error=access_denied"
        else:
            response = f"state={query['state']}&code=auth-code-1&iss={BASE}"

        def deliver() -> None:
            try:
                urllib.request.urlopen(f"{query['redirect_uri']}?{response}", timeout=5).read()
            except urllib.error.HTTPError:
                pass  # a refused response (the denial case) is the callback's answer

        threading.Thread(target=deliver, daemon=True).start()
        return True

    return opener


def authorization_url_view(url: str) -> dict:
    """The authorization URL's fixed parts; the state and challenge are random."""

    parts = urlsplit(url)
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    return {"endpoint": f"{parts.scheme}://{parts.netloc}{parts.path}",
            "names": [name for name, _ in pairs],
            "values": {name: normalized(value) for name, value in pairs if name not in ("state", "code_challenge")}}


def build_service(directory: Path, backend: MemoryKeyring, server: FakeAuthorizationServer, probe, sleeps: list):
    mock = httpx2.MockTransport(server)
    transport = HttpxOAuthTransport(transport=mock)
    client = OAuthClient(transport=transport)
    clock = [0.0]

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock[0] += seconds

    return OAuthProfileSessionService(
        profiles=ProfileStore(directory / "profiles.json"),
        credentials=NativeOAuthProfileCredentialStore(backend=backend, platform_name="Linux", enforce_native_backend=False),
        endpoint_discovery=McpOAuthEndpointDiscovery(transport=transport, http_transport=mock),
        discovery=OAuthDiscovery(transport=transport),
        authorization=BrowserAuthorizationFlow(discovery=OAuthDiscovery(transport=transport), client=client,
                                               sessions=None),
        device_authorization=DeviceAuthorizationFlow(client=client, sleep=sleep, monotonic=lambda: clock[0]),
        oauth=client,
        probe=probe,
        credential_lock_dir=directory / "locks",
        new_sign_in_wait=lambda **options: SignInWait(sleep=sleep, monotonic=lambda: clock[0], **options),
    )


AUTHORIZE_SCENARIOS = [
    {"name": "browser_whole_card", "authorize": {"client_metadata": {"kdcube_credential_use": "multi_resource"}}},
    {"name": "browser_connector", "authorize": {"whole_card": False, "client_name": "Relay agent"},
     "token": {**TOKEN_RESPONSE, "card_kind": "connector", "scope": "mcp:tools mcp:admin"}},
    {"name": "browser_provisioned_scope", "authorize": {"whole_card": True, "provisioned_client_id": "client-p",
                                                        "scope": " mcp:admin "},
     "token": {k: v for k, v in TOKEN_RESPONSE.items() if k != "refresh_token"}},
    {"name": "browser_default_scope", "authorize": {"whole_card": True, "default_scope": "ignored:by-challenge"}},
    {"name": "device_whole_card", "authorize": {"whole_card": True, "device": True},
     "device_script": ["authorization_pending", "slow_down", "ok"]},
    {"name": "device_access_denied", "authorize": {"whole_card": True, "device": True},
     "device_script": ["authorization_pending", "access_denied"]},
    {"name": "device_without_presenter", "authorize": {"whole_card": True, "device": True, "no_presenter": True}},
    {"name": "access_id_missing", "authorize": {"whole_card": True},
     "token": {k: v for k, v in TOKEN_RESPONSE.items() if k != "access_id"}},
    {"name": "card_kind_missing", "authorize": {"whole_card": True},
     "token": {k: v for k, v in TOKEN_RESPONSE.items() if k != "card_kind"}},
    {"name": "card_kind_missing_revoke_fails", "authorize": {"whole_card": True}, "revoke_status": 500,
     "token": {k: v for k, v in TOKEN_RESPONSE.items() if k != "card_kind"}},
    {"name": "probe_rejected", "authorize": {"whole_card": True}, "probe": "reject"},
    {"name": "callback_denied", "authorize": {"whole_card": True}, "callback": "error"},
    {"name": "profile_exists", "authorize": {"whole_card": True}, "existing": True},
    # The server restarts or asks for fewer calls before the person has their link.
    {"name": "device_server_restarts", "authorize": {"whole_card": True, "device": True},
     "away": {"/mcp": ["503:2", "502"], "/.well-known/oauth-protected-resource/mcp": ["503"]}},
    {"name": "registration_not_confirmed", "authorize": {"whole_card": True},
     "away": {"/oauth/register": ["504"]}},
    {"name": "device_request_not_confirmed", "authorize": {"whole_card": True, "device": True},
     "away": {"/oauth/device": ["503:3"]}},
    {"name": "device_too_many_requests", "authorize": {"whole_card": True, "device": True},
     "away": {"/mcp": ["429:5"], "/.well-known/oauth-protected-resource/mcp": ["429:5"],
              "/.well-known/oauth-authorization-server": ["429:5"], "/oauth/register": ["429:5"], "/oauth/device": ["429:5"]}},
    {"name": "browser_too_many_requests", "authorize": {"whole_card": True}, "away": {"/oauth/register": ["429", "429:1"]}},
    {"name": "rate_limit_recovers_after_a_minute", "authorize": {"whole_card": True, "device": True},
     "away": {"/.well-known/oauth-authorization-server": ["429:65"]}},
    {"name": "all_steps_share_the_rate_limit_budget", "authorize": {"whole_card": True, "device": True},
     "away": {"/mcp": ["429:65"], "/oauth/device": ["429:60"]}},
    {"name": "late_rate_limit_uses_the_original_deadline", "authorize": {"whole_card": True, "device": True},
     "away": {"/mcp": ["503:59"], "/.well-known/oauth-authorization-server": ["429:65"]}},
    {"name": "server_offers_no_sign_in", "authorize": {"whole_card": True, "device": True},
     "away": {"/mcp": ["200"]}},
    {"name": "server_stays_away", "authorize": {"whole_card": True, "device": True}, "away": {"/mcp": ["503:2"] * 40}},
    {"name": "server_stays_away_without_a_hint", "authorize": {"whole_card": True}, "away": {"/mcp": ["502"] * 40}},
    {"name": "server_asks_for_an_hour", "authorize": {"whole_card": True, "device": True},
     "away": {"/oauth/register": ["429:3600"]}},
    {"name": "all_steps_share_one_minute", "authorize": {"whole_card": True, "device": True},
     "away": {"/mcp": ["503:40"], "/.well-known/oauth-authorization-server": ["503:40"]}},
]

RECONNECT_SCENARIOS = [
    {"name": "reconnect_server_restarts", "first": {"whole_card": True}, "reconnect": {"device": True},
     "away": {"/mcp": ["503:2"], "/oauth/device": ["429:4"]}},
    {"name": "reconnect_browser", "first": {"whole_card": True},
     "token": {**TOKEN_RESPONSE, "access_token": "access-2", "refresh_token": "refresh-2", "scope": "mcp:tools"}},
    {"name": "reconnect_device", "first": {"whole_card": True}, "reconnect": {"device": True},
     "device_script": ["ok"],
     "token": {**TOKEN_RESPONSE, "access_token": "access-2", "refresh_token": "refresh-2"}},
    {"name": "reconnect_card_mismatch", "first": {"whole_card": True},
     "token": {**TOKEN_RESPONSE, "access_token": "access-2", "access_id": "acc_99"}},
    {"name": "reconnect_continuity_required", "first": {"whole_card": True}, "reconnect": {"device": True},
     "device_refusal": "card_continuity_required"},
    {"name": "reconnect_device_client_unauthorized", "first": {"whole_card": True}, "reconnect": {"device": True},
     "device_refusal": "unauthorized_client"},
    {"name": "reconnect_probe_fails", "first": {"whole_card": True}, "probe": "reject",
     "token": {**TOKEN_RESPONSE, "access_token": "access-2", "refresh_token": "refresh-2"}},
]


def fake_probe(scenario: dict):
    async def probe(*, endpoint: str, bearer: str) -> ProbeResult:
        if scenario.get("probe") == "reject":
            raise UpstreamError("mcp_authorization_rejected",
                                "The Connection Hub MCP endpoint rejected the selected caller profile.")
        return ProbeResult(tool_count=1, server_name="connection-hub", server_version="9.9")

    return probe


def state_of(directory: Path, backend: MemoryKeyring) -> dict:
    profiles = directory / "profiles.json"
    return {"profiles_json": profiles.read_text(encoding="utf-8") if profiles.exists() else "",
            "keyring": [{"service": s, "account": a, "value": v} for (s, a), v in sorted(backend.values.items())]}


def run_scenario(scenario: dict, *, reconnect: bool) -> dict:
    uuids = iter(FIXED_UUIDS)
    with tempfile.TemporaryDirectory() as raw:
        directory = Path(raw)
        backend = MemoryKeyring()
        first = FakeAuthorizationServer({"token": TOKEN_RESPONSE})
        server = FakeAuthorizationServer(scenario)
        sleeps: list[float] = []
        presented: list[dict] = []
        opened: list[str] = []
        original_uuid4 = caller_models.uuid.uuid4
        caller_models.uuid.uuid4 = lambda: uuid.UUID(next(uuids))
        original_now = caller_models.utc_now
        caller_models.utc_now = lambda: FIXED_TIMESTAMP
        original_time = auth_models.time
        auth_models.time = types.SimpleNamespace(time=lambda: FIXED_NOW)
        oauth_discovery.clear_discovery_cache()
        try:
            if reconnect or scenario.get("existing"):
                setup = build_service(directory, backend, first, fake_probe({}), [])
                asyncio.run(setup.authorize(name="relay", endpoint=f"{BASE}/mcp",
                                            browser_opener=browser_opener_for({}, []),
                                            **scenario.get("first", {"whole_card": True})))
                oauth_discovery.clear_discovery_cache()
            service = build_service(directory, backend, server, fake_probe(scenario), sleeps)
            options = dict(scenario.get("reconnect" if reconnect else "authorize", {}))
            no_presenter = options.pop("no_presenter", False)
            presenter = None if no_presenter or not options.get("device") else (lambda p: presented.append(prompt_dict(p)))
            try:
                if reconnect:
                    result = asyncio.run(service.reconnect("relay", device_presenter=presenter,
                                                           browser_opener=browser_opener_for(scenario, opened),
                                                           **options))
                else:
                    result = asyncio.run(service.authorize(name="relay", endpoint=f"{BASE}/mcp",
                                                           device_presenter=presenter,
                                                           browser_opener=browser_opener_for(scenario, opened),
                                                           **options))
                outcome = {"profile": result.profile.to_dict(), "probe": result.probe.to_dict()}
            except ConnectionHubClientError as exc:
                outcome = {"error": exc.code, "message": ITEM_RE.sub("", exc.message),
                           "details": normalized({key: value for key, value in (getattr(exc, "details", {}) or {}).items()
                                                  if key != "request_id"})}
        finally:
            caller_models.uuid.uuid4 = original_uuid4
            caller_models.utc_now = original_now
            auth_models.time = original_time
            oauth_discovery.clear_discovery_cache()
        return {"name": scenario["name"], "scenario": {k: v for k, v in scenario.items() if k != "name"},
                "reconnect": reconnect, "outcome": outcome, "requests": server.requests, "sleeps": sleeps,
                "presented": presented, "authorization_urls": [authorization_url_view(url) for url in opened],
                **state_of(directory, backend)}


def flow_cases() -> dict:
    return {
        "base": BASE, "now": FIXED_NOW, "timestamp": FIXED_TIMESTAMP, "credential_refs": FIXED_UUIDS,
        "callback": callback_cases(),
        "authorize": [run_scenario(s, reconnect=False) for s in AUTHORIZE_SCENARIOS],
        "reconnect": [run_scenario(s, reconnect=True) for s in RECONNECT_SCENARIOS],
    }
