"""The Hub's fixed codes on the Card-save path, as explicit literals (#709 review, 10 Oct 2026).

A trace line names a code only when it is one of these exact literals; anything else logs as "other".
Generated from the Hub modules a Card save passes through (the managed edit forward, project
authorization, the lifecycle PLAN operation/planners and its plan-authorize callback);
tests/test_card_save_trace_hub.py re-scans them, so a new code cannot be missing here.
"""

from __future__ import annotations

CARD_SAVE_CODES = frozenset({
    "a2a_family_requires_project_transaction",  # W937: only the project's own Control edit sets A2A agents
    "account_scope_policy_requires_control_card",  # W941: only a Control Card carries an account policy
    "account_scope_policy_requires_control_transaction",  # W941: only the Control's own transaction sets its account policy
    "agent_card",
    "agent_descriptor_control_needs_publication",  # only the agent's application can make its Control current (retryable)
    "descriptor_control_changed",  # a publication first changed the Control under the Save; names what it removed
    "agent_plan_already_bound",
    "agent_plan_authorization_invalid",
    "agent_plan_catalog_unavailable",
    "agent_plan_profile_empty",
    "agent_plan_profile_invalid",
    "agent_plan_profile_not_declared",
    "agent_plan_profile_resource_missing",
    "agent_plan_project_control_invalid",
    "agent_plan_replacement_invalid",  # W1055: a replaced agent Card ends only in the plan that attaches its replacement
    "agent_plan_scoped_actor_not_owner",  # W1060: only the Card's owner links a further project
    "agent_plan_scoped_card_not_new",  # W1060: a further project needs a new Card of the owner's consent
    "agent_plan_scoped_card_scope_mismatch",  # W1060: only a Card scoped to this project is ended by leaving it
    "agent_plan_scoped_card_step_invalid",  # W1060: a scoped Card is never merely attached, detached or replaced
    "agent_plan_target_invalid",
    "agent_plan_update_invalid",
    "card_custom_mcp_owner_only",  # W918: only the Card's owner adds or changes their MCP connectors
    "card_entry_bound_row_not_selectable",  # W937: a Card editor never adds an entry-bound row
    "card_grantor_inventory_unavailable",  # W918 H2: an addition only the Card's owner can prove
    "card_grantor_proof_invalid",  # W918 H1: the owner's authority proof does not verify for this edit
    "conversation_targets_invalid",  # an owner's ungoverned Card Save names an invalid conversation application
    "card_plan_remove_person_agents_incomplete",  # W1060: a person's Cards scoped to the project end with the removal
    "delegated_access_grants_not_delegable",  # W941: an addition beyond what this saver may add, named
    "card_group_control_read_missing",
    "card_group_member_duplicate",
    "card_group_too_large",
    "card_lifecycle_plan",
    "card_participant_caller_unknown",
    "card_participant_unauthenticated",
    "card_participant_unavailable",
    "card_plan_actor_invalid",
    "card_plan_application_identity_invalid",
    "card_plan_attach_conflict",
    "card_plan_attach_identity_invalid",
    "card_plan_audit_time_invalid",
    "card_plan_authorization_invalid",
    "card_plan_authorization_refused",
    "card_plan_authorization_target_mismatch",
    "card_plan_authorization_unavailable",
    "card_plan_catalog_hash_missing",
    "card_plan_catalog_version_missing",
    "card_plan_creation_identity_invalid",
    "card_plan_creation_invalid",
    "card_plan_creation_ref_duplicate",
    "card_plan_creation_ref_invalid",
    "card_plan_empty",
    "card_plan_holder_invalid",
    "card_plan_invitation_not_consumed",
    "card_plan_invitation_seed_invalid",
    "card_plan_kind_invalid",
    "card_plan_invitation_identity_invalid",
    "card_transactions_direct_write_refused",  # W578: a managed project Card; W562 F3: a W260 project Control Card on its creator's path
    "control_card_account_scope_policy_invalid",  # W941: a Control's account policy is "caller"
    "project_invitation_control_selection_empty",
    "card_plan_my_parent_invalid",
    "card_plan_person_settings_invalid",
    "card_plan_person_settings_owner_required",
    "card_plan_person_settings_stage_required",
    "card_plan_display_person_settings_invalid",
    "card_plan_original_revision_changed",
    "card_plan_parent_cycle",
    "card_plan_parent_invalid",
    "card_plan_parent_not_active",
    "card_plan_parent_unresolved",
    "card_plan_project_control_missing",
    "card_plan_project_ref_invalid",
    "card_plan_refused",
    "card_plan_remove_person_incomplete",
    "card_plan_request_id_invalid",
    "card_plan_request_invalid",
    "card_plan_reset_control_moved",
    "card_plan_reset_display_moved",
    "card_plan_reset_not_held",
    "card_plan_reset_unchanged",
    "card_plan_project_control_read_missing",  # W918 H2: the agent's project Control could not be read
    "card_plan_role_operation_unknown",
    "card_plan_role_unchanged",
    "card_plan_agent_follow_add_only",  # W850: an agent Card's role follow never removes
    "card_plan_agent_card_target_not_agent",  # W852: an agent-Card edit names a Card that is not an agent's own
    "card_plan_already_applied",
    "card_plan_accepted_operations_invalid",  # W723: a malformed "Accept update" set
    "card_plan_catalog_moved",  # W723: the catalog an acceptance was reviewed under is no longer active
    "card_plan_catalog_unavailable",  # W1165: a resident Card's resources are read from the active catalog
    "card_edit_admin_grant_role_only",
    "card_plan_revision_invalid",
    "card_plan_revoke_not_active",
    "card_plan_scope_forbidden",
    "card_plan_seed_origin_invalid",
    "card_plan_selection_empty",
    "card_plan_selection_invalid",
    "card_plan_selection_unchanged",
    "card_plan_target_exists",
    "card_plan_target_invalid",
    "card_plan_too_large",
    "card_plan_undisplayed_change",
    "card_plan_update_action_invalid",
    "card_plan_update_invalid",
    "card_plan_update_scope_invalid",
    "card_plan_update_target_absent",
    "card_revision",
    "catalog_digest",
    "catalog_version",
    "control_card_a2a_family_invalid",  # W937: the project's A2A switch is on or off
    "control_card_composition_mode_invalid",
    "control_card_external_mcp_family_invalid",  # W918: the project's External MCP switch is on or off
    "control_card_initial_selection",
    "control_card_initial_selection_empty",
    "control_id",
    "control_selection_unresolved",
    "delegated_cards_unavailable",
    "delegated_catalog_unavailable",
    "external_mcp_family_requires_project_transaction",  # W918: only the project's own Control edit sets External MCP
    "lifecycle_plan_authorization_decision_invalid",
    "lifecycle_plan_authorization_request_mismatch",
    "lifecycle_plan_authorization_step_unknown",
    "lifecycle_plan_authorization_steps_mismatch",
    "lifecycle_plan_request_digest_invalid",
    "lifecycle_plan_steps_invalid",
    "managed_card_edit_answer_invalid",
    "managed_card_edit_body",
    "managed_card_edit_fields_unsupported",
    "managed_card_edit_owner_required",
    "managed_card_edit_route_unavailable",
    "managed_card_edit_outcome_unknown",
    "managed_card_edit_refused",
    "managed_card_edit_request_invalid",
    "project_actor_membership_missing",
    "project_actor_role_not_administrative",
    "project_administrative_roles_invalid",
    "project_administrative_roles_missing",
    "project_agent_lifecycle_plan_audit",
    "project_authorization_actor_mismatch",
    "project_authorization_actor_missing",
    "project_authorization_admin_flag_invalid",
    "project_authorization_allow_reason_invalid",
    "project_authorization_allowed_invalid",
    "project_authorization_decision_invalid",
    "project_authorization_denial_authority_invalid",
    "project_authorization_denial_reason_missing",
    "project_authorization_denied",
    "project_authorization_evidence_invalid",
    "project_authorization_grants_invalid",
    "project_authorization_operation_invalid",
    "project_authorization_operation_mismatch",
    "project_authorization_operation_missing",
    "project_authorization_project_ref_mismatch",
    "project_authorization_project_ref_missing",
    "project_authorization_request_digest_invalid",
    "project_authorization_request_digest_mismatch",
    "project_authorization_request_id_mismatch",
    "project_authorization_request_id_missing",
    "project_authorization_target_mismatch",
    "project_authorization_target_missing",
    "project_board_restarting",
    "project_card_edit",
    "project_control",
    "project_control_locator_invalid",
    "project_control_locator_mismatch",
    "project_control_locator_missing",
    "project_control_not_exact",
    "project_control_not_root",
    "project_creation",
    "project_invitation_binding_email_mismatch",
    "project_invitation_control_not_active",
    "project_lifecycle_plan_authorize",
    "project_membership_config_invalid",
    "project_membership_evidence_invalid",
    "project_membership_project_ref_mismatch",
    "project_membership_project_ref_missing",
    "project_membership_provider_invalid",
    "project_membership_provider_not_ready",
    "project_membership_provider_unavailable",
    "project_membership_resolver",
    "project_membership_resolver_missing",
    "project_membership_role_missing",
    "project_membership_subject_mismatch",
    "project_membership_subject_missing",
    "project_person_control",
    "project_person_control_decided_by_admin",
    "project_person_control_selection_empty",
    "project_person_my_card",
    "project_person_my_card_property_invalid",
    "project_person_my_card_property_self_only",
    "project_invitation_control",
    "project_person_my_selection_empty",
    "project_ref",
    "project_target_membership_missing",
    "resident_card_not_exact",  # W1165: a deleted project retires only an OAuth resident Card whose resources all declare the resident profile
    "resource_acceptance",
    "resource_grants",
    "resource_operations",
    "resource_row_for_required",
})

__all__ = ["CARD_SAVE_CODES"]
