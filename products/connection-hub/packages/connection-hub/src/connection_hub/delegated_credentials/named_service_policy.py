# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Named-service boundary narrowing, shared by grant issuance and the managed guard.

Imports nothing from the delegated-credential package: both callers import it at
module level.
"""

from __future__ import annotations

import copy
from typing import Any, Iterable, Mapping


def clean_text(value: Any) -> str:
    return str(value or "").strip()


def as_string_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        values = value.replace(",", " ").split()
    elif isinstance(value, (list, tuple, set)):
        values = value
    else:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in values:
        text = clean_text(item)
        if text and text not in seen:
            seen.add(text)
            out.append(text)
    return out


class NamedServiceOperationsLackGrants(ValueError):
    """Selected named-service operations whose declared grants the selection does not carry.

    ``operations`` holds one ``(namespace, operation, missing_grants)`` row per
    such operation, sorted, so a refusal can name each action and what it
    lacks instead of only that the selection was invalid.
    """

    def __init__(self, message: str, operations: Iterable[tuple[str, str, tuple[str, ...]]]) -> None:
        super().__init__(message)
        self.operations = tuple(sorted(operations))


def operation_grants(policy: Mapping[str, Any], fallback: Mapping[str, Any]) -> set[str]:
    return set(
        as_string_list(
            policy.get("grants")
            or policy.get("scopes")
            or fallback.get("grants")
            or fallback.get("scopes")
        )
    )


def project_tool_needs(tool: Any) -> tuple[tuple[str, ...], dict[str, tuple[str, ...]]] | None:
    """The rights and the accounts a tool of a ``project_decides`` row names, or None when no project can allow it.

    The project's own door and the server's own address both read a tool here, so they never differ. Left out: a tool
    with a stricter way of its own or for this app alone (``for_host``), without named rights or accounts, or with "*" among either. An account without named
    rights would count as every right. Any mark but a plain false counts, so a typo only closes.

    A server that says itself what its tools need gives the accounts as a list; every entry is needed, so entries of two
    providers are more than one account can give. One entry may be a choice (``any_of``): then an account of any of its
    providers does, each named once. For which connected app an account must be is ``project_tool_apps``.
    """
    if not isinstance(tool, Mapping) or any(tool.get(mark) not in (None, False) for mark in ("stricter_way", "for_host")):
        return None

    def names(value: Any) -> tuple[str, ...]:
        values = value if isinstance(value, (list, tuple, set, frozenset)) else ()
        return tuple(sorted({str(one).strip() for one in values if str(one or "").strip()}))

    grants, named = names(operation_grants(tool, {})), tool.get("accounts")
    if isinstance(named, (list, tuple)):
        choice = _choice(named)
        listed: dict[str, list[Any]] = {}
        for one in named if choice is None else choice:
            if not isinstance(one, Mapping) or not {"provider_id", "claims"} <= set(one) <= _ACCOUNT or not names(one["claims"]):
                return None
            provider = str(one["provider_id"] or "")
            if choice is not None and provider in listed:
                return None
            listed.setdefault(provider, []).extend(one["claims"])
        named = {} if "" in listed or (choice is None and len(listed) > 1) else listed
    accounts = {str(provider): names(rights) for provider, rights in named.items()} if isinstance(named, Mapping) else {}
    if not grants or not accounts or any(not rights or "*" in rights for rights in (grants, *accounts.values())):
        return None
    return grants, accounts


_PROJECT_MARKS = ("sends", "recipients", "publishes", "others_text", "not_given", "shown_files", "asked_only", "for_host")


def only_through_the_project(tool: Any) -> bool:
    """Whether a tool has a mark that only a project's own door can keep: to whom it writes (``sends``, ``recipients``), that it
    makes something public (``publishes``), that it gives an agent what others wrote (``others_text``: only there it is kept who
    was given some) which arguments no agent may use (``not_given``) and which hold files
    (``shown_files``: only there they are looked through, and closed to a yes from before). Any mark but a plain false counts, so a typo only closes."""
    return isinstance(tool, Mapping) and any(tool.get(mark) not in (None, False) for mark in _PROJECT_MARKS)


def only_where_asked(tool: Any) -> bool:
    """Whether a tool works only where the account's owner is asked first (``asked_only``): then its server's address refuses it to
    everybody but the door that asks, under a project or not. Any mark but a plain false counts, so a typo only closes."""
    return isinstance(tool, Mapping) and tool.get("asked_only") not in (None, False)


LOAN_CLIENT_PREFIX = "connection-hub-loan:"   # the client of a Card this app makes for a loan and keeps to itself


def is_loan_client(client_id: Any) -> bool:
    """Whether a call comes with the Card of a loan. The Hub alone gives such an id."""
    return isinstance(client_id, str) and client_id.startswith(LOAN_CLIENT_PREFIX) and client_id != LOAN_CLIENT_PREFIX


_ACCOUNT = {"provider_id", "claims", "connector_app_id"}


def _choice(accounts: Any) -> Any:
    """The members of the one entry that is a choice, or None."""
    one = accounts[0] if len(accounts) == 1 else None
    return one["any_of"] if isinstance(one, Mapping) and set(one) == {"any_of"} and isinstance(one["any_of"], (list, tuple)) else None


def project_tool_apps(tool: Any) -> dict[str, tuple[str, ...]]:
    """Provider -> the connected apps an account must be of, where a tool ``project_tool_needs`` reads names any."""
    named = tool.get("accounts") if isinstance(tool, Mapping) else None
    found: dict[str, set[str]] = {}
    for one in (_choice(named) or named) if isinstance(named, (list, tuple)) else ():
        if isinstance(one, Mapping) and one.get("connector_app_id"):
            found.setdefault(str(one["provider_id"]), set()).add(str(one["connector_app_id"]))
    return {provider: tuple(sorted(apps)) for provider, apps in found.items()}


def only_for_the_host(tool: Any) -> bool:
    """Whether a tool answers only the door that asks a person before another one goes out (``for_host``), read as strictly."""
    return isinstance(tool, Mapping) and tool.get("for_host") not in (None, False)


WORKS_ONLY_IN_A_PROJECT = "This works only inside a project, where the account's owner approves it each time."


def said_beside_the_tick(description: Any, asked_only: bool) -> str:
    """The text a person reads beside the tick for a tool: first where it works, if a tick alone doesn't let an agent use it."""
    text = clean_text(description)
    return f"{WORKS_ONLY_IN_A_PROJECT} {text}".strip() if asked_only else text


