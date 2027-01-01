# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Durable, non-secret records for user-owned remote MCP connectors."""

from __future__ import annotations

import copy
import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

CONNECTOR_SCHEMA = "connection_hub.remote_mcp_connector.v1"
CONNECTOR_POINTER_SCHEMA = "connection_hub.remote_mcp_connector_current.v1"

CONNECTOR_ACTIVE = "active"
CONNECTOR_DISABLED = "disabled"
CONNECTOR_DELETED = "deleted"

DESCRIPTOR_ACCEPTED = "accepted"
DESCRIPTOR_DRIFTED = "drifted"

AUTH_NONE = "none"
AUTH_BEARER = "bearer"
AUTH_HEADER = "header"
AUTH_OAUTH = "oauth"

OAUTH_CREDENTIAL_SCHEMA = "connection_hub.remote_mcp_oauth_credential.v1"

OAUTH_CLIENT_SOURCE_CIMD = "client_metadata_document"
OAUTH_CLIENT_SOURCE_DCR = "dynamic_registration"
OAUTH_CLIENT_SOURCE_PROVISIONED = "provisioned"

_OAUTH_CLIENT_SOURCES = frozenset(
    {
        OAUTH_CLIENT_SOURCE_CIMD,
        OAUTH_CLIENT_SOURCE_DCR,
        OAUTH_CLIENT_SOURCE_PROVISIONED,
    }
)
_OAUTH_TOKEN_AUTH_METHODS = frozenset(
    {"none", "client_secret_post", "client_secret_basic"}
)

RESOURCE_PREFIX = "urn:connection-hub:remote-mcp:"

_CONNECTOR_ID_PATTERN = re.compile(r"^mcp_[a-z0-9]{24}$")
_HEADER_PATTERN = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]{1,128}$")
_TOOL_SLUG_PATTERN = re.compile(r"[^A-Za-z0-9._-]+")
_BLOCKED_HEADERS = frozenset(
    {
        "connection",
        "content-length",
        "cookie",
        "forwarded",
        "host",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "x-forwarded-for",
        "x-forwarded-host",
        "x-forwarded-proto",
    }
)


