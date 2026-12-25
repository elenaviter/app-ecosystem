"""Independent H4 boundary checks for App Ecosystem PR867 at 1db7e123."""

import dataclasses

import pytest

from connection_hub.delegated_credentials.controls.project_mcp_family import (
    project_family_gate,
)
from test_w918_project_mcp_family import (
    CONNECTOR_A, CONNECTOR_B, CREATOR, FAMILY, agent, person_chain, policy,
    project_control, resolve, resolve_person,
)


# W918 (claude-main): the family policy is now an explicit, immutable composition
# input (see test_w918_project_mcp_family.POLICY); the module-global
# configuration these cases first used no longer exists.


async def test_same_holder_implicit_binding_still_gets_the_project_gate():
    p = project_control("on")
    caller = agent(p)
    caller = dataclasses.replace(
        caller, grantor_subject=CREATOR, source="agent", delegate_subject="integration:review",
        control_card=dataclasses.replace(caller.control_card, holder_subject=""),
    )
    # Existing managed_target_kind explicitly resolves an empty holder to
    # the caller grantor for an agent owned by P's own holder.
    assert project_family_gate(caller, (p,)) is True
    assert CONNECTOR_A in (await resolve(caller, [p])).resource_grants


async def test_root_or_cannot_contribute_a_connector_when_gate_is_off():
    my, c, p, _ = person_chain("off", connectors=())
    p = dataclasses.replace(
        p, composition_mode="or",
        resource_grants={**p.resource_grants, CONNECTOR_B: ("external_mcp:use",)},
        resource_operations={**p.resource_operations, CONNECTOR_B: ("search",)},
    )
    effective = await resolve_person(my, c, p)
    assert CONNECTOR_B not in effective.resource_grants


async def test_pattern_miss_cannot_escape_gate_off_through_or_folding():
    families = policy(resource_patterns=[CONNECTOR_B])
    my, c, p, _ = person_chain("off", connectors=(CONNECTOR_A,))
    c = dataclasses.replace(c, composition_mode="or")
    p = dataclasses.replace(p, composition_mode="or")
    effective = await resolve_person(my, c, p, families=families)
    assert CONNECTOR_A not in effective.resource_grants


async def test_same_holder_or_control_cannot_add_unselected_connector():
    p = project_control("on", mode="or", selection=(CONNECTOR_B,))
    p = dataclasses.replace(p, resource_grants={CONNECTOR_B: ("external_mcp:use",)})
    caller = agent(p, connectors=(CONNECTOR_A,))
    caller = dataclasses.replace(caller, grantor_subject=CREATOR, source="agent",
                                 delegate_subject="integration:review")
    effective = await resolve(caller, [p])
    assert CONNECTOR_A in effective.resource_grants
    assert CONNECTOR_B not in effective.resource_grants


async def test_unrelated_application_control_keeps_ordinary_and_behavior():
    from connection_hub.delegated_credentials.controls.model import control_card_id_for_issuer

    reference = "urn:example:unrelated-application"
    p = project_control(None, selection=(CONNECTOR_A,))
    p = dataclasses.replace(
        p, issuer_ref=reference,
        access_id=control_card_id_for_issuer("application", reference, grantor_subject=CREATOR),
        resource_grants={CONNECTOR_A: ("external_mcp:use",)},
    )
    caller = agent(p)
    caller = dataclasses.replace(
        caller, grantor_subject=CREATOR,
        control_card=dataclasses.replace(caller.control_card, issuer_ref=reference),
    )
    named = dataclasses.replace(policy(), project_reference_prefix="work:project:")
    assert project_family_gate(caller, (p,), project_families=named) is None
    assert CONNECTOR_A in (await resolve(caller, [p], families=named)).resource_grants

    # The deployment didn't say whose references are projects: the stricter reading, and no right appears.
    for unnamed in (None, policy()):
        assert project_family_gate(caller, (p,), project_families=unnamed) is False
        assert CONNECTOR_A not in (await resolve(caller, [p], families=unnamed)).resource_grants


async def test_a_mistyped_prefix_takes_no_switch_that_is_off_out_of_force():
    mistyped = dataclasses.replace(policy(), project_reference_prefix="work:projct:")

    def holding(switch):
        return dataclasses.replace(project_control(switch, selection=(CONNECTOR_A,)),
                                   resource_grants={CONNECTOR_A: ("external_mcp:use",)})

    p = holding("off")
    assert project_family_gate(agent(p), (p,), project_families=mistyped) is False
    assert CONNECTOR_A not in (await resolve(agent(p), [p], families=mistyped)).resource_grants
    # On: the project's own rule isn't found, and a connector its Control doesn't hold stays out.
    p = project_control("on")
    assert CONNECTOR_A not in (await resolve(agent(p), [p], families=mistyped)).resource_grants
    # A person's own "off" under a project that is on.
    my, c, p, _ = person_chain("on", "off")
    assert project_family_gate(my, (c, p), project_families=mistyped) is False