def without_asked_only(config: Any) -> dict[str, Any]:
    """A named-service tree without what works only where its account's owner is asked first (``asked_only``).

    Nobody is asked on this road, so such an operation is neither offered nor carried out here. What is left may not open it
    again: a tool without any operation left goes too, for no list means every operation, and so does the parent ``object.action``
    once the last action named beside it went, for it stands for every action that isn't named.
    """
    if not isinstance(config, Mapping):
        return {}
    namespaces = config.get("namespaces")
    if not isinstance(namespaces, Mapping):
        return dict(config)
    return {**config, "namespaces": {name: _without_asked_only(space) for name, space in namespaces.items()}}


def _without_asked_only(space: Any) -> Any:
    tools = space.get("tools") if isinstance(space, Mapping) else None
    if not isinstance(tools, Mapping):
        return space
    kept: dict[Any, Any] = {}
    for name, tool in tools.items():
        if only_where_asked(tool):
            continue
        operations = tool.get("operations") if isinstance(tool, Mapping) else None
        if isinstance(operations, Mapping):
            left = {key: one for key, one in operations.items() if not only_where_asked(one)}
            gone, action = set(operations) - set(left), "object.action"
            if any(str(key).startswith(action + ".") for key in gone) and not any(str(key).startswith(action + ".") for key in left):
                left.pop(action, None)
            if gone and not left:
                continue
            tool = {**tool, "operations": left} if gone else tool
        kept[name] = tool
    return {**space, "tools": kept}


def as_mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


_ONLY_READS = ("object.get", "object.list", "object.resolve", "object.schema", "object.search", "provider.about", "provider.capabilities")


def without_project_marks(config: Any) -> Any:
    """A named-service tree without these words. They only close something, so what somebody accepted before stays accepted."""
    if isinstance(config, Mapping):
        return {key: without_project_marks(value) for key, value in config.items()
                if key not in _PROJECT_MARKS or isinstance(value, Mapping)}
    return [without_project_marks(one) for one in config] if isinstance(config, (list, tuple)) else config