class RemoteMCPRecordError(ValueError):
    """A connector record or discovered descriptor is not usable."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _clean(value: Any) -> str:
    return str(value or "").strip()


def _mapping(value: Any, *, reason: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise RemoteMCPRecordError(reason)
    return copy.deepcopy(dict(value))


def _canonical_hash(value: Any) -> str:
    try:
        payload = json.dumps(
            value,
            ensure_ascii=True,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise RemoteMCPRecordError("descriptor_not_json") from exc
    return hashlib.sha256(payload).hexdigest()


def validated_connector_id(value: Any) -> str:
    connector_id = _clean(value).lower()
    if not _CONNECTOR_ID_PATTERN.fullmatch(connector_id):
        raise RemoteMCPRecordError("connector_id_invalid")
    return connector_id


def connector_resource(connector_id: str) -> str:
    return f"{RESOURCE_PREFIX}{validated_connector_id(connector_id)}"


def connector_id_from_resource(resource: Any) -> str:
    value = _clean(resource)
    if not value.startswith(RESOURCE_PREFIX):
        return ""
    try:
        return validated_connector_id(value[len(RESOURCE_PREFIX) :])
    except RemoteMCPRecordError:
        return ""


def validated_auth_header(value: Any) -> str:
    header = _clean(value)
    if not _HEADER_PATTERN.fullmatch(header):
        raise RemoteMCPRecordError("credential_header_invalid")
    if header.lower() in _BLOCKED_HEADERS:
        raise RemoteMCPRecordError("credential_header_forbidden")
    return header


def proxy_tool_name(connector_id: str, tool_name: str) -> str:
    connector = validated_connector_id(connector_id)
    original = _clean(tool_name)
    if not original:
        raise RemoteMCPRecordError("tool_name_missing")
    slug = _TOOL_SLUG_PATTERN.sub("_", original).strip("._-") or "tool"
    slug = slug[:48]
    suffix = hashlib.sha256(original.encode("utf-8")).hexdigest()[:10]
    return f"{connector}__{slug}_{suffix}"


@dataclass(frozen=True)
class RemoteMCPCredential:
    """An in-memory upstream credential. Its value is never serialized."""

    mode: str = AUTH_NONE
    value: str = field(default="", repr=False)
    header: str = ""

    def request_headers(self) -> dict[str, str]:
        mode = _clean(self.mode).lower() or AUTH_NONE
        if mode == AUTH_NONE:
            return {}
        if not self.value:
            raise RemoteMCPRecordError("credential_value_missing")
        if mode == AUTH_BEARER:
            return {"Authorization": f"Bearer {self.value}"}
        if mode == AUTH_HEADER:
            return {validated_auth_header(self.header): self.value}
        if mode == AUTH_OAUTH:
            return RemoteMCPOAuthCredential.from_json(self.value).request_headers()
        raise RemoteMCPRecordError("credential_mode_invalid")


@dataclass(frozen=True)
class RemoteMCPProvisionedOAuthClient:
    """Provider-console OAuth client supplied for one owner connection flow."""

    client_id: str
    client_secret: str = field(default="", repr=False)
    token_endpoint_auth_method: str = "client_secret_basic"

    @classmethod
    def from_mapping(cls, value: Any) -> "RemoteMCPProvisionedOAuthClient":
        if not isinstance(value, Mapping):
            raise RemoteMCPRecordError("oauth_client_not_object")
        client = cls(
            client_id=_clean(value.get("client_id")),
            client_secret=_clean(value.get("client_secret")),
            token_endpoint_auth_method=(
                _clean(value.get("token_endpoint_auth_method"))
                or "client_secret_basic"
            ),
        )
        client.verify()
        return client

    def verify(self) -> None:
        if not self.client_id or len(self.client_id) > 4096:
            raise RemoteMCPRecordError("oauth_client_id_invalid")
        method = self.token_endpoint_auth_method
        if method not in _OAUTH_TOKEN_AUTH_METHODS:
            raise RemoteMCPRecordError("oauth_token_auth_method_unsupported")
        if method == "none" and self.client_secret:
            raise RemoteMCPRecordError("oauth_client_secret_unexpected")
        if method != "none" and not self.client_secret:
            raise RemoteMCPRecordError("oauth_client_secret_missing")
        if len(self.client_secret) > 65536:
            raise RemoteMCPRecordError("oauth_client_secret_too_large")

    def to_client_info(self) -> dict[str, Any]:
        self.verify()
        return {
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "token_endpoint_auth_method": self.token_endpoint_auth_method,
        }


def _agreed_origins(value: Any) -> tuple[str, ...]:
    """Kept as it was agreed to. Anything else is no agreement, and never a smaller one."""
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)) or not all(isinstance(one, str) and 0 < len(one) <= 300 for one in value):
        raise RemoteMCPRecordError("oauth_agreed_origins_invalid")
    return tuple(value)


@dataclass(frozen=True)
class RemoteMCPOAuthCredential:
    """Server-side OAuth material for one upstream MCP connector."""

    access_token: str = field(repr=False)
    client_id: str
    token_endpoint: str
    token_type: str = "Bearer"
    refresh_token: str = field(default="", repr=False)
    expires_at: int = 0
    scope: str = ""
    resource: str = ""
    authorization_server: str = ""
    revocation_endpoint: str = ""
    client_secret: str = field(default="", repr=False)
    token_endpoint_auth_method: str = "none"
    client_source: str = ""
    issued_at: int = 0
    client_loan: str = ""   # made with an app that was lent; its secret is filled in when it is read, never kept here
    # The origins its person agreed to, when the sign-in isn't at the server's own. Empty: it is, or nobody was asked yet.
    agreed_sign_in_origins: tuple[str, ...] = ()

    @classmethod
    def from_mapping(cls, value: Any) -> "RemoteMCPOAuthCredential":
        if not isinstance(value, Mapping):
            raise RemoteMCPRecordError("oauth_credential_not_object")
        if _clean(value.get("schema")) != OAUTH_CREDENTIAL_SCHEMA:
            raise RemoteMCPRecordError("oauth_credential_schema_mismatch")
        try:
            expires_at = int(value.get("expires_at") or 0)
            issued_at = int(value.get("issued_at") or 0)
        except (TypeError, ValueError) as exc:
            raise RemoteMCPRecordError("oauth_credential_time_invalid") from exc
        credential = cls(
            access_token=_clean(value.get("access_token")),
            client_id=_clean(value.get("client_id")),
            token_endpoint=_clean(value.get("token_endpoint")),
            token_type=_clean(value.get("token_type")) or "Bearer",
            refresh_token=_clean(value.get("refresh_token")),
            expires_at=expires_at,
            scope=_clean(value.get("scope")),
            resource=_clean(value.get("resource")),
            authorization_server=_clean(value.get("authorization_server")),
            revocation_endpoint=_clean(value.get("revocation_endpoint")),
            client_secret=_clean(value.get("client_secret")),
            token_endpoint_auth_method=(
                _clean(value.get("token_endpoint_auth_method")) or "none"
            ),
            client_source=_clean(value.get("client_source")),
            issued_at=issued_at,
            client_loan=_clean(value.get("client_loan")),
            agreed_sign_in_origins=_agreed_origins(value.get("agreed_sign_in_origins")),
        )
        credential.verify()
        return credential

    @classmethod
    def from_json(cls, value: Any) -> "RemoteMCPOAuthCredential":
        try:
            payload = json.loads(str(value or ""))
        except (TypeError, ValueError) as exc:
            raise RemoteMCPRecordError("oauth_credential_not_json") from exc
        return cls.from_mapping(payload)

    def verify(self) -> None:
        if not self.access_token or len(self.access_token) > 65536:
            raise RemoteMCPRecordError("oauth_access_token_invalid")
        if self.token_type.lower() != "bearer":
            raise RemoteMCPRecordError("oauth_token_type_unsupported")
        if not self.client_id or len(self.client_id) > 4096:
            raise RemoteMCPRecordError("oauth_client_id_invalid")
        if not self.token_endpoint or len(self.token_endpoint) > 2048:
            raise RemoteMCPRecordError("oauth_token_endpoint_invalid")
        method = self.token_endpoint_auth_method
        if method not in _OAUTH_TOKEN_AUTH_METHODS:
            raise RemoteMCPRecordError("oauth_token_auth_method_unsupported")
        if method != "none" and not self.client_secret:
            raise RemoteMCPRecordError("oauth_client_secret_missing")
        if len(self.refresh_token) > 65536 or len(self.client_secret) > 65536:
            raise RemoteMCPRecordError("oauth_credential_value_too_large")
        if self.client_source and self.client_source not in _OAUTH_CLIENT_SOURCES:
            raise RemoteMCPRecordError("oauth_client_source_invalid")
        if self.expires_at < 0 or self.issued_at < 0:
            raise RemoteMCPRecordError("oauth_credential_time_invalid")

    def request_headers(self) -> dict[str, str]:
        self.verify()
        return {"Authorization": f"Bearer {self.access_token}"}

    def is_expiring(self, *, now: int, leeway_seconds: int = 60) -> bool:
        if self.expires_at <= 0:
            return False
        return self.expires_at <= int(now) + max(0, int(leeway_seconds))

    def to_dict(self) -> dict[str, Any]:
        self.verify()
        return {
            "schema": OAUTH_CREDENTIAL_SCHEMA,
            "access_token": self.access_token,
            "client_id": self.client_id,
            "token_endpoint": self.token_endpoint,
            "token_type": "Bearer",
            "refresh_token": self.refresh_token,
            "expires_at": self.expires_at,
            "scope": self.scope,
            "resource": self.resource,
            "authorization_server": self.authorization_server,
            "revocation_endpoint": self.revocation_endpoint,
            "client_secret": self.client_secret,
            "token_endpoint_auth_method": self.token_endpoint_auth_method,
            "client_source": self.client_source,
            "issued_at": self.issued_at,
            **({"client_loan": self.client_loan} if self.client_loan else {}),
            **({"agreed_sign_in_origins": list(self.agreed_sign_in_origins)} if self.agreed_sign_in_origins else {}),
        }

    def to_json(self) -> str:
        return json.dumps(
            self.to_dict(),
            ensure_ascii=True,
            sort_keys=True,
            separators=(",", ":"),
        )


@dataclass(frozen=True)
class RemoteMCPTool:
    name: str
    proxy_name: str
    description: str = ""
    input_schema: Mapping[str, Any] = field(default_factory=dict)
    output_schema: Mapping[str, Any] | None = None
    descriptor_digest: str = ""
    # What its server says of its effect. In no fingerprint: a yes from before this was kept stays good. ``reads``: it
    # says that it only reads, or doesn't, and then it can change something; None: kept before anybody looked for this.
    deletes: bool = False
    reads: bool | None = None

    @classmethod
    def build(
        cls,
        *,
        connector_id: str,
        name: Any,
        description: Any = "",
        input_schema: Any = None,
        output_schema: Any = None,
        deletes: bool = False,
        reads: bool | None = None,
    ) -> "RemoteMCPTool":
        tool_name = _clean(name)
        if not tool_name or len(tool_name) > 256:
            raise RemoteMCPRecordError("tool_name_invalid")
        inputs = _mapping(input_schema, reason="tool_input_schema_invalid")
        outputs = (
            None
            if output_schema is None
            else _mapping(output_schema, reason="tool_output_schema_invalid")
        )
        descriptor = {
            "name": tool_name,
            "description": _clean(description),
            "input_schema": inputs,
            "output_schema": outputs,
        }
        return cls(
            name=tool_name,
            proxy_name=proxy_tool_name(connector_id, tool_name),
            description=descriptor["description"],
            input_schema=inputs,
            output_schema=outputs,
            descriptor_digest=_canonical_hash(descriptor),
            deletes=deletes is True,
            reads=_reads(reads, deletes),
        )

    @classmethod
    def from_mapping(cls, value: Any) -> "RemoteMCPTool":
        if not isinstance(value, Mapping):
            raise RemoteMCPRecordError("tool_not_object")
        tool = cls(
            name=_clean(value.get("name")),
            proxy_name=_clean(value.get("proxy_name")),
            description=_clean(value.get("description")),
            input_schema=_mapping(
                value.get("input_schema"), reason="tool_input_schema_invalid"
            ),
            output_schema=(
                None
                if value.get("output_schema") is None
                else _mapping(
                    value.get("output_schema"), reason="tool_output_schema_invalid"
                )
            ),
            descriptor_digest=_clean(value.get("descriptor_digest")).lower(),
            deletes=value.get("deletes") is True,
            reads=_reads(value.get("reads"), value.get("deletes")),
        )
        if not tool.name or not tool.proxy_name or len(tool.descriptor_digest) != 64:
            raise RemoteMCPRecordError("tool_invalid")
        return tool

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "name": self.name,
            "proxy_name": self.proxy_name,
            "description": self.description,
            "input_schema": copy.deepcopy(dict(self.input_schema)),
            "descriptor_digest": self.descriptor_digest,
        }
        if self.output_schema is not None:
            payload["output_schema"] = copy.deepcopy(dict(self.output_schema))
        if self.deletes:
            payload["deletes"] = True
        if self.reads is not None:
            payload["reads"] = self.reads
        return payload


# What a server says of a tool's effect. In a kept record it stands beside the tools, in a field of its own with a hash of its own:
# a version from before it leaves out what it doesn't know, and its hash of the rest must still be the record's.
_EFFECT = ("deletes", "reads")
_TOOL_LISTS = ("tools", "pending_tools")


def _without_effect(tool: "RemoteMCPTool") -> dict[str, Any]:
    return {name: value for name, value in tool.to_dict().items() if name not in _EFFECT}


def _with_effects(value: Mapping[str, Any]) -> Mapping[str, Any]:
    """The record with each tool's effect at the tool again. One without the field is from before it."""
    kept = value.get("tool_effects")
    if kept is None:
        return value
    if not isinstance(kept, Mapping) or any(not isinstance(kept.get(where, {}), Mapping) for where in _TOOL_LISTS):
        raise RemoteMCPRecordError("tool_effects_invalid")
    said = {where: kept.get(where, {}) for where in _TOOL_LISTS}
    if kept.get("hash") != _canonical_hash(said):
        raise RemoteMCPRecordError("tool_effects_hash_mismatch")
    return {**value, **{where: [
        {**tool, **said[where].get(tool.get("name"), {})} if isinstance(tool, Mapping) else tool for tool in value[where]]
        for where in _TOOL_LISTS if isinstance(value.get(where), list)}}


