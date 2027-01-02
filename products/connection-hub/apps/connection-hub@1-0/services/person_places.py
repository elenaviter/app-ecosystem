"""Connection Hub's own places for the deletion of one person's data: every table it makes, and what happens there.

The platform's look (``kdcube_ai_app.ops.person_data``) counts by this list and stops at a table or column that isn't
in it. Two places are searched and reported only, because a rule for one person could take something from others:
a registered program (``connection_hub_oauth_clients``) that several people may have signed in with, and the decision
log, whose sealed entries can name everybody of a project.
"""

from __future__ import annotations

from kdcube_ai_app.ops.person_data import CLEAR, DELETE, Declaration, Match, Rule, Table, Via
from kdcube_ai_app.ops.person_data.declaration import HASH, PERSON

HUB = "connection_hub_"
_POINTERS = HUB + "card_pointers"
_FAMILIES = HUB + "oauth_credential_families"
_DEVICES = HUB + "oauth_profile_devices"
_RIGHTS = HUB + "application_right"

_CARD = Via("access_id", _POINTERS, "access_id")
_LENT = "they lent it; whoever used it loses it, which the look says before"
_ENDED = "somebody else's loan; only the name of who changed or ended it goes"


def _table(name: str, *rules: Rule, may: str = "", never: str = "") -> Table:
    return Table(HUB + name, rules, tuple(may.split()), tuple(never.split()))


def _theirs(columns: str, why: str = "their own") -> Rule:
    return Rule(DELETE, why, tuple(Match(column) for column in columns.split()))


def _hangs(why: str, *places: Via | Match) -> Rule:
    return Rule(DELETE, why, places)


def _pressed(columns: str) -> Rule:
    return Rule(CLEAR, _ENDED, tuple(Match(column) for column in columns.split()))


_WAITING = ("id application project_ref loan_id incarnation access_id client_id machine_id session_id service tool "
            "digest checksum state")

CARDS = (
    _table("card_pointers", _hangs("their Cards and their agents'", Match("subject_hash", form=HASH)), may="document",
           never="tenant project access_id digest credentialless_revisions"),
    _table("card_pointer_authority", never="tenant project"),
    _table("card_version_txns", may="document", never="tenant project txn incarnation"),
    _table("card_handle_metadata", _hangs("hangs on their Cards", _CARD), may="cleanup_last_error",
           never="tenant project resident_access_secret_ref resident_access_sha256 session_id state "
                 "cleanup_claim_token"),
    _table("card_prepared_resident_secrets", _hangs("hangs on their Cards", _CARD), may="cleanup_last_error",
           never="secret_ref resident_access_sha256 state cleanup_claim_token"),
    _table("card_retired_resident_secrets", _hangs("hangs on their Cards", _CARD), may="cleanup_last_error",
           never="secret_ref resident_access_sha256 cleanup_claim_token"),
    _table("card_succession", _hangs("hangs on their Cards", Via("predecessor_access_id", _POINTERS, "access_id")),
           may="receipt succeeding", never="proof_access_id"),
    _table("agent_launch_consent", _theirs("owner_subject"), may="scope approval_profile",
           never="project_ref grant_id"),
)

SIGN_INS = (
    _table("oauth_credential_families", _hangs("their agents' sign-ins", Match("subject"), Via(
        "registry_access_id", _POINTERS, "access_id")), may="identity_scope",
        never="family_id tenant project card_kind client_id current_generation_id state"),
    _table("oauth_refresh_generations", _hangs("hangs on these sign-ins", Via("family_id", _FAMILIES, "family_id")),
           may="record", never="generation_id token_sha256 state"),
    _table("oauth_access_bindings", _hangs(
        "hangs on these sign-ins", Match("record", ("credential", "attrs", "grantor_subject"), PERSON),
        Via("registry_access_id", _POINTERS, "access_id")), never="token_sha256 tenant project state"),
    _table("oauth_clients", may="metadata redirect_uris", never="client_id tenant project grant_types "
           "token_endpoint_auth_method application_type"),
    _table("oauth_issuance_plans", _hangs("how their Cards were made", Match("plan", ("grantor_subject",), PERSON)),
           may="plan completing_owner",
           never="tenant project decision_request_id original_input_digest transaction_id"),
    _table("oauth_issuance_plan_attempts", may="candidate", never="tenant project decision_request_id"),
    _table("oauth_issuance_reservations", _theirs("subject", "sign-ins under way"), may="record",
           never="reservation_id tenant project transaction_id slot token_sha256 registry_access_id client_id "
                 "original_input_digest reservation_digest state outcome pin"),
    _table("oauth_profile_devices", _theirs("subject"), may="identity_scope device_label public_jwk",
           never="device_id tenant project registry_access_id card_kind enrollment_family_id current_family_id "
                 "client_id thumbprint state"),
    _table("oauth_device_families", _hangs("hangs on their devices", Via("device_id", _DEVICES, "device_id")),
           never="family_id state"),
    _table("oauth_device_access_bindings", _hangs("hangs on their devices", Via("device_id", _DEVICES, "device_id")),
           never="token_sha256 family_id state"),
    _table("oauth_device_recovery_attempts", _hangs(
        "hangs on their devices", Via("device_id", _DEVICES, "device_id")),
        never="attempt_id registry_access_id state package_id terminal_reason"),
    _table("oauth_device_packages", _hangs("hangs on their devices", Via("device_id", _DEVICES, "device_id")),
           never="package_id package_kind attempt_id family_id source_generation_id registry_access_id state "
                 "jwe_ciphertext delivery_nonce_sha256 terminal_reason"),
)

