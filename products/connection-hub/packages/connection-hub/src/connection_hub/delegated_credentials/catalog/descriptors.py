# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Per-resource accepted descriptor state.

A card grants operations on several resources, and each resource has its own
authority over what those operations mean:

    static catalog row          the deployment catalog version and the row's
                                published tools
    user-owned MCP connector    the connector's descriptor revision and the
                                discovered tool descriptors
    future gateway provider     its own declared revision contract

The card therefore records, per resource, what it accepted: the resource kind,
the revision and digest of the descriptor it was saved against, the claims it
saw, and one digest per operation the resource offered. Drift is then judged
resource by resource. An unrelated change elsewhere in the deployment catalog
cannot make an unchanged connector's grants look new, and a tool the server
started advertising stays ungranted.

What a changed selected operation means depends on who enforces it
(``changed_operation_effect``). A remote MCP connector's call is checked
against the accepted per-tool digest, so a changed tool is suspended until the
owner accepts exactly that change. A catalog row (the deployment's own apps,
such as the project host's MCP and named services) is not: its calls are decided
by the Card's selected operations and grants alone, so a changed operation
stays in effect and is only shown for review. Accepting records the review in
both cases (the Card screen once said "suspended" for catalog
operations that agents were still running).

Rows arriving through an owner overlay (remote MCP connectors) carry their own
descriptor evidence as attributes; a plain catalog row is digested here from
its published projection. Nothing in this module reads a store.
"""

from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from connection_hub.delegated_credentials.named_service_policy import without_project_marks
from connection_hub.operation_groups import without_grouping

RESOURCE_KIND_CATALOG = "catalog"
RESOURCE_KIND_REMOTE_MCP = "remote_mcp"

# What a changed selected operation does until the owner accepts it.
CHANGE_EFFECT_SUSPENDED = "suspended_until_accepted"
CHANGE_EFFECT_REVIEW = "in_effect_review"


def changed_operation_effect(kind: Any) -> str:
    """Suspended where the call checks the accepted digest, else in effect for review.

    Only a remote MCP connector's calls (and a gateway provider's, which keep
    their own acceptance) check the accepted per-operation digest. A catalog
    row's calls do not, so saying "suspended" there would be untrue.
    """

    return CHANGE_EFFECT_REVIEW if (_clean(kind) or RESOURCE_KIND_CATALOG) == RESOURCE_KIND_CATALOG else CHANGE_EFFECT_SUSPENDED

# Optional attributes an overlay row may carry to declare its own descriptor
# authority. Absent attributes mean "a static catalog row".
ROW_ATTR_KIND = "descriptor_kind"
ROW_ATTR_PROVIDER = "descriptor_provider"
ROW_ATTR_REVISION = "descriptor_revision"
ROW_ATTR_DIGEST = "descriptor_digest"
ROW_ATTR_OPERATION_DIGESTS = "operation_digests"

# A catalog row whose server says its tools itself (``catalog.server_tools``) is accepted with what
# the server said, under a revision of this form. Its calls check the accepted digest of the tool, so
# a tool whose access changed is suspended. An acceptance from the time the catalog listed the tools
# has the catalog's version there, and its digests say nothing about a server's own answer.
SERVER_TOOLS_REVISION = "server-tools:"


def accepted_from_server(revision: Any) -> bool:
    return _clean(revision).startswith(SERVER_TOOLS_REVISION)


ONLY_STRICTER = ("publishes", "others_text")   # what a server says of a tool that gives it nothing
ASKED = "asked_only"   # it works only where its account's owner is asked first
WITH_FILES = "shown_files"   # it takes files that a person is shown: a yes from before stays good for everything else


def server_tool_digest(
    *, name: str, service_id: str, grants: Iterable[str], read_only: bool, stricter_way: bool,
    accounts: Iterable[Mapping[str, Any]] | None, marks: Mapping[str, Any] | None = None,
) -> str:
    """What a yes to a server's own tool is bound to: what it may do, never its wording.

    Two halves of 32 characters: the tool with its rights, whether it only reads and what else it says of
    its calls (``marks``: to whom it writes, for one), then the connected accounts it runs on. An endpoint that can't name the accounts (``None``) gets the first half alone.

    ``publishes`` and ``others_text`` only let a host be stricter. So each is sealed over the rest (``_sealed``): a yes from
    before the server said it stays good, and one given while it said it ends when the server stops saying it.

    ``shown_files`` is sealed over all of it, as the last one: a yes from before stays good too, and ``yes_to_files`` tells it
    from one that was given with them.

    ``asked_only`` is sealed over that: every yes from before stays good, and one given while the server said it ends when it stops.
    """
    said = marks or {}
    stricter = [word for word in ONLY_STRICTER if said.get(word) is True]
    marks = {name: value for name, value in said.items() if name not in (*ONLY_STRICTER, WITH_FILES, ASKED)}
    files = _files_word(said.get(WITH_FILES) or ())
    does = canonical_digest({
        "name": name, "service": service_id, "grants": list(_strings(grants)),
        "read_only": bool(read_only), "stricter_way": bool(stricter_way),
        **({"marks": dict(marks)} if marks else {})})[:32]
    does = _sealed(does, [*stricter, *files, *([ASKED] if said.get(ASKED) is True else [])])
    return does if accounts is None else does + canonical_digest({"name": name, "accounts": list(accounts)})[:32]


def _files_word(names: Iterable[str]) -> tuple[str, ...]:
    """The last word of a tool that takes files, with the arguments that hold them: another argument is another yes."""
    return (f"{WITH_FILES}:{','.join(sorted(names))}",) if names else ()


def _sealed(does: str, words: Iterable[str]) -> str:
    """The first half of a tool that says these words, made from the half it has without them. It goes one way only: from the
    sealed half nobody gets back to the open one."""
    for word in words:
        does = canonical_digest([word, does])[:32]
    return does


def same_server_access(accepted: str, declared: str, files: Iterable[str] = ()) -> bool:
    """Whether the access a yes was given for is the one the endpoint declares, or that one with words
    added since that only let a host be stricter, or with files, which this yes then doesn't open
    (``yes_to_files``). ``files``: which arguments of the declared tool hold them. Without either there is no yes."""
    return yes_to_files(accepted, declared) or _fits(accepted, declared, _files_word(tuple(files)))


def yes_to_files(accepted: str, declared: str) -> bool:
    """The same, but a yes from before the tool took files is none. Asked only of a tool that says which arguments hold them."""
    return _fits(accepted, declared, ())


def _fits(accepted: str, declared: str, last: tuple[str, ...]) -> bool:
    if len(accepted) != 64 or len(declared) not in (32, 64):
        return False
    later = ((), *((word,) for word in ONLY_STRICTER), ONLY_STRICTER)
    return any((_sealed(accepted[:32], (*words, *last, *asked)) + accepted[32:]).startswith(declared)
               for words in later for asked in ((), (ASKED,)))


def server_row_digest(*, resource: str, grants: Iterable[str], identity_scope: str, operations: Mapping[str, str]) -> str:
    """The digest of an entry whose server says its tools: what they may do, never their wording."""
    return canonical_digest({
        "resource": resource, "grants": sorted(grants), "identity_scope": identity_scope, "operations": dict(operations)})


def _same_access(accepted: "ResourceAcceptance", current: "ResourceAcceptance", name: str) -> bool:
    """Whether the yes to this tool still holds, asked as a call asks it."""
    given, now = accepted.operations.get(name, ""), current.operations.get(name, "")
    return given == now or (
        accepted_from_server(accepted.revision) and accepted_from_server(current.revision)
        and same_server_access(given, now))


def _same_row(accepted: "ResourceAcceptance", current: "ResourceAcceptance", row: Any) -> bool:
    """Whether nothing but words that only let a host be stricter came to the row since it was accepted."""
    if accepted.digest == current.digest:
        return True
    if not (accepted_from_server(accepted.revision) and accepted_from_server(current.revision)):
        return False
    then = {name: accepted.operations[name] if name in accepted.operations and _same_access(accepted, current, name) else now
            for name, now in current.operations.items()}
    return accepted.digest == _digest_with(row, then)


def _digest_with(row: Any, operations: Mapping[str, str]) -> str:
    return server_row_digest(
        resource=getattr(row, "resource", ""), grants=getattr(row, "grants", ()) or (),
        identity_scope=getattr(row, "identity_scope", ""), operations=operations)


def accepted_server_access(
    acceptance: Mapping[str, "ResourceAcceptance"], selected: Mapping[str, Iterable[str]],
) -> dict[str, dict[str, str]]:
    """``resource -> tool -> digest``: what an access check needs of an acceptance, for the ticked tools only.

    A tool that isn't in it was accepted while the catalog listed the tools and goes on. An empty digest says that
    nobody accepted its access: it was ticked where neither the catalog nor the server's answer showed it.
    """
    out: dict[str, dict[str, str]] = {}
    for resource, names in selected.items():
        accepted = acceptance.get(resource)
        if accepted is None or accepted.kind != RESOURCE_KIND_CATALOG or resource.rstrip("/") == "*":
            continue
        by_server = accepted_from_server(accepted.revision)
        tools = {name: accepted.operations.get(name, "") for name in sorted(names)
                 if by_server or name not in accepted.operations}
        if tools:
            out[resource] = tools
    return out


class ResourceAcceptanceError(ValueError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _clean(value: Any) -> str:
    return str(value or "").strip()


def _strings(values: Any) -> tuple[str, ...]:
    if values is None:
        return ()
    if isinstance(values, str):
        values = values.replace(",", " ").split()
    return tuple(sorted({_clean(item) for item in values if _clean(item)}))


def canonical_digest(value: Any) -> str:
    """Full lowercase SHA-256 of the canonical JSON encoding of ``value``."""
    payload = json.dumps(
        value,
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def operation_descriptor_digest(tool: Any) -> str:
    """Digest of one published outer operation: what a grantor reads when they
    tick it. A connector tool carries its own digest over its schemas; a
    catalog tool is digested from its declared projection."""
    own = _clean(getattr(tool, "descriptor_digest", ""))
    if own:
        return own.lower()
    return canonical_digest(
        {
            "name": _clean(getattr(tool, "name", "")),
            "label": _clean(getattr(tool, "label", "")),
            "description": _clean(getattr(tool, "description", "")),
            "grants": list(_strings(getattr(tool, "grants", ()))),
        }
    )


def resource_row_digest(row: Any) -> str:
    """Digest of one catalog row's published projection.

    Covers the claim ceiling, the outer tools, the named-service tree, and the
    identity facts a grantor accepts with the row. Deliberately excludes the
    catalog version: the version changes whenever anything anywhere changes,
    the row digest only when this row does.
    """
    own = _clean(getattr(row, ROW_ATTR_DIGEST, ""))
    if own:
        return own.lower()
    tools = sorted(
        (
            {
                "name": _clean(getattr(tool, "name", "")),
                "label": _clean(getattr(tool, "label", "")),
                "description": _clean(getattr(tool, "description", "")),
                "grants": list(_strings(getattr(tool, "grants", ()))),
            }
            for tool in (getattr(row, "tools", ()) or ())
            if _clean(getattr(tool, "name", ""))
        ),
        key=lambda item: item["name"],
    )
    named_services = getattr(row, "named_services", None)
    projection = {
        "resource": _clean(getattr(row, "resource", "")),
        "label": _clean(getattr(row, "label", "")),
        "identity_scope": _clean(getattr(row, "identity_scope", "")),
        "admin_only": bool(getattr(row, "admin_only", False)),
        "grants": list(_strings(getattr(row, "grants", ()))),
        "tools": tools,
        # Grouping is presentation: regrouping must not change the digest.
        "named_services": without_grouping(copy.deepcopy(without_project_marks(named_services)))
        if isinstance(named_services, Mapping)
        else {},
    }
    managed = sorted(_strings(getattr(row, "managed_grants", ())))
    if managed:
        # Only when declared: a row without managed grants keeps its existing digest.
        projection["managed_grants"] = managed
    if getattr(row, "tools_from_server", False):
        projection["tools_from_server"] = True
    return canonical_digest(projection)


@dataclass(frozen=True)
class ResourceAcceptance:
    """What a card accepted for one resource when it was last saved."""

    kind: str
    revision: str
    digest: str
    grants: tuple[str, ...] = ()
    operations: Mapping[str, str] = field(default_factory=dict)
    provider: str = ""

    def __post_init__(self) -> None:
        kind = _clean(self.kind) or RESOURCE_KIND_CATALOG
        digest = _clean(self.digest).lower()
        if not digest:
            raise ResourceAcceptanceError("resource_acceptance_digest_missing")
        operations = {
            _clean(name): _clean(value).lower()
            for name, value in dict(self.operations or {}).items()
            if _clean(name) and _clean(value)
        }
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "revision", _clean(self.revision))
        object.__setattr__(self, "digest", digest)
        object.__setattr__(self, "grants", _strings(self.grants))
        object.__setattr__(self, "operations", operations)
        object.__setattr__(self, "provider", _clean(self.provider))

    @classmethod
    def from_mapping(cls, value: Any) -> "ResourceAcceptance":
        if not isinstance(value, Mapping):
            raise ResourceAcceptanceError("resource_acceptance_not_object")
        operations = value.get("operations")
        if operations is not None and not isinstance(operations, Mapping):
            raise ResourceAcceptanceError("resource_acceptance_operations_invalid")
        return cls(
            kind=_clean(value.get("kind")),
            revision=_clean(value.get("revision")),
            digest=_clean(value.get("digest")),
            grants=_strings(value.get("grants")),
            operations=dict(operations or {}),
            provider=_clean(value.get("provider")),
        )

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "kind": self.kind,
            "revision": self.revision,
            "digest": self.digest,
            "grants": list(self.grants),
            "operations": dict(sorted(self.operations.items())),
        }
        if self.provider:
            payload["provider"] = self.provider
        return payload


def joined_server_access(
    own: Mapping[str, str], other: Mapping[str, str]
) -> dict[str, str]:
    """Two yeses to the tools of one resource, both needed: where they were given for different access, neither holds."""
    out: dict[str, str] = {}
    for name in sorted({*own, *other}):
        given = {tools[name] for tools in (own, other) if name in tools}
        out[name] = given.pop() if len(given) == 1 else ""
    return out


def with_server_access(acceptance: "ResourceAcceptance | None", tools: Mapping[str, str]) -> "ResourceAcceptance":
    """``acceptance`` as it reads once ``tools`` decides, for the view of a joined Card. It is never stored."""
    return ResourceAcceptance(
        kind=RESOURCE_KIND_CATALOG,
        revision=acceptance.revision if acceptance is not None and accepted_from_server(acceptance.revision)
        else f"{SERVER_TOOLS_REVISION}joined",
        digest=acceptance.digest if acceptance is not None else canonical_digest(dict(tools)),
        grants=acceptance.grants if acceptance is not None else (),
        operations={**(acceptance.operations if acceptance is not None else {}), **tools},
        provider=acceptance.provider if acceptance is not None else "",
    )


def row_acceptance(row: Any, *, catalog_version: str) -> ResourceAcceptance:
    """The acceptance a save would record for ``row`` right now."""
    kind = _clean(getattr(row, ROW_ATTR_KIND, "")) or RESOURCE_KIND_CATALOG
    revision = _clean(getattr(row, ROW_ATTR_REVISION, "")) or _clean(catalog_version)
    declared = getattr(row, ROW_ATTR_OPERATION_DIGESTS, None)
    if isinstance(declared, Mapping) and declared:
        operations = {_clean(name): _clean(value) for name, value in declared.items()}
    else:
        operations = {
            _clean(getattr(tool, "name", "")): operation_descriptor_digest(tool)
            for tool in (getattr(row, "tools", ()) or ())
            if _clean(getattr(tool, "name", ""))
        }
    return ResourceAcceptance(
        kind=kind,
        revision=revision,
        digest=resource_row_digest(row),
        grants=_strings(getattr(row, "grants", ())),
        operations=operations,
        provider=_clean(getattr(row, ROW_ATTR_PROVIDER, "")),
    )


def parse_resource_acceptance(value: Any) -> dict[str, ResourceAcceptance]:
    """``resource -> ResourceAcceptance`` from a stored or submitted mapping."""
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ResourceAcceptanceError("resource_acceptance_invalid")
    out: dict[str, ResourceAcceptance] = {}
    for resource, entry in value.items():
        key = _clean(resource)
        if not key:
            continue
        out[key] = ResourceAcceptance.from_mapping(entry)
    return out


def next_resource_acceptance(
    *,
    resources: Iterable[str],
    row_for: Any,
    catalog_version: str,
    selected_operations: Mapping[str, Iterable[str]],
    previous: Mapping[str, ResourceAcceptance] | None = None,
    accepted_operations: Mapping[str, Iterable[str]] | None = None,
) -> dict[str, ResourceAcceptance]:
    """The acceptance a save writes for each resource it keeps.

    ``row_for(resource)`` returns the governing row or ``None``. A resource the
    card had not accepted before, or whose kind changed, is accepted as the
    current row shows it. A resource accepted before keeps the digest it
    accepted for every SELECTED operation whose descriptor has since changed,
    unless that operation is named in ``accepted_operations``: an ordinary save
    (a rename, a claim edit) does not silently accept a changed tool.
    Operations not selected carry the current digest, so a tool the resource
    starts advertising is recorded as seen and stops reading as new after this
    save, while remaining ungranted.
    """
    previous = dict(previous or {})
    accepted = {
        _clean(resource): {_clean(op) for op in ops if _clean(op)}
        for resource, ops in dict(accepted_operations or {}).items()
    }
    out: dict[str, ResourceAcceptance] = {}
    for raw_resource in resources:
        resource = _clean(raw_resource)
        if not resource:
            continue
        row = row_for(resource)
        prior = previous.get(resource)
        if prior is not None and getattr(row, "tools_from_server", False):
            # The server's answer isn't at hand, so nothing about its tools is accepted here.
            out[resource] = prior
            continue
        if row is None:
            # Withdrawn from the catalog: the reconciliation that runs before
            # this prunes it; keep the prior evidence if it is still keyed.
            if prior is not None:
                out[resource] = prior
            continue
        current = row_acceptance(row, catalog_version=catalog_version)
        if (
            prior is None
            or prior.kind != current.kind
            or accepted_from_server(prior.revision) != accepted_from_server(current.revision)
        ):
            out[resource] = current
            continue
        selected = {_clean(op) for op in (selected_operations.get(resource) or ()) if _clean(op)}
        operations: dict[str, str] = {}
        for name, current_digest in current.operations.items():
            old_digest = prior.operations.get(name)
            if (
                name in selected
                and old_digest
                and old_digest != current_digest
                and name not in accepted.get(resource, set())
            ):
                operations[name] = old_digest
            else:
                operations[name] = current_digest
        kept = ResourceAcceptance(kind=current.kind, revision=prior.revision, digest=prior.digest, operations=operations)
        suspended = any(not _same_access(kept, current, name) for name in operations)
        # A yes that holds although its tool says more now stays the yes it was; the row is recorded with it.
        digest = current.digest if operations == dict(current.operations) or suspended else _digest_with(row, operations)
        out[resource] = ResourceAcceptance(
            kind=current.kind,
            # The row-level evidence advances only when nothing selected is
            # left suspended, so the resource keeps reading as changed until
            # the owner has reviewed every changed selected operation.
            revision=current.revision if not suspended else prior.revision,
            digest=digest if not suspended else prior.digest,
            grants=current.grants,
            operations=operations,
            provider=current.provider,
        )
    return out


def resource_descriptor_state(
    *,
    accepted: ResourceAcceptance | None,
    row: Any,
    catalog_version: str,
    selected_operations: Iterable[str],
    selected_grants: Iterable[str] = (),
) -> dict[str, Any]:
    """Compare one resource's accepted state with what its authority shows now.

    Statuses:

        current           accepted evidence matches the current descriptor
        changed           a selected operation's descriptor changed (see
                          ``changed_effect``: suspended until accepted for a
                          remote MCP connector, still in effect and shown for
                          review for a catalog row), a selected operation or
                          claim was withdrawn, or the resource now advertises
                          operations or claims it did not before
        removed           the resource is no longer offered
        unknown           the card carries no acceptance for it (written before
                          this evidence existed)
    """
    selected = [_clean(op) for op in selected_operations if _clean(op)]
    held_claims = _strings(selected_grants)
    if row is None:
        return {
            "status": "removed",
            "kind": accepted.kind if accepted is not None else "",
            "changed_effect": changed_operation_effect(accepted.kind if accepted is not None else ""),
            "accepted_revision": accepted.revision if accepted is not None else "",
            "accepted_digest": accepted.digest if accepted is not None else "",
            "current_revision": "",
            "current_digest": "",
            "changed_operations": [],
            "removed_operations": list(selected),
            "added_operations": [],
            "removed_claims": list(held_claims),
            "added_claims": [],
        }
    current = row_acceptance(row, catalog_version=catalog_version)
    if accepted is None:
        # Without any record nobody can tell what a tool did when it was ticked: named like the ones below.
        unbound = sorted(op for op in selected if op in current.operations) if accepted_from_server(
            current.revision) else []
        return {
            "status": "changed" if unbound else "unknown",
            "kind": current.kind,
        "changed_effect": changed_operation_effect(current.kind),
            "changed_effect": changed_operation_effect(current.kind),
            "accepted_revision": "",
            "accepted_digest": "",
            "current_revision": current.revision,
            "current_digest": current.digest,
            "changed_operations": unbound,
            "removed_operations": [] if getattr(row, "tools_from_server", False) else sorted(
                op for op in selected if op not in current.operations
            ),
            "added_operations": [],
            "removed_claims": sorted(set(held_claims) - set(current.grants))
            if current.grants
            else [],
            "added_claims": [],
        }
    unread = bool(getattr(row, "tools_from_server", False))
    by_server = accepted_from_server(accepted.revision)
    comparable = not unread and by_server == accepted_from_server(current.revision)
    # A Card from the time the catalog listed the tools: nobody can tell whether a tool still does what it did
    # then, so each ticked one is named until a save binds it to what the server says.
    unbound = not by_server and accepted_from_server(current.revision)
    changed = sorted(
        op
        for op in selected
        if (comparable or unbound)
        and op in current.operations
        and accepted.operations.get(op)
        and (unbound or not _same_access(accepted, current, op))
    )
    # still allowed, only without files: a page says that apart from a tool that needs a new yes to go on
    says = getattr(row, "access", None) or {}
    files = [] if unbound else [
        op for op in changed if op in says and not yes_to_files(accepted.operations[op], current.operations[op])
        and same_server_access(accepted.operations[op], current.operations[op], says[op].shown_files)]
    removed_ops = [] if unread else sorted(op for op in selected if op not in current.operations)
    added_ops = sorted(op for op in current.operations if op not in accepted.operations)
    removed_claims = (
        sorted(set(held_claims) - set(current.grants)) if current.grants else []
    )
    added_claims = sorted(set(current.grants) - set(accepted.grants))
    status = (
        "changed"
        if changed or removed_ops or added_ops or removed_claims or added_claims
        or (comparable and not _same_row(accepted, current, row))
        else "current"
    )
    return {
        "status": status,
        "kind": current.kind,
        "changed_effect": CHANGE_EFFECT_SUSPENDED if by_server else changed_operation_effect(current.kind),
        "accepted_revision": accepted.revision,
        "accepted_digest": accepted.digest,
        "current_revision": current.revision,
        "current_digest": current.digest,
        "changed_operations": changed,
        **({"files_need_yes": files} if files else {}),
        "removed_operations": removed_ops,
        "added_operations": added_ops,
        "removed_claims": removed_claims,
        "added_claims": added_claims,
    }


__all__ = [
    "CHANGE_EFFECT_REVIEW",
    "CHANGE_EFFECT_SUSPENDED",
    "RESOURCE_KIND_CATALOG",
    "RESOURCE_KIND_REMOTE_MCP",
    "ROW_ATTR_DIGEST",
    "SERVER_TOOLS_REVISION",
    "accepted_from_server",
    "accepted_server_access",
    "joined_server_access",
    "with_server_access",
    "same_server_access",
    "server_row_digest",
    "yes_to_files",
    "server_tool_digest",
    "changed_operation_effect",
    "ROW_ATTR_KIND",
    "ROW_ATTR_OPERATION_DIGESTS",
    "ROW_ATTR_PROVIDER",
    "ROW_ATTR_REVISION",
    "ResourceAcceptance",
    "ResourceAcceptanceError",
    "canonical_digest",
    "next_resource_acceptance",
    "operation_descriptor_digest",
    "parse_resource_acceptance",
    "resource_descriptor_state",
    "resource_row_digest",
    "row_acceptance",
]