PROJECT_ISSUER_KIND = "application"
# A Card that says one of these exists only inside a project: a person's Control, their own Card there, an invitation's Control.
INSIDE_A_PROJECT = frozenset({PROJECT_ISSUER_KIND, "project", "project-person", "project-invitation"})


def under_project(composition: Any) -> bool:
    """Whether a project stands above the caller. Its Card may be missing, or an old Control may name none: then nothing marked opens."""
    if composition.project_control is not None:
        return True
    above = (getattr(composition.caller_card, "control_card", None), composition.control_card,
             getattr(composition.control_card, "control_card", None))
    return any(getattr(one, "issuer_kind", "") in INSIDE_A_PROJECT for one in above)


def named_service_denial(namespace: str, operation: str) -> dict[str, Any]:
    """Whatever the Cards hold: no Card opens it, so nobody is sent to change one."""
    return {
        "ok": False,
        "status": 403,
        "error": {
            "code": "named_service_only_through_the_project",
            "message": (f"In a project {operation} isn't carried out here, for nobody would be asked. Use the project's own "
                        "services, which the list of the project's tools names: there the account's owner approves it."),
            "retryable": False,
        },
        "ret": {"namespace": namespace, "operation": operation, "recovery": {
            "action": "use_the_projects_services", "retry_same_request": False, "request_user_consent": False}},
    }


def refused_in_a_project(config: Mapping[str, Any] | None, *, namespace: str, operation: str) -> bool:
    """Whether a caller under a project may not have this operation inside a named service: nobody is asked on that road.

    ``config`` is the active catalog's tree. An operation, or the tool that holds it, says ``sends`` or ``publishes`` with the
    same words as a tool of its own (``only_through_the_project``). In a service where one operation says so, every other one
    that does more than read is refused too, until it says a plain ``false``: then somebody has looked at it. A service without
    any such word is as before.
    """
    wanted, name = clean_text(namespace).lower().rstrip(":"), clean_text(operation)
    spaces = as_mapping((config or {}).get("namespaces"))
    held = [(clean_text(key), as_mapping(one), as_mapping(tool))
            for space_name, space in spaces.items() if clean_text(space_name).lower().rstrip(":") == wanted
            for tool_name, tool in as_mapping(as_mapping(space).get("tools")).items()
            for key, one in (as_mapping(as_mapping(tool).get("operations"))
                             or {as_mapping(tool).get("operation") or tool_name: tool}).items()]
    if not any(only_through_the_project(one) or only_through_the_project(tool) for _, one, tool in held):
        return False
    if name in _ONLY_READS:
        return any(only_through_the_project(one) or only_through_the_project(tool) for key, one, tool in held if key == name)
    here = [(one, tool) for key, one, tool in held if key == name]
    looked_at = all(any(word in one for word in ("sends", "publishes")) for one, _ in here)
    return not here or not looked_at or any(only_through_the_project(one) or only_through_the_project(tool) for one, tool in here)


def configured_named_service_operations(
    config: Mapping[str, Any] | None,
    *,
    grants: Iterable[str] | None = None,
) -> dict[str, set[str]]:
    """``namespace -> operations`` a named-service descriptor configures.

    Namespace keys are normalized the way a selection normalizes them;
    operations keep the descriptor's own spelling.

    With ``grants``, only operations those claims authorize are returned. A
    boundary materialized from a wildcard is the descriptor tree unfiltered —
    the claim check happens per call — so anything turning a boundary back into
    a storable selection has to apply that filter itself.
    """
    available = set(as_string_list(list(grants))) if grants is not None else None
    namespaces = config.get("namespaces") if isinstance(config, Mapping) else None
    if not isinstance(namespaces, Mapping):
        return {}
    out: dict[str, set[str]] = {}
    for namespace, raw_policy in namespaces.items():
        name = clean_text(namespace).lower().rstrip(":")
        if not name or not isinstance(raw_policy, Mapping):
            continue
        operations = out.setdefault(name, set())
        raw_tools = raw_policy.get("tools")
        raw_tools = dict(raw_tools or {}) if isinstance(raw_tools, Mapping) else {}
        for tool_name, raw_tool_policy in raw_tools.items():
            if not isinstance(raw_tool_policy, Mapping):
                continue
            operation_policies = raw_tool_policy.get("operations")
            if isinstance(operation_policies, Mapping) and operation_policies:
                for operation, raw_operation_policy in operation_policies.items():
                    value = clean_text(operation)
                    if not value:
                        continue
                    if available is not None:
                        required = operation_grants(
                            dict(raw_operation_policy)
                            if isinstance(raw_operation_policy, Mapping)
                            else {},
                            dict(raw_tool_policy),
                        )
                        if not required.issubset(available):
                            continue
                    operations.add(value)
                continue
            value = clean_text(raw_tool_policy.get("operation") or tool_name)
            if not value:
                continue
            if available is not None and not operation_grants(
                dict(raw_tool_policy), {}
            ).issubset(available):
                continue
            operations.add(value)
    return out