def _reads(said: Any, deletes: Any) -> bool | None:
    """A server that says both isn't believed that it only reads."""
    return None if not isinstance(said, bool) else said and deletes is not True


def _says(tool: Mapping[str, Any], mark: str) -> bool:
    said = tool.get("annotations")
    return isinstance(said, Mapping) and said.get(mark) is True


def says_it_deletes(tool: Mapping[str, Any]) -> bool:
    """MCP's mark for a destructive tool, as its server sets it in ``tools/list``. Only a plain true counts: a server that
    says nothing isn't said to delete."""
    return _says(tool, "destructiveHint")


def says_it_reads(tool: Mapping[str, Any]) -> bool:
    """MCP's mark for a tool that changes nothing. Only a plain true counts: every other tool can change something."""
    return _says(tool, "readOnlyHint")


@dataclass(frozen=True)
class RemoteMCPDiscovery:
    tools: tuple[RemoteMCPTool, ...]
    server_name: str = ""
    server_version: str = ""
    protocol_version: str = ""
    descriptor_digest: str = ""

    @classmethod
    def build(
        cls,
        *,
        connector_id: str,
        tools: Iterable[Any],
        server_name: Any = "",
        server_version: Any = "",
        protocol_version: Any = "",
    ) -> "RemoteMCPDiscovery":
        normalized: list[RemoteMCPTool] = []
        seen: set[str] = set()
        for raw in tools or ():
            if isinstance(raw, RemoteMCPTool):
                tool = RemoteMCPTool.build(
                    connector_id=connector_id,
                    name=raw.name,
                    description=raw.description,
                    input_schema=raw.input_schema,
                    output_schema=raw.output_schema,
                    deletes=raw.deletes,
                    reads=raw.reads,
                )
            elif isinstance(raw, Mapping):
                tool = RemoteMCPTool.build(
                    connector_id=connector_id,
                    name=raw.get("name"),
                    description=raw.get("description"),
                    input_schema=raw.get("input_schema") or raw.get("inputSchema"),
                    output_schema=raw.get("output_schema") or raw.get("outputSchema"),
                    deletes=raw.get("deletes") is True or says_it_deletes(raw),
                    reads=says_it_reads(raw) if "annotations" in raw else raw.get("reads"),
                )
            else:
                raise RemoteMCPRecordError("discovered_tool_invalid")
            if tool.name in seen:
                raise RemoteMCPRecordError("duplicate_tool_name")
            seen.add(tool.name)
            normalized.append(tool)
        normalized.sort(key=lambda item: item.name)
        identity = {
            "server_name": _clean(server_name),
            "server_version": _clean(server_version),
            "protocol_version": _clean(protocol_version),
            "tools": [_without_effect(tool) for tool in normalized],
        }
        return cls(
            tools=tuple(normalized),
            server_name=identity["server_name"],
            server_version=identity["server_version"],
            protocol_version=identity["protocol_version"],
            descriptor_digest=_canonical_hash(identity),
        )

    def tool_map(self) -> dict[str, RemoteMCPTool]:
        return {tool.name: tool for tool in self.tools}


