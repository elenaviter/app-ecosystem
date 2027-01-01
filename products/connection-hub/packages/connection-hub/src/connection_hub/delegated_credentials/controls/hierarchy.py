# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Bounded current Control dependencies; no read-side Card persistence."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from typing import Awaitable, Callable, Mapping

from connection_hub.delegated_credentials.cards.model import CardAuthority
from connection_hub.delegated_credentials.catalog.descriptors import joined_server_access
from connection_hub.delegated_credentials.controls.effective import (
    ControlCardMismatch, compose_card_authority_selection, effective_card_authority,
)
from connection_hub.delegated_credentials.controls.project_person_composition import (
    compose_with_project_control, compose_with_project_held_control, project_control_parent,
    project_held_control,
)
from connection_hub.delegated_credentials.controls.project_mcp_family import (
    FAMILY_SWITCHES, ProjectFamilyPolicy, admitted_family_resources, project_family_gate,
    split_family_resources, strip_connectors,
)
from connection_hub.delegated_credentials.project_decision import PROJECT_ISSUER_KIND

# The most Controls above one Card.
MAX_CONTROL_DEPTH = 32


@dataclass(frozen=True)
class ControlHierarchy:
    effective_card: CardAuthority
    control_card: CardAuthority | None
    effective_control_card: CardAuthority | None
    dependencies: tuple[CardAuthority, ...]
    # How the project's External MCP switch decided the caller's own
    # connectors on this chain: "on" (admitted), "off" (dropped), or "" when
    # the chain is not a validated project chain and connectors fold as usual.
    external_mcp_family: str = ""
    # The same for the caller's own remote A2A connectors and the
    # project's A2A switch (``a2a_family``).
    a2a_family: str = ""


def compose_resolved_control_hierarchy(
    card: CardAuthority, dependencies: tuple[CardAuthority, ...], *,
    project_families: ProjectFamilyPolicy | None = None,
) -> ControlHierarchy:
    """Validate and compose an already current, ordered dependency vector.

    ``project_families`` is the owning service's own deployment policy
    for the External MCP switch. None closes that gate: on a project chain the
    caller's connectors are then dropped, never folded.
    """

    chain = [card, *dependencies]
    if len(dependencies) > 32:
        raise ControlCardMismatch("control_card_chain_too_deep")
    seen = {(card.grantor_subject, card.access_id)}
    for child, parent in zip(chain, chain[1:]):
        coordinate = (parent.grantor_subject, parent.access_id)
        if coordinate in seen:
            raise ControlCardMismatch("control_card_chain_cycle")
        seen.add(coordinate)
        if project_held_control(child):
            compose_with_project_held_control(child, parent)
        elif project_control_parent(child):
            compose_with_project_control(child, parent)  # Exact C -> P
        else:
            effective_card_authority(child, parent)
    if chain[-1].control_card is not None:
        raise ControlCardMismatch("control_card_unresolvable")

    def compose_subtree(leaf: CardAuthority, parents: tuple[CardAuthority, ...]) -> CardAuthority:
        selection = leaf
        for index, parent in enumerate(parents):
            previous_binding = selection.control_card
            selection = compose_card_authority_selection(selection, parent)
            if index:
                # The result still identifies the leaf's immediate Control,
                # never an ancestor revision under that immediate Control ID.
                selection = replace(selection, control_card=previous_binding)
        return selection

    # Each upstream operation applies to EVERYTHING below it. Folding from
    # the leaf gives P op_P (C op_C My), not (P op_P C) op_C My.
    # On a validated project chain the caller's own MCP connectors are
    # decided by the project's External MCP switch, not folded: no Control can
    # list them, and none may contribute one. The caller's own A2A
    # connectors the same way, by the project's A2A switch. Every other chain
    # is unchanged.
    gate = project_family_gate(card, dependencies, project_families=project_families)
    switches: dict[str, str] = {}
    if gate is None:
        effective = compose_subtree(card, dependencies)
    else:
        # No Control on a project chain contributes or folds a connector of
        # any kind, whatever its mode (AND or OR).
        effective = compose_subtree(strip_connectors(card), tuple(strip_connectors(control) for control in dependencies))
        # Each connector kind is decided by its own switch and its own family.
        for resource_kind, family_id, switch_property in FAMILY_SWITCHES:
            family = (project_families.switched_family(family_id, resource_kind)
                      if project_families is not None else None)
            switch_on = bool(project_family_gate(card, dependencies, switch_property=switch_property,
                                                 project_families=project_families))
            switches[resource_kind] = "on" if switch_on and family is not None else "off"
            _rest, connector_grants, connector_operations = split_family_resources(card, family)
            if not (switch_on and family is not None and connector_grants):
                continue
            admitted_grants, admitted_operations = admitted_family_resources(
                family, connector_grants, connector_operations)
            # The caller's own acceptance evidence for an admitted connector stays the caller's.
            # A Card of an access check carries none.
            acceptance = {"resource_acceptance": {
                **effective.resource_acceptance,
                **{resource: card.resource_acceptance[resource] for resource in admitted_grants
                   if resource in card.resource_acceptance},
            }} if isinstance(card, CardAuthority) else {}
            effective = replace(
                effective,
                resource_grants={**effective.resource_grants, **admitted_grants},
                resource_operations={**effective.resource_operations, **admitted_operations},
                **acceptance,
            )
    folded = dependencies if gate is None else tuple(strip_connectors(control) for control in dependencies)
    effective_control = compose_subtree(folded[0], folded[1:]) if folded else None
    effective = _under_the_projects_yes(effective, dependencies)
    return ControlHierarchy(effective, dependencies[0] if dependencies else None,
                            effective_control, dependencies,
                            external_mcp_family=switches.get("remote_mcp", ""),
                            a2a_family=switches.get("remote_a2a", ""))


