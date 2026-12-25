"""Scoped agent Cards: a Card that exists for one further project only.

An agent's first project keeps the agent's own Card, unscoped. Each further
project gets a new Card by the owner's consent, and the link that binds it
stamps that project as the Card's ``scope_ref``. A scoped Card is bound only
under the Control its scope names, and its scope never changes or clears.
Unscoped records are unchanged byte for byte.
"""

from __future__ import annotations

import pytest

from connection_hub.delegated_credentials.caller_writer_gate import (
    PROJECT_AGENT_LIFECYCLE_AUDIT_KEY,
    candidate_shape_refusal,
)
from connection_hub.delegated_credentials.cards.identity import (
    CARD_KIND_AGENT,
    CARD_KIND_AUTOMATION,
    CARD_KIND_CONTROL,
    stable_automation_access_id,
)
from connection_hub.delegated_credentials.cards.model import (
    SCOPE_REF_MAX_CHARS,
    CardAuthority,
    CardRecordError,
    ControlCardBinding,
    card_authority_payload_hash,
    is_valid_scope_ref,
)

OWNER = "user-owner"
CLIENT = "pb-client-2"
SCOPE_A = "work:project:alpha"
SCOPE_B = "work:project:beta"


def _card(**overrides) -> CardAuthority:
    fields = dict(
        access_id=stable_automation_access_id(OWNER, CLIENT),
        client_id=CLIENT,
        grantor_subject=OWNER,
        delegate_subject=f"integration:agent:{OWNER}",
        source="oauth",
        card_kind=CARD_KIND_AUTOMATION,
        card_revision=1,
    )
    fields.update(overrides)
    return CardAuthority(**fields)


def _binding(issuer_ref: str = SCOPE_A, issuer_kind: str = "application") -> ControlCardBinding:
    return ControlCardBinding(
        control_id="ctl-p", issuer_ref=issuer_ref, issuer_kind=issuer_kind, control_revision=1
    )


@pytest.mark.parametrize(
    "scope", ["", " padded", "padded ", "line\nbreak", "x" * (SCOPE_REF_MAX_CHARS + 1), None, 7]
)
def test_invalid_scope_refs_are_not_valid(scope) -> None:
    assert not is_valid_scope_ref(scope)


def test_a_scoped_card_round_trips_through_its_record() -> None:
    card = _card(scope_ref=SCOPE_A, control_card=_binding())
    payload = card.to_dict()
    assert payload["scope_ref"] == SCOPE_A
    again = CardAuthority.from_mapping(payload)
    assert again.scope_ref == SCOPE_A
    assert again.to_dict() == payload


def test_an_unscoped_card_record_is_byte_for_byte_unchanged() -> None:
    payload = _card().to_dict()
    assert "scope_ref" not in payload
    again = CardAuthority.from_mapping(payload)
    assert again.scope_ref == ""
    assert card_authority_payload_hash(again.to_dict()) == card_authority_payload_hash(payload)


def test_a_scoped_card_binds_only_under_the_control_its_scope_names() -> None:
    _card(scope_ref=SCOPE_A, control_card=_binding(SCOPE_A))
    with pytest.raises(CardRecordError, match="scoped_card_binding_scope_mismatch"):
        _card(scope_ref=SCOPE_A, control_card=_binding(SCOPE_B))
    with pytest.raises(CardRecordError, match="scoped_card_binding_scope_mismatch"):
        _card(scope_ref=SCOPE_A, control_card=_binding(SCOPE_A, issuer_kind="kdcube_agent_descriptor"))


def test_only_agent_or_automation_cards_are_scoped() -> None:
    _card(scope_ref=SCOPE_A, card_kind=CARD_KIND_AGENT)
    with pytest.raises(CardRecordError, match="scoped_card_kind_invalid"):
        _card(scope_ref=SCOPE_A, card_kind=CARD_KIND_CONTROL)


@pytest.mark.parametrize("stored", [" " + SCOPE_A, ["not", "text"], None, 7])
def test_a_malformed_stored_scope_is_refused_not_ignored(stored) -> None:
    payload = _card().to_dict()
    payload["scope_ref"] = stored
    with pytest.raises(CardRecordError, match="scope_ref_invalid"):
        CardAuthority.from_mapping(payload)


def _shape(action: str, before: CardAuthority | None, after: CardAuthority) -> str | None:
    return candidate_shape_refusal(action, before.to_dict() if before else None, after.to_dict())


def test_the_link_that_attaches_a_card_may_stamp_its_scope_once() -> None:
    before = _card()
    after = _card(card_revision=2, scope_ref=SCOPE_A, control_card=_binding())
    assert _shape("attach", before, after) is None


@pytest.mark.parametrize("action", ["update", "detach", "revoke", "prolong", "reset"])
def test_no_other_action_may_stamp_a_scope(action) -> None:
    before = _card(control_card=_binding()) if action in ("detach", "revoke") else _card()
    after = CardAuthority.from_mapping({**before.to_dict(), "card_revision": 2, "scope_ref": SCOPE_A})
    assert _shape(action, before, after) == "caller_writer_scope_ref_changed"


def test_a_created_card_is_never_born_scoped() -> None:
    assert _shape("create", None, _card(scope_ref=SCOPE_A)) == "caller_writer_scope_ref_changed"


@pytest.mark.parametrize("action", ["attach", "update", "detach", "revoke"])
def test_a_scope_never_changes_or_clears(action) -> None:
    before = _card(scope_ref=SCOPE_A, control_card=_binding())
    changed = CardAuthority.from_mapping(
        {**before.to_dict(), "card_revision": 2, "scope_ref": SCOPE_B, "control_card": None}
    )
    cleared = CardAuthority.from_mapping(
        {k: v for k, v in before.to_dict().items() if k != "scope_ref"} | {"card_revision": 2}
    )
    assert _shape(action, before, changed) == "caller_writer_scope_ref_changed"
    assert _shape(action, before, cleared) == "caller_writer_scope_ref_changed"


def test_a_scope_is_never_stamped_on_a_card_that_is_bound() -> None:
    before = _card(control_card=_binding())
    after = CardAuthority.from_mapping({**before.to_dict(), "card_revision": 2, "scope_ref": SCOPE_A})
    assert _shape("attach", before, after) == "caller_writer_scope_ref_card_not_new"


def test_a_scope_is_never_stamped_on_a_card_a_project_has_linked_before() -> None:
    # Re-attached after a detach: unbound now, but the project lifecycle audit shows it was linked.
    before = _card(provenance={PROJECT_AGENT_LIFECYCLE_AUDIT_KEY: {"action": "detach_agent"}})
    after = _card(card_revision=2, scope_ref=SCOPE_A, control_card=_binding(),
                  provenance=dict(before.provenance))
    assert _shape("attach", before, after) == "caller_writer_scope_ref_card_not_new"


def test_the_gate_reads_the_same_audit_key_the_agent_steps_stamp() -> None:
    from connection_hub.delegated_credentials.agent_lifecycle_plan import AUDIT_KEY

    assert PROJECT_AGENT_LIFECYCLE_AUDIT_KEY == AUDIT_KEY