@pytest.mark.parametrize("a2a", [None, "on", "off"])
@pytest.mark.parametrize("prefix", ["urn:host:project:", "work:projct:"])
async def test_an_off_on_one_switch_never_opens_the_other(prefix, a2a):
    """A Control the prefix doesn't match: External MCP is on, the connector isn't listed, whatever A2A says."""
    from connection_hub.delegated_credentials.controls.external_mcp_switch import A2A_FAMILY_PROPERTY

    families = dataclasses.replace(policy(), project_reference_prefix=prefix)
    p = project_control("on")
    if a2a is not None:
        p = dataclasses.replace(p, properties={**p.properties, A2A_FAMILY_PROPERTY: a2a})
    assert project_family_gate(agent(p), (p,), project_families=families) is (False if a2a == "off" else None)
    assert CONNECTOR_A not in (await resolve(agent(p), [p], families=families)).resource_grants


@pytest.mark.parametrize("prefix", ["", "work:project:"])
async def test_a_project_s_own_switch_decides_with_and_without_the_named_form(prefix):
    families = dataclasses.replace(policy(), project_reference_prefix=prefix)
    for switch, admitted in (("on", True), ("off", False), (None, False)):
        p = project_control(switch)
        caller = agent(p)
        assert project_family_gate(caller, (p,), project_families=families) is admitted
        assert (CONNECTOR_A in (await resolve(caller, [p], families=families)).resource_grants) is admitted


async def test_switch_only_screen_save_is_a_real_signed_forward():
    from types import SimpleNamespace

    from connection_hub.delegated_credentials.automation_access import record_from_card
    from test_w638_managed_card_selection_plan import PROJECT, project_control as stored_p
    from test_w638_project_control_forward import Host, service
    from test_w756_whole_card_diff import Catalog

    peer = Host()
    host = service(peer)
    record = record_from_card(stored_p())

    async def current(*args, **kwargs):
        return record, "active"

    async def active():
        return SimpleNamespace(version=record.catalog_version)

    async def config(*args, **kwargs):
        return Catalog()

    host._load_record_any_state = current
    host._active_catalog = active
    host._catalog_config = config
    result = await host._forward_agent_card_edit(
        {"user_id": "alice"}, record=record, project_ref=PROJECT,
        request_id="switch-screen-save", kind="project_control",
        changes={"expected_card_revision": record.card_revision,
                 "expected_catalog_version": record.catalog_version,
                 "_screen_save": True, "external_mcp_family": "on"},
    )
    assert result["ok"] is True
    assert len(peer.calls) == 1
    assert peer.calls[0][2]["external_mcp_family"] == "on"


async def test_or_control_cannot_replace_the_callers_connector_acceptance():
    from connection_hub.delegated_credentials.catalog.descriptors import ResourceAcceptance

    old = ResourceAcceptance(kind="remote_mcp", revision="1", digest="owner-old",
                             grants=("external_mcp:use",), operations={"search": "old-tool"})
    newer = ResourceAcceptance(kind="remote_mcp", revision="2", digest="control-new",
                               grants=("external_mcp:use",), operations={"search": "new-tool"})
    p = project_control("on", mode="or", selection=(CONNECTOR_A,))
    p = dataclasses.replace(p, resource_grants={CONNECTOR_A: ("external_mcp:use",)},
                            resource_acceptance={CONNECTOR_A: newer})
    caller = dataclasses.replace(agent(p), grantor_subject=CREATOR, source="agent",
                                 delegate_subject="integration:review",
                                 resource_acceptance={CONNECTOR_A: old})
    effective = await resolve(caller, [p])
    assert effective.resource_acceptance[CONNECTOR_A] == old


async def test_family_ceiling_is_request_scoped_across_dependency_awaits():
    # Review case 8, ported to the explicit policy: request A (max_resources=1)
    # pauses in its dependency read while request B composes under its own wider
    # policy; A must still refuse under A's policy.
    import asyncio

    from connection_hub.delegated_credentials.controls.effective import ControlCardMismatch
    from connection_hub.delegated_credentials.controls.hierarchy import compose_control_hierarchy

    p = project_control("on")
    caller = agent(p, connectors=(CONNECTOR_A, CONNECTOR_B))
    reading = asyncio.Event()
    changed = asyncio.Event()

    async def strict_request():
        async def load_control(control_id, *, grantor_subject):
            reading.set()
            await changed.wait()
            return p

        with pytest.raises(ControlCardMismatch, match="project_resource_family_resource_limit"):
            await compose_control_hierarchy(caller, load_control=load_control,
                                            project_families=policy(max_resources=1))

    async def other_request():
        await reading.wait()

        async def load_control(control_id, *, grantor_subject):
            return p

        await compose_control_hierarchy(caller, load_control=load_control, project_families=policy(max_resources=8))
        changed.set()

    await asyncio.gather(strict_request(), other_request())