def _under_the_projects_yes(effective: CardAuthority, dependencies: tuple[CardAuthority, ...]) -> CardAuthority:
    """A tool the server names itself needs the project's yes to its access too, not only the one on the Card."""
    project = next((one for one in reversed(dependencies) if one.issuer_kind == PROJECT_ISSUER_KIND), None)
    given = project.accepted_access if project is not None else {}
    if not given:
        return effective
    own = effective.accepted_access
    return effective.with_accepted_access({
        resource: joined_server_access(
            own.get(resource, {}),
            {name: digest for name, digest in given.get(resource, {}).items() if name in names})
        for resource, names in effective.resource_operations.items()})


async def compose_control_hierarchy(
    card: CardAuthority, *,
    load_control: Callable[..., Awaitable[CardAuthority | None]],
    max_depth: int = MAX_CONTROL_DEPTH,
    preloaded: Mapping[tuple[str, str], CardAuthority] | None = None,
    project_families: ProjectFamilyPolicy | None = None,
) -> ControlHierarchy:
    """Resolve exact current coordinates and compose the downstream subtree.

    Every edge is validated against the raw current Card, including special
    exact-identity cross-owner edges. Dependencies are re-read before return;
    any concurrent change refuses this attempt, never serves a stale snapshot.
    This is read validation, not an atomic business-transaction commit gate.

    ``preloaded`` holds Cards the caller has just read, by
    ``(grantor_subject, access_id)``. The walk uses one instead of reading it again;
    the dependency re-read below still reads every Card, so a changed one refuses.
    """

    chain = [card]
    coordinates = [(card.grantor_subject, card.access_id)]
    seen = set(coordinates)
    observed_hashes: list[str] = []
    while chain[-1].control_card is not None:
        if len(chain) > max_depth:
            raise ControlCardMismatch("control_card_chain_too_deep")
        child = chain[-1]
        binding = child.control_card
        held = project_held_control(child)
        subject = held.grantor_subject if held else binding.holder_subject or child.grantor_subject
        coordinate = (subject, binding.control_id)
        if coordinate in seen:
            raise ControlCardMismatch("control_card_chain_cycle")
        parent = (preloaded or {}).get(coordinate)
        if parent is None:
            try:
                parent = await load_control(binding.control_id, grantor_subject=subject)
            except Exception as exc:
                raise ControlCardMismatch("control_card_lookup_unavailable") from exc
        if parent is None:
            raise ControlCardMismatch("control_card_unresolvable")
        if parent.grantor_subject != subject or parent.access_id != binding.control_id:
            raise ControlCardMismatch("control_card_grantor_mismatch")
        # Validate the edge BEFORE consuming or following parent authority.
        if held:
            compose_with_project_held_control(child, parent)
        elif project_control_parent(child):
            compose_with_project_control(child, parent)  # Exact C -> P
        else:
            effective_card_authority(child, parent)
        chain.append(parent)
        observed_hashes.append(parent.comparison_hash())
        coordinates.append(coordinate)
        seen.add(coordinate)

    result = compose_resolved_control_hierarchy(card, tuple(chain[1:]), project_families=project_families)
    # The dependency re-reads are independent, so they run together; the first
    # failure in chain order decides the refusal, as it did when they ran one by one.
    currents = await asyncio.gather(
        *(load_control(access_id, grantor_subject=subject) for subject, access_id in coordinates[1:]),
        return_exceptions=True,
    )
    for current, observed_hash in zip(currents, observed_hashes):
        if isinstance(current, BaseException):
            if not isinstance(current, Exception):
                raise current
            raise ControlCardMismatch("control_card_lookup_unavailable") from current
        if current is None or current.comparison_hash() != observed_hash:
            raise ControlCardMismatch("control_card_dependency_changed")
    return result