def descriptor_drift(
    accepted: Iterable[RemoteMCPTool], observed: Iterable[RemoteMCPTool]
) -> dict[str, list[str]]:
    known = {tool.name: tool for tool in accepted}
    current = {tool.name: tool for tool in observed}
    return {
        "added": sorted(set(current) - set(known)),
        "changed": sorted(
            name
            for name in set(known) & set(current)
            if known[name].descriptor_digest != current[name].descriptor_digest
        ),
        "removed": sorted(set(known) - set(current)),
    }


@dataclass(frozen=True)
class RemoteMCPConnector:
    connector_id: str
    owner_subject: str
    label: str
    endpoint: str
    transport: str
    resource: str
    revision: int
    state: str
    credential_mode: str
    credential_header: str = ""
    credential_ref: str = ""
    tools: tuple[RemoteMCPTool, ...] = ()
    descriptor_digest: str = ""
    descriptor_revision: int = 1
    descriptor_state: str = DESCRIPTOR_ACCEPTED
    pending_tools: tuple[RemoteMCPTool, ...] = ()
    pending_descriptor_digest: str = ""
    drift: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    server_name: str = ""
    server_version: str = ""
    protocol_version: str = ""
    created_at: int = 0
    updated_at: int = 0
    last_checked_at: int = 0
    last_error: str = ""
    # where the store for secrets keeps the address, when that holds a key; the record then has only its host
    endpoint_ref: str = ""
    # only while it is read, never written: the store for secrets has no answer, so what stands here is no address to call or compare
    address_missing: bool = False

    @classmethod
    def from_mapping(cls, value: Any) -> "RemoteMCPConnector":
        if not isinstance(value, Mapping):
            raise RemoteMCPRecordError("connector_not_object")
        if _clean(value.get("schema")) != CONNECTOR_SCHEMA:
            raise RemoteMCPRecordError("schema_mismatch")
        value = _with_effects(value)
        connector_id = validated_connector_id(value.get("connector_id"))
        state = _clean(value.get("state"))
        if state not in {CONNECTOR_ACTIVE, CONNECTOR_DISABLED, CONNECTOR_DELETED}:
            raise RemoteMCPRecordError("connector_state_invalid")
        auth_mode = _clean(value.get("credential_mode")).lower() or AUTH_NONE
        if auth_mode not in {AUTH_NONE, AUTH_BEARER, AUTH_HEADER, AUTH_OAUTH}:
            raise RemoteMCPRecordError("credential_mode_invalid")
        auth_header = _clean(value.get("credential_header"))
        if auth_mode == AUTH_HEADER:
            auth_header = validated_auth_header(auth_header)
        descriptor_state = _clean(value.get("descriptor_state")) or DESCRIPTOR_ACCEPTED
        if descriptor_state not in {DESCRIPTOR_ACCEPTED, DESCRIPTOR_DRIFTED}:
            raise RemoteMCPRecordError("descriptor_state_invalid")
        tools_raw = value.get("tools")
        pending_raw = value.get("pending_tools", [])
        if not isinstance(tools_raw, list) or not isinstance(pending_raw, list):
            raise RemoteMCPRecordError("connector_tools_invalid")
        drift_raw = value.get("drift") or {}
        if not isinstance(drift_raw, Mapping):
            raise RemoteMCPRecordError("connector_drift_invalid")
        connector = cls(
            connector_id=connector_id,
            owner_subject=_clean(value.get("owner_subject")),
            label=_clean(value.get("label")),
            endpoint=_clean(value.get("endpoint")),
            transport=_clean(value.get("transport")) or "streamable-http",
            resource=_clean(value.get("resource")),
            revision=int(value.get("revision") or 0),
            state=state,
            credential_mode=auth_mode,
            credential_header=auth_header,
            credential_ref=_clean(value.get("credential_ref")),
            tools=tuple(RemoteMCPTool.from_mapping(item) for item in tools_raw),
            descriptor_digest=_clean(value.get("descriptor_digest")).lower(),
            descriptor_revision=int(value.get("descriptor_revision") or 0),
            descriptor_state=descriptor_state,
            pending_tools=tuple(
                RemoteMCPTool.from_mapping(item) for item in pending_raw
            ),
            pending_descriptor_digest=_clean(
                value.get("pending_descriptor_digest")
            ).lower(),
            drift={
                str(key): tuple(_clean(item) for item in raw if _clean(item))
                for key, raw in drift_raw.items()
                if isinstance(raw, (list, tuple))
            },
            server_name=_clean(value.get("server_name")),
            server_version=_clean(value.get("server_version")),
            protocol_version=_clean(value.get("protocol_version")),
            created_at=int(value.get("created_at") or 0),
            updated_at=int(value.get("updated_at") or 0),
            last_checked_at=int(value.get("last_checked_at") or 0),
            last_error=_clean(value.get("last_error")),
            endpoint_ref=_clean(value.get("endpoint_ref")),
        )
        connector.verify()
        return connector

    def verify(self) -> None:
        if not self.owner_subject:
            raise RemoteMCPRecordError("owner_subject_missing")
        if not self.label or len(self.label) > 160:
            raise RemoteMCPRecordError("connector_label_invalid")
        if not self.endpoint:
            raise RemoteMCPRecordError("connector_endpoint_missing")
        if self.transport != "streamable-http":
            raise RemoteMCPRecordError("connector_transport_invalid")
        if self.resource != connector_resource(self.connector_id):
            raise RemoteMCPRecordError("connector_resource_invalid")
        if self.revision < 1 or self.descriptor_revision < 1:
            raise RemoteMCPRecordError("connector_revision_invalid")
        if len(self.descriptor_digest) != 64:
            raise RemoteMCPRecordError("descriptor_digest_invalid")
        if self.credential_mode == AUTH_NONE and self.credential_ref:
            raise RemoteMCPRecordError("credential_ref_unexpected")
        if self.credential_mode != AUTH_NONE and not self.credential_ref:
            raise RemoteMCPRecordError("credential_ref_missing")
        if self.descriptor_state == DESCRIPTOR_DRIFTED:
            if len(self.pending_descriptor_digest) != 64:
                raise RemoteMCPRecordError("pending_descriptor_digest_invalid")
        elif self.pending_tools or self.pending_descriptor_digest or self.drift:
            raise RemoteMCPRecordError("pending_descriptor_unexpected")
        names = [tool.name for tool in self.tools]
        aliases = [tool.proxy_name for tool in self.tools]
        if len(names) != len(set(names)) or len(aliases) != len(set(aliases)):
            raise RemoteMCPRecordError("connector_tools_duplicate")

    @property
    def credential_present(self) -> bool:
        return self.credential_mode != AUTH_NONE and bool(self.credential_ref)

    def tool_map(self) -> dict[str, RemoteMCPTool]:
        return {tool.name: tool for tool in self.tools}

    def proxy_tool_map(self) -> dict[str, RemoteMCPTool]:
        return {tool.proxy_name: tool for tool in self.tools}

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": CONNECTOR_SCHEMA,
            "connector_id": self.connector_id,
            "owner_subject": self.owner_subject,
            "label": self.label,
            "endpoint": self.endpoint,
            "transport": self.transport,
            "resource": self.resource,
            "revision": self.revision,
            "state": self.state,
            "credential_mode": self.credential_mode,
            "credential_header": self.credential_header,
            "credential_ref": self.credential_ref,
            "tools": [_without_effect(tool) for tool in self.tools],
            "descriptor_digest": self.descriptor_digest,
            "descriptor_revision": self.descriptor_revision,
            "descriptor_state": self.descriptor_state,
            "pending_tools": [_without_effect(tool) for tool in self.pending_tools],
            "pending_descriptor_digest": self.pending_descriptor_digest,
            "drift": {key: list(values) for key, values in self.drift.items()},
            "server_name": self.server_name,
            "server_version": self.server_version,
            "protocol_version": self.protocol_version,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "last_checked_at": self.last_checked_at,
            "last_error": self.last_error,
            # only where it is used: a record without it keeps the hash it was written with
            **({"endpoint_ref": self.endpoint_ref} if self.endpoint_ref else {}),
            **self._tool_effects(),
        }

    def _tool_effects(self) -> dict[str, Any]:
        said = {where: {tool.name: marks for tool in getattr(self, where)
                        if (marks := {name: value for name, value in tool.to_dict().items() if name in _EFFECT})}
                for where in _TOOL_LISTS}
        return {"tool_effects": {**said, "hash": _canonical_hash(said)}} if any(said.values()) else {}

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "connector_id": self.connector_id,
            "label": self.label,
            "endpoint": self.endpoint,
            "transport": self.transport,
            "resource": self.resource,
            "revision": self.revision,
            "state": self.state,
            "credential_mode": self.credential_mode,
            "credential_header": self.credential_header,
            "credential_present": self.credential_present,
            "tools": [tool.to_dict() for tool in self.tools],
            "descriptor_digest": self.descriptor_digest,
            "descriptor_revision": self.descriptor_revision,
            "descriptor_state": self.descriptor_state,
            "pending_tools": [tool.to_dict() for tool in self.pending_tools],
            "pending_descriptor_digest": self.pending_descriptor_digest,
            "drift": {key: list(values) for key, values in self.drift.items()},
            "server_name": self.server_name,
            "server_version": self.server_version,
            "protocol_version": self.protocol_version,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "last_checked_at": self.last_checked_at,
            "last_error": self.last_error,
        }

    def content_hash(self) -> str:
        # Only the fields every version knows, so that one from before the newer ones reads the record too, after a way back.
        # Left out: the place of a hidden address, which follows from the connector's own id, and the tools' effects, which
        # have a hash of their own. A new field in the record belongs in here.
        return _canonical_hash({name: value for name, value in self.to_dict().items() if name not in ("endpoint_ref", "tool_effects")})

    def has_content_hash(self, said: str) -> bool:
        """Also for a record written while a tool's effect stood at the tool and counted in this hash."""
        return said == self.content_hash() or said == _canonical_hash({
            **{name: value for name, value in self.to_dict().items() if name not in ("endpoint_ref", "tool_effects")},
            **{where: [tool.to_dict() for tool in getattr(self, where)] for where in _TOOL_LISTS}})