def boundary_permits_operation(
    named_services: Mapping[str, Any] | None,
    *,
    namespace: str,
    operation: str,
) -> bool:
    """Whether a card's materialized boundary covers one inner operation.

    The boundary is the card's selection already expanded under the catalog
    version it was saved against, so it answers every stored state without
    re-deriving one: an exact map narrowed it, ``{}`` produced an empty tree,
    and ``"*"`` produced the expansion of that generation — which is why a
    wildcard card does not gain operations added later.

    An absent boundary is not an empty one. A pre-encoding record carries no
    tree and is not decided here; its caller owns that compatibility path.
    """
    offered = configured_named_service_operations(named_services)
    return clean_text(operation) in offered.get(
        clean_text(namespace).lower().rstrip(":"), set()
    )


def narrow_named_service_config(
    *,
    config: Mapping[str, Any],
    selected: Mapping[str, list[str]],
    grants: Iterable[str],
    resource: str,
) -> dict[str, Any]:
    """Keep only explicitly selected, grant-authorized namespace operations.

    The returned object retains the existing descriptor schema. The named-
    service bridge therefore enforces this selection through its normal
    ``NamedServiceBoundaryCatalog`` path.

    Raises ``ValueError`` when the selection names a namespace or operation the
    descriptor does not configure, or an operation whose declared grants the
    selection does not carry.
    """

    raw_namespaces = config.get("namespaces")
    if not isinstance(raw_namespaces, Mapping):
        if any(selected.values()):
            raise ValueError(
                f"resource {resource!r} does not configure named-service namespaces"
            )
        narrowed = copy.deepcopy(dict(config))
        narrowed["namespaces"] = {}
        return narrowed

    configured_by_name = {
        clean_text(namespace).lower().rstrip(":"): (namespace, raw_policy)
        for namespace, raw_policy in raw_namespaces.items()
        if clean_text(namespace) and isinstance(raw_policy, Mapping)
    }
    unknown_namespaces = sorted(set(selected) - set(configured_by_name))
    if unknown_namespaces:
        raise ValueError(
            f"unknown named-service namespace(s) for {resource!r}: "
            + ", ".join(unknown_namespaces)
        )

    available_grants = set(as_string_list(list(grants)))
    narrowed_namespaces: dict[str, Any] = {}
    for namespace, requested_operations in selected.items():
        requested = set(as_string_list(requested_operations))
        if not requested:
            continue
        raw_namespace, raw_policy = configured_by_name[namespace]
        raw_tools = raw_policy.get("tools")
        raw_tools = dict(raw_tools or {}) if isinstance(raw_tools, Mapping) else {}
        configured_operations: set[str] = set()
        authorized_operations: set[str] = set()
        # The grants a requested operation lacks, the smallest set over its tools.
        missing_grants: dict[str, set[str]] = {}
        narrowed_tools: dict[str, Any] = {}

        def note_missing(operation_value: str, required: set[str]) -> None:
            if operation_value not in requested:
                return
            lacking = required - available_grants
            known = missing_grants.get(operation_value)
            if known is None or len(lacking) < len(known):
                missing_grants[operation_value] = lacking

        for tool_name, raw_tool_policy in raw_tools.items():
            if not isinstance(raw_tool_policy, Mapping):
                continue
            tool_policy = dict(raw_tool_policy)
            operation_policies = tool_policy.get("operations")
            if isinstance(operation_policies, Mapping) and operation_policies:
                narrowed_operations: dict[str, Any] = {}
                for operation, raw_operation_policy in operation_policies.items():
                    operation_value = clean_text(operation)
                    if not operation_value:
                        continue
                    configured_operations.add(operation_value)
                    operation_policy = (
                        dict(raw_operation_policy)
                        if isinstance(raw_operation_policy, Mapping)
                        else {}
                    )
                    required = operation_grants(operation_policy, tool_policy)
                    note_missing(operation_value, required)
                    if operation_value in requested and required.issubset(available_grants):
                        narrowed_operations[operation] = copy.deepcopy(raw_operation_policy)
                        authorized_operations.add(operation_value)
                if narrowed_operations:
                    narrowed_tool = copy.deepcopy(tool_policy)
                    narrowed_tool["operations"] = narrowed_operations
                    narrowed_tools[tool_name] = narrowed_tool
                continue

            operation_value = clean_text(tool_policy.get("operation") or tool_name)
            if not operation_value:
                continue
            configured_operations.add(operation_value)
            required = operation_grants(tool_policy, {})
            note_missing(operation_value, required)
            if operation_value in requested and required.issubset(available_grants):
                narrowed_tools[tool_name] = copy.deepcopy(raw_tool_policy)
                authorized_operations.add(operation_value)

        unknown_operations = sorted(requested - configured_operations)
        if unknown_operations:
            raise ValueError(
                f"unknown named-service operation(s) for {resource!r}/{namespace}: "
                + ", ".join(unknown_operations)
            )
        unauthorized_operations = sorted(requested - authorized_operations)
        if unauthorized_operations:
            raise NamedServiceOperationsLackGrants(
                f"named-service operation(s) lack selected grants for "
                f"{resource!r}/{namespace}: " + ", ".join(unauthorized_operations),
                [
                    (namespace, operation, tuple(sorted(missing_grants.get(operation, ()))))
                    for operation in unauthorized_operations
                ],
            )
        if narrowed_tools:
            narrowed_policy = copy.deepcopy(dict(raw_policy))
            narrowed_policy["tools"] = narrowed_tools
            narrowed_namespaces[raw_namespace] = narrowed_policy

    narrowed = copy.deepcopy(dict(config))
    narrowed["namespaces"] = narrowed_namespaces
    return narrowed