RIGHTS = (
    _table("application_right", _theirs("subject owner_subject"), may="account_ref agent_ref",
           never="id application scope_ref connector_id"),
    _table("application_right_holder", _hangs("hangs on these rights", Via("right_id", _RIGHTS, "id")), may="policy",
           never="card permit_id report_digest"),
    _table("application_right_usage", _hangs("hangs on these rights", Via("right_id", _RIGHTS, "id")), may="files",
           never="card call permit_id tool became"),
    _table("application_right_change", may="deliveries"),
    _table("application_right_receipt", never="application change_id"),
    _table("application_right_setting", never="application"),
    _table("application_account_change", _theirs("owner_subject"), never="application connector_id marker"),
)

LOANS = (
    _table("project_account_loan", _theirs("lender_subject", _LENT), _pressed("changed_by ended_by"),
           may="lender_term account_id end_reason rights rights_allowed",
           never="loan_id application project_ref provider_id incarnation"),
    _table("project_server_loan", _theirs("lender_subject", _LENT), _pressed("changed_by ended_by purpose_by"),
           may="lender_term end_reason purpose tools tools_allowed access_allowed ways upload_sites",
           never="loan_id application project_ref connector_id incarnation server_mark"),
    _table("lent_app", _theirs("lender_subject", _LENT), _pressed("ended_by"), may="endpoint end_reason",
           never="app_id application project_ref connector_id client_id"),
    _table("lent_app_account", _hangs("their own sign-in at a lent app, or one that hangs on their app",
                                      Match("member_subject"), Via("app_id", HUB + "lent_app", "app_id")),
           never="connector_id secret_ref"),
    _table("project_mail_recipients", _theirs("lender_subject", _LENT), may="recipients",
           never="loan_id connector_id incarnation"),
    _table("project_account_question", _theirs("owner_subject"), may="accounts",
           never="question_digest application project_ref session_digest"),
    _table("project_account_switch", _theirs("owner_subject subject")),
    _table("project_account_use", _theirs("lender_subject"), may="report files invocation",
           never="use_id loan_id project_ref access_id client_id right_name operation refused became waiting_id"),
    _table("project_letter_reader", _theirs("agent"), never="what"),
    _table("project_file_link", _theirs("person"), may="filename staged_ref",
           never="application link_sha256 project_ref access_id client_id sha256 media_type state loan_id "
                 "incarnation tool digest"),
    _table("project_file_link_fetch", _theirs("person"), never="application link_sha256 project_ref"),
    _table("project_upload_act", _theirs("lender_subject"),
           may="staged_ref receipt site reference_from reference_name header_names form_names",
           never="application id project_ref loan_id access_id client_id binding phase address_sha256 outcome way "
                 "last_tool sha256 mode waiting_id copy_key"),
    _table("project_upload_slot", _theirs("lender_subject"), may="staged_ref",
           never="application access_id client_id loan_id id"),
    _table("project_waiting_call", _theirs("lender_subject"), may="account title staged post mail", never=_WAITING),
    _table("project_waiting_upload", _theirs("lender_subject"), may="account title upload staged post mail",
           never=_WAITING),
    _table("remote_mcp_service_name", _theirs("owner_subject"), may="address name"),
    _table("server_traffic_receipt", _theirs("owner", "traffic counted for one person"),
           never="id application project_ref"),
)

OWN = (
    _table("admission_replay_claims", never="service_id nonce_sha256 tenant project"),
    _table("authority_cutovers", may="prerequisites source_counts target_counts",
           never="generation_id source_generation target_generation preview_sha256"),
    _table("always_opened"),
    _table("request_authenticators", may="label selector verifier properties",
           never="authenticator_id tenant project bundle_id provider authority_id connection_id subject_namespace "
                 "secret_ref"),
    # Shared with the applications that decide together with the Hub. It lies in the project's schema and in one
    # of its own; both are looked at.
    Table("service_foundation_decisions", (), ("namespace", "replay_scope", "request_id", "intent_bytes", "prepared",
                                               "finished"),
          ("transaction_id", "intent_digest", "state", "witness_digest"),
          stays="sealed entries of decisions: retries still read them, and taking a name out would break the seal"),
)

CONNECTION_HUB = Declaration("Connection Hub", CARDS + SIGN_INS + RIGHTS + LOANS + OWN)