@dataclass(frozen=True)
class RemoteMCPCurrentPointer:
    connector_id: str
    revision: int
    revision_name: str
    content_hash: str
    updated_at: int

    @classmethod
    def from_mapping(cls, value: Any) -> "RemoteMCPCurrentPointer":
        if not isinstance(value, Mapping):
            raise RemoteMCPRecordError("pointer_not_object")
        if _clean(value.get("schema")) != CONNECTOR_POINTER_SCHEMA:
            raise RemoteMCPRecordError("pointer_schema_mismatch")
        pointer = cls(
            connector_id=validated_connector_id(value.get("connector_id")),
            revision=int(value.get("revision") or 0),
            revision_name=_clean(value.get("revision_name")),
            content_hash=_clean(value.get("content_hash")).lower(),
            updated_at=int(value.get("updated_at") or 0),
        )
        if pointer.revision < 1 or not pointer.revision_name:
            raise RemoteMCPRecordError("pointer_invalid")
        if len(pointer.content_hash) != 64:
            raise RemoteMCPRecordError("pointer_hash_invalid")
        return pointer

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": CONNECTOR_POINTER_SCHEMA,
            "connector_id": self.connector_id,
            "revision": self.revision,
            "revision_name": self.revision_name,
            "content_hash": self.content_hash,
            "updated_at": self.updated_at,
        }


__all__ = [
    "AUTH_BEARER",
    "AUTH_HEADER",
    "AUTH_NONE",
    "AUTH_OAUTH",
    "CONNECTOR_ACTIVE",
    "CONNECTOR_DELETED",
    "CONNECTOR_DISABLED",
    "CONNECTOR_POINTER_SCHEMA",
    "CONNECTOR_SCHEMA",
    "DESCRIPTOR_ACCEPTED",
    "DESCRIPTOR_DRIFTED",
    "RESOURCE_PREFIX",
    "RemoteMCPConnector",
    "RemoteMCPCredential",
    "RemoteMCPOAuthCredential",
    "RemoteMCPCurrentPointer",
    "RemoteMCPDiscovery",
    "says_it_deletes",
    "says_it_reads",
    "RemoteMCPRecordError",
    "RemoteMCPTool",
    "OAUTH_CREDENTIAL_SCHEMA",
    "connector_id_from_resource",
    "connector_resource",
    "descriptor_drift",
    "proxy_tool_name",
    "validated_auth_header",
    "validated_connector_id",
]