def _joined(target: Any, source: Any, *inner: str) -> Any:
    """Both mappings in one, the source's value where both have a key. What they hold under ``inner`` is joined too,
    level by level: ``inner`` starts with the key to descend into, and ``*`` stands for every key."""
    if not isinstance(target, Mapping) or not isinstance(source, Mapping):
        return copy.deepcopy(source)
    joined = copy.deepcopy(dict(target))
    for key, value in source.items():
        joined[key] = _joined(joined[key], value, *inner[1:]) if (
            key in joined and inner and inner[0] in ("*", key)) else copy.deepcopy(value)
    return joined


def merge_named_service_configs(
    target: dict[str, Any],
    source: Mapping[str, Any],
) -> dict[str, Any]:
    """The policies of two resources in one tree, with every operation of both.

    The tree does not say which resource an operation came from, so it can't decide alone: the Card's selection
    says for which resource an operation was chosen (``NamedServiceSelection.selects``).
    """
    if not target:
        return copy.deepcopy(dict(source))
    merged = copy.deepcopy(target)
    for key, value in source.items():
        if key == "namespaces" and isinstance(value, Mapping):
            merged["namespaces"] = _joined(merged.get("namespaces") or {}, value, "*", "tools", "*", "operations")
            continue
        merged.setdefault(key, copy.deepcopy(value))
    return merged


def named_service_policy_for_resource(
    *,
    named_services: Mapping[str, Any] | None,
    resource: str,
    selection: Mapping[str, Any] | None,
    grants: Iterable[str],
) -> dict[str, Any]:
    """The boundary policy one configured resource contributes to a credential.

    ``selection`` is the whole resource -> namespace -> operations map, as the
    create request sends it and the registry card stores it:

        None            -> full descriptor policy
        resource listed -> narrowed to its operations
        resource absent -> narrowed to nothing, an empty map included
    """
    if not isinstance(named_services, Mapping) or not named_services:
        return {}
    if selection is None:
        return copy.deepcopy(dict(named_services))
    return narrow_named_service_config(
        config=named_services,
        selected=dict(selection.get(resource) or {}),
        grants=grants,
        resource=resource,
    )


__all__ = [
    "NamedServiceOperationsLackGrants",
    "as_string_list",
    "boundary_permits_operation",
    "clean_text",
    "configured_named_service_operations",
    "merge_named_service_configs",
    "named_service_policy_for_resource",
    "narrow_named_service_config",
    "operation_grants",
]
