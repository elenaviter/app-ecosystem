from __future__ import annotations

import logging
import asyncio
import copy
import functools
import hashlib
import html
import inspect
import hashlib
import hmac
import json
import pathlib
import re
import time
import traceback
import uuid
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, AsyncIterator, Awaitable, Callable, Dict, Mapping, Optional
from urllib.parse import quote, urlencode, urlsplit, urlunsplit

from fastapi.responses import HTMLResponse, JSONResponse, Response

from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.federated_tokens.data_bus import issue_federated_data_bus_token
from kdcube_ai_app.apps.chat.emitters import ChatRelayCommunicator
from kdcube_ai_app.apps.chat.sdk.integrations import file_staging
from kdcube_ai_app.apps.chat.sdk.integrations.connections import settings as connections_settings
from kdcube_ai_app.apps.middleware.token_extract import extract_auth_tokens_from_query_params
from kdcube_ai_app.apps.chat.sdk.integrations.email import settings as email_settings
from kdcube_ai_app.apps.chat.sdk.integrations.telegram import (
    extract_telegram_init_data_from_request,
    validate_telegram_init_data,
)
from kdcube_ai_app.apps.chat.sdk.config import get_secret, get_settings, set_bundle_prop
from connection_hub.delegated_credentials.automation_access import _subject_from_user
from connection_hub.phase_timing import timing_phases
from connection_hub import request_counters
from connection_hub.authenticators.models import RequestEnvelope
from connection_hub.authority_registry_config import (
    authority_registry_config,
)
from connection_hub.authority_projection import (
    authority_has_platform_privilege,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.authority_registry_client import (
    AuthorityRegistryClient,
)
from kdcube_ai_app.apps.chat.sdk.solutions.chatbot.entrypoint import BaseEntrypoint
from kdcube_ai_app.apps.chat.sdk.solutions.named_services_providers import (
    NamedServiceRegistry,
    dispatch_named_service_api_request,
)
from kdcube_ai_app.infra.plugin.bundle_loader import api as platform_api
from kdcube_ai_app.infra.plugin.bundle_loader import bundle_entrypoint, bundle_id, cron, mcp, start_bundle_background_task, ui_widget
from kdcube_ai_app.infra.namespaces import ns_key
from kdcube_ai_app.infra.redis.one_time_state import (
    OneTimeStateUnavailable,
    RedisOneTimeStatePayloadStore,
    is_custody_failure,
)
from connection_hub.delegated_credentials.controls.descriptor_control import is_application_authority_subject
from connection_hub.delegated_credentials.controls.descriptor_publication import (
    DescriptorControlPublication,
    DescriptorPublication,
    descriptor_control_changed_refusal,
)
from connection_hub.delegated_credentials.cards.cache import DelegatedCardRuntimeCache
from connection_hub.delegated_credentials.cards.composition import (
    CardTransactionsUnavailable,
    bind_card_transactions,
    card_transaction_coordinator,
    card_transactions_enabled,
    postgres_decision_store,
    recover_card_transactions,
)
from connection_hub.delegated_credentials.cards.census_read import CardCensusReadOperation
from connection_hub.delegated_credentials.cards.card_read_collection_operation import CardReadCollectionOperation
from connection_hub.delegated_credentials.cards.lifecycle_plan_operation import CardLifecyclePlanOperation
from connection_hub.delegated_credentials.cards.participant_card_version import CardVersionOperation
from connection_hub.delegated_credentials.card_lifecycle_plan import plan_card_lifecycle
from connection_hub.delegated_credentials.cards.participant_descriptor import (
    build_participant_callers,
    participant_caller_descriptors,
)
from connection_hub.delegated_credentials.cards.participant_operation import CardTransactionParticipantOperation
from connection_hub.delegated_credentials.cards.reconcile import CardProjectionReconciler

# The standalone site shell is served as plain files, so every file index.html
# references and every module site.js imports (directly or through another
# module) must be in this list; tests/test_main_view_site_build.py checks it.
SITE_BUILD_COMMAND = "cp index.html site.js site-routing.js styles.css <VI_BUILD_DEST_ABSOLUTE_PATH>/"
from kdcube_ai_app.infra.service_hub.inventory import Config

from connection_hub.hub.authenticator_store import AuthenticatorStore
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.hub.authenticators import (
    authenticate_request as authenticate_request_with_authenticators,
    descriptor_authenticator_rows,
    merged_authenticator_rows,
    matching_authenticator_rows,
    supported_authenticator_providers,
)
from connection_hub.hub.edges import (
    ConnectionEdgeStore,
    edge_actor,
    edge_target,
    resolve_principal_roles,
)
from connection_hub.hub.edge_cache import (
    ConnectionEdgeRuntimeCache,
    ConnectionEdgeRuntimeCacheError,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.hub.provider_impl import ConnectionHubProvider
from connection_hub.hub.resolver import (
    resolve_delegated_identity_scope,
    resolve_identity_family,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth.config import (
    DEFAULT_CLAUDE_REDIRECT_URIS,
    DEFAULT_DCR_REDIRECT_URIS,
    oauth_delegated_config,
)
from connection_hub.delegated_credentials.access_map import (
    build_delegated_access_map,
)
from connection_hub.delegated_credentials.admission import AdmissionConfig
from connection_hub.delegated_credentials import action_confirmation as action_confirmations
from connection_hub.delegated_credentials.authority_config import (
    AUTHORITY_BACKEND_POSTGRESQL,
    AUTHORITY_BACKEND_REDIS_MIGRATION_SOURCE,
    DelegatedAuthorityConfig,
)
from connection_hub.delegated_credentials.consent_denial import (
    connection_hub_grant_url,
    connection_hub_invocation_policy_url,
)
from connection_hub.delegated_credentials.resource_operations import resource_matches
from connection_hub.delegated_credentials.request_approval import (
    RequestApprovalTicket,
    RequestApprovalTicketError,
    peek_request_approval_ticket,
    verify_request_approval_ticket,
)
from connection_hub.delegated_credentials.oauth.store import GrantStore
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.automation_access import (
    AutomationAccessService,
)
from connection_hub.delegated_credentials.controls.project_mcp_family import ProjectFamilyPolicy
from connection_hub.delegated_credentials.cache_settings import (
    DelegatedCacheSettings,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.catalog.publisher import (
    ensure_delegated_catalog,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.cards.persistence import (
    DurableCardPersistence,
)
from connection_hub.delegated_credentials.cards.store import (
    BundleStorageDelegatedCardStore,
)
from connection_hub.delegated_credentials.catalog.resolver import (
    DelegatedCatalogResolver,
)
from connection_hub.delegated_credentials.catalog.runtime_cache import (
    DelegatedCatalogRuntimeCache,
)
from connection_hub.delegated_credentials.catalog.source import (
    connections_from_props,
)
from connection_hub.delegated_credentials.catalog.store import (
    BundleStorageDelegatedCatalogStore,
)
from connection_hub.remote_mcp import (
    AUTH_OAUTH,
    EXTERNAL_MCP_GRANT,
    RemoteMCPConnectorConflict,
    RemoteMCPConnectorNotFound,
    RemoteMCPCredential,
    RemoteMCPEndpointDenied,
    RemoteMCPOAuthStateError,
    RemoteMCPRecordError,
    remote_mcp_resource_rows,
)
from connection_hub.remote_mcp.address import holds_a_key, host_of
from connection_hub.invocation_policy import (
    POLICY_ALWAYS,
    POLICY_CHANGE_COMMITTED,
    POLICY_CHANGE_PREPARED,
    POLICY_ONCE,
    SURFACE_OUTER,
    InvocationAuthority,
    InvocationPolicyConflict,
    InvocationPolicyRecordError,
)
from connection_hub.invocation_policy.service import (
    invocation_policy_conflict_response,
    recovery_transaction_ref,
)
from connection_hub.delegated_credentials.secret_resources import (
    SECRET_RESOURCE_PREFIX,
    SecretResource,
    SecretResourceError,
)
from connection_hub.connection_edges import request_origin as _request_origin
from connection_hub.delegated_to_kdcube.public_base import (
    PUBLIC_BASE_URL_CONFIG_KEY,
    public_base_url_from_hub_props,
    set_connection_hub_public_base_url,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.remote_mcp import (
    KDCubeRemoteMCPSecretStore,
    KDCubeRemoteMCPTransport,
    RemoteMCPOAuthFlowError,
    build_remote_mcp_connector_service,
    build_remote_mcp_oauth_service,
    remote_mcp_endpoint_policy,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.remote_mcp.sign_in_addresses import (
    origin_of as sign_in_origin,
    own_hosts_of,
)
from app_foundation.a2a import A2AClient, A2AClientError
from app_foundation.net import OutboundEndpointDenied, OutboundEndpointPolicy
from connection_hub.remote_a2a import (
    BundleStorageRemoteA2AConnectorStore,
    RemoteA2AConnectorConflict,
    RemoteA2AConnectorNotFound,
    RemoteA2AConnectorService,
    RemoteA2ARecordError,
    remote_a2a_resource_rows,
)
from kdcube_ai_app.storage.observed_file_locks import (
    ObservedFileLockTimeout,
    observed_file_lock_async,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.invocation_policy import (
    build_invocation_policy_service,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_to_kdcube import (
    RedisOAuthStateStore,
    DelegatedToKdcubeClient,
    DelegatedToKdcubeStore,
    operations_for_user,
    delegated_to_kdcube_config,
    state_digest,
)
import connection_hub.delegated_to_kdcube.providers  # noqa: F401
from connection_hub.delegated_to_kdcube.oauth import OAuthStateStore, consume_oauth_state, peek_state_payload
from connection_hub.remote_mcp.oauth_state import BundleStorageRemoteMCPOAuthStateStore
from connection_hub.connect_return import ConnectReturnRefused, require_person_who_started
from connection_hub.delegated_to_kdcube.operations import NothingGranted
from connection_hub.one_time_state import OneTimeStateError
from connection_hub.delegated_to_kdcube.refresh_lock import RedisRefreshLock
from connection_hub.delegated_credentials.credential_view import DelegatedCredentialView
from connection_hub.project_github_key import AgentGitHubTokenIssuer, ProjectGitHubKey
from connection_hub.delegated_credentials.oauth.metadata import (
    authorization_server_metadata,
    protected_resource_metadata,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth.http.routes import (
    authorize as oauth_authorize,
    authorize_consent as oauth_authorize_consent,
    authorize_consent_decision as oauth_authorize_consent_decision,
    authorize_consent_draft as oauth_authorize_consent_draft,
    device_authorization as oauth_device_authorization,
    device_complete as oauth_device_complete,
    oauth_logout,
    register_client as oauth_register_client,
    revoke as oauth_revoke,
    token as oauth_token,
    verify_device as oauth_verify_device,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth.surface_guard import (
    authorize_delegated_mcp_proxy_request,
)
from connection_hub.mcp_metadata import (
    kdcube_icon_descriptor,
    kdcube_icon_url,
    kdcube_website_url,
)
from kdcube_ai_app.infra.redis.client import get_async_redis_client
from .surfaces.card_bearer import authenticate_card_bearer, card_bearer, forget_card_bearer
from .surfaces.delegated_admission import (
    AdmissionHostContext,
    claim_admission_nonce,
    handle_delegated_admission,
)
from .surfaces.remote_mcp import build_remote_mcp_proxy_app
from .surfaces.delegated_gateway import (
    build_delegated_mcp_gateway_app,
    describe_delegated_gateway_access,
)
from .surfaces.delegated_gateway_host import build_hosted_gateway_binding, managed_surface_locator, why_left_to_the_project
from .services.durable_authority import ConnectionHubDurableAuthority
from .services.agent_launch_consent import (
    ROTATE_SHARED, OwnerCardsUnavailable, agent_launch_consent, agent_launch_permission, agent_launch_pool, card_succession_store,
    launch_consent_store, launch_profile_change, launch_profile_whole, launch_profile_within,
)
from .services import application_rights, other_mailbox, person_press, project_account_tools, project_accounts, project_servers, remote_mcp_names
from .services.connector_rights_changes import ConnectorRightsChanges
from .services.platform_servers import (
    PlatformServers, ServersSay, account_of, allowed as allowed_by_project, allowed_files as files_by_project,
    doors as decided_servers, shown_or_none,
)
from .services.project_account_documents import GoogleDocumentTool
from .services.project_account_mail import MailMessageReferences, ReadMailTool, SearchMailTool
from .services.project_account_loan import END_ACCOUNT
from .services import each_time, github_setup, person_device_approval
from .services.each_time import for_page
from .services.file_scan import Scanner
from .services.staged_files import StagedFiles, of_row as staged_of_row
from .services.old_yeses import OldYeses
from .services.project_account_use import ProjectAccountRefused, project_of, switched_on
from .services.ended_access import says_when_an_access_did_not_end
from .services.outside_limits import LimitReached, Numbers as OutsideNumbers, OutsideLimits, WithinA2ALimits, WithinLimits
from .services.hour_reached import HourReached
from .services.project_account_limit import AccountHourlyLimit
from .services.mail_question import READS_AN_HOUR
from .services.post_question import WRONG_NAMES_AN_HOUR
from .services.project_mail_recipients import PostgresMailRecipients
from .services.waiting_calls import PostgresWaitingCalls, WaitingCallsForPeople, channel_of
from .services.files_beside import FilesBeside
from .services.upload_act_execution import OwnerUpload
from .services.upload_act_files import FETCH as UPLOAD_ACT_FETCH, STAGE as UPLOAD_ACT_STAGE, UploadFiles
from .services.upload_act_store import PostgresUploadActs
from .services.project_server_loan import PostgresProjectServerLoans, incarnation_of
from .services.lent_apps import UNKNOWN as APP_UNKNOWN, LentAppRefused, LentApps, LentSecrets, NothingKept, PostgresLentApps, kept_return
from .services.own_app_return import ReturnKept
from .services.noted_services import NotedService
from .services import server_traffic
from .services.project_server_tools import ProjectServerTools
from .services.platform_loans import (
    LOAN_CLIENT_PREFIX, TOOLS_OF, LenderMayNot, LoanCards, PlatformConnector, PlatformLoans, client_of, is_platform, without_loan_cards,
)
from .services.project_yes import ProjectYes
from .services.project_server_use import ProjectServerDoor, ServerRule, ServiceNames, address_for_others, refused_there
from .services.issuer_authorities import (
    issuer_registry_from_connections, issuer_read_registry_from_connections,
    issuer_snapshot_registry_from_connections,
)
from .services.project_invitation_binding import (
    descriptor_project_invitation_binding_resolver,
)
from connection_hub.authorities import AuthorityConfigError
from .services.project_membership import (
    descriptor_agent_card_port,
    credential_release_authority,
    descriptor_github_authorizer,
    descriptor_control_card_port,
    descriptor_project_authorization_port,
)
from connection_hub.delegated_credentials.project_control_card_access import (
    ProjectControlCardAccess,
)
from connection_hub.delegated_credentials.project_agent_card_access import (
    ProjectAgentCardAccess,
)
from connection_hub.delegated_credentials.agent_card_shares import AgentCardShares

BUNDLE_ID = "connection-hub@1-0"
ENTRYPOINT_NAME = "connection-hub"
LOGGER = logging.getLogger("kdcube.playground.connection_hub")
# A per-agent delegated grant is a standing consent (the agent keeps acting for
# the user across turns), so default it to the delegated-session ceiling; re-consent
# refreshes it. Bounded by _bounded_ttl (7 days) inside create_access.
AGENT_GRANT_DEFAULT_TTL_SECONDS = 7 * 24 * 3600

# Operation POSTs are classified exhaustively. Mutations require a distributed,
# single-use CSRF token when browser cookies carry authentication. Read-only
# POST adapters are explicit exemptions; bearer/internal callers are unaffected.
CSRF_PROTECTED_OPERATION_ALIASES = frozenset({
    "action_confirmation_decide",
    "project_account_loan_open",
    "project_account_loan_lower",
    "project_account_loan_end",
    "project_account_question_answer",
    "project_account_switch_choose",
    "project_server_loan_open",
    "project_server_loan_lower",
    "project_server_loan_describe",
    "project_server_project_yes",
    "project_server_loan_write_to",
    "project_server_loan_end",
    "project_server_app_lend",
    "project_server_app_end",
    "project_server_question_answer",
    "waiting_call_answer",
    "authenticators_remove",
    "authenticators_upsert",
    "authority_provider_set",
    "platform_sign_in_set",
    "connection_edge_challenge_claim",
    "connection_edge_challenge_create",
    "connection_edge_remove",
    "connections_disconnect",
    "connections_start_oauth",
    "dcr_allowlist_set",
    "delegated_access_create",
    "control_card_get",
    "control_card_create",
    "control_card_update",
    "descriptor_controls_migrate",
    "project_control_card_get",
    "project_control_card_update",
    "project_control_card_attach",
    "project_control_card_detach",
    "project_person_control_get",
    "project_person_controls_get",
    "project_agent_card_get",
    "project_agent_card_update",
    "project_agent_card_apply_profile",
    "project_agent_card_add_operations",
    "project_agent_launch_consent",
    "agent_card_share",
    "agent_card_unshare",
    "agent_card_shares",
    "project_person_control_create",
    "project_person_control_update",
    "project_person_control_revoke",
    "project_person_control_bind_invitation",
    "project_person_control_bind_project",
    "project_person_my_card_seed",
    "project_person_github_key_link",
    "project_person_github_key_unlink",
    "project_person_github_key_status",
    "project_person_commit_email_set",
    "control_card_attach",
    "control_card_detach",
    "control_card_revoke",
    "delegated_access_project_control_basis",
    "delegated_access_project_control_attach",
    "delegated_access_project_control_detach",
    "delegated_invocation_policies_read",
    "delegated_invocation_policy_set",
    "delegated_access_renew",
    "delegated_access_revoke",
    "issuer_managed_lifecycle_apply",
    "issuer_managed_lifecycle_read",
    "issuer_managed_card_snapshots",
    "issuer_managed_card_update",
    "delegated_access_update",
    "delegated_access_apply_profile",
    "delegated_access_add_operations",
    "delegated_agent_grant_create",
    "delegated_to_kdcube_connect_credential",
    "mailbox_connect",
    "delegated_to_kdcube_disconnect",
    "delegated_to_kdcube_reach",
    "delegated_to_kdcube_create_repository",
    "delegated_to_kdcube_start_oauth",
    "email_connect_app_password",
    "email_disconnect_account",
    "named_service",
    "remote_mcp_connector_accept_descriptor",
    "remote_mcp_connector_create",
    "remote_mcp_connector_delete",
    "remote_mcp_connector_refresh",
    "remote_mcp_connector_rename",
    "remote_mcp_connector_set_enabled",
    "remote_mcp_connector_start_oauth",
    "remote_mcp_connector_update_credential",
    "remote_a2a_connector_accept_descriptor",
    "remote_a2a_connector_create",
    "remote_a2a_connector_delete",
    "remote_a2a_connector_refresh",
    "remote_a2a_connector_set_enabled",
    "remote_a2a_connector_update_credential",
})
CSRF_EXEMPT_POST_OPERATION_ALIASES = frozenset({
    # Server-to-server, proven by the service's own proof; the browser session decides nothing.
    "action_confirmation_create",
    "action_confirmation_poll",
    # Read-only: the named person reads what they are asked to confirm.
    "action_confirmation_read",
    # Read-only: the project's accounts for its owners and admins, and a person's own.
    "project_account_loans_read",
    "project_account_loans_mine",
    "project_account_loan_uses",
    "project_account_question_read",
    "project_server_loans_read",
    "project_server_loans_shared",
    "project_server_loans_mine",
    "project_server_loans_before",
    "project_server_loan_uses",
    "project_server_question_read",
    # Read-only: what waits for a person's own yes, and whether a call is the one that was asked about.
    "waiting_calls_list",
    "waiting_call_file",
    "waiting_call_look",
    "project_account_switch_read",
    # Restricted to the configured services on this server.
    "project_account_use",
    # Read-only, for the configured project host.
    "project_owner_github_link_state",
    # Restricted to the authenticated project host.
    "project_agent_launch_authorize",
    "project_agent_launch_pool",
    "project_agent_launch_approve",
    # Read-only, asked by the project host under the person's session.
    "agent_card_shared_with_me",
    "agent_capabilities",
    "agent_selection_update",
    "authority_provider_validate",
    "authority_provider_resolve",
    "connection_edge_challenge_status",
    "delegated_identity_scope_resolve",
    "delegated_to_kdcube_resolve",
    "economic_usage",
    "identity_family_resolve",
    # Server-to-server, admission-proof-gated, read-only; no browser form.
    "identity_provider_subject_resolve",
    "project_operation_authorize_for_person",
    "identity_resolve",
    "opex",
    "project_operation_authorize",
    "project_operations_authorize",
    # Read-only, asked by the project host under the invitee's session.
    "project_invitation_pending_revision",
    "react_context_preview",
})
# These public POSTs use their own protocol authentication/anti-forgery contract
# or are read-only resolvers. They never inherit browser-operation CSRF.
CSRF_EXEMPT_PUBLIC_POST_ALIASES = frozenset({
    # A signed write grant and a single-use slot authorize staging from the relay.
    UPLOAD_ACT_STAGE,
    "authority_provider_entrypoint_resolve",
    # Authenticated only by the peer's admission proof and single-use
    # nonce; the browser session is discarded (``del request``) and never
    # establishes authority.
    "card_census_read",
    "card_candidate_set_register",
    "card_candidate_set_read_prepared",
    "card_invitation_census_read",
    "card_lifecycle_plan",
    "card_read_collection_register",
    "card_transaction_participant",
    "card_version",
    "delegated_admission",
    "federated_data_bus_claim",
    "project_agent_github_token_issue",
    "oauth",
    "request_authenticate",
    "telegram_connection_edge_complete",
    "telegram_connection_edge_remove",
    "telegram_connection_edge_start",
})


api = person_press.guarded(platform_api, project_host=lambda app: _project_host_bundle_id(app))


def _project_host_bundle_id(app: Any) -> str:
    """The application this deployment names as the owner of its projects; empty when none is named."""
    from .services.project_membership import project_membership_config

    return str(project_membership_config(app).provider_bundle_id or "").strip()


def _api_visibility(alias: str) -> Dict[str, str]:
    return {
        "user_types_config": f"surfaces.as_provider.api.operations.{alias}.visibility.user_types",
        "roles_config": f"surfaces.as_provider.api.operations.{alias}.visibility.roles",
    }


def _widget_visibility(alias: str) -> Dict[str, str]:
    return {
        "user_types_config": f"surfaces.as_provider.widget.{alias}.visibility.user_types",
        "roles_config": f"surfaces.as_provider.widget.{alias}.visibility.roles",
    }


# The platform makes these calls as the peer application. Card-transaction calls may run while the original Card is
# reserved, and rights notices run after the lending application commits its change. Older platforms keep the Card check.
_PROVED_BY_THE_PEERS_SIGNATURE = (
    {"caller_proof": "service"} if "caller_proof" in inspect.signature(platform_api).parameters else {}
)

# Keep the operation off direct HTTP and MCP even though the in-process SDK uses the public route name.
# A runtime without both peer gates does not register it.
_APPLICATION_RIGHTS_PEER = (
    api(method="POST", alias=application_rights.OPERATION, route="public", caller_proof="service",
        peer_callers_config=application_rights.PEER_CALLERS_CONFIG)
    if _PROVED_BY_THE_PEERS_SIGNATURE and "peer_callers_config" in inspect.signature(platform_api).parameters
    else lambda handler: handler
)


def _payload(data: Optional[Mapping[str, Any]] = None, **kwargs: Any) -> Dict[str, Any]:
    merged: Dict[str, Any] = {}
    if isinstance(data, Mapping):
        nested = data.get("data")
        if isinstance(nested, Mapping):
            merged.update({str(k): v for k, v in nested.items()})
        else:
            merged.update({str(k): v for k, v in data.items()})
    for key, value in kwargs.items():
        if key not in {"request", "alias", "route", "endpoint_alias"} and value is not None:
            merged[key] = value
    return merged


def _control_card_changes(payload: Mapping[str, Any]) -> Dict[str, Any]:
    """The Control Card edit fields, read the same way for the creator and the project path."""

    return {
        "resource_grants": (
            dict(payload.get("resource_grants") or {})
            if "resource_grants" in payload
            else None
        ),
        "resource_operations": (
            dict(payload.get("resource_operations") or {})
            if "resource_operations" in payload
            else None
        ),
        "named_service_operations": (
            payload.get("named_service_operations")
            if "named_service_operations" in payload
            else None
        ),
        "account_scope": (
            dict(payload.get("account_scope") or {})
            if "account_scope" in payload
            else None
        ),
        "properties": (
            dict(payload.get("properties") or {})
            if "properties" in payload
            and isinstance(payload.get("properties"), Mapping)
            else None
        ),
        "composition_mode": (
            str(payload.get("composition_mode") or "").strip()
            if "composition_mode" in payload
            else None
        ),
        "label": str(payload.get("label") or "").strip() or None,
        "expected_card_revision": _expected_card_revision(payload),
        "expected_catalog_version": str(
            payload.get("expected_catalog_version") or ""
        ).strip()
        or None,
        "accepted_operations": (
            dict(payload.get("accepted_operations") or {})
            if "accepted_operations" in payload
            else None
        ),
        # The project's External MCP switch; the Control-Card writer refuses it on any other Card.
        "external_mcp_family": (
            str(payload.get("external_mcp_family") or "").strip()
            if "external_mcp_family" in payload
            else None
        ),
        # The project's A2A switch, the same rule.
        "a2a_family": (
            str(payload.get("a2a_family") or "").strip()
            if "a2a_family" in payload
            else None
        ),
    }


def _profile_resource_scope(payload: Mapping[str, Any]) -> list[str] | None:
    """The optional ``resources`` scope of a profile apply: declared
    selectors whose Card resources take the profile. Absent means unscoped."""

    if "resources" not in payload or payload.get("resources") is None:
        return None
    value = payload.get("resources")
    if not isinstance(value, (list, tuple)) or not all(isinstance(item, str) for item in value):
        raise ValueError("resources must be a list of declared resource selectors")
    return [item.strip() for item in value]


def _revoke_requested(payload: Mapping[str, Any]) -> bool:
    """An Agent Card Save that also withdraws every permission left unticked."""
    if "revoke" not in payload:
        return False
    if not isinstance(payload.get("revoke"), bool):
        raise ValueError("revoke must be true or false")
    return bool(payload["revoke"])


def _expected_card_revision(payload: Mapping[str, Any]) -> Optional[int]:
    """The revision the editor loaded. Absent means no precondition.

    A malformed value raises rather than defaulting, so a bad request cannot
    read as a stale-editor conflict.
    """
    if "expected_card_revision" not in payload:
        return None
    raw = payload.get("expected_card_revision")
    if raw is None or raw == "":
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        raise ValueError("expected_card_revision must be an integer")


def _bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in {"1", "true", "yes", "on", "enabled"}


def _named_service_operations_for(payload: Mapping[str, Any], resource: str) -> Any:
    """The card-level selection a per-resource grant payload carries.

    The demand names one door, so its payload names namespaces under that door;
    `"*"` is card-level and travels as the string. Absent stays absent — the
    service decides what an omitted selection means per entrance.
    """
    raw = payload.get("named_service_operations")
    if isinstance(raw, str):
        return raw.strip() or None
    if isinstance(raw, Mapping) and raw:
        return {resource: dict(raw)}
    return None


def _accepts_keyword(function: Any, name: str) -> bool:
    """Whether ``function`` takes keyword ``name`` (or any keyword)."""
    try:
        parameters = inspect.signature(function).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(
        parameter.name == name or parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters
    )


def _named_service_operations_for_resource(value: Any, resource: str) -> Any:
    """Return one resource's persisted namespace/operation coverage."""
    if isinstance(value, str):
        return "*" if value.strip() == "*" else {}
    if not isinstance(value, Mapping):
        return {}
    per_resource = value.get(resource)
    return dict(per_resource) if isinstance(per_resource, Mapping) else {}


def _merge_consent_extras(payload: Mapping[str, Any], *, resource: str, claims: list[str],
                          resource_operations: Any, named_service_operations: Any) -> tuple[dict, Any, Any]:
    """Merge the review's extras into the request's own grant, for one Card write.

    ``extras`` lists further per-resource grants chosen in the same consent
    review: ``{resource, claims, resource_operations?, named_service_operations?}``.
    They join the agent's own request in one Card transaction, so either all of
    them commit or none does. Returns ``(resource_grants, resource_operations,
    named_service_operations)`` shaped as Card maps.
    """
    raw = payload.get("extras")
    grants: dict[str, list[str]] = {resource: list(claims)}
    if raw is None:
        return grants, resource_operations, named_service_operations
    if not isinstance(raw, list) or isinstance(named_service_operations, str):
        raise ValueError("extras must be a list of per-resource grants")
    operations = dict(resource_operations) if isinstance(resource_operations, Mapping) else (
        {} if resource_operations is None else None)
    named = dict(named_service_operations) if isinstance(named_service_operations, Mapping) else {}
    for extra in raw:
        if not isinstance(extra, Mapping):
            raise ValueError("an extra must be an object")
        extra_resource = str(extra.get("resource") or "").strip()
        if not extra_resource:
            raise ValueError("an extra names its resource")
        extra_claims = _safe_list(extra.get("claims"))
        grants[extra_resource] = list(dict.fromkeys([*grants.get(extra_resource, []), *extra_claims]))
        extra_operations = _resource_operations_for(extra, extra_resource)
        if isinstance(extra_operations, Mapping):
            if operations is None:
                raise ValueError("extras cannot widen an unbounded operation selection")
            for key, values in extra_operations.items():
                operations[key] = list(dict.fromkeys([*operations.get(key, []), *values]))
        extra_named = _named_service_operations_for(extra, extra_resource)
        if isinstance(extra_named, str):
            raise ValueError("an extra names exact named-service operations")
        for key, namespaces in (extra_named or {}).items():
            merged = dict(named.get(key) or {})
            for namespace, values in dict(namespaces).items():
                merged[namespace] = list(dict.fromkeys([*_safe_list(merged.get(namespace)), *_safe_list(values)]))
            named[key] = merged
    return grants, (operations if operations else resource_operations), (named or named_service_operations)


def _resource_operations_for(payload: Mapping[str, Any], resource: str) -> Any:
    """The exact outer operation selection carried by a focused grant.

    The UI sends the card-shaped ``resource_operations`` map. A denial deep
    link may instead carry one ``outer_operation``; both become the same map.
    Absent stays absent so a claim-only extension preserves the card's current
    operation boundary.
    """
    raw = payload.get("resource_operations")
    if isinstance(raw, Mapping):
        return {
            str(key).strip(): _safe_list(value)
            for key, value in raw.items()
            if str(key or "").strip()
        }
    outer_operation = str(payload.get("outer_operation") or "").strip()
    if outer_operation and resource:
        return {resource: [outer_operation]}
    return None


def _resource_operations_for_resource(value: Any, resource: str) -> list[str]:
    if not isinstance(value, Mapping):
        return []
    return _safe_list(value.get(resource))


def _invocation_modes(value: Any) -> Dict[str, Dict[str, str]]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError("invocation_policies must be an object")
    selected: Dict[str, Dict[str, str]] = {}
    for raw_resource, raw_operations in value.items():
        resource = str(raw_resource or "").strip()
        if not resource or not isinstance(raw_operations, Mapping):
            raise ValueError("invocation_policies must be keyed by resource")
        operations: Dict[str, str] = {}
        for raw_operation, raw_mode in raw_operations.items():
            operation = str(raw_operation or "").strip()
            mode = str(raw_mode or "").strip().lower()
            if not operation or mode not in {POLICY_ALWAYS, POLICY_ONCE}:
                raise ValueError("invocation policy entries require an operation and mode")
            _validate_secret_invocation_mode(resource=resource, mode=mode)
            operations[operation] = mode
        selected[resource] = operations
    return selected


def _validate_create_invocation_modes(
    *,
    resource_operations: Any,
    invocation_modes: Mapping[str, Mapping[str, str]],
) -> None:
    if not isinstance(resource_operations, Mapping):
        raise ValueError("resource_operations must be an object")
    selected = {
        str(resource or "").strip(): set(_safe_list(operations))
        for resource, operations in resource_operations.items()
        if str(resource or "").strip()
    }
    for resource, operation_modes in invocation_modes.items():
        unknown = sorted(set(operation_modes) - selected.get(resource, set()))
        if unknown:
            raise ValueError(
                "invocation policy names an unselected operation: "
                + ", ".join(unknown)
            )
    for resource, operations in selected.items():
        if not resource.startswith(SECRET_RESOURCE_PREFIX):
            continue
        missing = sorted(operations - set(invocation_modes.get(resource, {})))
        if missing:
            raise ValueError(
                "secret management operations require Once or Always: "
                + ", ".join(missing)
            )


def _safe_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [part for part in (item.strip() for item in value.replace(",", " ").split()) if part]
    if isinstance(value, (list, tuple, set)):
        return [part for part in (str(item or "").strip() for item in value) if part]
    return []


def _dedupe(values: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for value in values:
        text = str(value or "").strip()
        if text and text not in seen:
            seen.add(text)
            out.append(text)
    return out


AUTHENTICATOR_SECRET_VALUE_KEYS = {
    "secret_value",
    "secret",
    "token",
    "bot_token",
    "webhook_secret",
    "client_secret",
    "signing_secret",
    "api_key",
}


def _contains_authenticator_secret_value(payload: Mapping[str, Any]) -> bool:
    for key, value in payload.items():
        if str(key).strip().lower() in AUTHENTICATOR_SECRET_VALUE_KEYS and str(value or "").strip():
            return True
        if isinstance(value, Mapping) and _contains_authenticator_secret_value(value):
            return True
    return False


def _account_lock(entrypoint: Any) -> Any:
    """The shared lock of one connected-account record, across every process and host (Redis).

    The same key prefix as the SDK client's (``account_lock_prefix``), so the
    Hub app and every bundle writing account records serialize on one key per
    (user, account). Status writers (the GitHub key and agent token paths
    included) wait at most ``ACCOUNT_LOCK_WAIT_SECONDS``.
    """
    from connection_hub.delegated_to_kdcube.account_lock import RedisAccountLock, account_lock_prefix

    redis = getattr(entrypoint, "redis", None) or get_async_redis_client(get_settings().REDIS_URL)
    tenant, project = _runtime_tenant_project(entrypoint)
    return RedisAccountLock(redis, prefix=account_lock_prefix(tenant, project))


def _own_server_address(entrypoint: Any, resource: str) -> str:
    """Where an app's own MCP server of this deployment is reached, "" for an entry that isn't one."""
    base = public_base_url_from_hub_props(getattr(entrypoint, "bundle_props", None) or {})
    locator = managed_surface_locator(resource)
    if not base or locator is None or "*" in locator.bundle_id:
        return ""
    tenant, project = _runtime_tenant_project(entrypoint)
    return (f"{base.rstrip('/')}/api/integrations/bundles/{quote(tenant, safe='')}/{quote(project, safe='')}/"
            f"{locator.bundle_id}/{locator.route}/mcp/{locator.endpoint_alias}")


async def _own_server_says(resource: str) -> Any:
    """What a server of this deployment says of its tools: asked inside this process, in nobody's name, and only while a
    request runs. No address of the server, no Card and no person's access is used for it. It gives no right."""
    from kdcube_ai_app.apps.chat.sdk.infra.bundle_operations import call_bundle_tool_list

    locator = managed_surface_locator(resource)
    if locator is None or "*" in locator.bundle_id:
        raise ValueError("no_server_of_this_deployment")
    return await call_bundle_tool_list(
        bundle_id=locator.bundle_id, endpoint_alias=locator.endpoint_alias, route=locator.route)


async def _platform_servers(entrypoint: Any, say: ServersSay | None = None) -> PlatformServers:
    """This deployment's own servers a project may allow. Whoever needs them in more than one place of a request hands
    ``say`` on, so that each server is asked once in it."""

    async def accounts(owner: str) -> Any:
        return await _delegated_to_kdcube_store(entrypoint, owner).list_accounts()

    connections = _connections_config(entrypoint)
    return PlatformServers(connections=connections, accounts=accounts,   # nothing marked: not even the secret is asked
                           say=say or ServersSay(_own_server_says), any_mailbox=_other_mailbox_enabled(entrypoint),
                           secret=await _delegated_to_kdcube_oauth_state_secret(entrypoint) if decided_servers(connections) else "",
                           address=lambda resource: _own_server_address(entrypoint, resource))


def _delegated_to_kdcube_store(entrypoint: Any, user_id: str) -> Any:
    """A connected-account store for one user, bound to the shared account lock."""
    store = DelegatedToKdcubeStore(user_id=user_id, bundle_id=BUNDLE_ID)
    lock = _account_lock(entrypoint)
    if lock is not None and callable(getattr(store, "bind_account_lock", None)):
        store.bind_account_lock(lock)
    return store


def _storage_root_or_error(entrypoint: Any) -> Any:
    root = entrypoint.bundle_storage_root()
    if root is None:
        raise RuntimeError("Bundle storage root is unavailable")
    return root


def _target_user_id(
    entrypoint: Any,
    *,
    user_id: Optional[str] = None,
    fingerprint: Optional[str] = None,
) -> str:
    comm = getattr(entrypoint, "comm", None)
    return (
        str(user_id or "").strip()
        or str(fingerprint or "").strip()
        or str(getattr(comm, "user_id", None) or "").strip()
        or str(getattr(comm, "fingerprint", None) or "").strip()
        or "anonymous"
    )


def _entrypoint_identity_authority(entrypoint: Any) -> Dict[str, Any]:
    context_user = getattr(getattr(entrypoint, "comm_context", None), "user", None)
    raw = getattr(context_user, "identity_authority", None)
    if isinstance(raw, Mapping):
        return dict(raw)

    comm = getattr(entrypoint, "comm", None)
    raw = getattr(comm, "identity_authority", None)
    if isinstance(raw, Mapping):
        return dict(raw)

    service = getattr(comm, "service", None)
    if isinstance(service, Mapping):
        user_obj = service.get("user_obj")
        if isinstance(user_obj, Mapping):
            raw = user_obj.get("identity_authority")
            if isinstance(raw, Mapping):
                return dict(raw)
    return {}


def _platform_user_id(
    entrypoint: Any,
    *,
    user_id: Optional[str] = None,
) -> str:
    """Return a real authenticated platform user id, never an anonymous fingerprint.

    External/channel actors keep their actor user id (for example
    ``telegram_100200300``) even when platform authority is projected onto the
    session. In those cases the platform id must come from the explicit
    ``identity_authority.platform_user_id`` edge, not from legacy ``user_type``.
    """
    authority = _entrypoint_identity_authority(entrypoint)
    projected_platform_user = str(authority.get("platform_user_id") or "").strip()
    if projected_platform_user:
        return projected_platform_user

    actor_user_id = str(authority.get("actor_user_id") or "").strip()
    authority_id = str(
        authority.get("authority_id")
        or authority.get("issuer_authority_id")
        or authority.get("authority")
        or ""
    ).strip()
    external_authority = bool(authority_id and authority_id != "platform") or bool(actor_user_id)
    if external_authority:
        return ""

    comm = getattr(entrypoint, "comm", None)
    comm_user_id = str(getattr(comm, "user_id", None) or "").strip()
    explicit_user_id = str(user_id or "").strip()
    candidate = comm_user_id or explicit_user_id
    if candidate and candidate != "anonymous" and not candidate.startswith("telegram_"):
        return candidate
    if comm is not None:
        return ""
    if explicit_user_id and explicit_user_id != "anonymous" and not explicit_user_id.startswith("telegram_"):
        return explicit_user_id
    return ""


def _entrypoint_user_roles_permissions(entrypoint: Any) -> tuple[list[str], list[str]]:
    roles: list[str] = []
    permissions: list[str] = []

    context_user = getattr(getattr(entrypoint, "comm_context", None), "user", None)
    roles.extend(_safe_list(getattr(context_user, "roles", None)))
    permissions.extend(_safe_list(getattr(context_user, "permissions", None)))

    comm = getattr(entrypoint, "comm", None)
    roles.extend(_safe_list(getattr(comm, "roles", None)))
    permissions.extend(_safe_list(getattr(comm, "permissions", None)))

    service = getattr(comm, "service", None)
    if isinstance(service, Mapping):
        user_obj = service.get("user_obj")
        if isinstance(user_obj, Mapping):
            roles.extend(_safe_list(user_obj.get("roles")))
            permissions.extend(_safe_list(user_obj.get("permissions")))

    authority = _entrypoint_identity_authority(entrypoint)
    roles.extend(_safe_list(authority.get("platform_roles") or authority.get("roles")))
    permissions.extend(_safe_list(authority.get("platform_permissions") or authority.get("permissions")))
    return _dedupe(roles), _dedupe(permissions)


def _platform_delegation_grant_options(entrypoint: Any, platform_user_id: str) -> list[dict[str, Any]]:
    roles, permissions = _entrypoint_user_roles_permissions(entrypoint)
    principal = resolve_principal_roles(
        platform_user_id=platform_user_id,
        identity_config=_identity_config(entrypoint),
    )
    roles = _dedupe(roles + _safe_list(principal.get("roles")))
    permissions = _dedupe(permissions + _safe_list(principal.get("permissions")))

    options: list[dict[str, Any]] = [
        {
            "grant": "identity:family",
            "kind": "identity",
            "label": "Use linked KDCube identities",
            "description": (
                "Allow this Telegram account to read product data, such as Memories, "
                "across identities linked to this KDCube account."
            ),
            "default": True,
        },
        {
            "grant": "economics:platform-user",
            "kind": "economics",
            "label": "Use this KDCube account for usage limits",
            "description": (
                "Allow runtime accounting and paid-service limits to be evaluated "
                "against this KDCube account while Telegram remains the actor."
            ),
            "default": True,
        },
    ]
    for role in roles:
        options.append(
            {
                "grant": role,
                "kind": "platform_role",
                "label": role.replace("kdcube:role:", "KDCube role: "),
                "description": "Allow Telegram to derive this platform role when a boundary requires platform authority.",
                "default": False,
            }
        )
    for permission in permissions:
        options.append(
            {
                "grant": permission,
                "kind": "platform_permission",
                "label": permission,
                "description": "Allow Telegram to derive this platform permission when a boundary requires platform authority.",
                "default": False,
            }
        )
    return options


def _platform_admin_denied(entrypoint: Any) -> Dict[str, Any] | None:
    """Guard for operator surface: authenticator config names authority
    realms and secret refs, so only platform-privileged users may read or
    write it, regardless of widget/descriptor visibility settings."""
    roles, _permissions = _entrypoint_user_roles_permissions(entrypoint)
    if authority_has_platform_privilege(roles):
        return None
    return {
        "ok": False,
        "error": "platform_admin_required",
        "message": "Authenticator configuration is available to platform administrators only.",
    }


def _platform_user_payload(entrypoint: Any, *, user_id: Optional[str] = None) -> Dict[str, Any]:
    platform_user_id = _platform_user_id(entrypoint, user_id=user_id)
    if not platform_user_id:
        return {}
    if is_application_authority_subject(platform_user_id):
        # An application's synthetic holder is never a person; no request
        # authenticates as it (the Hub alone acts for it, after its own checks).
        return {}
    roles, permissions = _entrypoint_user_roles_permissions(entrypoint)
    principal = resolve_principal_roles(
        platform_user_id=platform_user_id,
        identity_config=_identity_config(entrypoint),
    )
    roles = _dedupe(roles + _safe_list(principal.get("roles")))
    permissions = _dedupe(permissions + _safe_list(principal.get("permissions")))
    return {
        "sub": platform_user_id,
        "user_id": platform_user_id,
        "roles": roles,
        "permissions": permissions,
    }


def _platform_authority_ids(entrypoint: Any) -> set[str]:
    """The authority ids that name KDCube's own sign-in: `platform`, `kdcube.platform` (the platform's default,
    `auth.connection_hub.authority_id`), and any registry authority marked `platform: true`."""
    ids = {"platform", "kdcube.platform"}
    registry_authorities = _authority_registry_config(entrypoint).get("authorities")
    if isinstance(registry_authorities, Mapping):
        ids.update(
            str(configured_id).strip()
            for configured_id, configured in registry_authorities.items()
            if isinstance(configured, Mapping) and _bool(configured.get("platform"), False)
        )
    return ids


def _protected_lifecycle_actor(entrypoint: Any) -> str:
    """Positive platform-human context, never a grantor/metadata fallback."""
    user = getattr(getattr(entrypoint, "comm_context", None), "user", None)
    user_type = getattr(user, "user_type", "")
    user_type = str(getattr(user_type, "value", user_type) or "")
    authority = getattr(user, "identity_authority", None) or {}
    if not isinstance(authority, Mapping) or user_type not in ("registered", "privileged"):
        return ""
    if (str(getattr(user, "username", "") or "").startswith("integration:")
            # A platform session names its authority as configured (`kdcube.platform` by default), never only
            # "platform"; refusing it answered every signed-in person "Sign in to KDCube" in the launch-consent pane.
            or str(authority.get("authority_id", "platform") or "").strip() not in _platform_authority_ids(entrypoint)
            or any(authority.get(key) for key in ("delegate_identity", "delegated_card_binding", "grantor_user_id"))):
        return ""
    actor = str(getattr(user, "user_id", "") or "").strip()
    if not actor or actor == "anonymous" or actor.startswith(("telegram_", "integration:")):
        return ""
    return actor


def _protected_lifecycle_read_context(entrypoint: Any) -> tuple[str, str, str, str]:
    actor = _protected_lifecycle_actor(entrypoint)
    user = getattr(getattr(entrypoint, "comm_context", None), "user", None)
    classification = getattr(user, "user_type", "")
    classification = str(getattr(classification, "value", classification) or "")
    try:
        scope = entrypoint.runtime_identity()
    except Exception:
        scope = {}
    if (not actor or not isinstance(scope, Mapping)
            or any(type(scope.get(k)) is not str or not scope[k].strip() for k in ("tenant", "project"))):
        return "", "", "", ""
    return actor, classification, scope["tenant"], scope["project"]


def _lifecycle_lock_scope(entrypoint: Any) -> str:
    delegated = _connections_config(entrypoint).get("delegated_credentials")
    storage = delegated.get("lifecycle_storage") if isinstance(delegated, Mapping) else None
    scope = storage.get("lock_scope") if isinstance(storage, Mapping) else None
    return scope if scope in ("same-host-flock", "shared-flock-verified") else ""


# The PostgreSQL pointer/marker rows of each activated scope,
# by its Card storage root (one root per tenant/project). Filled at bundle load; every Card store attaches them.
# Process-scoped on purpose: every proc runs process-local on_bundle_load before admission
# (docs/service/cicd/embedding-control-plane-frontend-README.md), while an entrypoint instance "may be cached as
# a singleton" (docs/sdk/bundle/bundle-entrypoint-classes-README.md), not must: rows held on one instance could
# be missing on the next, and a Card store without them would write file-only in an activated scope.
_CARD_ROWS_BY_ROOT: Dict[str, Any] = {}
CARD_ROWS_POSTGRESQL = "postgresql"


def _guarded_card_store(storage_root: Any, *, entrypoint: Any = None, **kwargs: Any) -> BundleStorageDelegatedCardStore:
    """Every Card store the Hub builds is write-guarded: Card files are written only in chat-proc, and with
    lock_backend "redis" (option R) only while this operation still owns its Card's Redis lock key.

    Option P: when the scope's Card rows are active, the store reads and writes its pointer and txn markers
    through them (row first, file hint after)."""
    from connection_hub.delegated_credentials.cards.locks import guard_card_store_writes

    store = BundleStorageDelegatedCardStore(storage_root, **kwargs)
    rows = _CARD_ROWS_BY_ROOT.get(str(store.root))
    if rows is not None:
        store.card_rows = rows
    store = guard_card_store_writes(store)
    if entrypoint is not None and _card_lock_backend(entrypoint) == "redis":
        from connection_hub.delegated_credentials.cards.redis_lock import guard_card_store_lock_owner

        guard_card_store_lock_owner(store)
    return store


def _card_rows_configured(entrypoint: Any) -> bool:
    """The bundle property connections.delegated_credentials.lifecycle_storage.card_rows == "postgresql"
    (kdcube docs sdk/bundle/bundle-properties-and-secrets-lifecycle-README.md: a feature toggle is a descriptor
    property, never an env var)."""
    return _card_lock_settings(entrypoint).get("card_rows") == CARD_ROWS_POSTGRESQL


async def _activate_card_rows(entrypoint: Any, pg_pool: Any) -> bool:
    """Option P at bundle load. Configured: ensure the scope's rows and record activation (C1). Activation is
    ONE-WAY: once a scope is activated, this code uses its rows even if the property is later removed, so a
    config rollback never silently returns to file-only pointer writes. A pre-P binary cannot be refused by new
    code: the cutover is stop-old-then-start-new (docs/connection-hub/package/card-version-store.md).
    Configured without pg_pool refuses the load (fail closed)."""
    configured = _card_rows_configured(entrypoint)
    if pg_pool is None:
        if configured:
            raise RuntimeError("card_rows_require_pg_pool")
        return False
    from connection_hub.delegated_credentials.cards.pointer_authority import PostgresCardRows
    from connection_hub.hub.authenticator_store import schema_for_scope

    tenant, project = _runtime_tenant_project(entrypoint)
    rows = PostgresCardRows(pg_pool, schema=schema_for_scope(tenant=tenant, project=project),
                            tenant=tenant, project=project)
    if configured:
        await rows.ensure_schema()
        await rows.activate()
    elif not await rows.activation_recorded():
        return False  # P is off and never was: no DDL in this scope
    else:
        await rows.ensure_schema()  # activated before: keep the schema current
    _CARD_ROWS_BY_ROOT[str(BundleStorageDelegatedCardStore(_storage_root_or_error(entrypoint)).root)] = rows
    return True


def _card_lock_settings(entrypoint: Any) -> Mapping[str, Any]:
    delegated = _connections_config(entrypoint).get("delegated_credentials")
    storage = delegated.get("lifecycle_storage") if isinstance(delegated, Mapping) else None
    return storage if isinstance(storage, Mapping) else {}


def _card_lock_backend(entrypoint: Any) -> str:
    """"redis" selects option R (the per-Card KDCube Redis lock); anything else is the phase-1 local lock."""
    return "redis" if _card_lock_settings(entrypoint).get("lock_backend") == "redis" else "local"


def _card_lock_root(entrypoint: Any) -> str | None:
    """The Card file-lock root is this bundle's platform storage root plus "_card_locks" (see
    sdk/bundle/bundle-storage-and-cache-README.md). No host path, no config
    root: a host path (/run) broke every Card write for the non-root app user. None when there is no storage root."""
    from connection_hub.delegated_credentials.cards.locks import card_lock_root

    storage_root = entrypoint.bundle_storage_root()
    return None if storage_root is None else str(card_lock_root(storage_root))


def _refusing_card_lock(code: str) -> Any:
    from contextlib import asynccontextmanager

    from connection_hub.delegated_credentials.cards.store import CardStorageError

    @asynccontextmanager
    async def lock(**kwargs: Any) -> Any:
        raise CardStorageError(code)
        yield  # pragma: no cover - never reached

    return lock


def _card_mutation_lock(entrypoint: Any) -> Any:
    """The SDK flock on a container-local file, granted only in role proc.

    K1 showed flock on the shared /bundle-storage bind is not exclusive; chat-ingress also loads this bundle.
    """
    from connection_hub.delegated_credentials.cards.locks import hub_card_mutation_lock
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.cards.service import (
        _kdcube_card_mutation_lock,
    )

    root = _card_lock_root(entrypoint)
    if root is None:
        return _refusing_card_lock("card_lock_root_unavailable")  # fail closed: no storage root, no Card write
    if _card_lock_backend(entrypoint) == "redis":
        # As critical-section-README "Git Bundle Materialization": the
        # shared Redis lock, then the observed file lock. Fail closed: no Redis client refuses every Card mutation.
        from connection_hub.delegated_credentials.cards.locks import hub_redis_card_mutation_lock
        from kdcube_ai_app.storage.observed_file_locks import make_lock_metadata
        from kdcube_ai_app.storage.observed_redis_locks import observed_redis_lock_async

        settings = _card_lock_settings(entrypoint)
        overrides = {name: settings[key] for key, name in (("lock_ttl_seconds", "ttl_seconds"),
                                                            ("lock_renew_seconds", "renew_seconds"))
                     if isinstance(settings.get(key), (int, float)) and not isinstance(settings.get(key), bool)}
        # R-5: a configured TTL stays above the project host's 60 s idle-in-transaction bound, renewal under TTL/2.
        ttl = overrides.get("ttl_seconds", 120)
        renew = overrides.get("renew_seconds", 20)
        if not (ttl > 60 and 0 < renew < ttl / 2):
            return _refusing_card_lock("card_lock_settings_invalid")
        redis = getattr(entrypoint, "redis", None) or get_async_redis_client(get_settings().REDIS_URL)
        tenant, project = _runtime_tenant_project(entrypoint)
        return hub_redis_card_mutation_lock(redis, _kdcube_card_mutation_lock, root,
                                            tenant=tenant, project=project, observed_lock=observed_redis_lock_async,
                                            make_metadata=make_lock_metadata, **overrides)
    return hub_card_mutation_lock(_kdcube_card_mutation_lock, root)


def _edge_store(entrypoint: Any) -> ConnectionEdgeStore:
    return ConnectionEdgeStore(_storage_root_or_error(entrypoint))


def _edge_runtime_cache(entrypoint: Any) -> ConnectionEdgeRuntimeCache:
    redis = getattr(entrypoint, "redis", None)
    if redis is None:
        raise ConnectionEdgeRuntimeCacheError(
            "shared Redis is required for connection-edge coordination"
        )
    tenant, project = _runtime_tenant_project(entrypoint)
    return ConnectionEdgeRuntimeCache(redis, tenant=tenant, project=project)


@asynccontextmanager
async def _edge_mutation(entrypoint: Any) -> AsyncIterator[None]:
    cache = _edge_runtime_cache(entrypoint)
    async with cache.mutation_lock():
        yield


def _edge_coordination_unavailable(exc: Exception) -> Dict[str, Any]:
    LOGGER.error(
        "[connection-hub.identity] shared edge coordination failed: %s",
        exc,
        exc_info=True,
    )
    return {
        "ok": False,
        "error": "connection_edge_coordination_unavailable",
        "message": "Connection identity changes are temporarily unavailable.",
    }


async def _project_connection_edge(entrypoint: Any, edge: Mapping[str, Any]) -> None:
    cache = _edge_runtime_cache(entrypoint)
    await cache.publish_edge(edge)


async def _remove_connection_edge_projection(
    entrypoint: Any,
    edges: Any,
) -> None:
    cache = _edge_runtime_cache(entrypoint)
    if not isinstance(edges, list):
        return
    for edge in edges:
        if isinstance(edge, Mapping):
            source = edge_actor(edge)
            authority_id = str(source.get("authority_id") or "").strip()
            subject = str(source.get("subject") or "").strip()
            if authority_id and subject:
                await cache.remove(authority_id=authority_id, subject=subject)


def _authenticator_store(entrypoint: Any) -> AuthenticatorStore:
    tenant, project = _runtime_tenant_project(entrypoint)
    return AuthenticatorStore(
        pg_pool=getattr(entrypoint, "pg_pool", None),
        tenant=tenant,
        project=project,
        bundle_id=_entrypoint_bundle_id(entrypoint),
    )


def _delegated_authority_config(entrypoint: Any) -> DelegatedAuthorityConfig:
    return DelegatedAuthorityConfig.from_connections(
        _connections_config(entrypoint)
    )


def _durable_authority(entrypoint: Any) -> ConnectionHubDurableAuthority:
    existing = getattr(entrypoint, "_durable_authority", None)
    if existing is not None:
        return existing
    config = _delegated_authority_config(entrypoint)
    if not config.uses_postgresql:
        raise RuntimeError("PostgreSQL delegated authority is not selected")
    pg_pool = getattr(entrypoint, "pg_pool", None)
    if pg_pool is None:
        raise RuntimeError("PostgreSQL delegated authority is unavailable")
    tenant, project = _runtime_tenant_project(entrypoint)
    authority = ConnectionHubDurableAuthority.compose(
        config=config,
        redis=getattr(entrypoint, "redis", None),
        pg_pool=pg_pool,
        tenant=tenant,
        project=project,
        settings=get_settings(),
    )
    entrypoint._durable_authority = authority
    return authority


async def _oauth_grant_store(entrypoint: Any) -> GrantStore:
    config = _delegated_authority_config(entrypoint)
    if config.uses_postgresql:
        return await _durable_authority(entrypoint).oauth_grants.resolve()
    existing = getattr(entrypoint, "_oauth_grant_store", None)
    if existing is not None:
        return existing
    redis = getattr(entrypoint, "redis", None)
    if redis is None:
        raise RuntimeError("shared Redis is unavailable for OAuth handoffs")
    tenant, project = _runtime_tenant_project(entrypoint)
    store = GrantStore(
        redis,
        tenant,
        project,
    )
    entrypoint._oauth_grant_store = store
    return store


def _identity_config(entrypoint: Any) -> Dict[str, Any]:
    props = getattr(entrypoint, "bundle_props", None)
    if isinstance(props, Mapping):
        raw = props.get("identity")
        return dict(raw) if isinstance(raw, Mapping) else {}
    return {}


def _control_saver_proof(connections: Mapping[str, Any]) -> bool:
    """``connections.delegated_credentials.control_saver_proof``; only a literal true turns it on."""

    delegated = connections.get("delegated_credentials") if isinstance(connections, Mapping) else None
    return isinstance(delegated, Mapping) and delegated.get("control_saver_proof") is True


def _connections_config(entrypoint: Any) -> Dict[str, Any]:
    props = getattr(entrypoint, "bundle_props", None)
    if isinstance(props, Mapping):
        raw = props.get("connections")
        connections = dict(raw) if isinstance(raw, Mapping) else {}
    else:
        connections = {}
    return connections


def _project_resource_families(connections: Mapping[str, Any]) -> ProjectFamilyPolicy:
    """This request's own External MCP family policy, an immutable value read from its descriptor.

    Each service that composes Card chains receives it at construction; nothing is process-wide, so one
    tenant's or request's declaration never reaches another's. Absent or invalid is the empty policy, which
    keeps every project's switch closed.
    """
    return ProjectFamilyPolicy.from_connections(connections)


def _delegated_gateway_auth_config(entrypoint: Any) -> Dict[str, Any]:
    default = {
        "mode": "delegated_proxy",
        "authority_id": "delegated_client",
    }
    props = getattr(entrypoint, "bundle_props", None)
    if not isinstance(props, Mapping):
        return default
    node: Any = props
    for key in (
        "surfaces",
        "as_provider",
        "mcp",
        "delegated_mcp_gateway",
        "auth",
    ):
        if not isinstance(node, Mapping):
            return default
        node = node.get(key)
    return dict(node) if isinstance(node, Mapping) else default


def _authority_registry_config(entrypoint: Any) -> Dict[str, Any]:
    props = getattr(entrypoint, "bundle_props", None)
    try:
        from kdcube_ai_app.apps.chat.sdk.config_scopes import _load_bundles_plain

        current = _load_bundles_plain(
            f"{_entrypoint_bundle_id(entrypoint)}.authority_registry"
        )
        if isinstance(current, Mapping):
            props = {"authority_registry": current}
    except Exception:
        pass
    return authority_registry_config(props if isinstance(props, Mapping) else {})


def _oauth_adapter_config(entrypoint: Any, request: Any) -> Dict[str, Any]:
    connections = _connections_config(entrypoint)
    delegated = connections.get("delegated_credentials")
    delegated_node = delegated if isinstance(delegated, Mapping) else {}
    raw = delegated_node.get("oauth")
    cfg: Dict[str, Any] = dict(raw) if isinstance(raw, Mapping) else {}
    tenant, project = _runtime_tenant_project(entrypoint)
    cfg["tenant"] = tenant
    cfg["project"] = project
    cfg.setdefault("enabled", False)
    cfg.setdefault("brand", "KDCube")
    cfg.setdefault(
        "public_clients",
        [
            {
                "client_id": "claude",
                "redirect_uris": list(DEFAULT_CLAUDE_REDIRECT_URIS),
            }
        ],
    )
    cfg.setdefault(
        "dynamic_client_registration",
        {
            "enabled": True,
            "allowed_redirect_uris": list(DEFAULT_DCR_REDIRECT_URIS),
        },
    )
    cfg.setdefault("client_id_metadata_documents", {"enabled": True})
    public_base = _oauth_public_base_url(request)
    cfg["issuer"] = str(cfg.get("issuer") or public_base).rstrip("/")
    return cfg


def _oauth_public_base_url(request: Any) -> str:
    """The deployment's public OAuth surface for this request.

    The path is this request's own, trimmed to the bundle's public OAuth mount;
    the origin comes from the one shared derivation so every surface agrees.
    """
    if request is None:
        return ""
    path = str(getattr(getattr(request, "url", None), "path", "") or "")
    marker = "/public/oauth"
    if marker in path:
        public_path = path.split(marker, 1)[0] + marker
    else:
        public_path = path.rstrip("/")
    origin = _request_origin(request).rstrip("/")
    if origin:
        return f"{origin}{public_path}".rstrip("/")
    return f"{str(request.base_url).rstrip('/')}{public_path}".rstrip("/")


async def _bind_delegated_client_request_config(
    entrypoint: Any,
    request: Any,
) -> Dict[str, Any]:
    cfg = _oauth_adapter_config(entrypoint, request)
    if request is not None:
        original_exchange_enabled = card_transactions_enabled(_connections_config(entrypoint))
        if original_exchange_enabled:
            # Present before any asynchronous composition: a missing host
            # capability must not select the legacy consume/mint workflow.
            request.state.oauth_original_exchange_factory = None
        request.state.oauth_delegated_config = cfg
        request.state.oauth_delegated_issuer = str(cfg.get("issuer") or "").rstrip("/")
        request.state.oauth_grant_store_required = True
        # This request's own External MCP family policy, for the platform's
        # OAuth surfaces that compose Card chains (MCP surface guard, token refresh).
        request.state.connection_hub_project_resource_families = _project_resource_families(
            _connections_config(entrypoint))
        if original_exchange_enabled and _bool(cfg.get("enabled"), default=False):
            from .surfaces.oauth_original_exchange_host import (
                OriginalExchangeHostingUnavailable, configured_issuer,
            )
            delegated = _connections_config(entrypoint).get("delegated_credentials") or {}
            oauth = delegated.get("oauth") or {}
            try:
                issuer = configured_issuer(oauth.get("issuer"))
            except OriginalExchangeHostingUnavailable:
                # The productive authorization mount must close too, before
                # discovery, consent or code creation. The older request-Host
                # fallback is not a configured original-exchange issuer.
                cfg["issuer"] = ""
                cfg["original_exchange_unavailable"] = True
                request.state.oauth_delegated_issuer = ""
                return cfg
            cfg["issuer"] = issuer
            request.state.oauth_delegated_issuer = issuer
        authority_config = _delegated_authority_config(entrypoint)
        request.state.oauth_authority_backend = authority_config.backend
        request.state.oauth_authority_generation_id = authority_config.generation_id
        if getattr(entrypoint, "redis", None) is not None:
            request.state.oauth_grant_store = await _oauth_grant_store(entrypoint)
        request.state.connection_hub_authority_registry = _authority_registry_config(entrypoint)
        # Parsed provider/claim registry, so the OAuth consent page can resolve
        # which connected accounts the requested scope needs (the "Accounts this
        # connection needs" panel). Best-effort; the panel hides if unavailable.
        try:
            request.state.connections_delegated_config = delegated_to_kdcube_config(
                getattr(entrypoint, "bundle_props", {}) or {}
            )
        except Exception:
            request.state.connections_delegated_config = None
        # The delegated-access service is composed here because only the bundle
        # knows its storage root and catalog. SDK request code receives the
        # capability and never builds it. Lazy: most OAuth requests never touch
        # it, and the frozen config keeps a later build consistent with what
        # this request validated.
        if getattr(entrypoint, "redis", None) is not None:
            parsed = oauth_delegated_config(request)
            access_service = await _automation_access_service_for(entrypoint, parsed)
            request.state.automation_access_factory = lambda: access_service
            if original_exchange_enabled:
                from .surfaces.oauth_original_exchange_host import bind_original_exchange
                connections = _connections_config(entrypoint)
                delegated = connections.get("delegated_credentials") or {}
                oauth = delegated.get("oauth") or {}
                original = oauth.get("original_exchange") or {}

                async def original_signing_secret(reference: str):
                    return await _bundle_secret_value(entrypoint, secret_path=reference,
                        trace_scope="oauth-original-refresh", warn_missing=False)

                # All providers come from this configured host. No browser
                # selector, new decision coordinator or implicit schema install.
                try:
                    if not authority_config.uses_postgresql:
                        raise RuntimeError("original_exchange_postgresql_not_selected")
                    persistence = await _delegated_card_persistence(entrypoint, entrypoint.redis)
                    await bind_original_exchange(request, tenant=parsed.tenant, project=parsed.project,
                        pg_pool=getattr(entrypoint, "pg_pool", None),
                        configured_public_issuer=oauth.get("issuer"), hub=access_service,
                        grant_store=request.state.oauth_grant_store,
                        issuance_store=_durable_authority(entrypoint).oauth,
                        cards=persistence.card_store, settings=get_settings(),
                        refresh_signing_secret_ref=original.get("refresh_signing_secret_ref"),
                        resolve_secret=original_signing_secret,
                        owner_bundle_id=_entrypoint_bundle_id(entrypoint))
                except Exception:
                    # Exception text may contain a provider value. The SDK
                    # returns a finite 503 from the present closed binding.
                    request.state.oauth_original_exchange_factory = None
    return cfg


async def _delegated_oauth_config_from_entrypoint(entrypoint: Any, request: Any) -> Any:
    raw_cfg = await _bind_delegated_client_request_config(entrypoint, request)
    if request is not None:
        return oauth_delegated_config(request)
    state = SimpleNamespace(oauth_delegated_config=raw_cfg)
    return oauth_delegated_config(SimpleNamespace(state=state))


def _delegated_catalog_resolver(entrypoint: Any, redis: Any) -> Any:
    """Resolver over this bundle's registered catalog, or ``None`` when its
    storage root is unavailable — card writes then fail closed."""
    storage_root = entrypoint.bundle_storage_root()
    if storage_root is None:
        return None
    tenant, project = _runtime_tenant_project(entrypoint)
    connections = _connections_config(entrypoint)
    return DelegatedCatalogResolver(
        cache=DelegatedCatalogRuntimeCache(redis, tenant=tenant, project=project),
        store=BundleStorageDelegatedCatalogStore(storage_root),
        settings=DelegatedCacheSettings.from_connections(connections),
    )


def _delegated_catalog_store(entrypoint: Any) -> Any:
    """The catalog store a Card transaction reserves its active version in, or None (fail closed)."""
    storage_root = entrypoint.bundle_storage_root()
    return BundleStorageDelegatedCatalogStore(storage_root) if storage_root is not None else None


async def _repair_legacy_project_bindings(entrypoint: Any) -> dict[str, int]:
    """Legacy C under its project's one P, and My pointers, exactly as new Cards are bound."""
    from connection_hub.delegated_credentials.cards.locks import CARD_WRITER_ROLE, current_process_role
    from connection_hub.delegated_credentials.legacy_binding_repair import repair_legacy_project_bindings

    role = current_process_role()
    if role != CARD_WRITER_ROLE:
        # Cards are written only in chat-proc. chat-ingress loads this bundle for
        # request_authenticate; it must not repair (the Card lock would refuse it there anyway).
        LOGGER.info("[connection-hub] legacy project binding repair skipped in process role=%s", role or "unset")
        return {}
    storage_root = entrypoint.bundle_storage_root()
    if storage_root is None:
        return {}
    store = _guarded_card_store(storage_root, entrypoint=entrypoint, lifecycle_lock_scope=_lifecycle_lock_scope(entrypoint))
    host = await _automation_access_service(entrypoint, None)
    return await repair_legacy_project_bindings(host, store)


def _card_version_store(entrypoint: Any, persistence: Any) -> Any:
    """Piece 1's Card version store over this deployment's Card service and catalog.

    STAGE reads the active catalog under the Card locks, so the
    store is bound with the catalog store; None when either is missing.
    """
    from connection_hub.delegated_credentials.cards.card_version_port import ServiceCardVersionStore
    from connection_hub.delegated_credentials.cards.participant_card_version import CardVersionRefused

    card_service = getattr(persistence, "card_service", None)
    catalog_store = _delegated_catalog_store(entrypoint)
    if card_service is None or catalog_store is None:
        return None
    return ServiceCardVersionStore(card_service, refused=CardVersionRefused, catalog_store=catalog_store)


async def _delegated_card_persistence(entrypoint: Any, redis: Any) -> Any:
    """Durable card persistence, or ``None`` when bundle storage is
    unavailable — card operations then fail closed."""
    storage_root = entrypoint.bundle_storage_root()
    if storage_root is None:
        return None
    tenant, project = _runtime_tenant_project(entrypoint)
    credential_handles = None
    config = _delegated_authority_config(entrypoint)
    if config.uses_postgresql:
        durable = _durable_authority(entrypoint)
        await durable.ensure_ready()
        credential_handles = durable.card_handles
    return DurableCardPersistence(
        redis=redis,
        tenant=tenant,
        project=project,
        card_store=_guarded_card_store(storage_root, entrypoint=entrypoint,
                                       lifecycle_lock_scope=_lifecycle_lock_scope(entrypoint)),
        settings=DelegatedCacheSettings.from_connections(_connections_config(entrypoint)),
        mutation_lock=_card_mutation_lock(entrypoint),
        credential_handles=credential_handles,
        authority_backend=config.backend,
    )


async def _admission_replay_claims(entrypoint: Any) -> Any:
    config = _delegated_authority_config(entrypoint)
    if not config.uses_postgresql:
        return None
    durable = _durable_authority(entrypoint)
    await durable.ensure_ready()
    return durable.admission_replay


def _outside_limits(entrypoint: Any) -> OutsideLimits:
    """How much one person's outside services take of this server."""
    redis = getattr(entrypoint, "redis", None) or get_async_redis_client(get_settings().REDIS_URL)
    tenant, project = _runtime_tenant_project(entrypoint)
    return OutsideLimits(redis, f"connection-hub:{tenant}:{project}:outside", OutsideNumbers.read(_connections_config(entrypoint)))


def _lent_app_store(entrypoint: Any) -> PostgresLentApps:
    tenant, project = _runtime_tenant_project(entrypoint)
    return PostgresLentApps(pool=entrypoint.pg_pool, tenant=tenant, project=project,
                            application=_project_account_authority(entrypoint)[0] or "none")


def _lent_apps(entrypoint: Any) -> Optional[LentApps]:
    """Apps that people lend to their projects' members; None without the records of them."""
    if getattr(entrypoint, "pg_pool", None) is None:
        return None
    lender = _project_account_lender(entrypoint)

    async def role(project_ref: str, person: str, endpoint: str, *, member: bool) -> bool:
        service = (await _service_naming(entrypoint)).at(endpoint)
        return (await lender(project_ref, person, service=service, own_agents=member))["admin"]

    async def withdraw(member: str, connector: Any, credential: str) -> bool:
        return await KDCubeRemoteMCPTransport(
            own_hosts=own_hosts_of(_connections_config(entrypoint)), endpoint_policy=remote_mcp_endpoint_policy(project_servers.strict_connections(_connections_config(entrypoint))),
            secret_store=NothingKept()).revoke_credential(
                connector_id=connector.connector_id, endpoint=connector.endpoint, transport=connector.transport,
                credential=RemoteMCPCredential(mode=AUTH_OAUTH, value=credential), owner_subject=member,
                credential_ref=connector.credential_ref)

    return LentApps(store=_lent_app_store(entrypoint), role=role, withdraw=withdraw, address=address_for_others,
                    accounts=build_remote_mcp_connector_service(   # past ``LentSecrets``: what is really kept
                        storage_root=_storage_root_or_error(entrypoint), bundle_id=BUNDLE_ID, connections=_connections_config(entrypoint)))


def _sign_in_secrets(entrypoint: Any, returned_to: str = "") -> LentSecrets:
    """``returned_to``: the short address, when a sign-in just came back to it; an own app is kept together with it."""
    return LentSecrets(ReturnKept(KDCubeRemoteMCPSecretStore(bundle_id=BUNDLE_ID), returned_to),
                       lambda: _lent_apps(entrypoint), time.time)


async def _with_lent_app(entrypoint: Any, owner: str, endpoint: str, payload: Mapping[str, Any]) -> Dict[str, Any]:
    """The request with the app a project lends in place of the project's name. Only this server says which loan that is."""
    asked = dict(payload)
    asked.pop("return_address", None)   # only this server says it, from what is kept with the app
    if isinstance(asked.get("oauth_client"), Mapping):
        asked["oauth_client"] = {name: value for name, value in asked["oauth_client"].items() if name != "client_loan"}
    project_ref = asked.pop("app_of_project", None)
    if not project_ref:
        return asked
    apps = _lent_apps(entrypoint)
    if apps is None or not isinstance(project_ref, str) or _protected_lifecycle_actor(entrypoint) != owner \
            or not _browser_session(entrypoint):
        raise LentAppRefused("oauth_app_not_lent")   # nor for a Card: only a member in their own browser signs in with it
    asked["oauth_client"] = client = await apps.for_sign_in(member=owner, project_ref=project_ref, endpoint=endpoint)
    asked["oauth_client_mode"], asked["return_address"] = "provisioned", client.pop("return_address", "")
    if origins := client.pop("agreed_sign_in_origins"):   # the app's owner agreed to exactly these for this service
        asked["agreed_sign_in"] = {"gets_access": sign_in_origin(endpoint), "sign_in_origins": origins}
    return asked


def _remote_mcp_service(entrypoint: Any, returned_to: str = "") -> Any:
    service = build_remote_mcp_connector_service(
        storage_root=_storage_root_or_error(entrypoint),
        bundle_id=BUNDLE_ID,
        connections=_connections_config(entrypoint),
        secret_store=_sign_in_secrets(entrypoint, returned_to),
    )
    if changes := _connector_rights_changes(entrypoint):
        service.use_authority_changes(changes)
    return WithinLimits(says_when_an_access_did_not_end(service), lambda: _outside_limits(entrypoint),
        other_services=lambda owner: _remote_a2a_service(entrypoint).list(owner_subject=owner))


def _remote_mcp_oauth_service(entrypoint: Any, returned_to: str = "") -> Any:
    connections = _connections_config(entrypoint)
    return build_remote_mcp_oauth_service(
        storage_root=_storage_root_or_error(entrypoint),
        bundle_id=BUNDLE_ID,
        connections=connections,
        connector_service=_remote_mcp_service(entrypoint, returned_to),
        endpoint_policy=remote_mcp_endpoint_policy(connections),
        secret_store=_sign_in_secrets(entrypoint),
    )


def _remote_a2a_config(entrypoint: Any) -> Mapping[str, Any]:
    connections = _connections_config(entrypoint)
    value = connections.get("remote_a2a") if isinstance(connections, Mapping) else None
    return value if isinstance(value, Mapping) else {}


def _remote_a2a_endpoint_policy(config: Mapping[str, Any]) -> OutboundEndpointPolicy:
    outbound = config.get("outbound") if isinstance(config.get("outbound"), Mapping) else {}
    raw_hosts = outbound.get("allowed_hosts")
    hosts = (
        frozenset(str(item or "").strip().lower().rstrip(".") for item in raw_hosts if str(item or "").strip())
        if isinstance(raw_hosts, (list, tuple, set))
        else frozenset()
    )
    return OutboundEndpointPolicy(
        allow_http=_bool(outbound.get("allow_http"), False),
        allow_private_networks=_bool(outbound.get("allow_private_networks"), False),
        allowed_hosts=hosts,
    )


@asynccontextmanager
async def _remote_a2a_mutation_lock(**kwargs: Any):
    try:
        async with observed_file_lock_async(**kwargs) as metadata:
            yield metadata
    except ObservedFileLockTimeout as exc:
        raise RemoteA2AConnectorConflict("connector_mutation_lock_timeout") from exc


def _remote_a2a_service(entrypoint: Any) -> WithinA2ALimits:
    """User-owned outbound A2A connectors.

    The protocol client and its outbound policy are App Foundation's; the
    connector registry, credential custody and drift are Connection Hub's.
    A card whose endpoint is on another origin than the card URL is refused
    (``card_endpoint_cross_origin``) unless the deployment sets
    ``connections.remote_a2a.allow_cross_origin_endpoint``.
    """

    config = _remote_a2a_config(entrypoint)
    try:
        timeout = float(config.get("read_timeout_seconds") or 30.0)
        max_bytes = int(config.get("max_response_bytes") or 1024 * 1024)
    except (TypeError, ValueError):
        timeout, max_bytes = 30.0, 1024 * 1024
    service = RemoteA2AConnectorService(
        store=BundleStorageRemoteA2AConnectorStore(_storage_root_or_error(entrypoint)),
        secret_store=KDCubeRemoteMCPSecretStore(bundle_id=BUNDLE_ID),
        client=A2AClient(
            endpoint_policy=_remote_a2a_endpoint_policy(config),
            timeout_seconds=max(1.0, timeout),
            max_response_bytes=max(1024, max_bytes),
        ),
        mutation_lock=_remote_a2a_mutation_lock,
        allow_cross_origin_endpoint=_bool(config.get("allow_cross_origin_endpoint"), False),
    )
    return WithinA2ALimits(service, lambda: _outside_limits(entrypoint),
                           other_services=lambda owner: _remote_mcp_service(entrypoint).list(owner_subject=owner))


_REMOTE_MCP_OAUTH_CALLBACK_PATH = re.compile(r"(?:/[A-Za-z0-9_-]+)+")


def _remote_mcp_oauth_public_url(
    entrypoint: Any, request: Any, *, operation: str
) -> str:
    connections = _connections_config(entrypoint)
    remote = connections.get("remote_mcp") if isinstance(connections, Mapping) else {}
    remote = remote if isinstance(remote, Mapping) else {}
    oauth = remote.get("oauth") if isinstance(remote.get("oauth"), Mapping) else {}
    base = str(oauth.get("public_base_url") or "").strip().rstrip("/")
    if not base:
        base = _request_origin(request).rstrip("/")
    if not base:
        raise RemoteMCPOAuthFlowError("oauth_public_base_url_unavailable")
    tenant, project = _runtime_tenant_project(entrypoint)
    return (
        f"{base}/api/integrations/bundles/{tenant}/{project}/"
        f"{BUNDLE_ID}/public/{operation}"
    )


_REGISTRATION_REFUSED = frozenset({"oauth_dynamic_client_registration_failed", "oauth_dynamic_client_registration_invalid",
                                   "oauth_dynamic_client_registration_unavailable"})


async def _begin_remote_mcp_sign_in(entrypoint: Any, request: Any, **asked: Any) -> Dict[str, Any]:
    """Registers at the service; hands over the address of our own description only where that is refused or not offered.

    The other order would be the standard's. But a service that refuses a description says so in the person's browser,
    where nobody here hears it; a refused registration is heard at once, and the same press goes on.
    """
    service = _remote_mcp_oauth_service(entrypoint)
    try:
        return await service.start(client_metadata_url="", **asked)
    except RemoteMCPOAuthFlowError as exc:
        if exc.reason not in _REGISTRATION_REFUSED:
            raise
        refused = exc
    try:
        return await service.start(client_metadata_url=_remote_mcp_oauth_client_metadata_url(entrypoint, request), **asked)
    except RemoteMCPOAuthFlowError as exc:   # it reads no descriptions either: what counts is why it refused to register us
        raise refused if exc.reason in _REGISTRATION_REFUSED else exc from None


def _remote_mcp_oauth_client_metadata_url(entrypoint: Any, request: Any) -> str:
    return _remote_mcp_oauth_public_url(
        entrypoint,
        request,
        operation="remote_mcp_oauth_client_metadata",
    )


def _remote_mcp_oauth_callback_url(entrypoint: Any, request: Any) -> str:
    return _remote_mcp_oauth_public_url(
        entrypoint,
        request,
        operation="remote_mcp_oauth_callback",
    )


async def _own_app_callback_url(entrypoint: Any, request: Any, *, owner: str, connector_id: str) -> str:
    """The address a person gives a server for their own app there, or "" when this deployment names no public address.

    Exactly the one the sign-in with that app uses (``_remote_mcp_return_address``). It is written down at another server
    and stays there, so it is told only out of the settings, never as this one request came in.
    """
    remote = _connections_config(entrypoint).get("remote_mcp")
    oauth = remote.get("oauth") if isinstance(remote, Mapping) else None
    if not isinstance(oauth, Mapping) or not str(oauth.get("public_base_url") or "").strip():
        return ""
    try:
        return await _remote_mcp_return_address(entrypoint, request, owner=owner, connector_id=connector_id, payload={})
    except Exception as exc:  # noqa: BLE001 - the refusal itself stays; an address nobody is sure of isn't told
        LOGGER.warning("[connection-hub.remote_mcp] no return address to tell: %s", type(exc).__name__)
        return ""


async def _new_app_return(entrypoint: Any, request: Any) -> Dict[str, str]:
    """For a page that shows the address before a sign-in is asked for. It never puts one together itself."""
    try:
        return {"oauth_callback_url": await _remote_mcp_return_address(entrypoint, request, owner="", connector_id="", payload={})}
    except RemoteMCPOAuthFlowError:
        return {}


async def _describe_remote_mcp_sign_in(
    entrypoint: Any, request: Any, *, owner: str, endpoint: str,
) -> Dict[str, Any]:
    await _outside_limits(entrypoint).described(owner)
    callback = await _own_app_callback_url(entrypoint, request, owner=owner, connector_id="")
    if not callback:
        raise RemoteMCPOAuthFlowError("oauth_public_base_url_unavailable")
    details = await _remote_mcp_oauth_service(entrypoint).describe(endpoint=endpoint)
    return {"ok": True, "details": {**details, "oauth_callback_url": callback}}


def _known_app_return(entrypoint: Any, request: Any, about: Mapping[str, Any]) -> Dict[str, Any]:
    """What is told of an account, with the address its own app knows. Where nobody can say it, none is told."""
    told = {name: value for name, value in about.items() if name != "return_address"}
    if "return_address" in about:
        try:
            known = about["return_address"] if _remote_mcp_oauth_callback_path(entrypoint) else ""   # as the sign-in does it
            told["oauth_callback_url"] = known or _remote_mcp_oauth_callback_url(entrypoint, request)
        except RemoteMCPOAuthFlowError:
            pass
    return told


def _remote_mcp_oauth_callback_path(entrypoint: Any) -> str:
    """The deployment's own short path for the return of a sign-in, or "" without one.

    ``connections.remote_mcp.oauth.callback_path`` names it: a path of this
    server that a site serves for ``remote_mcp_oauth_callback``.
    """

    connections = _connections_config(entrypoint)
    remote = connections.get("remote_mcp") if isinstance(connections, Mapping) else {}
    oauth = remote.get("oauth") if isinstance(remote, Mapping) else {}
    return _short_return_path(oauth)


def _short_return_path(oauth: Any) -> str:
    path = str(oauth.get("callback_path") or "").strip() if isinstance(oauth, Mapping) else ""
    if path and not _REMOTE_MCP_OAUTH_CALLBACK_PATH.fullmatch(path):
        raise RemoteMCPOAuthFlowError("oauth_callback_url_invalid")
    return path


def _returned_by_path(request: Any, short: str) -> bool:
    path = str(getattr(getattr(request, "url", None), "path", "") or "").rstrip("/")
    return bool(short) and path.endswith(short)


def _remote_mcp_oauth_site_callback_url(entrypoint: Any, request: Any) -> str:
    path = _remote_mcp_oauth_callback_path(entrypoint)
    if not path:
        return ""
    full = _remote_mcp_oauth_callback_url(entrypoint, request)
    return full[: full.index("/api/integrations/bundles/")] + path


def _remote_mcp_returned_to_short_address(entrypoint: Any, request: Any) -> bool:
    """Whether the browser came back by the short path that is set.

    The site route keeps the end of the path. Every other path counts as the
    full address, so a return under another site's name does not match.
    """

    return _returned_by_path(request, _remote_mcp_oauth_callback_path(entrypoint))


async def _remote_mcp_return_address(
    entrypoint: Any, request: Any, *, owner: str, connector_id: str, payload: Mapping[str, Any]
) -> str:
    """Where this sign-in comes back to: the short address when one is set, but for an own app the one that app knows.

    A person registers their app at the outside server with the address they were shown, and only they can change it
    there. So it is kept with the app (``services.own_app_return``). One that is new gets the address of today; one from
    before the short address knows the full one. An app that is lent comes with its owner's address.
    """

    short, full = _remote_mcp_oauth_site_callback_url(entrypoint, request), _remote_mcp_oauth_callback_url(entrypoint, request)
    if not short:
        return full
    if "return_address" in payload:
        return str(payload["return_address"] or "") or full
    if str(payload.get("oauth_client_mode") or "").strip().lower() == "automatic" or not connector_id:
        return short
    credential = await _remote_mcp_service(entrypoint).resolve_credential(owner_subject=owner, connector_id=connector_id)
    try:
        kept = json.loads(credential.value)
    except (TypeError, ValueError):
        return full
    known = kept_return(kept)   # also when another app is typed in here: its person was shown this one address for it
    return short if known is None else known or full


def _invocation_policy_service(entrypoint: Any) -> Any:
    service = build_invocation_policy_service(
        storage_root=_storage_root_or_error(entrypoint)
    )
    # Recovery remains available for transaction-owned markers when new Card
    # transactions are disabled. The callback is lazy, so marker-free writes
    # never construct the transaction authority.
    async def settle(change: Any, owner_subject: str) -> bool:
        from connection_hub.delegated_credentials.cards.policy_marker_settlement import CardPolicyMarkerSettler

        try:
            if (change.change_id.endswith(":" + change.authority.key)
                    and recovery_transaction_ref(change) is None):
                # CardVersion PUBLISH has its own completion proof. Do not
                # require a legacy decision authority before trying it.
                store = _guarded_card_store(
                    _storage_root_or_error(entrypoint), entrypoint=entrypoint,
                    lifecycle_lock_scope=_lifecycle_lock_scope(entrypoint),
                )
                return await CardPolicyMarkerSettler(
                    card_store=store, coordinator=None, callers={},
                )(change, owner_subject)
            config = _delegated_authority_config(entrypoint)
            pg_pool = getattr(entrypoint, "pg_pool", None)
            if not config.uses_postgresql or pg_pool is None:
                raise CardTransactionsUnavailable("card_transactions_unavailable")
            redis = getattr(entrypoint, "redis", None) or get_async_redis_client(get_settings().REDIS_URL)
            persistence = await _delegated_card_persistence(entrypoint, redis)
            if persistence is None:
                raise CardTransactionsUnavailable("card_transactions_unavailable")
            built = await _card_participant_callers(entrypoint, persistence)
            decisions = await _card_decision_store(entrypoint, pg_pool)
            coordinator, _ = card_transaction_coordinator(
                persistence=persistence, decisions=decisions,
                grant_store=await _oauth_grant_store(entrypoint), policies=service,
                authorities=built.authorities, catalog_store=_delegated_catalog_store(entrypoint),
                accounts_for=lambda owner: _delegated_to_kdcube_store(entrypoint, owner),
                issuance_store=_durable_authority(entrypoint).oauth,
                credential_handles=_durable_authority(entrypoint).card_handles,
                resident_credentials=_resident_credential_provider(),
            )
            return await CardPolicyMarkerSettler(
                card_store=persistence.card_store, coordinator=coordinator, callers=built.callers,
            )(change, owner_subject)
        except InvocationPolicyConflict:
            raise
        except Exception as exc:
            raise InvocationPolicyConflict(
                "invocation_policy_earlier_change_undecided",
                transaction_ref=recovery_transaction_ref(change),
            ) from exc

    service.bind_transaction_settler(settle)
    return service


def _invocation_policy_failure(exc: Exception) -> Dict[str, Any]:
    if isinstance(exc, InvocationPolicyConflict):
        return invocation_policy_conflict_response(exc)
    if isinstance(exc, InvocationPolicyRecordError):
        return {"ok": False, "error": exc.reason, "status": 400}
    LOGGER.exception("[connection-hub.invocation_policy] operation failed")
    return {
        "ok": False,
        "error": "delegated_invocation_policy_unavailable",
        "status": 503,
        "retryable": True,
    }


async def _validated_request_approval(
    entrypoint: Any,
    *,
    access_service: Any,
    invocation_policy_service: Any,
    owner_subject: str,
    authority: InvocationAuthority,
    approval_ticket: str,
    client_id: str,
    access_id: str,
    resource: str,
    operation: str,
    invocation_id: str,
    request_digest: str,
    request_card_revision: int,
    request_authority_revision: str,
    approval_context: Mapping[str, str],
    invocation_mode: str,
    card: Mapping[str, Any],
) -> RequestApprovalTicket:
    """Verify the server-authored browser handoff before mutating authority."""

    try:
        unverified = peek_request_approval_ticket(approval_ticket)
    except RequestApprovalTicketError as exc:
        raise InvocationPolicyRecordError(exc.reason) from exc
    config = AdmissionConfig.from_connections(_connections_config(entrypoint))
    service = config.service(unverified.service_id)
    if (
        service is None
        or not service.allows_resource(resource)
        or not service.requires_request_permit(operation)
    ):
        raise InvocationPolicyRecordError("request_approval_service_invalid")
    service_secret = await _bundle_secret_value(
        entrypoint,
        secret_path=service.secret_ref,
        trace_scope=f"delegated_admission.service.{service.service_id}",
        warn_missing=True,
    )
    if len(service_secret.encode("utf-8")) < 32:
        raise RuntimeError("request_approval_secret_unavailable")
    try:
        ticket = verify_request_approval_ticket(
            approval_ticket,
            secret=service_secret,
        )
    except RequestApprovalTicketError as exc:
        raise InvocationPolicyRecordError(exc.reason) from exc

    expected = (
        client_id,
        access_id,
        resource,
        operation,
        invocation_id,
        request_digest,
    )
    actual = (
        ticket.client_id,
        ticket.access_id,
        ticket.resource,
        ticket.operation,
        ticket.invocation_id,
        ticket.request_digest,
    )
    if actual != expected:
        raise InvocationPolicyConflict("request_approval_identity_moved")
    if (
        request_card_revision != ticket.card_revision
        or request_authority_revision != ticket.authority_revision
        or dict(sorted(approval_context.items()))
        != dict(ticket.approval_context)
    ):
        raise InvocationPolicyConflict("request_approval_display_moved")
    now = int(time.time())
    if (
        ticket.issued_at > now + config.max_clock_skew_seconds
        or ticket.expires_at - ticket.issued_at
        > service.request_permit_ttl_seconds
    ):
        raise InvocationPolicyRecordError("request_approval_lifetime_invalid")

    existing_change = await invocation_policy_service.get_policy_change(
        owner_subject=owner_subject,
        authority=authority,
    )
    committed_replay = bool(
        existing_change is not None
        and existing_change.state == POLICY_CHANGE_COMMITTED
        and existing_change.change_id == invocation_id
        and existing_change.mode == invocation_mode
    )
    if committed_replay:
        return ticket

    current_card_revision = int(card.get("card_revision") or 0)
    current_authority_revision = await access_service.active_catalog_version()
    if (
        current_card_revision != ticket.card_revision
        or current_authority_revision != ticket.authority_revision
    ):
        raise InvocationPolicyConflict("request_approval_authority_moved")
    return ticket


def _expected_invocation_policy_revision(payload: Mapping[str, Any]) -> int | None:
    if "expected_revision" not in payload:
        return None
    try:
        revision = int(payload.get("expected_revision"))
    except (TypeError, ValueError) as exc:
        raise InvocationPolicyRecordError("expected_revision_invalid") from exc
    if revision < 0:
        raise InvocationPolicyRecordError("expected_revision_invalid")
    return revision


def _audit_request_id(request: Any) -> str:
    """Host request identity for mutation evidence, never a payload claim."""

    state = getattr(request, "state", None) if request is not None else None
    for source in (state, request):
        for key in ("request_id", "trace_id", "invocation_id"):
            value = str(getattr(source, key, "") or "").strip()
            if value:
                return value
    scope = getattr(request, "scope", None) if request is not None else None
    if isinstance(scope, Mapping):
        for key in ("request_id", "trace_id", "invocation_id"):
            value = str(scope.get(key) or "").strip()
            if value:
                return value
    return f"connection-hub-{uuid.uuid4().hex}"


def _validate_secret_invocation_mode(*, resource: str, mode: str) -> None:
    """Standing wildcard secret authority is reusable by definition."""

    if not str(resource or "").startswith(SECRET_RESOURCE_PREFIX):
        return
    try:
        selected = SecretResource.parse(resource)
    except SecretResourceError as exc:
        raise InvocationPolicyRecordError(exc.args[0]) from exc
    if selected.broad and mode == POLICY_ONCE:
        raise InvocationPolicyRecordError(
            "broad_secret_selector_requires_always"
        )


async def _remote_mcp_resource_overlay(
    entrypoint: Any, owner_subject: str
) -> tuple[Any, ...]:
    connectors = await _remote_mcp_service(entrypoint).list(
        owner_subject=owner_subject
    )
    return remote_mcp_resource_rows(connectors)


async def _remote_a2a_resource_overlay(entrypoint: Any, owner_subject: str) -> tuple[Any, ...]:
    connectors = await _remote_a2a_service(entrypoint).list(owner_subject=owner_subject)
    return remote_a2a_resource_rows(connectors)


async def _owner_connector_overlay(entrypoint: Any, owner_subject: str) -> tuple[Any, ...]:
    """The owner's remote MCP and remote A2A connectors as catalog rows."""

    return (
        *await _remote_mcp_resource_overlay(entrypoint, owner_subject),
        *await _remote_a2a_resource_overlay(entrypoint, owner_subject),
    )


def _remote_a2a_failure(exc: Exception) -> Dict[str, Any]:
    if isinstance(exc, LimitReached):
        return _outside_limit_failure(exc)
    if isinstance(exc, RemoteA2AConnectorConflict):
        return {"ok": False, "error": exc.reason, "status": 409, "current_revision": exc.current_revision}
    if isinstance(exc, RemoteA2AConnectorNotFound):
        return {"ok": False, "error": exc.reason, "status": 404}
    if isinstance(exc, A2AClientError):
        # A fixed App Foundation code; never the outside agent's text.
        return {"ok": False, "error": exc.code, "status": 400}
    if isinstance(exc, (OutboundEndpointDenied, RemoteA2ARecordError, RemoteMCPRecordError)):
        return {"ok": False, "error": exc.reason, "status": 400}
    LOGGER.exception("[connection-hub.remote_a2a] operation failed")
    return {"ok": False, "error": "remote_a2a_connector_unavailable", "status": 503, "retryable": True}


def _kind_and_place(exc: Exception) -> str:
    """What a log may say of an error that can carry what a person typed: never its text."""
    at = traceback.extract_tb(exc.__traceback__)[-1:]
    return " at ".join([type(exc).__name__, *(f"{pathlib.PurePath(one.filename).name}:{one.lineno}" for one in at)])


def _outside_limit_failure(exc: LimitReached) -> Dict[str, Any]:
    return {"ok": False, "error": exc.reason, "message": exc.message, "status": 429,
            **({"retry_after": exc.retry_after} if exc.retry_after else {}), **({"limit": exc.limit} if exc.limit else {})}


def _remote_mcp_failure(exc: Exception) -> Dict[str, Any]:
    if isinstance(exc, LimitReached):
        return _outside_limit_failure(exc)
    if isinstance(exc, LentAppRefused) and exc.reason == APP_UNKNOWN:
        return {"ok": False, "error": exc.reason, "status": 503, "retryable": True}
    if isinstance(exc, RemoteMCPConnectorConflict):
        return {
            "ok": False,
            "error": exc.reason,
            "status": 409,
            "current_revision": exc.current_revision,
        }
    if isinstance(exc, RemoteMCPConnectorNotFound):
        return {"ok": False, "error": exc.reason, "status": 404}
    if isinstance(
        exc,
        (
            RemoteMCPEndpointDenied,
            RemoteMCPOAuthFlowError,
            RemoteMCPOAuthStateError,
            RemoteMCPRecordError,
        ),
    ):
        refused: Dict[str, Any] = {"ok": False, "error": exc.reason, "status": 400}
        # A refusal a person can act on brings its sentence and what it is about.
        if getattr(exc, "message", ""):
            refused["message"] = str(exc.message)
        if getattr(exc, "details", None):
            refused["details"] = dict(exc.details)
        return refused
    if refused_there(exc):   # the server itself, to what it was shown: a mistyped key isn't a server that is away
        return {"ok": False, "error": "remote_mcp_credential_refused", "status": 400}
    # an error of the web library tells the address it called, and that can hold a person's key
    LOGGER.error("[connection-hub.remote_mcp] operation failed: %s", _kind_and_place(exc))
    return {
        "ok": False,
        "error": "remote_mcp_connector_unavailable",
        "status": 503,
        "retryable": True,
    }


def _expected_remote_mcp_revision(payload: Mapping[str, Any]) -> int:
    try:
        revision = int(payload.get("expected_revision") or 0)
    except (TypeError, ValueError) as exc:
        raise RemoteMCPRecordError("expected_revision_invalid") from exc
    if revision < 1:
        raise RemoteMCPRecordError("expected_revision_invalid")
    return revision


async def _project_authorization_port(entrypoint: Any) -> Any | None:
    """Resolve an explicit host port or the descriptor-bound provider port."""

    try:
        port = getattr(entrypoint, "project_authorization_port", None)
        if port is None:
            factory = getattr(entrypoint, "project_authorization_port_factory", None)
            if callable(factory):
                port = factory()
        if inspect.isawaitable(port):
            port = await port
        return port if port is not None else descriptor_project_authorization_port(entrypoint)
    except Exception:  # noqa: BLE001 - the host policy adapter is optional
        LOGGER.exception(
            "[connection-hub.project-person-control] "
            "project authorization port construction failed"
        )
        return None


async def _project_invitation_binding_resolver(entrypoint: Any) -> Any | None:
    """Resolve an explicit host resolver or the descriptor-bound provider."""

    try:
        resolver = getattr(entrypoint, "project_invitation_binding_resolver", None)
        if resolver is None:
            factory = getattr(
                entrypoint,
                "project_invitation_binding_resolver_factory",
                None,
            )
            if callable(factory):
                resolver = factory()
        if inspect.isawaitable(resolver):
            resolver = await resolver
        return (
            resolver
            if resolver is not None
            else descriptor_project_invitation_binding_resolver(entrypoint)
        )
    except Exception:  # noqa: BLE001 - the provider adapter is optional
        LOGGER.exception(
            "[connection-hub.project-invitation-control] "
            "invitation binding resolver construction failed"
        )
        return None


async def _automation_access_service_for(
    entrypoint: Any,
    config: Any,
    *,
    with_policies: bool = True,
) -> AutomationAccessService:
    """Build the service against an already-resolved delegated-client config.

    The config is the request's authorization input, so it is frozen by the
    caller rather than re-read here: bundle props are runtime-mutable, and a
    later rebuild could otherwise act under a config the handler never
    validated.

    ``with_policies=False`` is for a caller that only reads which card this is:
    a card's invocation policies are one stored file per operation, and a
    service that knows them reads all of them with every card.
    """
    tenant, project = _runtime_tenant_project(entrypoint)
    redis = getattr(entrypoint, "redis", None) or get_async_redis_client(get_settings().REDIS_URL)
    from kdcube_ai_app.apps.chat.sdk.infra.bundle_operations import call_bundle_operation

    async def issuer_secret(reference: str) -> str:
        return await _bundle_secret_value(entrypoint, secret_path=reference,
                                          trace_scope="issuer-authority", warn_missing=False)

    connections = copy.deepcopy(_connections_config(entrypoint))
    issuers = issuer_registry_from_connections(
        connections=connections, resolve_secret=issuer_secret,
        caller=call_bundle_operation,
    )
    issuer_reads = issuer_read_registry_from_connections(
        connections=connections, resolve_secret=issuer_secret, caller=call_bundle_operation,
    )
    issuer_snapshots = issuer_snapshot_registry_from_connections(
        connections=connections, resolve_secret=issuer_secret, caller=call_bundle_operation,
    )
    grant_store = await _oauth_grant_store(entrypoint)
    card_persistence = await _delegated_card_persistence(entrypoint, redis)
    service = AutomationAccessService(
        redis=redis,
        tenant=tenant,
        project=project,
        grant_store=grant_store,
        authority_backend=_delegated_authority_config(entrypoint).backend,
        config=config,
        catalog_resolver=_delegated_catalog_resolver(entrypoint, redis),
        card_persistence=card_persistence,
        resource_overlay_provider=lambda owner_subject: _owner_connector_overlay(
            entrypoint, owner_subject
        ),
        invocation_policy_service=_invocation_policy_service(entrypoint) if with_policies else None,
        project_resource_families=_project_resource_families(connections),
        # Dormant until the deployment sets it (no proof is issued, and an
        # addition only the owner can prove is refused card_grantor_inventory_unavailable).
        grantor_authority_secret=await _bundle_secret_value(
            entrypoint, secret_path="connections.delegated_credentials.grantor_authority_secret",
            trace_scope="delegated_credentials.grantor_authority", warn_missing=False),
        server_tools_provider=_own_server_says,   # rows that leave their tools to the server; asked when a Card is shown or saved
        # Issue the saver's proof for a managed Control's Save too; on only when set to true.
        control_saver_proof=_control_saver_proof(connections),
    )
    service.bind_issuer_registry(issuers, actor_subject=_platform_user_id(entrypoint))
    actor, classification, read_tenant, read_project = _protected_lifecycle_read_context(entrypoint)
    service.bind_issuer_read_registry(issuer_reads, actor_subject=actor, actor_classification=classification,
                                     tenant=read_tenant, project=read_project)
    service.bind_project_authorization_port(
        await _project_authorization_port(entrypoint)
    )
    service.bind_project_invitation_binding_resolver(
        await _project_invitation_binding_resolver(entrypoint)
    )
    pool = getattr(entrypoint, "pg_pool", None)
    if card_succession_store is not None and pool is not None and hasattr(service, "bind_card_succession"):
        service.bind_card_succession(claims=card_succession_store(entrypoint, tenant, project),
                                     consents=launch_consent_store(entrypoint, tenant, project))
    actor, classification, snapshot_tenant, snapshot_project = _protected_lifecycle_read_context(entrypoint)
    service.bind_issuer_snapshot_registry(issuer_snapshots, actor_subject=actor,
        actor_classification=classification, tenant=snapshot_tenant, project=snapshot_project)
    if card_transactions_enabled(connections):
        await _bind_card_transactions(entrypoint, service, persistence=card_persistence, grant_store=grant_store)
    # The Hub checks a conversation's owner and a turn's liveness in KDCube's records.
    pg_pool = getattr(entrypoint, "pg_pool", None)
    if pg_pool is not None:
        from kdcube_ai_app.apps.chat.sdk.context.vector.conv_index import ConvIndex
        from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.conversation_registry import (
            KDCubeConversationRegistry,
        )

        service.bind_conversation_registry(KDCubeConversationRegistry(
            conv_index=ConvIndex(pool=pg_pool), redis=redis, tenant=tenant, project=project))
    return service


async def _card_decision_store(entrypoint: Any, pg_pool: Any) -> Any:
    """The entrypoint's one Hub decision store; concurrent first callers wait for one creation."""
    decisions = getattr(entrypoint, "_card_decision_store", None)
    if decisions is None:
        lock = entrypoint.__dict__.setdefault("_card_decision_store_lock", asyncio.Lock())
        async with lock:
            decisions = getattr(entrypoint, "_card_decision_store", None)
            if decisions is None:
                tenant, project = _runtime_tenant_project(entrypoint)
                decisions = await postgres_decision_store(pg_pool, tenant=tenant, project=project)
                entrypoint._card_decision_store = decisions
    return decisions


async def _bind_card_transactions(entrypoint: Any, service: Any, *, persistence: Any, grant_store: Any) -> None:
    """Hub-initiated Card writes through the ONE protocol, only when enabled.

    Enabled without the PostgreSQL authority it refuses (fail closed); it
    never falls back to a direct Card write.
    """
    config = _delegated_authority_config(entrypoint)
    pg_pool = getattr(entrypoint, "pg_pool", None)
    if not config.uses_postgresql or pg_pool is None:
        raise CardTransactionsUnavailable("card_transactions_unavailable")
    decisions = await _card_decision_store(entrypoint, pg_pool)
    # A project's Control Card in a scope a configured caller plans is
    # written only through that caller's transaction (its plan_scope_prefix).
    # From the descriptors alone, so a caller whose secrets are incomplete
    # still protects its P (it fails closed rather than open).
    managed_scopes = [descriptor.plan_scope_prefix
                      for descriptor in participant_caller_descriptors(_connections_config(entrypoint)).values()]
    authority = _durable_authority(entrypoint)
    credential_handles = getattr(authority, "card_handles", None)
    bind_card_transactions(service, persistence=persistence, decisions=decisions, grant_store=grant_store,
                           policies=_invocation_policy_service(entrypoint),
                           authorities=(await _card_participant_callers(entrypoint, persistence)).authorities,
                           catalog_store=_delegated_catalog_store(entrypoint),
                           accounts_for=lambda owner: _delegated_to_kdcube_store(entrypoint, owner),
                           managed_control_scopes=managed_scopes,
                           # An original code exchange plans and activates its credentials in this
                           # authority; without it begin_oauth_issuance refuses card_transactions_unavailable.
                           issuance_store=authority.oauth,
                           credential_handles=credential_handles,
                           resident_credentials=(_resident_credential_provider()
                                                 if credential_handles is not None else None))
    # A managed Card edit is forwarded to the host that plans its scope,
    # signed with that caller's authority request signer. A caller whose
    # signer secret is unavailable gets no forwarder: its edits stay refused.
    service.bind_managed_card_edit(await _managed_card_edit_forwarders(entrypoint))


def _resident_credential_provider() -> Any:
    """The same inactive-original adapter for request and fresh recovery composition."""
    from kdcube_ai_app.auth.bundle import get_bundle_session_authority
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.cards.resident_issuance import ResidentCredentialProvider

    return ResidentCredentialProvider(authority_factory=get_bundle_session_authority)


async def _managed_card_edit_forwarders(entrypoint: Any) -> dict[str, Any]:
    from connection_hub.delegated_credentials.managed_card_edit_forward import PeerManagedCardEdit
    from kdcube_ai_app.apps.chat.sdk.infra.bundle_operations import call_bundle_operation

    async def call(**kwargs: Any) -> Any:
        # The host authenticates the forward by the Hub's proof, as a public operation.
        return await call_bundle_operation(route="public", **kwargs)

    forwarders: dict[str, Any] = {}
    for descriptor in participant_caller_descriptors(_connections_config(entrypoint)).values():
        if not descriptor.plan_scope_prefix:
            continue
        try:
            secret = str(await _bundle_secret_value(entrypoint, secret_path=descriptor.authority_request_secret_ref,
                                                    trace_scope="managed-card-edit", warn_missing=False) or "")
        except Exception:  # noqa: BLE001 - a secret store failure leaves this scope refused
            secret = ""
        if len(secret.encode("utf-8")) < 32:
            continue
        forwarders[descriptor.plan_scope_prefix] = PeerManagedCardEdit(
            call=call, bundle_id=descriptor.binding.bundle_id,
            signer_id=descriptor.authority_request_signer_id, secret=secret)
    return forwarders


async def _card_participant_callers(entrypoint: Any, persistence: Any) -> Any:
    """Each configured application allowed to drive the Hub's Card participant.

    From connections.card_transactions.callers only (bundle props); secrets by
    reference. The same authorities bind every Card store decision port, so a
    Card another application staged reads its decision from that authority.
    """
    from kdcube_ai_app.apps.chat.sdk.infra.bundle_operations import call_bundle_operation

    async def resolve(reference: str) -> str:
        request_counters.count("secret_resolve")  # Actual resolves, for a measurement
        return await _bundle_secret_value(entrypoint, secret_path=reference,
                                          trace_scope="card-transaction-participant", warn_missing=False)

    async def call(**kwargs: Any) -> Any:
        # A peer's transaction authority is a public operation it authenticates by proof.
        return await call_bundle_operation(route="public", **kwargs)

    request_counters.count("participant_callers_build")
    return await build_participant_callers(
        _connections_config(entrypoint), resolve_secret=resolve, call=call,
        card_store=getattr(persistence, "card_store", None), card_service=getattr(persistence, "card_service", None))


async def _candidate_attestation_secret(entrypoint: Any) -> str:
    config = _connections_config(entrypoint)
    options = config.get("card_transactions")
    if (not card_transactions_enabled(config) or not isinstance(options, Mapping)
            or options.get("candidate_registration_enabled") is not True):
        return ""
    reference = options.get("candidate_registration_attestation_secret_ref")
    if type(reference) is not str or not reference.strip():
        return ""
    if any(reference in (descriptor.request_secret_ref, descriptor.receipt_secret_ref,
                         descriptor.authority_secret_ref, descriptor.authority_request_secret_ref)
           for descriptor in participant_caller_descriptors(config).values()):
        return ""
    try:
        secret = await _bundle_secret_value(entrypoint, secret_path=reference,
                                            trace_scope="candidate-set-attestation", warn_missing=False)
    except Exception:
        return ""
    return secret if type(secret) is str and len(secret.encode("utf-8")) >= 32 else ""


async def _project_authorization_service(entrypoint: Any) -> AutomationAccessService:
    """The service the project authorize operations read through, without the request-wide composition.

    A decision reads only the person's Cards (Card persistence) and the ACTIVE catalog. The OAuth hosting,
    issuer registries and Card-transaction binding that ``_automation_access_service`` builds are for writes
    and OAuth; building them for every board view cost about 110 ms at the median (live, 2026-10-15). Every
    decision is still read live, so nothing here can serve a stale Card.
    """
    tenant, project = _runtime_tenant_project(entrypoint)
    redis = getattr(entrypoint, "redis", None) or get_async_redis_client(get_settings().REDIS_URL)
    return AutomationAccessService(
        redis=redis,
        tenant=tenant,
        project=project,
        grant_store=await _oauth_grant_store(entrypoint),
        authority_backend=_delegated_authority_config(entrypoint).backend,
        config=await _delegated_oauth_config_from_entrypoint(entrypoint, None),
        catalog_resolver=_delegated_catalog_resolver(entrypoint, redis),
        card_persistence=await _delegated_card_persistence(entrypoint, redis),
        project_resource_families=_project_resource_families(_connections_config(entrypoint)),
    )


_AUTHORIZE_OUTCOME = re.compile(r"[a-z][a-z0-9_]{0,79}")


async def _timed_project_authorize(entrypoint: Any, operations: int,
                                   decide: Callable[[AutomationAccessService], Awaitable[Dict[str, Any]]]) -> Dict[str, Any]:
    """One project authorize exchange, logged as its build and decide times. Fixed codes only."""
    started = time.monotonic()
    service = await _project_authorization_service(entrypoint)
    built = time.monotonic()
    outcome = "error"
    try:
        answer = await decide(service)
        error = str(answer.get("error") or "") if isinstance(answer, Mapping) else ""
        outcome = "ok" if not error else (error if _AUTHORIZE_OUTCOME.fullmatch(error) else "refused")
        return answer
    finally:
        ended = time.monotonic()
        LOGGER.info("[connection-hub.project-authorize] operations=%d build_ms=%.1f decide_ms=%.1f outcome=%s",
                    operations, (built - started) * 1000.0, (ended - built) * 1000.0, outcome)


async def _automation_access_service(
    entrypoint: Any,
    request: Any,
) -> AutomationAccessService:
    if request is not None:
        await _bind_delegated_client_request_config(entrypoint, request)
        factory = getattr(request.state, "automation_access_factory", None)
        if callable(factory):
            return factory()
    return await _automation_access_service_for(
        entrypoint,
        await _delegated_oauth_config_from_entrypoint(entrypoint, request),
    )


def _project_accounts_config(entrypoint: Any) -> Any:
    return project_accounts.ProjectAccountsConfig.read(_connections_config(entrypoint))


def _other_mailbox_enabled(entrypoint: Any) -> bool:
    config = _project_accounts_config(entrypoint)
    return config.enabled and config.mail_enabled


def _project_account_authority(entrypoint: Any) -> tuple[str, str]:
    """The application whose projects these are, and where the secret shared with it stands."""
    try:
        return credential_release_authority(entrypoint)
    except AuthorityConfigError as exc:   # nothing is lent through a configuration that can't be read
        LOGGER.warning("[connection-hub.project-accounts] no application: %s", exc.reason)
        return "", ""


def _project_account_stores(entrypoint: Any) -> tuple[Any, Any, Any]:
    """The records, the questions and the trace of the configured application."""
    tenant, project = _runtime_tenant_project(entrypoint)
    place = {"pool": entrypoint.pg_pool, "tenant": tenant, "project": project}
    application = _project_account_authority(entrypoint)[0] or "none"
    return (project_accounts.PostgresProjectAccountLoans(application=application, **place),
            project_accounts.PostgresProjectAccountQuestions(application=application, **place),
            project_accounts.PostgresProjectAccountTrace(**place))


def _server_traffic_receipts(entrypoint: Any) -> Any:
    tenant, project = _runtime_tenant_project(entrypoint)
    return server_traffic.PostgresReceipts(pool=entrypoint.pg_pool, tenant=tenant, project=project,
                                           application=_project_account_authority(entrypoint)[0] or "none")


def _project_account_switch(entrypoint: Any) -> Any:
    tenant, project = _runtime_tenant_project(entrypoint)
    return project_accounts.PostgresProjectAccountSwitch(pool=entrypoint.pg_pool, tenant=tenant, project=project)


def _service_names(entrypoint: Any) -> Any:
    tenant, project = _runtime_tenant_project(entrypoint)
    return remote_mcp_names.PostgresServiceNames(
        pool=entrypoint.pg_pool, tenant=tenant, project=project,
        secret=lambda: _delegated_to_kdcube_oauth_state_secret(entrypoint))


async def _names_of_services(entrypoint: Any, owner: str) -> Dict[str, str]:
    """A person's own names for services. Without them the list stays whole: each connection has its own name."""
    if getattr(entrypoint, "pg_pool", None) is None:
        return {}
    try:
        return await _service_names(entrypoint).of(owner)
    except Exception as exc:  # noqa: BLE001 - its kind only
        LOGGER.warning("[connection-hub.remote-mcp] names of services can't be read: %s", type(exc).__name__)
        return {}


async def _new_connection_named(entrypoint: Any, owner: str, payload: Mapping[str, Any]) -> tuple[str, Optional[str]]:
    """The names of a connection to add, its own and its service's, before anybody is asked to sign in or a key is kept.

    The service's is None where it keeps the name it has, because the person has a connection to it already. A name left
    by a sign-in that was given up doesn't count.
    """
    label = remote_mcp_names.checked_name(payload.get("label"))
    service = remote_mcp_names.checked_name(payload["service_label"]) if payload.get("service_label") else ""
    endpoint = str(payload.get("endpoint") or "")
    connectors = await _remote_mcp_service(entrypoint).list(owner_subject=owner)
    remote_mcp_names.refuse_taken(connectors, endpoint=endpoint, label=label)
    if any(remote_mcp_names.address_of(one.endpoint) == remote_mcp_names.address_of(endpoint) for one in connectors):
        named = (await _names_of_services(entrypoint, owner)).get(remote_mcp_names.address_of(endpoint))
        return label, None if named else service
    return label, service


async def _keep_service_name(entrypoint: Any, owner: str, endpoint: str, name: Optional[str]) -> None:
    """None leaves the name as it is; an empty one takes it away."""
    if name is None or getattr(entrypoint, "pg_pool", None) is None:
        return
    if name:
        await _service_names(entrypoint).keep(owner=owner, endpoint=endpoint, name=name)
    else:
        await _service_names(entrypoint).forget(owner=owner, endpoint=endpoint)


async def _keep_new_service_name(entrypoint: Any, owner: str, endpoint: str, name: Optional[str]) -> None:
    """Beside a connection that is made already: without its service's name it stands under its own, and stays connected."""
    try:
        await _keep_service_name(entrypoint, owner, endpoint, name)
    except Exception as exc:  # noqa: BLE001 - its kind only
        LOGGER.warning("[connection-hub.remote-mcp] a service's name was not kept: %s", type(exc).__name__)


async def _forget_service_name(entrypoint: Any, owner: str, removed: Any) -> None:
    """With the last connection to a service its name goes. A failure leaves a word nobody sees, so the removal stands."""
    if getattr(entrypoint, "pg_pool", None) is None:
        return
    try:
        address = remote_mcp_names.address_of(removed.endpoint)
        if all(remote_mcp_names.address_of(one.endpoint) != address
               for one in await _remote_mcp_service(entrypoint).list(owner_subject=owner)):
            await _service_names(entrypoint).forget(owner=owner, endpoint=removed.endpoint)
    except Exception as exc:  # noqa: BLE001 - its kind only
        LOGGER.warning("[connection-hub.remote-mcp] a service's name was not removed: %s", type(exc).__name__)


async def _project_account_secret(entrypoint: Any) -> str:
    _, secret_ref = _project_account_authority(entrypoint)
    if not secret_ref:
        return ""
    return str(await _bundle_secret_value(entrypoint, secret_path=secret_ref,
                                          trace_scope="project_membership.peer_proof", warn_missing=True) or "")


def _project_account_lender(entrypoint: Any) -> Any:
    tenant, project = _runtime_tenant_project(entrypoint)
    application, _ = _project_account_authority(entrypoint)
    return project_accounts.LenderQuestion(application=application, secret=lambda: _project_account_secret(entrypoint),
                                           tenant=tenant, project=project)


def _project_accounts_for_people(entrypoint: Any) -> Any:
    loans, questions, trace = _project_account_stores(entrypoint)
    lender = _project_account_lender(entrypoint)
    config = _project_accounts_config(entrypoint)
    return project_accounts.ProjectAccounts(
        loans=loans, questions=questions, trace=trace, lender=lender, tell=lender.tell,
        accounts_of=lambda subject: _delegated_to_kdcube_store(entrypoint, subject),
        claim_of=project_accounts.claims_by_right(_connections_config(entrypoint)),
        offered=config.rights, counts_for=config.counts_for, standing=lender.standing, changed=lender.changed,
        own_agents_rights=config.own_agents_rights)


def _agent_composition(entrypoint: Any) -> Any:
    """An agent's Card with its Control as they are now, by the ids a call shows."""
    from connection_hub.delegated_credentials.live_grant import resolve_live_grant_composition

    tenant, project = _runtime_tenant_project(entrypoint)
    connections, config = _connections_config(entrypoint), _project_accounts_config(entrypoint)

    async def composition(access_id: str, client_id: str) -> Any:
        redis = getattr(entrypoint, "redis", None) or get_async_redis_client(get_settings().REDIS_URL)
        return await resolve_live_grant_composition(
            redis, tenant=tenant, project=project, access_id=access_id, expected_client_id=client_id,
            project_families=_project_resource_families(connections))

    return composition


def _project_account_door(entrypoint: Any) -> Any:
    from connection_hub.invocation_policy.models import POLICY_ONCE

    loans, _questions, trace = _project_account_stores(entrypoint)
    connections, config = _connections_config(entrypoint), _project_accounts_config(entrypoint)

    async def asks_each_time(found: Any, right: str) -> bool:
        places = {resource for resource, grants in found.control_card.resource_grants.items() if right in grants}
        policies = _invocation_policy_service(entrypoint)
        for card in (found.caller_card, found.control_card):
            for policy in await policies.list_for_card(owner_subject=card.grantor_subject, access_id=card.access_id):
                if policy.mode == POLICY_ONCE and policy.authority.resource in places:
                    return True
        return False

    async def account(subject: str, _provider_id: str, account_id: str) -> Any:
        return await _delegated_to_kdcube_store(entrypoint, subject).get_account(account_id)

    return project_accounts.ProjectAccountDoor(
        loans=loans, trace=trace, composition=_agent_composition(entrypoint), account=account, asks_each_time=asks_each_time,
        chosen=lambda card: _project_account_choice(entrypoint, card),
        lender_role=project_accounts.lender_role(_project_account_lender(entrypoint)),
        claim_of=project_accounts.claims_by_right(connections), offered=config.rights, counts_for=config.counts_for,
        own_agents_rights=config.own_agents_rights, settled=_old_yeses(entrypoint).settled)


async def _project_account_choice(entrypoint: Any, card: Any) -> Any:
    return await _project_account_switch(entrypoint).chosen(card)


async def _keep_project_account_no(entrypoint: Any, request: Any, owner: str, access_id: str, user_code: str) -> None:
    """Before the agent that signs in with ``user_code`` takes over from the one of this Card: its owner's no goes over.

    Whoever never said no to one of their agents has nothing to carry, so nothing more is read for them.
    """
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth.http.device import (
        get_device_grant_store,
    )

    switch = _project_account_switch(entrypoint)
    if not await switch.said_no(owner=owner):
        return
    found = await get_device_grant_store(request).read_user_code(user_code, attempt_key=f"board-launch:{owner}")
    if found.status == "not_found":
        return   # decided already, by the call that this one repeats, or never asked: the approval says which
    client_id = str((found.request or {}).get("client_id") or "")
    if found.status != "found" or not client_id:
        raise RuntimeError("agent_sign_in_unreadable")
    service = await _automation_access_service(entrypoint, request)
    held = await service.held_card(grantor_subject=owner, access_id=access_id)
    await switch.keep_no(
        owner=owner, earlier=held.card if held is not None else None, client_id=client_id)


async def _keep_project_account_limit(entrypoint: Any, service: Any, user: Mapping[str, Any], access_id: str,
                                      grants: Any) -> None:
    """Before a Card is saved without the last right it had at a service of the project: its agent is switched off."""
    from connection_hub.delegated_credentials.cards.model import authority_is_credentialless

    if (getattr(entrypoint, "pg_pool", None) is None or not isinstance(grants, Mapping)
            or not _project_accounts_config(entrypoint).enabled):
        return
    owner = str(user.get("user_id") or "").strip()
    held = await service.held_card(grantor_subject=owner, access_id=access_id)
    if held is None or not project_of(held.card) or authority_is_credentialless(held.card):
        return   # such an account opens for no Card without a project, and for no Control: nothing to keep
    if await _project_account_door(entrypoint).loses_a_service(
            access_id=access_id, client_id=held.card.client_id, grants=grants):
        await _project_account_switch(entrypoint).choose(owner=owner, client_id=held.card.client_id, on=False)


def _project_account_tools(entrypoint: Any) -> Any:
    """What an agent finds in its list of tools for the accounts its project may use; None while this is off."""
    config = _project_accounts_config(entrypoint)
    if (getattr(entrypoint, "pg_pool", None) is None or not config.enabled
            or not (config.read_documents or config.mail_enabled)):
        return None
    door, connections = _project_account_door(entrypoint), _connections_config(entrypoint)

    def client_of(subject: str) -> Any:
        return DelegatedToKdcubeClient.from_entrypoint(
            entrypoint, user_id=subject, store=_delegated_to_kdcube_store(entrypoint, subject))

    tools = []
    if config.read_documents:
        tools.append(GoogleDocumentTool(door=door, client_of=client_of,
                                        claim_of=project_accounts.claims_by_right(connections)))
    if config.mail_enabled:
        delegated = connections.get("delegated_to_kdcube") or {}
        icloud = (delegated.get("providers") or {}).get("icloud_mail") or {}
        settings = icloud.get("settings") or {}
        references = MailMessageReferences(lambda: _project_account_secret(entrypoint))
        other = _other_mailboxes(entrypoint)
        tools.extend(tool(door=door, client_of=client_of, icloud_settings=settings, references=references, other=other)
                     for tool in (SearchMailTool, ReadMailTool))
    return project_account_tools.ProjectAccountTools(
        door=door, chosen=lambda card: _project_account_choice(entrypoint, card),
        accounts_of=lambda subject: _delegated_to_kdcube_store(entrypoint, subject), tools=tools,
        counts_for=config.counts_for)


# For a page that shows the answer's own sentence; nothing here names what the person typed.
_PASSWORD_CHECK_ANSWERS = {
    "mailbox_password_refused": "The mail server didn't take this address and password. Many companies want a password for apps, made in the settings of the mailbox.",
    "mailbox_too_many_tries": "Too many tries. Wait 15 minutes, then try again.",
}


def _mailbox_refusal(refusal: other_mailbox.MailboxRefused) -> Dict[str, Any]:
    status = {"mailbox_too_many_tries": 429, "mailbox_busy": 429, "mailbox_unavailable": 503}.get(refusal.code, 409)
    return {"ok": False, "error": refusal.code, "status": status}


def _other_mailboxes(entrypoint: Any) -> other_mailbox.OtherMailboxes:
    redis = getattr(entrypoint, "redis", None) or get_async_redis_client(get_settings().REDIS_URL)
    tenant, project = _runtime_tenant_project(entrypoint)
    settings = _connections_config(entrypoint).get("project_accounts") or {}
    test_hosts = settings.get("mailbox_allowed_hosts", ()) if isinstance(settings, Mapping) else ()
    # This optional deployment allowlist is used only by the disposable test deployment.
    hosts = frozenset(host for host in test_hosts if isinstance(host, str)) if isinstance(test_hosts, (list, tuple)) else frozenset()
    return other_mailbox.OtherMailboxes(
        accounts_of=lambda subject: _delegated_to_kdcube_store(entrypoint, subject),
        policy=OutboundEndpointPolicy(allowed_hosts=hosts),
        limits=other_mailbox.MailboxLimits(redis, f"connection-hub:{tenant}:{project}:mailbox"),
        connects_new=lambda owner, account_id: _end_links_of_account(entrypoint, owner, other_mailbox.PROVIDER, account_id))


def _project_question_page(entrypoint: Any, parameter: str, question: str) -> str:
    """The address of this app's page that asks a person this one question."""
    tenant, project = _runtime_tenant_project(entrypoint)
    page = (f"{public_base_url_from_hub_props(getattr(entrypoint, 'bundle_props', None) or {})}/api/integrations/bundles/"
            f"{quote(tenant, safe='')}/{quote(project, safe='')}/{quote(BUNDLE_ID, safe='')}/{ACTION_CONFIRMATION_PAGE}")
    return _append_query(page, {parameter: question})


def _project_servers_config(entrypoint: Any) -> Any:
    """A project counts for servers only where it counts for accounts too: the owner's switch for both stands there."""
    return project_servers.ProjectServersConfig.read(_connections_config(entrypoint))


def _project_server_loans(entrypoint: Any) -> Any:
    tenant, project = _runtime_tenant_project(entrypoint)
    config = _project_servers_config(entrypoint)
    return PostgresProjectServerLoans(pool=entrypoint.pg_pool, tenant=tenant, project=project, services=config.services, tools=config.tools,
                                      application=_project_account_authority(entrypoint)[0] or "none",
                                      rights=_application_rights(entrypoint))


def _application_rights(entrypoint: Any) -> application_rights.PostgresApplicationRights:
    tenant, project = _runtime_tenant_project(entrypoint)
    try:
        from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.connection_rights import ConnectionRightChange
    except ImportError:
        change_factory = None
    else:
        change_factory = ConnectionRightChange.new
    return application_rights.PostgresApplicationRights(
        pool=entrypoint.pg_pool, tenant=tenant, project=project, new_change=change_factory,
    )


# What the start of this process accepted for each tenant and project. The platform makes a new entrypoint for each request, so
# what the start keeps on its own object is missing on all others. Without an entry no access is given that may be kept.
_ACCEPTED_ISSUANCE: dict[tuple[str, str], application_rights.IssuanceSettings] = {}


def _application_rights_core(entrypoint: Any) -> tuple[Any, Any] | None:
    application, _ = _project_account_authority(entrypoint)
    if not application:
        return None
    try:
        from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.connection_rights import ConnectionRightChange, ConnectionRightsPublisher
    except ImportError:
        return None
    tenant, project = _runtime_tenant_project(entrypoint)
    redis = getattr(entrypoint, "redis", None) or get_async_redis_client(get_settings().REDIS_URL)
    return ConnectionRightsPublisher(redis, tenant=tenant, project=project, bundle_id=application), ConnectionRightChange


def _connector_rights_changes(entrypoint: Any) -> ConnectorRightsChanges | None:
    if getattr(entrypoint, "pg_pool", None) is None:
        return None
    application = _project_account_authority(entrypoint)[0]
    if not application:
        return None
    tenant, project = _runtime_tenant_project(entrypoint)
    return ConnectorRightsChanges(pool=entrypoint.pg_pool, tenant=tenant, project=project,
                                  application=application, rights=_application_rights(entrypoint))


async def _recover_connector_rights_changes(entrypoint: Any) -> None:
    if changes := _connector_rights_changes(entrypoint):
        pending = await changes.pending()
        if pending:
            service = _remote_mcp_service(entrypoint)
            for owner, connector_id in pending:
                try:
                    await service.recover_authority_change(owner, connector_id)
                except Exception as exc:  # noqa: BLE001 - the marker survives for retry
                    LOGGER.debug("[connection-hub.connector-rights] recovery deferred: %s", type(exc).__name__)


def _mail_recipients(entrypoint: Any) -> Any:
    """To whom each mailbox may write in a project."""
    tenant, project = _runtime_tenant_project(entrypoint)
    return PostgresMailRecipients(pool=entrypoint.pg_pool, tenant=tenant, project=project,
                                  application=_project_account_authority(entrypoint)[0] or "none",
                                  rights=_application_rights(entrypoint))


def _waiting_calls(entrypoint: Any) -> Any:
    """The calls that wait for an account's owner, of the configured application."""
    tenant, project = _runtime_tenant_project(entrypoint)
    return PostgresWaitingCalls(pool=entrypoint.pg_pool, tenant=tenant, project=project,
                                application=_project_account_authority(entrypoint)[0] or "none")


def _upload_acts(entrypoint: Any) -> PostgresUploadActs:
    tenant, project = _runtime_tenant_project(entrypoint)
    return PostgresUploadActs(pool=entrypoint.pg_pool, tenant=tenant, project=project,
                              application=_project_account_authority(entrypoint)[0] or "none")


def _upload_act_files(entrypoint: Any) -> UploadFiles:
    tenant, project = _runtime_tenant_project(entrypoint)
    return UploadFiles(root=lambda: file_staging.staging_root(str(getattr(get_settings(), "STORAGE_PATH", "") or "")),
                       secret=lambda: _delegated_to_kdcube_oauth_state_secret(entrypoint), tenant=tenant, project=project, bundle=BUNDLE_ID)


def _waiting_calls_for_people(entrypoint: Any) -> Any:
    platform = _platform_loans(entrypoint)

    async def outside(row: Mapping[str, Any], arguments: Mapping[str, Any], limit: bool = False) -> list[str] | None:
        loan = await _project_server_loans(entrypoint).read(project_ref=row["project_ref"], loan_id=row["loan_id"])
        if loan is None or not is_platform(loan["connector_id"]):
            return []
        return await platform.outside(loan, row["tool"], arguments, limit=limit, channel=channel_of(row))

    async def files(row: Mapping[str, Any]) -> tuple[str, ...] | None:
        """None: an outside server, which doesn't say which of its fields hold files."""
        loan = await _project_server_loans(entrypoint).read(project_ref=row["project_ref"], loan_id=row["loan_id"])
        return await platform.files_of(loan, row["tool"]) if loan is not None and is_platform(loan["connector_id"]) else None

    async def opens(row: Mapping[str, Any], arguments: Mapping[str, Any]) -> dict[str, str]:
        loan = await _project_server_loans(entrypoint).read(project_ref=row["project_ref"], loan_id=row["loan_id"])
        return await platform.opens_in(loan, row["tool"], arguments) if loan is not None and is_platform(loan["connector_id"]) else {}

    async def off(row: Mapping[str, Any]) -> bool:
        tools = _project_server_tools(entrypoint)
        return tools is None or await tools.is_off(row)   # None: no project uses any server here

    return WaitingCallsForPeople(
        calls=_waiting_calls(entrypoint), secret=lambda: _delegated_to_kdcube_oauth_state_secret(entrypoint),
        tell=_project_account_lender(entrypoint).waiting_call, outside=outside, off=off, files=files,
        limited=lambda row, arguments: outside(row, arguments, True), staged=_staged_files(entrypoint), opens=opens)


def _staged_files(entrypoint: Any) -> StagedFiles:
    """The platform's store for files on their way, which the services of this platform use too. Each belongs to one person here."""
    tenant, project = _runtime_tenant_project(entrypoint)

    def root() -> Any:
        return file_staging.staging_root(str(getattr(get_settings(), "STORAGE_PATH", "") or ""))

    def of(owner: str) -> dict[str, str]:
        return {"user_id": owner, "tenant": tenant, "project": project}

    async def load(owner: str, ref: str) -> tuple[str, bytes]:
        return await file_staging.load_staged_a(root(), ref, owner=of(owner))

    async def delete(owner: str, ref: str) -> None:
        await file_staging.delete_staged_a(root(), ref, owner=of(owner))

    longer = getattr(file_staging, "keep_staged_a", None)   # an older platform has no such thing

    async def keep(owner: str, ref: str) -> None:
        await longer(root(), ref, owner=of(owner))
    return StagedFiles(load=load, delete=delete, keep=keep if longer is not None else None)


async def _count_mail(entrypoint: Any, subject: str, account_id: str, *, project: str, most: int, agent: str = "", only_look: bool = False) -> int:
    """One more draft or message of this mailbox in this project: 0, or the seconds until it may write again. ``only_look``: it is
    asked about and doesn't leave yet, so it takes no place. ``agent``: the count of what this one sends without a question."""
    limit, scope = _mail_counter(entrypoint, account_id, project=project, most=most, agent=agent)
    wait = await limit(subject, scope, only_look=only_look)
    if wait:
        try:
            await _hour_reached(entrypoint).note(subject, account_id, project, agent=agent, most=most, wait=wait)
        except Exception as exc:  # noqa: BLE001 - its kind only: the refusal stands, only its owner doesn't see it on the page
            LOGGER.warning("[connection-hub.project-servers] a reached limit can't be noted: %s", type(exc).__name__)
    return wait


def _mail_counter(entrypoint: Any, account_id: str, *, project: str, most: int, agent: str = "") -> tuple[AccountHourlyLimit, str]:
    redis = getattr(entrypoint, "redis", None) or get_async_redis_client(get_settings().REDIS_URL)
    tenant, platform_project = _runtime_tenant_project(entrypoint)
    name, whose = ("mailbox-unasked", [account_id, project, agent]) if agent else ("mailbox-writes", [account_id, project])
    return AccountHourlyLimit(redis, f"connection-hub:{tenant}:{platform_project}:{name}", most), json.dumps(whose)


async def _count_permitted_calls(entrypoint: Any, *, owner: str, connector: str, scope: str, card: str,
                                 limits: Mapping[str, Any], recorded: Any) -> int:
    from .services.an_hour import an_hour

    hours = an_hour(limits)
    counters = (
        _mail_counter(entrypoint, connector, project=scope, most=hours["account"]),
        _mail_counter(entrypoint, connector, project=scope, most=hours["agent"], agent=card),
    )
    for row in recorded:
        call_id = "reported:" + hashlib.sha256(json.dumps([card, row["call"]]).encode()).hexdigest()
        for counter, key in counters:
            await counter.record(owner, key, call_id=call_id, at=int(row["called_at"].timestamp()))
    return min(await asyncio.gather(*(counter.remaining(owner, key) for counter, key in counters)))


def _hour_reached(entrypoint: Any) -> HourReached:
    redis = getattr(entrypoint, "redis", None) or get_async_redis_client(get_settings().REDIS_URL)
    tenant, platform_project = _runtime_tenant_project(entrypoint)
    return HourReached(redis, f"connection-hub:{tenant}:{platform_project}:hour-reached")


async def _count_wrong_channels(entrypoint: Any, subject: str, account_id: str, *, only_look: bool = False) -> int:
    """One more name that led to no channel of this account, over all projects: 0, or the seconds until another may be tried."""
    redis = getattr(entrypoint, "redis", None) or get_async_redis_client(get_settings().REDIS_URL)
    tenant, project = _runtime_tenant_project(entrypoint)
    return await AccountHourlyLimit(redis, f"connection-hub:{tenant}:{project}:wrong-channels", WRONG_NAMES_AN_HOUR)(
        subject, account_id, only_look=only_look)


async def _count_mail_heads(entrypoint: Any, subject: str, account_id: str) -> int:
    """One more mail of this account looked up for a question, over all projects: 0, or the seconds until another may be."""
    redis = getattr(entrypoint, "redis", None) or get_async_redis_client(get_settings().REDIS_URL)
    tenant, project = _runtime_tenant_project(entrypoint)
    return await AccountHourlyLimit(redis, f"connection-hub:{tenant}:{project}:mail-heads", READS_AN_HOUR)(subject, account_id)


def _lent_servers(entrypoint: Any) -> Any:
    """The service for people's own servers, held to public addresses over ``https`` whatever else is set."""
    return server_traffic.counts_calls(build_remote_mcp_connector_service(
        storage_root=_storage_root_or_error(entrypoint), bundle_id=BUNDLE_ID,
        connections=project_servers.strict_connections(_connections_config(entrypoint)),
        secret_store=_sign_in_secrets(entrypoint)))


def _platform_loans(entrypoint: Any, say: ServersSay | None = None) -> PlatformLoans:
    """What a loan at one of this platform's own servers needs: the entry, the project's ceiling, its Card and the call."""
    say = say or ServersSay(_own_server_says)

    async def one(owner: str, connector_id: str, tools: Any) -> Any:
        return await (await _platform_servers(entrypoint, say)).one(owner, connector_id, tools)

    async def list_tools(url: str, _access: str) -> Any:
        """The same for everybody. That the loan's Card still stands was looked at before; each call is checked with it."""
        return await (await _platform_servers(entrypoint, say)).tools_at(url)

    async def asks_each_time(found: Any, resource: str) -> bool:
        from connection_hub.delegated_credentials.resource_operations import resource_matches
        from connection_hub.invocation_policy.models import POLICY_ONCE

        policies = _invocation_policy_service(entrypoint)
        for card in (found.caller_card, found.control_card):
            for policy in await policies.list_for_card(owner_subject=card.grantor_subject, access_id=card.access_id):
                if policy.mode == POLICY_ONCE and (policy.authority.resource == resource
                                                   or resource_matches(policy.authority.resource, resource)):
                    return True
        return False

    async def send(url: str, access: str, tool: str, arguments: Mapping[str, Any]) -> Any:
        return await _own_server(entrypoint).call_tool(
            connector_id=TOOLS_OF, endpoint=_own_address(url), transport="streamable-http",
            headers={"Authorization": f"Bearer {access}"}, tool_name=tool, arguments=arguments)

    return PlatformLoans(
        one=one, list_tools=list_tools, allowed=allowed_by_project, files_too=files_by_project,
        asks_each_time=asks_each_time, send=send, recipients=_mail_recipients(entrypoint),
        count=functools.partial(_count_mail, entrypoint), count_unasked=functools.partial(_count_mail, entrypoint),
        count_wrong_channels=functools.partial(_count_wrong_channels, entrypoint),
        count_mail_heads=functools.partial(_count_mail_heads, entrypoint),
        mailboxes=_other_mailboxes(entrypoint) if _other_mailbox_enabled(entrypoint) else None, cards=LoanCards(
            access=lambda: _automation_access_service(entrypoint, None),
            person=lambda subject: _present_person(entrypoint, subject)))


def _old_yeses(entrypoint: Any, say: ServersSay | None = None) -> OldYeses:
    """What people allowed before the services of a project, and how it goes over to them."""
    lender, say = _project_account_lender(entrypoint), say or ServersSay(_own_server_says)

    async def successors() -> Any:
        return await (await _platform_servers(entrypoint, say)).successors()

    async def entry(owner: str, connector_id: str) -> Any:
        found = await (await _platform_servers(entrypoint, say)).one(owner, connector_id)
        if found is None:   # its provider doesn't give what the kind needs
            raise ProjectAccountRefused("lender_must_allow_at_the_provider")
        return PlatformConnector(owner_subject=owner, entry=found)

    async def account(owner: str, account_id: str) -> Any:
        return await _delegated_to_kdcube_store(entrypoint, owner).get_account(account_id)

    return OldYeses(old=_project_account_stores(entrypoint)[0], new=_project_server_loans(entrypoint),
                    cards=_platform_loans(entrypoint, say).cards, successors=successors, lender=lender, standing=lender.standing,
                    entry=entry, account=account, secret=lambda: _delegated_to_kdcube_oauth_state_secret(entrypoint),
                    changed=lender.changed, personal=project_accounts.personal_rights(_project_accounts_config(entrypoint).own_agents_rights),
                    claim_of=project_accounts.claims_by_right(_connections_config(entrypoint)))


async def _present_person(entrypoint: Any, subject: str) -> Dict[str, Any]:
    """Somebody's roles as the platform has them now. The server a loan's Card is for reads the same at each call."""
    from kdcube_ai_app.apps.chat.sdk.identity_authority import (
        PlatformAuthorityResolutionError, resolve_native_platform_identity,
    )

    tenant, project = _runtime_tenant_project(entrypoint)
    try:
        person = await resolve_native_platform_identity(tenant=tenant, project=project, platform_user_id=subject)
    except PlatformAuthorityResolutionError as exc:
        if exc.status_code == 503:
            raise ProjectAccountRefused("project_server_unavailable", retryable=True) from None
        LOGGER.warning("[connection-hub.platform-loans] the lender's roles can't be read: %s", exc.reason)
        if exc.reason == "target_authority_identity_disabled":
            raise LenderMayNot("lender_may_not_lend_this") from None
        # not known here, or a way of signing in whose people this platform can't look up: no Card, and nothing ends
        raise ProjectAccountRefused("lender_may_not_lend_this") from None
    return {"user_id": person.user_id, "sub": person.user_id, "roles": list(person.roles),
            "permissions": list(person.permissions)}


def _own_address(url: str) -> str:
    """The same server on this machine, or an error: an access of a loan's Card goes to no other address."""
    from urllib.parse import urlsplit

    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_mcp import (
        kdcube_runtime_local_base, self_hosted_url,
    )

    address, here = self_hosted_url({"self_hosted": True}, url), urlsplit(kdcube_runtime_local_base())
    if urlsplit(address)[:2] != here[:2]:
        raise ValueError("not_on_this_machine")
    return address


def _own_server(entrypoint: Any) -> Any:
    """The connection to this machine and to nothing else, whatever is set for outside servers. Its servers run on this same
    release: a call is one request, and counts once on the Card of its loan. A KDCube that can't be told so asks each server
    for its protocol version first, as before: the call works there too, and counts twice."""
    from inspect import signature
    from urllib.parse import urlsplit

    from connection_hub.remote_mcp import RemoteMCPEndpointPolicy
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_mcp import kdcube_runtime_local_base
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.remote_mcp.host import KDCubeRemoteMCPTransport

    here = str(urlsplit(kdcube_runtime_local_base()).hostname or "")
    told = {"server_of_this_release": True} if "server_of_this_release" in signature(KDCubeRemoteMCPTransport).parameters else {}
    return KDCubeRemoteMCPTransport(endpoint_policy=RemoteMCPEndpointPolicy(
        allow_http=True, allowed_hosts=frozenset({here})), **told)


async def _accounts_in_settings(entrypoint: Any, request: Any, owner: str) -> list[dict[str, str]] | None:
    """Which accounts the settings of a project name. None: that can't be read now, and a page must not call an account unused."""
    try:
        named = await (await _automation_access_service(entrypoint, request)).accounts_in_settings(grantor_subject=owner)
        return [{"project_ref": ref, "provider_id": provider, "account_id": account} for ref, provider, account in named]
    except Exception as exc:  # noqa: BLE001 - its kind only; the rest of the answer stays
        LOGGER.warning("[connection-hub.project-servers] accounts in settings can't be read: %s", type(exc).__name__)
        return None


async def _links_of_account(entrypoint: Any, owner: str, provider_id: str, account_id: str) -> tuple[str, ...]:
    """Under which client ids projects use a person's account now, of both kinds of link."""
    if project_accounts is None or getattr(entrypoint, "pg_pool", None) is None:
        return ()
    lent = await _project_account_stores(entrypoint)[0].open_of_lender(owner)
    served = await _project_server_loans(entrypoint).open_of_lender(owner)
    return (*(client_of(loan["loan_id"]) for loan in lent if (loan["provider_id"], loan["account_id"]) == (provider_id, account_id)),
            *(client_of(loan["loan_id"]) for loan in served
              if is_platform(loan["connector_id"]) and account_of(loan["connector_id"]) == (provider_id, account_id)))


async def _end_links_of_account(entrypoint: Any, owner: str, provider_id: str, account_id: str) -> bool:
    """After a person's account was removed, and before one that isn't there is connected: no project has a link to it any
    more. False: one may still stand, also after three tries. What had ended by then stays ended, so each try only does the
    rest."""
    if project_accounts is None or getattr(entrypoint, "pg_pool", None) is None:
        return True
    for wait in (0.2, 1.0, None):
        try:
            await _project_account_stores(entrypoint)[0].end_account(
                lender_subject=owner, provider_id=provider_id, account_id=account_id, ended_by=owner)
            await _end_platform_loans(entrypoint, owner, provider_id, account_id)
            return True
        except Exception as exc:  # noqa: BLE001 - its kind only
            LOGGER.warning("[connection-hub.delegated_to_kdcube] projects' links to a removed account not ended account=%s: %s",
                           account_id, type(exc).__name__)
            if wait is not None:
                await asyncio.sleep(wait)
    return False


async def _end_links_left_behind(entrypoint: Any, owner: str) -> None:
    """Before a person's list of links is shown: one to an account that is gone ends. It stayed when the Hub stopped between
    the account's removal and the end of its links. An account that can't be read counts as there."""
    try:
        lent = await _project_account_stores(entrypoint)[0].open_of_lender(owner)
        served = await _project_server_loans(entrypoint).open_of_lender(owner)
        linked = {(loan["provider_id"], loan["account_id"]) for loan in lent} | {
            account_of(loan["connector_id"]) for loan in served if is_platform(loan["connector_id"])}
        store = _delegated_to_kdcube_operations(entrypoint, owner).store
        for provider_id, account_id in sorted(linked - {("", "")}):
            if await store.get_account(account_id, for_write=True) is None:   # the strict read: a failed one raises
                await _end_links_of_account(entrypoint, owner, provider_id, account_id)
    except Exception as exc:  # noqa: BLE001 - its kind only; the list is shown all the same
        LOGGER.warning("[connection-hub.delegated_to_kdcube] links left behind not looked for: %s", type(exc).__name__)


async def _end_platform_loans(entrypoint: Any, owner: str, provider_id: str, account_id: str) -> None:
    """A person's account was removed: every project's use of it at this platform's own servers ends, record and Card.
    An error is the caller's."""
    loans, cards, used = _project_server_loans(entrypoint), _platform_loans(entrypoint).cards, set()
    for loan in await loans.open_of_lender(owner):
        if is_platform(loan["connector_id"]) and account_of(loan["connector_id"]) == (provider_id, account_id):
            await loans.end(project_ref=loan["project_ref"], loan_id=loan["loan_id"], ended_by=owner, reason=END_ACCOUNT)
            await cards.end(loan)
            used.add((loan["project_ref"], loan["own_agents"]))
    await _mail_recipients(entrypoint).forget_account(lender_subject=owner, provider_id=provider_id, account_id=account_id)
    if used:
        changed = _project_account_lender(entrypoint).changed
        await asyncio.gather(*(changed(project_ref, owner, own_agents) for project_ref, own_agents in used))


def _project_yes(entrypoint: Any, request: Any) -> ProjectYes:
    """The project's own yes to this platform's services, for the signed-in person of this request."""
    async def kinds() -> Any:
        names = ServiceNames(await _delegated_to_kdcube_oauth_state_secret(entrypoint))   # as in the list of accounts
        found = await (await _platform_servers(entrypoint)).ticked_kinds()
        return [(names.at(service), resource, needs, said) for service, resource, needs, said in found]

    async def personal_services(project_ref: str, services: tuple[str, ...]) -> set[str]:
        # The application's current mode is authoritative even when this person has no loan yet.
        owner = _protected_lifecycle_actor(entrypoint)
        asked = [{"subject": owner, "service": service, "own_agents": True} for service in services]
        try:
            async with asyncio.timeout(project_servers.LOOK_SECONDS):
                roles = await _project_account_lender(entrypoint).uses(project_ref, owner, asked)
            return {service for service, role in zip(services, roles, strict=True) if role.chosen}
        except Exception as exc:
            raise project_accounts.ProjectAccountRefused("project_server_unavailable", retryable=True) from exc

    return ProjectYes(user=_platform_user_payload(entrypoint) or {}, kinds=kinds, request_id=_audit_request_id(request),
                      cards=lambda: entrypoint._project_control_card_access(request), personal_services=personal_services)


def _project_servers_for_people(entrypoint: Any) -> Any:
    tenant, project = _runtime_tenant_project(entrypoint)
    application = _project_account_authority(entrypoint)[0] or "none"
    lender, config = _project_account_lender(entrypoint), _project_servers_config(entrypoint)
    say = ServersSay(_own_server_says)

    async def seen_by(person: str, resource: str) -> Any:
        return await (await _platform_servers(entrypoint, say)).seen_by(person, resource)

    return project_servers.ProjectServers(
        seen_by=seen_by,
        loans=_project_server_loans(entrypoint), trace=_project_account_stores(entrypoint)[2],
        questions=project_accounts.PostgresProjectAccountQuestions(
            pool=entrypoint.pg_pool, tenant=tenant, project=project, application=project_servers.questions_of(application)),
        servers=_lent_servers(entrypoint), rule=ServerRule(config.own_hosts), counts_for=config.counts_for,
        lender=lender, tell=lender.tell, standing=lender.standing, changed=lender.changed, uses=lender.uses,
        secret=lambda: _delegated_to_kdcube_oauth_state_secret(entrypoint), platform=_platform_loans(entrypoint, say),
        old=_old_yeses(entrypoint, say), shared_connectors_on_machines=config.shared_connectors_on_machines,
        rights=_application_rights(entrypoint), application=application,
        reached=lambda accounts: _hour_reached(entrypoint).read(accounts))


def _project_server_lists(entrypoint: Any) -> Any:
    """None: every reader asks the outside server for its tools. The server keeps no copy (``project_server_lists.KeptLists`` could)."""
    return None


def _project_server_tools(entrypoint: Any) -> Any:
    """The outside servers an agent's project may use, for its list of tools; None while this is off."""
    from connection_hub.invocation_policy.models import POLICY_ONCE
    from connection_hub.remote_mcp import connector_id_from_resource

    config = _project_servers_config(entrypoint)
    if getattr(entrypoint, "pg_pool", None) is None or not config.enabled or not config.own_hosts:
        return None

    async def asks_each_time(found: Any) -> bool:
        """Whether the Card or the Control wants a person asked before any outside server is used."""
        policies = _invocation_policy_service(entrypoint)
        for card in (found.caller_card, found.control_card):
            for policy in await policies.list_for_card(owner_subject=card.grantor_subject, access_id=card.access_id):
                if policy.mode == POLICY_ONCE and connector_id_from_resource(policy.authority.resource):
                    return True
        return False

    async def service_name(owner: str, endpoint: str) -> str:
        return (await _service_names(entrypoint).of(owner)).get(remote_mcp_names.address_of(endpoint), "")

    say = ServersSay(_own_server_says)

    async def several_kinds() -> Any:
        return await (await _platform_servers(entrypoint, say)).several_kinds()

    issuance = _ACCEPTED_ISSUANCE.get(_runtime_tenant_project(entrypoint))
    core = _application_rights_core(entrypoint) if issuance is not None else None
    upload_acts = _upload_acts(entrypoint)
    door = ProjectServerDoor(
        loans=_project_server_loans(entrypoint), trace=_project_account_stores(entrypoint)[2],
        composition=_agent_composition(entrypoint),
        lender_role=project_accounts.lender_role(_project_account_lender(entrypoint)),
        chosen=lambda card: _project_account_choice(entrypoint, card), asks_each_time=asks_each_time,
        servers=_lent_servers(entrypoint), rule=ServerRule(config.own_hosts), counts_for=config.counts_for,
        secret=lambda: _delegated_to_kdcube_oauth_state_secret(entrypoint), service_name=service_name,
        lists=_project_server_lists(entrypoint), platform=_platform_loans(entrypoint, say), old=_old_yeses(entrypoint, say),
        uses=_project_account_lender(entrypoint).uses, scan=Scanner.read(_connections_config(entrypoint).get("file_scan")),
        staged=_staged_files(entrypoint), upload_slots=upload_acts,
        beside=FilesBeside(files=_upload_act_files(entrypoint), slots=upload_acts, a_day=config.file_copies_a_day),
        waiting=_waiting_calls(entrypoint),
        told=_project_account_lender(entrypoint).waiting_call, places=_outside_limits(entrypoint).place,
        all_calls_from_here=config.all_calls_from_here,
        shared_connectors_on_machines=config.shared_connectors_on_machines, refuse_without_machine=config.refuse_without_machine,
        rights_store=_application_rights(entrypoint) if getattr(entrypoint, "pg_pool", None) is not None else None,
        rights_application=_project_account_authority(entrypoint)[0],
        rights_publisher=core[0] if core is not None else None, issuance=issuance,
        count_reported=functools.partial(_count_permitted_calls, entrypoint),
        receipts=server_traffic.Receipts(store=_server_traffic_receipts(entrypoint), send=_project_account_lender(entrypoint).server_traffic))
    return ProjectServerTools(several_kinds=several_kinds, door=door,
                              uploads=OwnerUpload(door=door, files=_upload_act_files(entrypoint), records=upload_acts))


def _noted(request: Any, service: Any, servers: Any) -> Any:
    """A person's own services as their agent uses them straight. Where no project uses services nobody needs to know."""
    if service is None or servers is None:
        return service

    async def note() -> None:
        view = DelegatedCredentialView.from_request(request)
        await servers.gave_others_text(access_id=view.registry_access_id, client_id=view.client_id)
    return NotedService(service, note)


async def _end_server_loans(entrypoint: Any, owner: str, connector_id: str) -> Dict[str, Any] | None:
    """Before its owner removes a server: no project uses it any more. A failure is answered."""
    if getattr(entrypoint, "pg_pool", None) is None:
        return None
    try:
        loans = _project_server_loans(entrypoint)
        used = {(loan["project_ref"], loan["own_agents"]) for loan in await loans.open_of_lender(owner)
                if loan["connector_id"] == connector_id}
        await loans.end_server(lender_subject=owner, connector_id=connector_id, ended_by=owner)
    except Exception as exc:  # noqa: BLE001 - its kind only
        LOGGER.warning("[connection-hub.project-servers] projects' use not ended: %s", type(exc).__name__)
        return {"ok": False, "error": "project_use_not_ended", "status": 503, "retryable": True}
    if used:
        changed = _project_account_lender(entrypoint).changed
        await asyncio.gather(*(changed(project_ref, owner, own_agents) for project_ref, own_agents in used))
    return None


async def _sign_ins_refused(entrypoint: Any, owner: str, connectors: Any) -> frozenset[str]:
    """Which of this person's servers refused the sign-in they have now, as a project's use of them found out."""
    if getattr(entrypoint, "pg_pool", None) is None or not _project_servers_config(entrypoint).enabled:
        return frozenset()
    now = {one.connector_id: incarnation_of(one) for one in connectors}
    try:
        loans = await _project_server_loans(entrypoint).open_of_lender(owner)
    except Exception as exc:  # noqa: BLE001 - the person's list doesn't wait for this
        LOGGER.warning("[connection-hub.project-servers] a sign-in's state can't be read: %s", type(exc).__name__)
        return frozenset()
    return frozenset(loan["connector_id"] for loan in loans if loan["sign_in_refused_at"] is not None
                     and now.get(loan["connector_id"]) == loan["incarnation"])


def _browser_session(entrypoint: Any) -> str:
    routing = getattr(getattr(entrypoint, "comm_context", None), "routing", None)
    return str(getattr(routing, "session_id", "") or "").strip()


def _delegated_to_kdcube_operations(entrypoint: Any, platform_user_id: str, *, mailbox_catalog: bool = False) -> Any:
    async def _consent_granted_notifier(
        *, provider_id: str, connector_app_id: str, claims: list, account_id: str,
    ) -> None:
        # Author `connections.consent.granted` conversation events for every
        # pending demand this grant satisfies (ingress event inception via the
        # per-conversation lane; passive — never starts a turn).
        from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_to_kdcube.consent_demand import (
            author_consent_granted_events,
        )

        redis = getattr(entrypoint, "redis", None)
        if redis is None:
            return
        await author_consent_granted_events(
            redis=redis,
            user_id=platform_user_id,
            provider_id=provider_id,
            connector_app_id=connector_app_id,
            granted_claims=claims,
            account_id=account_id,
            connection_hub_bundle_id=BUNDLE_ID,
        )

    config = delegated_to_kdcube_config(getattr(entrypoint, "bundle_props", {}) or {})
    if mailbox_catalog:
        # Discovery for the browser only. The generic SDK broker's provider config stays unchanged.
        mailbox = other_mailbox.catalog_provider(enabled=config.enabled and _other_mailbox_enabled(entrypoint))
        config = replace(config, providers={**config.providers, other_mailbox.PROVIDER: mailbox})
    operations = operations_for_user(
        user_id=platform_user_id,
        config=config,
        bundle_id=BUNDLE_ID,
        store=_delegated_to_kdcube_store(entrypoint, platform_user_id),
        consent_granted_notifier=_consent_granted_notifier,
    )
    operations.connects_new = lambda provider_id, account_id: _end_links_of_account(
        entrypoint, platform_user_id, provider_id, account_id)
    return operations


def _incident_id() -> str:
    return uuid.uuid4().hex[:12]


def _safe_failure_message(code: str, exc: BaseException) -> str:
    """The message for an *unexpected* failure: its code and an incident id,
    never the exception text, which can name internals. The exception is
    logged with the same incident id so the operator can find it.

    Deliberate rejections are different: a route that catches ``ValueError``
    (or a record error with a reason code) returns that reason, because the
    person needs it to correct the request ("require Once or Always").
    """
    incident = _incident_id()
    LOGGER.warning(
        "[connection-hub] request failed code=%s incident=%s error=%s",
        code,
        incident,
        type(exc).__name__,
    )
    return f"The request could not be completed (reason code {code}, incident {incident})."


ACCOUNT_CONNECT_STATE_UNAVAILABLE = "account_connect_state_unavailable"
ACCOUNT_CONNECT_ATTEMPT_UNAVAILABLE = "account_connect_attempt_unavailable"
ACCOUNT_CONNECT_FAILED = "account_connect_failed"
_ACCOUNT_CONNECT_FAILED_REASON = "The connection could not be completed. Start the connection again."
_ACCOUNT_CONNECT_STATE_REASON = (
    "The connection attempt could not be stored or read right now. Start the connection again."
)
_ACCOUNT_CONNECT_ATTEMPT_REASON = (
    "This connection attempt is unknown, expired or already used. Start the connection again."
)


class _AccountConnectStateStore(OAuthStateStore):
    """Account-connect state with coded, safe outcomes.

    A custody failure (Redis unreachable or erroring, the state secret
    missing) becomes ``account_connect_state_unavailable``; an attempt that is
    unknown, expired, already used, fenced by a Redis restart, or written by an
    older release to the secret provider becomes
    ``account_connect_attempt_unavailable``. Both carry a short reason for the
    person and are logged with the code and the error type only.
    """

    def __init__(self, inner: OAuthStateStore) -> None:
        self._inner = inner

    @staticmethod
    def _unavailable(exc: BaseException, *, operation: str) -> OneTimeStateUnavailable:
        LOGGER.warning(
            "[connection-hub.delegated_to_kdcube] account-connect state unavailable code=%s operation=%s error=%s",
            ACCOUNT_CONNECT_STATE_UNAVAILABLE,
            operation,
            type(exc).__name__,
        )
        return OneTimeStateUnavailable(ACCOUNT_CONNECT_STATE_UNAVAILABLE, reason=_ACCOUNT_CONNECT_STATE_REASON)

    async def put(self, state: str, payload: Mapping[str, Any], *, ttl_seconds: int) -> None:
        try:
            await self._inner.put(state, payload, ttl_seconds=ttl_seconds)
        except Exception as exc:
            if is_custody_failure(exc, OneTimeStateError):
                raise self._unavailable(exc, operation="put") from exc
            raise

    async def pop(self, state: str) -> dict[str, Any] | None:
        try:
            payload = await self._inner.pop(state)
        except Exception as exc:
            if is_custody_failure(exc, OneTimeStateError):
                raise self._unavailable(exc, operation="pop") from exc
            raise
        if payload is None:
            LOGGER.info(
                "[connection-hub.delegated_to_kdcube] account-connect attempt unavailable code=%s state=%s",
                ACCOUNT_CONNECT_ATTEMPT_UNAVAILABLE,
                state_digest(state) if state else "",
            )
            raise OneTimeStateUnavailable(ACCOUNT_CONNECT_ATTEMPT_UNAVAILABLE, reason=_ACCOUNT_CONNECT_ATTEMPT_REASON)
        return payload


async def _account_connect_state_secret(entrypoint: Any) -> str:
    """The account-connect state secret, or the coded outcome when it is missing.

    Signing (start) and verification (callback) both need it; without this
    check they fail inside the package with an uncoded ``ValueError``.
    """
    secret = await _delegated_to_kdcube_oauth_state_secret(entrypoint)
    if not str(secret or "").strip():
        LOGGER.warning(
            "[connection-hub.delegated_to_kdcube] account-connect state secret not configured code=%s",
            ACCOUNT_CONNECT_STATE_UNAVAILABLE,
        )
        raise OneTimeStateUnavailable(ACCOUNT_CONNECT_STATE_UNAVAILABLE, reason=_ACCOUNT_CONNECT_STATE_REASON)
    return secret


def _account_connect_attempt_unavailable(state: str, *, why: str) -> OneTimeStateUnavailable:
    LOGGER.info(
        "[connection-hub.delegated_to_kdcube] account-connect attempt unavailable code=%s why=%s state=%s",
        ACCOUNT_CONNECT_ATTEMPT_UNAVAILABLE,
        why,
        state_digest(state) if state else "",
    )
    return OneTimeStateUnavailable(ACCOUNT_CONNECT_ATTEMPT_UNAVAILABLE, reason=_ACCOUNT_CONNECT_ATTEMPT_REASON)


async def _consumed_account_connect_state(
    state_store: OAuthStateStore, state: str, secret: str
) -> dict[str, Any]:
    """The connection context behind the callback state, consumed once.

    The state is a random reference with this Hub's signature; its context is
    only in the state store. The package checks the signature before it touches
    the store, then the record's nonce and expiry. An unreadable, inauthentic
    or expired state is ``account_connect_attempt_unavailable``: the person
    starts again. The store's own coded outcomes pass through unchanged.
    """
    raw = str(state or "").strip()
    try:
        payload = await consume_oauth_state(state_store, state=raw, secret=secret)
    except ValueError:
        raise _account_connect_attempt_unavailable(raw, why="not_valid") from None
    if not str(payload.get("user_id") or "").strip():
        raise _account_connect_attempt_unavailable(raw, why="no_user")
    return payload


def _delegated_to_kdcube_oauth_state_store(entrypoint: Any) -> OAuthStateStore:
    tenant, project = _runtime_tenant_project(entrypoint)
    settings = get_settings()
    redis = getattr(entrypoint, "redis", None) or get_async_redis_client(settings.REDIS_URL)
    # The pointer keeps its established prefix, so attempts in flight during an
    # upgrade are still found (and then refused, see _AccountConnectStateStore).
    pointer_prefix = f"kdcube:connection-hub:{tenant}:{project}:delegated-to-kdcube:oauth-state"
    # The payload is new and app-owned: tenant-first through the SDK helper.
    # It stays in Redis with the attempt's TTL, sealed with the account-connect
    # state secret; never the deployment's secret provider, which has no expiry,
    # bills per record, and accumulates abandoned attempts.
    payload_prefix = ns_key(
        "kdcube:connection-hub:delegated-to-kdcube:oauth-state",
        tenant=tenant,
        project=project,
    )
    return _AccountConnectStateStore(
        RedisOAuthStateStore(
            redis,
            prefix=pointer_prefix,
            secret_store=RedisOneTimeStatePayloadStore(
                redis,
                prefix=payload_prefix,
                namespace="account-connect",
                seal_secret=lambda: _delegated_to_kdcube_oauth_state_secret(entrypoint),
            ),
        )
    )


async def _delegated_to_kdcube_oauth_state_secret(entrypoint: Any) -> str:
    return await _bundle_secret_value(
        entrypoint,
        secret_path="connections.delegated_to_kdcube.oauth_state_secret",
        trace_scope="delegated_to_kdcube.oauth_state",
        warn_missing=True,
    )


def _delegated_to_kdcube_oauth_callback_url(entrypoint: Any, request: Any, *, returned: bool = False) -> str:
    """Where a sign-in at a configured provider comes back to: the short address when one is set, otherwise the full one.

    ``connections.delegated_to_kdcube.oauth.callback_path`` names a path of this server that a site serves for
    ``delegated_to_kdcube_oauth_callback``. With ``returned`` it is the address this very return came by, because the
    provider wants the one the sign-in began with: one that began before the setting still ends.
    """

    connections = entrypoint.bundle_prop("connections", {}) or {}
    raw = connections.get("delegated_to_kdcube") if isinstance(connections, Mapping) else {}
    cfg = dict(raw) if isinstance(raw, Mapping) else {}
    oauth = cfg.get("oauth") if isinstance(cfg.get("oauth"), Mapping) else {}
    base = str(oauth.get("public_base_url") or "").strip().rstrip("/")
    if not base:
        base = _request_origin(request).rstrip("/")
    short = _short_return_path(oauth)
    if short and (not returned or _returned_by_path(request, short)):
        return f"{base}{short}"
    tenant, project = _runtime_tenant_project(entrypoint)
    return (
        f"{base}/api/integrations/bundles/{tenant}/{project}/"
        f"{BUNDLE_ID}/public/delegated_to_kdcube_oauth_callback"
    )


async def _delegated_to_kdcube_client_secret(
    entrypoint: Any,
    *,
    provider_id: str,
    connector_app_id: str,
    connector_app: Any,
) -> str:
    configured_ref = str(getattr(connector_app, "client_secret_ref", "") or "").strip()
    secret_ref = configured_ref or (
        f"connections.delegated_to_kdcube.providers.{provider_id}."
        f"connector_apps.{connector_app_id}.client_secret"
    )
    return await _bundle_secret_value(
        entrypoint,
        secret_path=secret_ref,
        trace_scope=f"delegated_to_kdcube.{provider_id}.{connector_app_id}.client_secret",
        warn_missing=True,
    )


def _delegated_to_kdcube_refresh_lock(entrypoint: Any) -> RedisRefreshLock:
    """One provider-token refresh at a time per connected account, across processes."""

    tenant, project = _runtime_tenant_project(entrypoint)
    redis = getattr(entrypoint, "redis", None) or get_async_redis_client(get_settings().REDIS_URL)
    return RedisRefreshLock(
        redis,
        prefix=f"kdcube:connection-hub:{tenant}:{project}:delegated-to-kdcube:refresh-lock:",
    )


async def _project_github_key(entrypoint: Any, request: Any, user: Mapping[str, Any]) -> ProjectGitHubKey:
    platform_user_id = str(user.get("user_id") or "").strip()

    async def _client_secret_resolver(*, provider_id: str, connector_app_id: str, connector_app: Any) -> str:
        return await _delegated_to_kdcube_client_secret(
            entrypoint,
            provider_id=provider_id,
            connector_app_id=connector_app_id,
            connector_app=connector_app,
        )

    return ProjectGitHubKey(
        access=await _automation_access_service(entrypoint, request),
        user=user,
        config=delegated_to_kdcube_config(getattr(entrypoint, "bundle_props", {}) or {}),
        store=_delegated_to_kdcube_store(entrypoint, platform_user_id),
        client_secret_resolver=_client_secret_resolver,
        refresh_lock=_delegated_to_kdcube_refresh_lock(entrypoint),
    )


def _github_setup(entrypoint: Any, platform_user_id: str) -> github_setup.GitHubSetup:
    async def _client_secret_resolver(*, provider_id: str, connector_app_id: str, connector_app: Any) -> str:
        return await _delegated_to_kdcube_client_secret(
            entrypoint, provider_id=provider_id, connector_app_id=connector_app_id, connector_app=connector_app,
        )

    return github_setup.GitHubSetup(
        config=delegated_to_kdcube_config(getattr(entrypoint, "bundle_props", {}) or {}),
        store=_delegated_to_kdcube_store(entrypoint, platform_user_id),
        client_secret_resolver=_client_secret_resolver,
        refresh_lock=_delegated_to_kdcube_refresh_lock(entrypoint),
    )


DELEGATED_TO_KDCUBE_BROADCAST_CHANNEL = "kdcube-connection-hub"


def _script_text(value: str) -> str:
    """A text as a JavaScript string that can't end the script it stands in."""
    return json.dumps(str(value)).replace("<", "\\u003c")


def _delegated_to_kdcube_html_done(
    *,
    title: str,
    body: str,
    link: str = "",
    notify: Mapping[str, Any] | None = None,
    stays_open: bool = False,
    go_on: str = "",
) -> HTMLResponse:
    """The end page of a window at a provider. ``go_on``: the same window goes on to this page of the provider, which comes
    from the settings and never from a request."""
    safe_title = html.escape(str(title or ""))
    safe_body = html.escape(str(body or ""))
    safe_link = html.escape(str(link or ""), quote=True)
    link_html = f'<p><a href="{safe_link}">{"Go on" if go_on else "Return"}</a></p>' if safe_link else ""
    notify_html = ""
    if notify:
        # Same-origin push to the Connection Hub widget that opened this tab:
        # it refreshes immediately, so by the time the user switches back the
        # plan/account cards already reflect the approval. Closing is
        # best-effort — browsers may refuse for a tab with history.
        payload = json.dumps(dict(notify))
        closing = "" if stays_open else "setTimeout(function(){try{window.close()}catch(e){}},1200);"
        if go_on:
            # a moment, so that the page that opened this window hears of it first
            closing = f"setTimeout(function(){{location.replace({_script_text(go_on)})}},400);"
        notify_html = (
            "<script>"
            "try{"
            f"new BroadcastChannel({json.dumps(DELEGATED_TO_KDCUBE_BROADCAST_CHANNEL)})"
            f".postMessage({payload});"
            "}catch(e){}"
            f"{closing}"
            "</script>"
        )
    content = (
        "<!doctype html><html><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        f"<title>{safe_title}</title>"
        "<style>"
        "body{font-family:system-ui,-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;"
        "margin:32px;line-height:1.45;max-width:680px;color:#0f172a}"
        "h1{font-size:24px;margin:0 0 12px}p{color:#475569}"
        "a{color:#0f766e;font-weight:700;text-decoration:none}"
        "</style></head><body>"
        f"<h1>{safe_title}</h1><p>{safe_body}</p>{link_html}{notify_html}</body></html>"
    )
    return HTMLResponse(content=content)


def _returning_session_user(entrypoint: Any, request: Any) -> str:
    """The user of the session in the browser a provider sent back; "" when nobody is signed in.

    The platform attaches the session it verified to a public call too. It also
    takes a sign-in from the address; whoever made the link chose that one, so
    here it counts as nobody.
    """

    if any(extract_auth_tokens_from_query_params(getattr(request, "query_params", None) or {})):
        return ""
    comm = getattr(entrypoint, "comm", None)
    context_user = getattr(getattr(entrypoint, "comm_context", None), "user", None)
    for holder in (comm, context_user):
        user_type = getattr(holder, "user_type", None)
        if str(getattr(user_type, "value", user_type) or "").strip().lower() == "anonymous":
            return ""
    user_id = str(getattr(comm, "user_id", None) or "").strip()
    return "" if user_id == "anonymous" else user_id


def _returning_person(entrypoint: Any, request: Any) -> str:
    """The platform person of that session, as the start of a connection stored them."""

    return _platform_user_id(entrypoint) if _returning_session_user(entrypoint, request) else ""


def _signed_state_person(state: str) -> str:
    """The person a readable signed state names, for the comparison only.

    The callback that uses the state verifies its signature itself; a changed
    name passes this comparison and fails there.
    """

    try:
        return str(peek_state_payload(state).get("user_id") or "").strip()
    except Exception:
        return ""


async def _require_remote_mcp_starter(entrypoint: Any, request: Any, state: str) -> bool:
    """Refuse the return of an outside server's sign-in to anybody but its starter.

    A refused attempt is used up. A missing state cannot identify a returning owner.
    """

    store = BundleStorageRemoteMCPOAuthStateStore(
        _storage_root_or_error(entrypoint),
        secret_store=KDCubeRemoteMCPSecretStore(bundle_id=BUNDLE_ID),
    )
    owner = await store.owner_of(state)
    if not owner:
        return False
    try:
        require_person_who_started(started_by=owner, signed_in=_returning_person(entrypoint, request))
    except ConnectReturnRefused:
        await store.consume(state=state)
        raise
    return True


_SIGN_IN_IS_OVER = frozenset({"oauth_state_missing_or_used", "oauth_state_expired"})
# What a server may name as its reason on the way back (RFC 6749, 8707). Anybody can write there: another word stays out of the log
_SERVER_REASONS = frozenset({
    "access_denied", "invalid_request", "invalid_scope", "invalid_target", "server_error", "temporarily_unavailable",
    "unauthorized_client", "unsupported_response_type"})


async def _service_naming(entrypoint: Any) -> ServiceNames:
    return ServiceNames(await _delegated_to_kdcube_oauth_state_secret(entrypoint))


def _named_projects(value: Any) -> list[str]:
    """The projects a page names, as a list or with commas between them."""
    named = value.split(",") if isinstance(value, str) else value if isinstance(value, (list, tuple)) else []
    return [one.strip() for one in named if isinstance(one, str) and one.strip()][:200]


async def _shown_connector(entrypoint: Any, connector: Any, naming: Optional[ServiceNames] = None) -> Dict[str, Any]:
    """A connection as its owner's page gets it. An address that could hold a key stays here: the page gets the host, and
    the name projects know the service by. Both say nothing for certain while the address can't be read."""
    naming = naming or await _service_naming(entrypoint)
    shown = connector.to_public_dict()
    for tools in (shown.get("tools"), shown.get("pending_tools")):
        for tool in tools or ():
            tool.update(for_page(connector, tool["name"]))
    return {**shown, "endpoint": address_for_others(connector.endpoint),
            "service": naming.of(connector), "address_missing": connector.address_missing}


_WANTS_OWN_APP = frozenset({"oauth_dynamic_client_registration_unavailable", "oauth_provisioned_client_required"})


async def _remote_mcp_start_failed(
    exc: Exception, *, endpoint: str, entrypoint: Any, request: Any, owner: str, connector_id: str
) -> Dict[str, Any]:
    """A sign-in that didn't begin. The log says at which server and why; the address's path and query stay out of it, and
    so does a host whose name could be the key.

    A server that lets us in only by an app its person makes there wants to know where the browser comes back. Without
    that address nobody can make one, so the refusal names it.
    """
    failure = _remote_mcp_failure(exc)
    if failure.get("error") in _WANTS_OWN_APP and (
            back := await _own_app_callback_url(entrypoint, request, owner=owner, connector_id=connector_id)):
        failure["details"] = {**failure.get("details", {}), "oauth_callback_url": back}
    LOGGER.warning("[connection-hub.remote_mcp] sign-in not begun code=%s host=%.253r", failure.get("error"),
                   urlsplit(host_of(endpoint)).hostname or "")
    return failure


def _remote_mcp_return_failed(
    failure: Mapping[str, Any], *, request: Any, state: str, provider_error: str, notify_board: bool = False,
) -> HTMLResponse:
    """The page after a sign-in at an outside server that connected nothing. The reason's code stands in the log only."""
    code = str(failure.get("error") or "remote_mcp_oauth_failed")
    LOGGER.warning(
        "[connection-hub.remote_mcp] sign-in not completed code=%s server_reason=%s state=%s", code,
        provider_error if provider_error in _SERVER_REASONS or not provider_error else "other", state_digest(state) if state else "")
    title = "Not connected"
    if code == "oauth_provider_denied" and provider_error == "access_denied":
        reason = "cancelled"
        body = "You chose not to allow it. Nothing was connected."
    elif code == "oauth_connected_service_refused":
        reason = "refused"
        body = "The service refused the connection."
    elif code in _SIGN_IN_IS_OVER:
        reason = "ended"
        body = "This sign-in is over. Start it again where you began."
    else:
        reason = "failed"
        title, body = "Connection failed", str(failure.get("message") or "It could not be connected. Try again.")
    notify = {
        "type": "remote_mcp.connector.not_connected",
        "reason": reason,
        "state_id": state_digest(state.strip()),
    } if notify_board else None
    return _delegated_to_kdcube_html_done(
        title=title, body=body, link=_request_origin(request), notify=notify, stays_open=True,
    )


def _connect_return_refused(exc: ConnectReturnRefused, *, request: Any, state: str) -> HTMLResponse:
    LOGGER.warning(
        "[connection-hub.connect] return refused code=%s state=%s",
        exc.code,
        state_digest(state) if state else "",
    )
    return _delegated_to_kdcube_html_done(
        title="Connection failed",
        body=exc.reason,
        link=_request_origin(request),
    )


def _delegated_client_capability_payload(request: Any, *, resource: str | None = None) -> list[dict[str, Any]]:
    cfg = oauth_delegated_config(request)
    caps = cfg.capability_map()
    tool_catalog = cfg.resource_tool_catalog(resource)
    out: list[dict[str, Any]] = []
    for grant in cfg.supported_scopes(resource):
        cap = caps.get(grant)
        if cap is None:
            out.append(
                {
                    "grant": grant,
                    "label": grant,
                    "description": "",
                    "tools": [
                        {
                            "name": tool.name,
                            "label": tool.label,
                            "description": tool.description,
                            "grants": list(tool.grants),
                        }
                        for tool in tool_catalog
                        if grant in tool.grants
                    ],
                }
            )
            continue
        out.append(
            {
                "grant": cap.grant,
                "label": cap.label,
                "description": cap.description,
                "tools": [
                    {
                        "name": tool.name,
                        "label": tool.label,
                        "description": tool.description,
                        "grants": list(tool.grants),
                    }
                    for tool in tool_catalog
                    if cap.grant in tool.grants
                ],
            }
        )
    return out


def _identity_link_flow_config(entrypoint: Any, provider: str) -> Dict[str, Any]:
    raw_flows = _identity_config(entrypoint).get("link_flows")
    flows = dict(raw_flows) if isinstance(raw_flows, Mapping) else {}
    raw = flows.get(provider)
    return dict(raw) if isinstance(raw, Mapping) else {}


def _telegram_link_flow_config(entrypoint: Any) -> Dict[str, Any]:
    return _identity_link_flow_config(entrypoint, "telegram")


def _authenticator_selector_cache_config(entrypoint: Any) -> Dict[str, Any]:
    identity = _identity_config(entrypoint)
    raw = identity.get("authenticator_selector_cache")
    if raw is None:
        raw = identity.get("selector_cache")
    cfg = dict(raw or {}) if isinstance(raw, Mapping) else {}
    try:
        ttl_seconds = int(cfg.get("ttl_seconds") or 30)
    except Exception:
        ttl_seconds = 30
    return {
        "enabled": _bool(cfg.get("enabled"), default=True),
        "ttl_seconds": max(1, ttl_seconds),
    }


def _authenticator_selector_cache_key(entrypoint: Any) -> str:
    tenant, project = _runtime_tenant_project(entrypoint)
    return f"kdcube:connection-hub:{tenant}:{project}:authenticators:v1"


async def _invalidate_authenticator_selector_cache(entrypoint: Any) -> None:
    redis = getattr(entrypoint, "redis", None)
    if redis is None:
        return
    try:
        await redis.delete(_authenticator_selector_cache_key(entrypoint))
    except Exception:
        LOGGER.warning("[connection-hub.authenticators] failed to invalidate selector cache", exc_info=True)


async def _cached_authenticator_rows(entrypoint: Any) -> list[dict[str, Any]]:
    cfg = _authenticator_selector_cache_config(entrypoint)
    redis = getattr(entrypoint, "redis", None)
    if redis is None or not cfg["enabled"]:
        return await _authenticator_store(entrypoint).list_rows()

    key = _authenticator_selector_cache_key(entrypoint)
    try:
        cached = await redis.get(key)
        if cached:
            if isinstance(cached, (bytes, bytearray)):
                cached = cached.decode("utf-8")
            rows = json.loads(str(cached))
            if isinstance(rows, list):
                return [dict(row) for row in rows if isinstance(row, Mapping)]
    except Exception:
        LOGGER.warning("[connection-hub.authenticators] failed to read selector cache", exc_info=True)

    rows = await _authenticator_store(entrypoint).list_rows()
    try:
        await redis.setex(
            key,
            int(cfg["ttl_seconds"]),
            json.dumps(rows, ensure_ascii=False, default=str),
        )
    except Exception:
        LOGGER.warning("[connection-hub.authenticators] failed to write selector cache", exc_info=True)
    return rows


async def _bootstrap_descriptor_authenticators(entrypoint: Any) -> int:
    rows = descriptor_authenticator_rows(_identity_config(entrypoint))
    if not rows:
        return 0
    store = _authenticator_store(entrypoint)
    count = 0
    for row in rows:
        await store.upsert_row(
            authenticator_id=str(row.get("authenticator_id") or row.get("id") or "").strip(),
            provider=str(row.get("provider") or "").strip(),
            authority_id=str(row.get("authority_id") or "").strip(),
            label=str(row.get("label") or "").strip(),
            enabled=row.get("enabled") is not False,
            connection_id=str(
                row.get("integration_id")
                or row.get("integrationId")
                or row.get("connection_id")
                or row.get("authenticator_id")
                or row.get("id")
                or ""
            ).strip(),
            role_providing=bool(row.get("role_providing")),
            subject_namespace=str(row.get("subject_namespace") or "").strip(),
            secret_ref=str(row.get("secret_ref") or "").strip(),
            selector=dict(row.get("selector") or {}) if isinstance(row.get("selector"), Mapping) else {},
            verifier=dict(row.get("verifier") or {}) if isinstance(row.get("verifier"), Mapping) else {},
            properties=dict(row.get("properties") or {}) if isinstance(row.get("properties"), Mapping) else {},
        )
        count += 1
    await _invalidate_authenticator_selector_cache(entrypoint)
    return count


async def _ensure_request_authenticators(entrypoint: Any) -> int:
    """The request-authenticator schema, then the descriptor's authenticators, on every Hub load.

    A failed schema setup fails the load visibly (the platform retries it): before, it was only logged, and
    a Hub that lost a concurrent-load race served without bootstrapping its request authenticators. A failing
    descriptor bootstrap is logged, as before.
    """

    await _authenticator_store(entrypoint).ensure_schema()
    try:
        return await _bootstrap_descriptor_authenticators(entrypoint)
    except Exception:
        LOGGER.exception("[connection-hub] on_bundle_load: failed to bootstrap request authenticators")
        return 0




def _same_origin_return_link(*, origin: str, candidate: str) -> str:
    base = str(origin or "").strip()
    value = str(candidate or "").strip()
    if not value:
        return ""
    try:
        base_parts = urlsplit(base)
        value_parts = urlsplit(value)
        base_origin = (
            base_parts.scheme.lower(),
            base_parts.hostname,
            base_parts.port,
        )
        value_origin = (
            value_parts.scheme.lower(),
            value_parts.hostname,
            value_parts.port,
        )
    except ValueError:
        return base
    if base_origin != value_origin:
        return base
    if value_parts.username is not None or value_parts.password is not None:
        return base
    return value


def _append_query(url: str, params: Mapping[str, str]) -> str:
    parts = urlsplit(url)
    existing = parts.query
    extra = urlencode({k: v for k, v in params.items() if v})
    query = f"{existing}&{extra}" if existing and extra else existing or extra
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))


_SECRET_LIKE_KEYS = {"id_token", "cookie", "client_secret", "secret", "secret_ref", "token"}
# Every selectable row below is defined in this app, so assembly.yaml keeps
# ``auth.type: bundle`` for the lookup. The resolved row tells the frontend
# whether it should use Cognito, simple sign-in, or a server-side login lane.
_AUTH_TYPE_FOR_PROVIDER_TYPE = {
    "bundle": "bundle",
    "multi_cognito": "bundle",
    "multi-cognito": "bundle",
    "cognito": "bundle",
    "cognito_id_token": "bundle",
    "simple_idp": "bundle",
    "simple-idp": "bundle",
    "simple": "bundle",
}


def _auth_type_for(provider_type: str) -> str:
    return _AUTH_TYPE_FOR_PROVIDER_TYPE.get(str(provider_type or "").strip().lower(), "")


def _yaml_text(value: Any) -> str:
    import yaml

    return yaml.safe_dump(value, sort_keys=False, default_flow_style=False, allow_unicode=True)


def _provider_yaml_block(provider_id: str, raw_provider: Mapping[str, Any]) -> str:
    """The provider's block as the admin would paste it, with every key that
    carries a secret reference or a cookie name shown as <unchanged>: those
    keys are kept as they are in the file, never shown, never retyped."""
    def scrub(value: Any, key: str = "") -> Any:
        if key.lower() in _SECRET_LIKE_KEYS or key.lower().endswith("_ref"):
            return "<unchanged>"
        if isinstance(value, Mapping):
            return {str(k): scrub(v, str(k)) for k, v in value.items()}
        if isinstance(value, list):
            return [scrub(item) for item in value]
        return value
    return _yaml_text({str(provider_id): scrub(dict(raw_provider))})


def _parse_provider_yaml(raw: Any) -> Dict[str, Any]:
    """The editing buffer as a mapping: `<provider_id>: {...}` or the block
    itself. Problems come back as sentences, never as a traceback."""
    import yaml

    text = str(raw or "")
    if not text.strip():
        return {"ok": False, "error": "yaml_empty", "problems": ["The buffer is empty."]}
    try:
        loaded = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" at line {mark.line + 1}, column {mark.column + 1}" if mark is not None else ""
        return {"ok": False, "error": "yaml_invalid", "problems": [f"The YAML does not parse{where}: {getattr(exc, 'problem', exc)}"]}
    if isinstance(loaded, Mapping) and len(loaded) == 1 and isinstance(next(iter(loaded.values())), Mapping) and "type" not in loaded:
        loaded = next(iter(loaded.values()))
    if not isinstance(loaded, Mapping):
        return {"ok": False, "error": "yaml_not_a_block", "problems": ["The buffer must be one provider block: a mapping with a `type`."]}
    return {"ok": True, "provider": {str(k): v for k, v in loaded.items()}}


def _render_provider_row(authority_id: str, provider_id: str, raw_provider: Mapping[str, Any], *, bundle: str) -> Dict[str, Any]:
    """One provider as the pane shows it, from a block that may not be in
    the file yet: the same whitelist the describer applies."""
    authenticator = raw_provider.get("authenticator")
    authenticator = dict(authenticator) if isinstance(authenticator, Mapping) else {}
    trusted = authenticator.get("trusted_providers")
    primary_client = str(authenticator.get("app_client_id") or "").strip()
    row: Dict[str, Any] = {
        "authority_id": authority_id,
        "provider_id": provider_id,
        "type": str(raw_provider.get("type") or "").strip(),
        "label": str(raw_provider.get("label") or "").strip(),
        "enabled": raw_provider.get("enabled") is not False,
        "authenticator": _authenticator_facts(authenticator),
        "trusted_providers": [
            _pool_row(item, primary=str(item.get("app_client_id") or "").strip() == primary_client)
            for item in (trusted if isinstance(trusted, list) else [])
            if isinstance(item, Mapping)
        ],
        "where": f"bundles.yaml: {bundle}.authority_registry.authorities.{authority_id}.providers.{provider_id}",
        "auth_type": _auth_type_for(str(raw_provider.get("type") or "")),
    }
    input_cfg = raw_provider.get("input")
    issuer_cfg = raw_provider.get("issuer")
    if isinstance(input_cfg, Mapping) and isinstance(input_cfg.get("authenticator_ref"), Mapping):
        ref = input_cfg.get("authenticator_ref") or {}
        row["lane"] = {
            "authenticator_ref": {
                "authority_id": str(ref.get("authority_id") or "").strip(),
                "provider_id": str(ref.get("provider_id") or ref.get("authenticator_id") or "").strip(),
                "bundle_id": str(ref.get("bundle_id") or "").strip(),
            },
            "scopes": [str(x) for x in (input_cfg.get("scopes") or []) if str(x).strip()],
            "groups_claim": str(input_cfg.get("groups_claim") or "").strip(),
            "return_origins": [
                str(x) for x in ((issuer_cfg or {}).get("return_origins") or []) if str(x).strip()
            ] if isinstance(issuer_cfg, Mapping) else [],
        }
    return row


def _switch_fragment(provider_id: str, auth_type: str) -> str:
    return (
        "auth:\n"
        f"  type: {auth_type}\n"
        "  connection_hub:\n"
        f"    provider_id: {provider_id}\n"
    )


def _pool_row(raw: Mapping[str, Any], *, primary: bool = False) -> Dict[str, Any]:
    return {
        "alias": str(raw.get("alias") or "").strip(),
        "kind": str(raw.get("kind") or "cognito").strip(),
        "region": str(raw.get("region") or "").strip(),
        "user_pool_id": str(raw.get("user_pool_id") or raw.get("pool_id") or "").strip(),
        "app_client_id": str(raw.get("app_client_id") or raw.get("client_id") or "").strip(),
        "hosted_ui_domain": str(raw.get("hosted_ui_domain") or "").strip(),
        "primary": bool(primary),
    }


def _authenticator_facts(raw: Mapping[str, Any]) -> Dict[str, Any]:
    """The public facts of an authenticator block: never a token, a cookie
    name, or a secret reference."""
    return {
        key: str(raw.get(key) or "").strip()
        for key in ("type", "region", "user_pool_id", "app_client_id", "hosted_ui_domain", "issuer", "service_client_id")
        if str(raw.get(key) or "").strip()
    }


async def _describe_authorities(entrypoint: Any) -> Dict[str, Any]:
    from kdcube_ai_app.apps.middleware.platform_auth import platform_authenticator_descriptor
    from kdcube_ai_app.auth.bundle.login_lane import accepted_cognito_providers, bundle_login_config

    settings = get_settings()
    bundle = _entrypoint_bundle_id(entrypoint)
    # 1. The platform's selection, and what the runtime built from it.
    platform_auth: Dict[str, Any] = {}
    try:
        platform_auth = dict(settings.connection_hub_platform_auth_config() or {})
    except Exception:
        platform_auth = {}
    descriptor: Dict[str, Any] = {}
    try:
        descriptor = dict(platform_authenticator_descriptor(settings) or {})
    except Exception:
        descriptor = {}
    login_cfg = None
    try:
        login_cfg = bundle_login_config(settings)
    except Exception:
        login_cfg = None
    pools: list[Dict[str, Any]] = []
    if login_cfg is not None:
        try:
            for cfg in accepted_cognito_providers(login_cfg, settings):
                pools.append(_pool_row(
                    {
                        "alias": getattr(cfg, "alias", ""),
                        "kind": getattr(cfg, "kind", "cognito"),
                        "region": getattr(cfg, "region", ""),
                        "user_pool_id": getattr(cfg, "user_pool_id", ""),
                        "app_client_id": getattr(cfg, "app_client_id", ""),
                        "hosted_ui_domain": getattr(cfg, "hosted_ui_domain", "") or "",
                    },
                    primary=bool(login_cfg.client_id and getattr(cfg, "app_client_id", "") == login_cfg.client_id),
                ))
        except Exception:
            pools = []
    selected_provider_id = str(platform_auth.get("provider_id") or "").strip()
    selected_authority_id = str(platform_auth.get("authority_id") or "").strip()
    platform_row: Dict[str, Any] = {
        "authority_id": selected_authority_id,
        "provider_id": selected_provider_id,
        "provider_type": str(platform_auth.get("provider_type") or "").strip(),
        "authenticator": str(descriptor.get("provider") or "").strip(),
        "authenticator_id": str(descriptor.get("authenticator_id") or "").strip(),
        "selected_by": str(descriptor.get("source") or "").strip(),
        "server_side_login": login_cfg is not None,
        "login_authenticator": (
            {
                "type": login_cfg.authenticator_type,
                "issuer_url": login_cfg.issuer_url,
                "client_id": login_cfg.client_id,
                "hosted_ui_domain": login_cfg.hosted_ui_domain,
            }
            if login_cfg is not None
            else {}
        ),
        "pools": pools,
        "where": "assembly.yaml: auth.connection_hub.provider_id (auth.type: bundle selects an app-defined entry)",
    }
    # 2. Every authority and provider this app's registry declares.
    registry = authority_registry_config(getattr(entrypoint, "bundle_props", None) or {})
    authorities_out: list[Dict[str, Any]] = []
    raw_authorities = registry.get("authorities") if isinstance(registry, Mapping) else None
    for authority_id, raw_authority in (raw_authorities or {}).items() if isinstance(raw_authorities, Mapping) else []:
        if not isinstance(raw_authority, Mapping):
            continue
        providers_out: list[Dict[str, Any]] = []
        raw_providers = raw_authority.get("providers")
        for provider_id, raw_provider in (raw_providers or {}).items() if isinstance(raw_providers, Mapping) else []:
            if not isinstance(raw_provider, Mapping):
                continue
            authenticator = raw_provider.get("authenticator")
            authenticator = dict(authenticator) if isinstance(authenticator, Mapping) else {}
            trusted = authenticator.get("trusted_providers")
            primary_client = str(authenticator.get("app_client_id") or "").strip()
            row: Dict[str, Any] = {
                "authority_id": str(authority_id),
                "provider_id": str(provider_id),
                "type": str(raw_provider.get("type") or "").strip(),
                "label": str(raw_provider.get("label") or "").strip(),
                "enabled": raw_provider.get("enabled") is not False,
                "platform": str(authority_id) == selected_authority_id and str(provider_id) == selected_provider_id,
                "authenticator": _authenticator_facts(authenticator),
                "trusted_providers": [
                    _pool_row(item, primary=str(item.get("app_client_id") or "").strip() == primary_client)
                    for item in (trusted if isinstance(trusted, list) else [])
                    if isinstance(item, Mapping)
                ],
                "where": f"bundles.yaml: {bundle}.authority_registry.authorities.{authority_id}.providers.{provider_id}",
                "yaml": _provider_yaml_block(str(provider_id), raw_provider),
                "auth_type": _auth_type_for(str(raw_provider.get("type") or "")),
            }
            input_cfg = raw_provider.get("input")
            issuer_cfg = raw_provider.get("issuer")
            if isinstance(input_cfg, Mapping) and isinstance(input_cfg.get("authenticator_ref"), Mapping):
                ref = input_cfg.get("authenticator_ref") or {}
                row["lane"] = {
                    "authenticator_ref": {
                        "authority_id": str(ref.get("authority_id") or "").strip(),
                        "provider_id": str(ref.get("provider_id") or ref.get("authenticator_id") or "").strip(),
                        "bundle_id": str(ref.get("bundle_id") or "").strip(),
                    },
                    "scopes": [str(x) for x in (input_cfg.get("scopes") or []) if str(x).strip()],
                    "groups_claim": str(input_cfg.get("groups_claim") or "").strip(),
                    "return_origins": [
                        str(x) for x in ((issuer_cfg or {}).get("return_origins") or []) if str(x).strip()
                    ] if isinstance(issuer_cfg, Mapping) else [],
                }
            providers_out.append(row)
        authorities_out.append({
            "authority_id": str(authority_id),
            "label": str(raw_authority.get("label") or "").strip(),
            "platform": bool(raw_authority.get("platform")) or str(authority_id) == selected_authority_id,
            "providers": providers_out,
        })
    # The switch: one two-line change per provider of the platform authority.
    switch_options: list[Dict[str, Any]] = []
    for authority in authorities_out:
        if str(authority.get("authority_id")) != selected_authority_id:
            continue
        for row in authority.get("providers") or []:
            if row.get("enabled") is False or not row.get("auth_type"):
                continue
            switch_options.append({
                "provider_id": row["provider_id"],
                "type": row.get("type", ""),
                "label": row.get("label", ""),
                "auth_type": row["auth_type"],
                "current": bool(row.get("platform")),
                "yaml": _switch_fragment(row["provider_id"], row["auth_type"]),
            })
    platform_row["switch_options"] = switch_options
    platform_row["switch_where"] = "assembly.yaml, the two lines auth.type and auth.connection_hub.provider_id; keep bundle_id and authority_id; then refresh the runtime"
    # 3. What apps registered when they loaded.
    discovered: list[Dict[str, Any]] = []
    redis = getattr(entrypoint, "redis", None)
    if redis is not None:
        try:
            from kdcube_ai_app.infra.plugin.authority_discovery import (
                list_authority_providers,
            )

            tenant, project = _runtime_tenant_project(entrypoint)
            for spec in await list_authority_providers(
                redis=redis,
                tenant=tenant,
                project=project,
            ):
                item = spec.to_dict()
                item.pop("metadata", None)
                discovered.append(item)
        except Exception:
            discovered = []
    return {"ok": True, "platform": platform_row, "authorities": authorities_out, "discovered": discovered}


def _agent_conversation(request: Any, client_id: str) -> str:
    """The conversation a resident agent's gateway call names, for its consent link; "" for other clients."""
    from connection_hub.delegated_credentials.consent_denial import request_conversation_id

    return request_conversation_id(request) if str(client_id or "").startswith("kdcube-agent:") else ""


def _consent_conversation(payload: Mapping[str, Any]) -> Dict[str, Any]:
    """The conversation a hosted agent's consent was raised in, as its link names it."""
    conversation_id = str(payload.get("conversation_id") or "").strip()
    if not conversation_id:
        return {}
    epoch = payload.get("conversation_epoch")
    try:
        epoch = int(epoch) if epoch not in (None, "") else None
    except (TypeError, ValueError):
        raise ValueError("conversation_epoch must be an integer") from None
    return {"conversation_id": conversation_id, "conversation_epoch": epoch}


_DESCRIPTOR_PUBLICATION = DescriptorControlPublication()


async def _publish_descriptor_control_first(
    entrypoint: Any, service: Any, user: Mapping[str, Any], *, control_id: str, holder_subject: str,
    debounce: bool,
) -> Optional[DescriptorPublication]:
    """Ask the agent's application to publish its descriptor before an administrator reads or saves it.

    None when the request is not about an application's shared descriptor
    Control. Called outside any Card key: the platform's publisher takes the
    application's publication lock and calls this Hub back.
    """

    if not holder_subject:
        return None
    target = await service.descriptor_control_target(
        user, control_id=control_id, holder_subject=holder_subject)
    if target is None:
        return None
    tenant, project = _runtime_tenant_project(entrypoint)
    if (target.tenant, target.project) != (tenant, project):
        return DescriptorPublication("unavailable")
    from kdcube_ai_app.apps.chat.sdk.infra.descriptor_control_publisher import (
        get_current_descriptor_control_publisher,
    )

    # A catalog move (another application's reload) asks again inside the debounce window.
    try:
        catalog_version = await service.active_catalog_version()
    except Exception:  # noqa: BLE001 - an unreadable catalog: a debounced ask stays per agent
        catalog_version = ""
    return await _DESCRIPTOR_PUBLICATION.publish_first(
        get_current_descriptor_control_publisher(), tenant=tenant, project=project,
        application=target.application, agent=target.agent, debounce=debounce,
        catalog_version=catalog_version)


def _shared_control_publisher(entrypoint: Any) -> Callable[[str], Awaitable[str]]:
    """Ask an agent's application, in this runtime, to publish its shared descriptor Control.

    The migration calls it before taking any Card key. An agent of another
    tenant or project, or an issuer_ref that names no single agent, is
    ``unavailable``; the platform's answer is returned as is.
    """

    async def publish(issuer_ref: str) -> str:
        from connection_hub.delegated_credentials.application_resources import ApplicationResource
        from kdcube_ai_app.apps.chat.sdk.infra.descriptor_control_publisher import (
            get_current_descriptor_control_publisher,
        )

        try:
            target = ApplicationResource.parse(issuer_ref)
        except ValueError:
            return "unavailable"
        tenant, project = _runtime_tenant_project(entrypoint)
        if (target.tenant, target.project) != (tenant, project) or "*" in (target.application, target.agent):
            return "unavailable"
        publication = await _DESCRIPTOR_PUBLICATION.publish_first(
            get_current_descriptor_control_publisher(), tenant=tenant, project=project,
            application=target.application, agent=target.agent, debounce=False)
        return publication.state

    return publish


async def _owner_save_after_publication(
    entrypoint: Any, service: Any, user: Mapping[str, Any], result: Any, *, access_id: str, holder_subject: str,
    save: Callable[[], Awaitable[Any]],
) -> Any:
    """The owner's Save of an Agent Card whose shared Control only a publication can make current.

    The Hub re-pins or re-expands a Control whose catalog moved; when it
    cannot (an entry the Control holds was removed), the package answers
    ``agent_descriptor_control_needs_publication``. Here, before any Card key,
    the agent's application is asked to publish (single-flight per agent), and
    the Save runs once more. A publication that narrowed the Control under the
    owner's choice answers ``descriptor_control_changed``, naming what it removed.
    """

    from connection_hub.delegated_credentials.controls.descriptor_publication import removed_control_entries
    from connection_hub.delegated_credentials.descriptor_control_current import NEEDS_PUBLICATION

    if holder_subject or not isinstance(result, dict) or result.get("error") != NEEDS_PUBLICATION:
        return result
    owned = await service.owner_descriptor_control(user, access_id=access_id)
    if owned is None:
        return result
    target, before = owned
    tenant, project = _runtime_tenant_project(entrypoint)
    if (target.tenant, target.project) != (tenant, project):
        return result
    from kdcube_ai_app.apps.chat.sdk.infra.descriptor_control_publisher import (
        get_current_descriptor_control_publisher,
    )

    try:
        catalog_version = await service.active_catalog_version()
    except Exception:  # noqa: BLE001 - the ask stays per agent
        catalog_version = ""
    publication = await _DESCRIPTOR_PUBLICATION.publish_first(
        get_current_descriptor_control_publisher(), tenant=tenant, project=project,
        application=target.application, agent=target.agent, debounce=False, catalog_version=catalog_version)
    if not publication.current:
        return result
    retried = await save()
    if publication.changed and isinstance(retried, dict) and retried.get("ok") is False:
        after = await service.owner_descriptor_control(user, access_id=access_id)
        removed = removed_control_entries(before, after[1]) if after is not None else []
        if removed:
            return descriptor_control_changed_refusal(publication, removed=removed)
    return retried


async def _with_descriptor_publication(
    service: Any, result: Any, publication: Optional[DescriptorPublication], *, control_id: str,
    holder_subject: str,
) -> Any:
    """Add what the application answered, and the revision and time of the Control shown."""

    if publication is None or not isinstance(result, dict) or result.get("ok") is False:
        return result
    access = result.get("access") if isinstance(result.get("access"), Mapping) else {}
    view = publication.to_dict(
        published_revision=access.get("card_revision"),
        published_at=await service.descriptor_control_revision_time(
            control_id=control_id, holder_subject=holder_subject),
    )
    result["descriptor_publication"] = view
    for key in ("card", "control_card", "access"):
        if isinstance(result.get(key), dict):
            result[key]["descriptor_publication"] = view
    return result


def _removed_outside_control(payload: Mapping[str, Any]) -> Optional[Dict[str, Dict[str, list]]]:
    """``removed_outside_control``: resource -> namespace -> operations the owner removes from the Card."""
    raw = payload.get("removed_outside_control")
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise ValueError("removed_outside_control must be an object")
    out: Dict[str, Dict[str, list]] = {}
    for resource, namespaces in raw.items():
        if not isinstance(namespaces, Mapping):
            raise ValueError("removed_outside_control entries must be objects")
        out[str(resource)] = {str(namespace): [str(op) for op in (operations or []) if str(op or "").strip()]
                              for namespace, operations in namespaces.items()
                              if isinstance(operations, (list, tuple))}
    return out


# The web apps that serve bundles in a KDCube process, the processor first. Read from
# ``sys.modules`` only: a module this process did not load is never imported here.
_SERVING_APP_MODULES = ("kdcube_ai_app.apps.chat.proc.web_app", "kdcube_ai_app.apps.chat.ingress.web_app")


def _serving_process_app() -> Any:
    """The web app of the process this code runs in, for an in-process carrier."""
    import sys
    from starlette.datastructures import State

    for name in _SERVING_APP_MODULES:
        app = getattr(sys.modules.get(name), "app", None)
        if isinstance(getattr(app, "state", None), State):
            return app
    return SimpleNamespace(state=State())


def _runtime_tenant_project(entrypoint: Any) -> tuple[str, str]:
    ident = entrypoint.runtime_identity()
    tenant = str(ident.get("tenant") or "default").strip()
    project = str(ident.get("project") or "default").strip()
    return tenant, project


def _entrypoint_bundle_id(entrypoint: Any, default: str = BUNDLE_ID) -> str:
    spec = getattr(getattr(entrypoint, "config", None), "ai_bundle_spec", None)
    return str(
        getattr(spec, "id", None)
        or getattr(spec, "bundle_id", None)
        or default
        or ""
    ).strip()


async def _publish_platform_settings_edit(
    entrypoint: Any,
    *,
    edit: Any,
    reason: str,
) -> Dict[str, Any]:
    """Wake the services that own the changed settings after a file edit."""
    if not tuple(getattr(edit, "changed", ()) or ()):
        return {"ok": True, "event_id": "", "subscribers": 0}
    from kdcube_ai_app.infra.platform_settings.updates import publish_platform_settings_update

    tenant, project = _runtime_tenant_project(entrypoint)
    redis = getattr(entrypoint, "redis", None) or get_async_redis_client(get_settings().REDIS_URL)
    event = await publish_platform_settings_update(
        redis,
        tenant=tenant,
        project=project,
        section="auth",
        scope=str(getattr(edit, "scope", "") or "").strip(),
        changed=tuple(getattr(edit, "changed", ()) or ()),
        reason=reason,
        actor=_platform_user_id(entrypoint) or _target_user_id(entrypoint),
    )
    return {
        "ok": True,
        "event_id": event.event_id,
        "subscribers": int(event.subscriber_count or 0),
    }


def _platform_claim_url(
    entrypoint: Any,
    *,
    request: Any,
    challenge_id: str,
    request_origin: str = "",
) -> str:
    cfg = _telegram_link_flow_config(entrypoint)
    template = str(cfg.get("platform_claim_url") or "").strip()
    if template:
        return template.replace("{challenge_id}", challenge_id)
    origin = str(request_origin or "").strip() or _request_origin(request)
    if not origin:
        return ""
    tenant, project = _runtime_tenant_project(entrypoint)
    url = (
        f"{origin}/api/integrations/bundles/{tenant}/{project}/"
        f"{BUNDLE_ID}/public/widgets/connections_settings"
    )
    return _append_query(url, {"claim_challenge": challenge_id})


async def _bundle_secret_value(
    entrypoint: Any,
    *,
    secret_path: str,
    trace_scope: str = "",
    warn_missing: bool = True,
) -> str:
    resolved_bundle_id = _entrypoint_bundle_id(entrypoint)
    descriptor_key = f"bundles.{resolved_bundle_id}.secrets.{secret_path}"
    token = str(await get_secret(f"b:{secret_path}", bundle_id=resolved_bundle_id) or "").strip()
    if token:
        LOGGER.info(
            "[connection-hub.secrets] secret resolved scope=%s descriptor_key=%s bundle_id=%s",
            trace_scope,
            descriptor_key,
            resolved_bundle_id,
        )
        return token
    if warn_missing:
        LOGGER.warning(
            "[connection-hub.secrets] secret not configured scope=%s descriptor_key=%s bundle_id=%s",
            trace_scope,
            descriptor_key,
            resolved_bundle_id,
        )
    return ""


async def _authenticator_secret_value(
    entrypoint: Any,
    *,
    secret_ref: str,
    authenticator_id: str = "",
    provider: str = "",
    trace_scope: str = "",
    warn_missing: bool = True,
) -> str:
    del provider
    del authenticator_id
    secret_path = str(secret_ref or "").strip()
    if not secret_path:
        return ""
    return await _bundle_secret_value(
        entrypoint,
        secret_path=secret_path,
        trace_scope=trace_scope,
        warn_missing=warn_missing,
    )


async def _authenticator_secret_configured(
    entrypoint: Any,
    *,
    secret_ref: str,
    authenticator_id: str = "",
    trace_scope: str,
) -> bool:
    secret_path = str(secret_ref or "").strip()
    if not secret_path:
        return False
    token = await _authenticator_secret_value(
        entrypoint,
        secret_ref=secret_path,
        authenticator_id=authenticator_id,
        trace_scope=trace_scope,
        warn_missing=False,
    )
    return bool(token)


async def _validate_telegram_init_data_any(
    entrypoint: Any,
    *,
    init_data: str,
    authority_id: str = "",
    authenticator_id: str = "",
    trace_scope: str,
) -> tuple[Any, str, str, str, str]:
    last_error = ""
    rows = matching_authenticator_rows(
        _identity_config(entrypoint),
        "telegram",
        authority_id=authority_id,
        authenticator_id=authenticator_id,
        stored_rows=await _cached_authenticator_rows(entrypoint),
    )
    if (authority_id or authenticator_id) and not rows:
        selector = authenticator_id or authority_id
        return None, "", "", "", f"authenticator_not_configured:{selector}"
    for row in rows:
        auth_id = str(row.get("authenticator_id") or "telegram").strip()
        token = await _authenticator_secret_value(
            entrypoint,
            secret_ref=str(row.get("secret_ref") or "").strip(),
            authenticator_id=auth_id,
            provider="telegram",
            trace_scope=f"{trace_scope}.{auth_id}",
            warn_missing=False,
        )
        if not token:
            last_error = "telegram_bot_token_not_configured"
            continue
        try:
            props = row.get("properties") if isinstance(row.get("properties"), Mapping) else {}
            definition = props.get("definition") if isinstance(props.get("definition"), Mapping) else {}
            raw_max_age = (
                definition.get("web_app_auth_max_age_seconds")
                if isinstance(definition, Mapping)
                else None
            )
            if raw_max_age is None:
                raw_max_age = props.get("web_app_auth_max_age_seconds")
            verified = validate_telegram_init_data(
                init_data,
                bot_token=token,
                max_age_seconds=int(raw_max_age or 86400),
            )
            return (
                verified,
                auth_id,
                str(row.get("connection_id") or auth_id).strip(),
                str(row.get("authority_id") or "").strip(),
                "",
            )
        except Exception as exc:
            # The reason is returned to the caller as its message: a code,
            # never the exception text.
            LOGGER.info(
                "[connection-hub.telegram] init data rejected by authenticator=%s error=%s",
                auth_id,
                type(exc).__name__,
            )
            last_error = "telegram_init_data_invalid"
    return None, "", "", "", last_error


def _auth_selector_hints_from_request_payload(request: Any, payload: Mapping[str, Any]) -> Dict[str, str]:
    def _direct(*keys: str) -> str:
        for key in keys:
            value = payload.get(key)
            if str(value or "").strip():
                return str(value).strip()
        return ""

    hints: Dict[str, str] = {
        "authority_id": _direct("auth_authority_id", "authority_id", "authAuthorityId", "authorityId"),
        "authenticator_id": _direct("authenticator_id", "authAuthenticatorId", "authenticatorId"),
        "provider": _direct("auth_provider", "provider", "authProvider"),
    }
    headers = getattr(request, "headers", {}) or {}
    header_keys = {
        "authority_id": ("x-kdcube-auth-authority-id", "x-kdcube-auth-authority"),
        "authenticator_id": ("x-kdcube-auth-authenticator-id",),
        "provider": ("x-kdcube-auth-provider", "x-kdcube-auth-provider-id"),
    }
    for target, keys in header_keys.items():
        if hints[target]:
            continue
        for key in keys:
            try:
                value = headers.get(key)
            except Exception:
                value = None
            if str(value or "").strip():
                hints[target] = str(value).strip()
                break
    query = getattr(request, "query_params", {}) or {}
    query_keys = {
        "authority_id": ("auth_authority_id", "authority_id", "kdcube_auth_authority_id"),
        "authenticator_id": ("authenticator_id", "auth_authenticator_id", "kdcube_auth_authenticator_id"),
        "provider": ("auth_provider", "provider", "kdcube_auth_provider"),
    }
    for target, keys in query_keys.items():
        if hints[target]:
            continue
        for key in keys:
            try:
                value = query.get(key)
            except Exception:
                value = None
            if str(value or "").strip():
                hints[target] = str(value).strip()
                break
    return hints


async def _may_sign_in(entrypoint: Any, platform_user_id: str) -> bool | None:
    """Whether the platform's own account record lets this person in now; None when it can't be read.

    An outside identity stays linked when its person's account is switched off, so whoever takes a link for a person asks
    this first, each time. A way of signing in whose people the platform keeps no records of has no such switch.
    """
    from kdcube_ai_app.apps.chat.sdk.identity_authority import (
        PlatformAuthorityResolutionError, resolve_native_platform_identity,
    )
    from kdcube_ai_app.apps.middleware.platform_auth import platform_authenticator_descriptor

    tenant, project = _runtime_tenant_project(entrypoint)
    try:
        if dict(platform_authenticator_descriptor(get_settings()) or {}).get("provider") != "bundle":
            return True
        await resolve_native_platform_identity(tenant=tenant, project=project, platform_user_id=platform_user_id)
    except PlatformAuthorityResolutionError as exc:
        return None if exc.status_code == 503 else False
    except Exception as exc:  # noqa: BLE001 - whatever it is, nobody knows, and then nobody is let through
        LOGGER.warning("[connection-hub.identity] account lookup failed error=%s", type(exc).__name__)
        return None
    return True


def _linked_person_refused(may: bool | None, **about: Any) -> Dict[str, Any]:
    """The answer for a link whose person may not sign in (False), or of whom nobody can tell (None)."""
    if may is None:
        return {"ok": False, "error": "identity_check_unavailable", "retryable": True, "status": 503,
                "message": "Whether this person may sign in can't be checked right now. Try again in a minute.", **about}
    return {"ok": False, "error": "identity_not_linked", "reason": "account_not_active", **about}


async def _authenticate_linked_request(entrypoint: Any, **kwargs: Any) -> Dict[str, Any]:
    """Every request signed by an outside identity comes through here. A linked identity acts as its person, so without
    an active account it is refused as a whole, never let in as an identity without a person."""
    result = dict(await authenticate_request_with_authenticators(entrypoint, **kwargs) or {})
    person = str(result.get("platform_user_id") or "").strip()
    if not result.get("ok") or not person:
        return result
    may = await _may_sign_in(entrypoint, person)
    if may:
        return result
    provider = result.get("provider") or ""
    refused = _linked_person_refused(may, authenticated=False, provider=provider,
                                     authority_id=result.get("authority_id") or "")
    if may is False:
        refused.update(error="linked_account_not_active", message="This person can't sign in here now.")
    LOGGER.info("[connection-hub.request_authenticate] declined provider=%s error=%s", provider, refused["error"])
    return refused


async def _authenticate_request_context(
    entrypoint: Any,
    *,
    request: Any = None,
    payload: Optional[Mapping[str, Any]] = None,
    trace_scope: str = "request",
) -> Dict[str, Any]:
    if request is not None:
        envelope = await RequestEnvelope.from_request(request, include_body=False)
        envelope_data = envelope.to_dict()
        if payload:
            envelope_data["body_text"] = json.dumps(dict(payload), ensure_ascii=False)
    elif isinstance(payload, Mapping) and isinstance(payload.get("request"), Mapping):
        envelope_data = dict(payload.get("request") or {})
    else:
        envelope_data = dict(payload or {})
    return await _authenticate_linked_request(
        entrypoint,
        request_envelope=envelope_data,
        edge_store=_edge_store(entrypoint),
        identity_config=_identity_config(entrypoint),
        stored_authenticators=await _cached_authenticator_rows(entrypoint),
        secret_resolver=lambda **kw: _authenticator_secret_value(
            entrypoint,
            trace_scope=f"{trace_scope}.{kw.get('authenticator_id') or kw.get('provider') or 'authenticator'}",
            **kw,
        ),
    )


def _authenticated_platform_request_context(entrypoint: Any) -> Dict[str, Any]:
    """Authentication result for a direct, host-authenticated platform call.

    Public bundle APIs still arrive with KDCube's trusted invocation context.
    A direct platform user can therefore claim a live Data Bus session without
    re-authenticating the browser cookie through Connection Hub's external
    authenticator registry.  An externally issued authority remains on the
    external-authenticator path even when it projects a linked platform user.
    """
    authority = _entrypoint_identity_authority(entrypoint)
    authority_id = str(
        authority.get("authority_id")
        or authority.get("issuer_authority_id")
        or authority.get("authority")
        or ""
    ).strip()
    context_user = getattr(getattr(entrypoint, "comm_context", None), "user", None)
    raw_user_type = getattr(context_user, "user_type", None)
    user_type = str(getattr(raw_user_type, "value", raw_user_type) or "").strip().lower()
    if user_type not in {"registered", "paid", "privileged"}:
        return {}

    platform_authority_ids = _platform_authority_ids(entrypoint)
    comm = getattr(entrypoint, "comm", None)
    platform_user_id = str(
        authority.get("platform_user_id")
        or getattr(context_user, "user_id", None)
        or getattr(comm, "user_id", None)
        or ""
    ).strip()
    if not platform_user_id or platform_user_id == "anonymous":
        return {}
    actor_user_id = str(authority.get("actor_user_id") or "").strip()
    if authority_id and authority_id not in platform_authority_ids:
        return {}
    if actor_user_id and actor_user_id != platform_user_id:
        return {}
    roles, permissions = _entrypoint_user_roles_permissions(entrypoint)
    resolved = resolve_principal_roles(
        platform_user_id=platform_user_id,
        identity_config=_identity_config(entrypoint),
    )
    roles = _dedupe(roles + _safe_list(resolved.get("roles")))
    permissions = _dedupe(permissions + _safe_list(resolved.get("permissions")))
    projected_authority = {
        **authority,
        "authority_id": "platform",
        "actor_user_id": platform_user_id,
        "platform_user_id": platform_user_id,
        "platform_roles": roles,
        "platform_permissions": permissions,
    }
    return {
        "ok": True,
        "authenticated": True,
        "provider": "platform",
        "provider_subject": platform_user_id,
        "actor_user_id": platform_user_id,
        "platform_user_id": platform_user_id,
        "authority_id": "platform",
        "selected_authenticator": "platform_session",
        "linked": True,
        "identity_authority": projected_authority,
    }


def _challenge_live_event(challenge: Mapping[str, Any] | None) -> Dict[str, Any]:
    metadata = challenge.get("metadata") if isinstance(challenge, Mapping) else {}
    if not isinstance(metadata, Mapping):
        return {}
    live_event = metadata.get("live_event")
    return dict(live_event) if isinstance(live_event, Mapping) else {}


def _edge_provider(edge: Mapping[str, Any] | None, challenge: Mapping[str, Any] | None = None) -> str:
    source = edge_actor(edge or {})
    return str(source.get("provider") or (challenge or {}).get("provider") or "").strip()


def _edge_subject(edge: Mapping[str, Any] | None, challenge: Mapping[str, Any] | None = None) -> str:
    source = edge_actor(edge or {})
    return str(source.get("subject") or (challenge or {}).get("provider_subject") or "").strip()


# A service-only reverse lookup (platform user -> provider subject).
# It discloses one provider subject per platform user, so it is open only to a
# registered admission service whose resources name that provider, verified by
# its HMAC peer proof; the request's user session is never consulted.
IDENTITY_SUBJECT_LOOKUP_OPERATION = "identity_provider_subject_resolve"
# A token-less, domain-separated signature of its own (no delegated token is
# presented): it cannot be confused with a delegated-admission proof.
IDENTITY_SUBJECT_LOOKUP_DOMAIN = "connection-hub.identity-provider-subject.v1"
IDENTITY_SUBJECT_LOOKUP_MIN_SECRET_BYTES = 32


def identity_subject_lookup_signature(*, secret: str, service_id: str, timestamp: str, nonce: str,
                                      platform_user_id: str, provider: str) -> str:
    """HMAC-SHA256 over the domain, service, time, nonce, operation, resource and request digest."""
    message = "\n".join([
        IDENTITY_SUBJECT_LOOKUP_DOMAIN, str(service_id), str(timestamp), str(nonce),
        IDENTITY_SUBJECT_LOOKUP_OPERATION, identity_subject_lookup_resource(provider),
        identity_subject_lookup_digest(platform_user_id=platform_user_id, provider=provider),
    ]).encode("utf-8")
    return hmac.new(str(secret).encode("utf-8"), message, hashlib.sha256).hexdigest()


def identity_subject_lookup_resource(provider: str) -> str:
    return f"urn:kdcube:identity:provider-subject:{str(provider or '').strip().lower()}"


def identity_subject_lookup_digest(*, platform_user_id: str, provider: str) -> str:
    body = json.dumps({"platform_user_id": str(platform_user_id or "").strip(),
                       "provider": str(provider or "").strip().lower()},
                      sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _identity_subject_audit(service_id: str, platform_user_id: str, provider: str, outcome: str) -> None:
    # Never the provider subject itself.
    LOGGER.info(
        "[connection-hub.identity_provider_subject_resolve] service=%s platform_user=%s provider=%s outcome=%s",
        service_id, platform_user_id, provider, outcome,
    )


async def _identity_provider_subject_resolve(entrypoint: Any, payload: Mapping[str, Any],
                                             *, now: int | None = None) -> Dict[str, Any]:
    platform_user = str(payload.get("platform_user_id") or "").strip()
    provider = str(payload.get("provider") or "").strip().lower()
    raw_proof = payload.get("service_proof")
    proof = {key: str((raw_proof or {}).get(key) or "") for key in ("service_id", "timestamp", "nonce", "signature")} \
        if isinstance(raw_proof, Mapping) else {"service_id": "", "timestamp": "", "nonce": "", "signature": ""}
    service_id = proof["service_id"]
    if not platform_user or not provider:
        return {"ok": False, "error": "identity_provider_subject_resolve_requires_user_and_provider", "status": 400}
    if not service_id or not proof["signature"] or not proof["nonce"]:
        _identity_subject_audit(service_id, platform_user, provider, "no_service_proof")
        return {"ok": False, "error": "identity_lookup_requires_service_proof", "status": 403}
    config = AdmissionConfig.from_connections(_connections_config(entrypoint))
    service = config.service(service_id) if config.enabled else None
    resource = identity_subject_lookup_resource(provider)
    authenticators = [
        row for row in matching_authenticator_rows(
            _identity_config(entrypoint), provider, stored_rows=await _cached_authenticator_rows(entrypoint))
        if row.get("enabled") is not False
    ]
    if service is None or not service.allows_resource(resource) or not authenticators:
        _identity_subject_audit(service_id, platform_user, provider, "not_permitted")
        return {"ok": False, "error": "identity_lookup_not_permitted", "status": 403}
    # The key that verifies this service is that service's own row secret.
    secret = await _bundle_secret_value(
        entrypoint, secret_path=service.secret_ref,
        trace_scope=f"identity_provider_subject.service.{service.service_id}", warn_missing=True)
    reason = ""
    try:
        issued_at = int(proof["timestamp"])
    except ValueError:
        issued_at, reason = 0, "timestamp_invalid"
    current = int(time.time()) if now is None else int(now)
    if len(secret.encode("utf-8")) < IDENTITY_SUBJECT_LOOKUP_MIN_SECRET_BYTES:
        reason = "service_secret_unavailable"
    elif not reason and abs(current - issued_at) > max(1, config.max_clock_skew_seconds):
        reason = "timestamp_outside_window"
    elif not reason:
        expected = identity_subject_lookup_signature(
            secret=secret, service_id=service_id, timestamp=proof["timestamp"], nonce=proof["nonce"],
            platform_user_id=platform_user, provider=provider)
        if not hmac.compare_digest(expected, proof["signature"]):
            reason = "signature_invalid"
    if reason:
        _identity_subject_audit(service_id, platform_user, provider, f"proof_refused:{reason}")
        return {"ok": False, "error": "identity_lookup_proof_invalid", "reason": reason, "status": 403}
    # One use per proof, across every process (no in-process state).
    redis = getattr(entrypoint, "redis", None) or get_async_redis_client(get_settings().REDIS_URL)
    if not await redis.set(f"connection_hub:identity_subject_nonce:{service_id}:{proof['nonce']}", "1",
                           nx=True, ex=config.nonce_ttl_seconds):
        _identity_subject_audit(service_id, platform_user, provider, "proof_replayed")
        return {"ok": False, "error": "identity_lookup_proof_replayed", "status": 403}
    # Typed platform id: matched exactly, never parsed as an actor id. Read every time.
    subjects = sorted({
        str(edge_actor(edge).get("subject") or "").strip()
        for edge in _edge_store(entrypoint).list_edges(target_user_id=platform_user, source_provider=provider)
    } - {""})
    if not subjects:
        _identity_subject_audit(service_id, platform_user, provider, "not_linked")
        return {"ok": False, "error": "identity_not_linked", "provider": provider}
    if len(subjects) > 1:
        _identity_subject_audit(service_id, platform_user, provider, "ambiguous")
        return {"ok": False, "error": "identity_lookup_ambiguous", "provider": provider}
    may = await _may_sign_in(entrypoint, platform_user)
    if not may:
        _identity_subject_audit(service_id, platform_user, provider, "account_unread" if may is None else "account_not_active")
        return _linked_person_refused(may, provider=provider)
    _identity_subject_audit(service_id, platform_user, provider, "resolved")
    return {"ok": True, "provider": provider, "provider_subject": subjects[0]}


# One person confirms one action on their own device, and Hub issues
# nothing (connection_hub.delegated_credentials.action_confirmation). A
# registered admission service whose resources name the action-confirmation
# resource creates and polls one, with its own one-use HMAC proof; only the
# person it names reads it and decides it, signed in to Hub as themselves.
ACTION_CONFIRMATION_PAGE = "public/widgets/connections_settings"


def _action_confirmation_audit(service_id: str, operation: str, outcome: str) -> None:
    LOGGER.info("[connection-hub.action_confirmation] service=%s operation=%s outcome=%s",
                service_id, operation, outcome)


def _action_confirmation_store(entrypoint: Any) -> "action_confirmations.ActionConfirmationStore":
    redis = getattr(entrypoint, "redis", None) or get_async_redis_client(get_settings().REDIS_URL)
    tenant, project = _runtime_tenant_project(entrypoint)
    return action_confirmations.ActionConfirmationStore(redis, tenant, project)


async def _action_confirmation_service(entrypoint: Any, raw_proof: Any, *, operation: str, digest: str,
                                       now: int | None = None) -> tuple[str, Dict[str, Any] | None]:
    """The proven service id, or a refusal: the same checks as the provider-subject lookup."""

    proof = {key: str((raw_proof or {}).get(key) or "") for key in ("service_id", "timestamp", "nonce", "signature")} \
        if isinstance(raw_proof, Mapping) else {"service_id": "", "timestamp": "", "nonce": "", "signature": ""}
    service_id = proof["service_id"]
    if not service_id or not proof["signature"] or not proof["nonce"]:
        _action_confirmation_audit(service_id, operation, "no_service_proof")
        return service_id, {"ok": False, "error": "action_confirmation_requires_service_proof", "status": 403}
    config = AdmissionConfig.from_connections(_connections_config(entrypoint))
    service = config.service(service_id) if config.enabled else None
    if service is None or not service.allows_resource(action_confirmations.RESOURCE):
        _action_confirmation_audit(service_id, operation, "not_permitted")
        return service_id, {"ok": False, "error": "action_confirmation_not_permitted", "status": 403}
    secret = await _bundle_secret_value(
        entrypoint, secret_path=service.secret_ref,
        trace_scope=f"action_confirmation.service.{service.service_id}", warn_missing=True)
    reason = ""
    try:
        issued_at = int(proof["timestamp"])
    except ValueError:
        issued_at, reason = 0, "timestamp_invalid"
    current = int(time.time()) if now is None else int(now)
    if len(secret.encode("utf-8")) < action_confirmations.MIN_SECRET_BYTES:
        reason = "service_secret_unavailable"
    elif not reason and abs(current - issued_at) > max(1, config.max_clock_skew_seconds):
        reason = "timestamp_outside_window"
    elif not reason:
        expected = action_confirmations.signature(
            secret=secret, service_id=service_id, timestamp=proof["timestamp"], nonce=proof["nonce"],
            operation=operation, digest=digest)
        if not hmac.compare_digest(expected, proof["signature"]):
            reason = "signature_invalid"
    if reason:
        _action_confirmation_audit(service_id, operation, f"proof_refused:{reason}")
        return service_id, {"ok": False, "error": "action_confirmation_proof_invalid", "reason": reason,
                            "status": 403}
    redis = getattr(entrypoint, "redis", None) or get_async_redis_client(get_settings().REDIS_URL)
    if not await redis.set(f"connection_hub:action_confirmation_nonce:{service_id}:{proof['nonce']}", "1",
                           nx=True, ex=config.nonce_ttl_seconds):
        _action_confirmation_audit(service_id, operation, "proof_replayed")
        return service_id, {"ok": False, "error": "action_confirmation_proof_replayed", "status": 403}
    return service_id, None


def _action_confirmation_refusal(exc: Exception) -> Dict[str, Any]:
    if isinstance(exc, action_confirmations.ActionConfirmationError):
        return {"ok": False, "error": exc.code, "status": 404 if exc.code.endswith("not_found") else 400}
    return {"ok": False, "error": "action_confirmation_unavailable", "status": 503}


async def _action_confirmation_create(entrypoint: Any, payload: Mapping[str, Any],
                                      *, now: int | None = None) -> Dict[str, Any]:
    subject = str(payload.get("subject") or "").strip()
    raw_lines = payload.get("lines")
    purpose = str(payload.get("purpose") or "").strip()
    try:
        lines = action_confirmations.validate_lines(raw_lines)
    except action_confirmations.ActionConfirmationError as exc:
        return _action_confirmation_refusal(exc)
    digest = action_confirmations.request_digest(subject=subject, lines=lines, purpose=purpose)
    service_id, refused = await _action_confirmation_service(
        entrypoint, payload.get("service_proof"), operation=action_confirmations.OPERATION_CREATE, digest=digest,
        now=now)
    if refused:
        return refused
    try:
        confirmation_id, expires_at = await _action_confirmation_store(entrypoint).create(
            service_id=service_id, subject=subject, lines=lines, now=now)
    except (action_confirmations.ActionConfirmationError, action_confirmations.ActionConfirmationUnavailable) as exc:
        _action_confirmation_audit(service_id, "create", "refused")
        return _action_confirmation_refusal(exc)
    tenant, project = _runtime_tenant_project(entrypoint)
    path = _append_query(f"/api/integrations/bundles/{tenant}/{project}/{BUNDLE_ID}/{ACTION_CONFIRMATION_PAGE}",
                         {"confirm": confirmation_id})
    _action_confirmation_audit(service_id, "create", "created")
    return {"ok": True, "confirmation_id": confirmation_id, "expires_at": expires_at, "confirm_path": path}


async def _action_confirmation_poll(entrypoint: Any, payload: Mapping[str, Any],
                                    *, now: int | None = None) -> Dict[str, Any]:
    confirmation_id = str(payload.get("confirmation_id") or "").strip()
    service_id, refused = await _action_confirmation_service(
        entrypoint, payload.get("service_proof"), operation=action_confirmations.OPERATION_POLL,
        digest=action_confirmations.poll_digest(confirmation_id), now=now)
    if refused:
        return refused
    try:
        result = await _action_confirmation_store(entrypoint).poll(confirmation_id, service_id=service_id, now=now)
    except action_confirmations.ActionConfirmationUnavailable as exc:
        return _action_confirmation_refusal(exc)
    if result.decided:
        _action_confirmation_audit(service_id, "poll", result.status)
    return {"ok": True, "status": result.status, "decided_by": result.decided_by}


async def _action_confirmation_read(entrypoint: Any, payload: Mapping[str, Any], *, user_id: Optional[str] = None,
                                    now: int | None = None) -> Dict[str, Any]:
    user = _platform_user_payload(entrypoint, user_id=user_id)
    if not user:
        return {"ok": False, "error": "action_confirmation_requires_authenticated_user", "status": 401}
    try:
        seen = await _action_confirmation_store(entrypoint).read(
            payload.get("confirmation_id"), subject=user["sub"], now=now)
    except (action_confirmations.ActionConfirmationError, action_confirmations.ActionConfirmationUnavailable) as exc:
        return _action_confirmation_refusal(exc)
    config = AdmissionConfig.from_connections(_connections_config(entrypoint))
    service = config.service(seen.service_id) if config.enabled else None
    return {"ok": True, "confirmation_id": seen.confirmation_id, "service_id": seen.service_id,
            "service_label": str(getattr(service, "label", "") or seen.service_id), "lines": list(seen.lines),
            "state": seen.state, "expires_at": seen.expires_at}


async def _action_confirmation_decide(entrypoint: Any, payload: Mapping[str, Any], *,
                                      user_id: Optional[str] = None, now: int | None = None) -> Dict[str, Any]:
    user = _platform_user_payload(entrypoint, user_id=user_id)
    if not user:
        return {"ok": False, "error": "action_confirmation_requires_authenticated_user", "status": 401}
    decision = str(payload.get("decision") or "").strip()
    try:
        await _action_confirmation_store(entrypoint).decide(
            payload.get("confirmation_id"), subject=user["sub"], decision=decision, now=now)
    except (action_confirmations.ActionConfirmationError, action_confirmations.ActionConfirmationUnavailable) as exc:
        return _action_confirmation_refusal(exc)
    return {"ok": True, "state": decision}


# A project operation authorized for one PROVEN person, not the request's caller.
# the project host's Telegram webhook runs under one bound caller, so the ordinary
# project_operation_authorize would decide for that caller, not the member who
# wrote. This operation is open only to a registered admission service whose
# resources name the provider, proven by its own HMAC (token-less, domain
# separated), single use; the sender must hold exactly that provider edge, and
# the decision is that person's own live Control and My Cards. The request's
# user session is never consulted and never authorizes anything here.
PERSON_OPERATION_AUTHORIZE = "project_operation_authorize_for_person"
PERSON_OPERATION_DOMAIN = "connection-hub.project-operation-person.v1"
PERSON_OPERATION_FIELDS = ("project_ref", "person_subject", "provider", "provider_subject", "resource",
                           "operation", "required_grants", "request_resource", "surface")


def person_operation_resource(provider: str) -> str:
    return f"urn:kdcube:project-operation:{str(provider or '').strip().lower()}"


def person_operation_request(payload: Mapping[str, Any]) -> Dict[str, Any]:
    """The exact signed request: every field that shapes the decision, canonical."""
    grants = payload.get("required_grants") or []
    return {
        "project_ref": str(payload.get("project_ref") or "").strip(),
        "person_subject": str(payload.get("person_subject") or "").strip(),
        "provider": str(payload.get("provider") or "").strip().lower(),
        "provider_subject": str(payload.get("provider_subject") or "").strip(),
        "resource": str(payload.get("resource") or "").strip(),
        "operation": str(payload.get("operation") or "").strip(),
        "required_grants": [str(grant) for grant in grants] if isinstance(grants, (list, tuple)) else None,
        "request_resource": str(payload.get("request_resource") or "").strip(),
        "surface": str(payload.get("surface") or "application").strip(),
    }


def person_operation_digest(request: Mapping[str, Any]) -> str:
    body = json.dumps({name: request.get(name) for name in PERSON_OPERATION_FIELDS},
                      sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def person_operation_signature(*, secret: str, service_id: str, timestamp: str, nonce: str,
                               request: Mapping[str, Any]) -> str:
    """HMAC-SHA256 over the domain, service, time, nonce, operation, resource and request digest."""
    message = "\n".join([
        PERSON_OPERATION_DOMAIN, str(service_id), str(timestamp), str(nonce), PERSON_OPERATION_AUTHORIZE,
        person_operation_resource(str(request.get("provider") or "")), person_operation_digest(request),
    ]).encode("utf-8")
    return hmac.new(str(secret).encode("utf-8"), message, hashlib.sha256).hexdigest()


def _person_operation_audit(service_id: str, request: Mapping[str, Any], outcome: str) -> None:
    # Never the provider subject itself.
    LOGGER.info(
        "[connection-hub.project_operation_authorize_for_person] service=%s person=%s provider=%s project=%s "
        "operation=%s outcome=%s", service_id, request.get("person_subject"), request.get("provider"),
        request.get("project_ref"), request.get("operation"), outcome,
    )


async def _project_operation_authorize_for_person(entrypoint: Any, payload: Mapping[str, Any], *,
                                                  request: Any = None, now: int | None = None) -> Dict[str, Any]:
    signed = person_operation_request(payload)
    raw_proof = payload.get("service_proof")
    proof = {key: str((raw_proof or {}).get(key) or "") for key in ("service_id", "timestamp", "nonce", "signature")} \
        if isinstance(raw_proof, Mapping) else {"service_id": "", "timestamp": "", "nonce": "", "signature": ""}
    service_id = proof["service_id"]
    if (any(not signed[name] for name in ("project_ref", "person_subject", "provider", "provider_subject",
                                          "resource", "operation")) or signed["required_grants"] is None):
        return {"ok": False, "error": "project_operation_for_person_request_invalid", "status": 400}
    if not service_id or not proof["signature"] or not proof["nonce"]:
        _person_operation_audit(service_id, signed, "no_service_proof")
        return {"ok": False, "error": "project_operation_for_person_requires_service_proof", "status": 403}
    config = AdmissionConfig.from_connections(_connections_config(entrypoint))
    service = config.service(service_id) if config.enabled else None
    authenticators = [
        row for row in matching_authenticator_rows(
            _identity_config(entrypoint), signed["provider"], stored_rows=await _cached_authenticator_rows(entrypoint))
        if row.get("enabled") is not False
    ]
    if (service is None or not service.allows_resource(person_operation_resource(signed["provider"]))
            or not authenticators):
        _person_operation_audit(service_id, signed, "not_permitted")
        return {"ok": False, "error": "project_operation_for_person_not_permitted", "status": 403}
    secret = await _bundle_secret_value(
        entrypoint, secret_path=service.secret_ref,
        trace_scope=f"project_operation_for_person.service.{service.service_id}", warn_missing=True)
    reason = ""
    try:
        issued_at = int(proof["timestamp"])
    except ValueError:
        issued_at, reason = 0, "timestamp_invalid"
    current = int(time.time()) if now is None else int(now)
    if len(secret.encode("utf-8")) < IDENTITY_SUBJECT_LOOKUP_MIN_SECRET_BYTES:
        reason = "service_secret_unavailable"
    elif not reason and abs(current - issued_at) > max(1, config.max_clock_skew_seconds):
        reason = "timestamp_outside_window"
    elif not reason:
        expected = person_operation_signature(secret=secret, service_id=service_id, timestamp=proof["timestamp"],
                                              nonce=proof["nonce"], request=signed)
        if not hmac.compare_digest(expected, proof["signature"]):
            reason = "signature_invalid"
    if reason:
        _person_operation_audit(service_id, signed, f"proof_refused:{reason}")
        return {"ok": False, "error": "project_operation_for_person_proof_invalid", "reason": reason, "status": 403}
    redis = getattr(entrypoint, "redis", None) or get_async_redis_client(get_settings().REDIS_URL)
    if not await redis.set(f"connection_hub:project_operation_person_nonce:{service_id}:{proof['nonce']}", "1",
                           nx=True, ex=config.nonce_ttl_seconds):
        _person_operation_audit(service_id, signed, "proof_replayed")
        return {"ok": False, "error": "project_operation_for_person_proof_replayed", "status": 403}
    # The sender is that person only through their own provider edge: exactly that subject, read every time.
    subjects = sorted({
        str(edge_actor(edge).get("subject") or "").strip()
        for edge in _edge_store(entrypoint).list_edges(target_user_id=signed["person_subject"],
                                                       source_provider=signed["provider"])
    } - {""})
    if subjects != [signed["provider_subject"]]:
        _person_operation_audit(service_id, signed, "sender_not_linked" if signed["provider_subject"] not in subjects
                                else "sender_ambiguous")
        return {"ok": False, "error": "project_operation_sender_not_linked", "status": 403}
    # That person's own live Cards decide; the request's caller is never used.
    decision = await (await _automation_access_service(entrypoint, request)).project_operation_authorize(
        {"user_id": signed["person_subject"]}, project_ref=signed["project_ref"], resource=signed["resource"],
        operation=signed["operation"], required_grants=signed["required_grants"],
        request_resource=signed["request_resource"], surface=signed["surface"])
    allowed = decision.get("allowed") if isinstance(decision, Mapping) else None
    _person_operation_audit(service_id, signed, "allowed" if allowed is True else "refused")
    return {**dict(decision), "person_subject": signed["person_subject"], "provider": signed["provider"]}


def _edge_platform_user_id(edge: Mapping[str, Any] | None) -> str:
    target = edge_target(edge or {})
    return str(target.get("user_id") or "").strip()


async def _emit_connection_edge_changed(
    entrypoint: Any,
    *,
    challenge: Mapping[str, Any] | None,
    edge: Mapping[str, Any] | None,
    action: str,
) -> None:
    live_event = _challenge_live_event(challenge)
    session_id = str(live_event.get("session_id") or "").strip()
    if not session_id:
        LOGGER.info(
            "[connection-hub.identity] no live requestor to notify action=%s challenge_id=%s",
            action,
            (challenge or {}).get("challenge_id") if isinstance(challenge, Mapping) else "",
        )
        return
    tenant, project = _runtime_tenant_project(entrypoint)
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    challenge_id = str((challenge or {}).get("challenge_id") or "")
    provider = _edge_provider(edge, challenge)
    provider_subject = _edge_subject(edge, challenge)
    payload = {
        "type": "connection_hub.edge.changed",
        "timestamp": now,
        "service": {
            "request_id": f"connection-edge-{challenge_id}",
            "tenant": tenant,
            "project": project,
            "user": _edge_platform_user_id(edge),
            "bundle_id": BUNDLE_ID,
        },
        "conversation": {
            "session_id": session_id,
            "conversation_id": session_id,
            "turn_id": "",
        },
        "event": {
            "agent": "connection-hub",
            "title": "Connection Edge Changed",
            "status": "completed",
            "step": "connection.edge",
        },
        "data": {
            "action": action,
            "provider": provider,
            "provider_subject": provider_subject,
            "linked": action != "unlinked",
            "challenge_id": challenge_id,
            "edge": dict(edge or {}),
        },
        "route": "chat_service",
    }
    relay = ChatRelayCommunicator()
    try:
        LOGGER.info(
            "[connection-hub.identity] emitting live notification action=%s session_id=%s challenge_id=%s provider=%s provider_subject=%s",
            action,
            session_id,
            challenge_id,
            provider,
            provider_subject,
        )
        await relay.emit(
            event="chat_service",
            data=payload,
            tenant=tenant,
            project=project,
            session_id=session_id,
        )
        LOGGER.info(
            "[connection-hub.identity] notified live requestor action=%s session_id=%s challenge_id=%s",
            action,
            session_id,
            challenge_id,
        )
    except Exception:
        LOGGER.exception(
            "[connection-hub.identity] failed to notify live requestor action=%s session_id=%s challenge_id=%s",
            action,
            session_id,
            challenge_id,
        )


# Bind the bundle-owned policy hooks once (mirrors task-and-memo-app wiring).
connections_settings.configure_connections(
    storage_root_or_error=_storage_root_or_error,
    target_user_id=_target_user_id,
    bundle_id=BUNDLE_ID,
)
email_settings.configure_email_settings(
    storage_root_or_error=_storage_root_or_error,
    target_user_id=_target_user_id,
    resolve_identity=None,
    bundle_id=BUNDLE_ID,
)


# A Card listing slower than this logs where its time went, phase by phase.
_SLOW_LISTING_MS = 1000.0


# One call reads the policies of at most this many Cards: what a page shows open, never a person's whole list.
_INVOCATION_POLICY_READ_LIMIT = 50


def _project_of_listed(item: Mapping[str, Any]) -> str:
    """The project of an agent's Card as the list shows it: only an application's Control names one."""
    linked = item.get("control_card")
    binding = linked.get("binding") if isinstance(linked, Mapping) else None
    named = isinstance(binding, Mapping) and binding.get("issuer_kind") == "application"
    return str(binding.get("issuer_ref") or "") if named else ""


async def _with_project_accounts_word(entrypoint: Any, shown: Any) -> Any:
    """A waiting request, with what the person said before about this agent and what their projects share.

    Only to read: an approval doesn't change that word, so a page that shows it makes no yes out of an earlier no. It is
    left out while no project may use such accounts, and when it can't be read: then the page says nothing about it."""
    if getattr(shown, "status_code", 0) != 200 or not _project_accounts_config(entrypoint).enabled:
        return shown
    try:
        answer = json.loads(shown.body)
        word = await _project_account_switch(entrypoint).said_about(
            owner=answer["grantor"]["subject"], client_id=answer["client"]["client_id"])
    except Exception as exc:  # noqa: BLE001 - the request itself is shown all the same
        LOGGER.warning("[connection-hub.project-accounts] the earlier word can't be read: %s", type(exc).__name__)
        return shown
    return JSONResponse({**answer, "project_accounts": word},
                        headers={name: value for name, value in shown.headers.items()
                                 if name.lower() not in {"content-length", "content-type"}})


async def _with_project_account_switches(entrypoint: Any, listing: Dict[str, Any]) -> None:
    """Each of the owner's agents that works in a project, with their choice about its accounts.

    The choice is there while accounts are used here at all. An earlier no to an agent without a project is told, so that
    approving it again can't turn it into a yes.
    """
    config = _project_accounts_config(entrypoint)
    if listing.get("ok") is not True or not config.enabled or getattr(entrypoint, "pg_pool", None) is None:
        return
    owner = str(listing.get("platform_user_id") or "").strip()
    items = [item for item in listing.get("items") or []
             if item.get("grantor_subject") == owner and item.get("source") != "control"]
    switch = _project_account_switch(entrypoint)
    try:
        chosen = await switch.chosen_of(owner=owner, cards=[
            (str(item.get("client_id") or ""), str(item.get("access_id") or ""), _project_of_listed(item))
            for item in items])
        taken_out = await switch.took_agents_out(owner=owner)
    except Exception as exc:  # noqa: BLE001 - the page then shows no switch instead of a wrong one
        LOGGER.warning("[connection-hub.project-accounts] the switches can't be read: %s", type(exc).__name__)
        return
    listing["project_accounts"] = True
    listing["project_accounts_taken_out"] = taken_out
    for item in items:
        said = chosen.get(item.get("access_id"))
        project_ref = _project_of_listed(item)
        if project_ref:
            item["project_accounts_on"] = switched_on(
                card_kind=str(item.get("card_kind") or ""), source=str(item.get("source") or ""), chosen=said)
        elif said is False:
            item["project_accounts_no"] = True


async def _delegated_access_listing(
    entrypoint: Any, request: Any, user: Mapping[str, Any], timer: Any, *, policies_omitted: bool = False
) -> Dict[str, Any]:
    service = await _automation_access_service(entrypoint, request)
    timer.lap("service")
    response = without_loan_cards(await service.list_access(user))
    await _with_project_account_switches(entrypoint, response)
    if response.get("ok") is not True or policies_omitted:
        return response
    owner = str(response.get("platform_user_id") or "").strip()
    try:
        policy_service = _invocation_policy_service(entrypoint)
        items = list(response.get("items") or [])
        # One listing of the owner's policy folders, then a read only for the
        # Cards that have one: most Cards have no policy.
        access_ids = [str(item.get("access_id") or "") for item in items]
        policies = (
            await policy_service.list_for_cards(owner_subject=owner, access_ids=access_ids)
            if access_ids
            else {}
        )
        for item, access_id in zip(items, access_ids):
            item["invocation_policies"] = [
                policy.to_public_dict() for policy in policies[access_id]
            ]
    except Exception as exc:
        return _invocation_policy_failure(exc)
    timer.lap("policies")
    return response


def _succeeding_device_approval(entrypoint: Any) -> Any:
    """The approval of a Card that takes over from another, when every part of it is here; else ``None``."""
    try:
        from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth.http import routes
    except ImportError:
        return None
    if card_succession_store is None or not ROTATE_SHARED or getattr(entrypoint, "pg_pool", None) is None:
        return None
    return getattr(routes, "approve_device_for_person", None) or getattr(routes, "approve_succeeding_device", None)


@bundle_entrypoint(
    name=ENTRYPOINT_NAME,
    version="0.1.0",
    priority=20,
    allowed_roles_config="surfaces.as_provider.bundle.visibility.allowed_roles",
)
@bundle_id(id=BUNDLE_ID)
class ConnectionHubEntrypoint(BaseEntrypoint):
    """Connections hub: exposes the public `connections` named-service contract.

    Serves the whole contract over HTTP via the `named_service` alias, owns the
    public OAuth callback redirect route, and provides thin widget helper ops.
    """

    BUNDLE_ID = BUNDLE_ID

    def __init__(
        self,
        config: Config,
        pg_pool: Any = None,
        redis: Any = None,
        comm_context: Any = None,
    ) -> None:
        super().__init__(config=config, pg_pool=pg_pool, redis=redis, comm_context=comm_context)
        self._named_service_registry: Optional[NamedServiceRegistry] = None
        self._connection_hub_ns: Optional[ConnectionHubProvider] = None

    # ── named-service registry ───────────────────────────────────────────────

    def _connection_hub_provider(self) -> ConnectionHubProvider:
        if self._connection_hub_ns is None:
            self._connection_hub_ns = ConnectionHubProvider(
                entrypoint=self,
                bundle_id=self._named_services_bundle_id(),
                # The delegated-grant store for the per-agent grant lookup. This
                # bundle owns the delegated config sourcing; no request is needed
                # for a per-agent grant read (the issuer only shapes connect URLs).
                automation_access_factory=lambda: _automation_access_service(self, None),
            )
        return self._connection_hub_ns

    def _named_service_providers(self) -> list:
        # Contribute the connection-hub provider; BaseEntrypoint owns the registry,
        # discovery, and on_bundle_load publishing.
        return list(super()._named_service_providers()) + [self._connection_hub_provider()]

    def _named_services(self) -> NamedServiceRegistry:
        # Local registry for the bundle's own named-service API dispatch.
        if self._named_service_registry is None:
            registry = NamedServiceRegistry()
            registry.register(self._connection_hub_provider())
            self._named_service_registry = registry
        return self._named_service_registry

    async def on_app_deploy(self, **kwargs: Any) -> None:
        """Publish the delegated-service catalog for this app generation.

        The generation is ready only after the immutable version and the
        complete active document are committed durably and in Redis. Request
        paths never publish; they may only restore an expired projection.
        """
        await super().on_app_deploy(**kwargs)
        props = kwargs.get("props")
        if props is None:
            props = getattr(self, "bundle_props", None)
        storage_root = kwargs.get("storage_root") or self.bundle_storage_root()
        if storage_root is None:
            raise RuntimeError(
                "[connection-hub] on_app_deploy: bundle storage is unavailable; "
                "the delegated catalog cannot be published"
            )
        redis = kwargs.get("redis") or getattr(self, "redis", None)
        if redis is None:
            redis = get_async_redis_client(get_settings().REDIS_URL)
        tenant = str(kwargs.get("tenant") or "").strip()
        project = str(kwargs.get("project") or "").strip()
        if not (tenant and project):
            tenant, project = _runtime_tenant_project(self)

        connections = connections_from_props(props)
        reread_props = kwargs.get("reread_props")

        async def _reread_connections() -> Mapping[str, Any]:
            return connections_from_props(await reread_props())

        result = await ensure_delegated_catalog(
            connections=connections,
            store=BundleStorageDelegatedCatalogStore(storage_root),
            cache=DelegatedCatalogRuntimeCache(redis, tenant=tenant, project=project),
            reread=_reread_connections if callable(reread_props) else None,
            settings=DelegatedCacheSettings.from_connections(connections),
            reason=str(kwargs.get("reason") or "app_deploy"),
        )
        LOGGER.info(
            "[connection-hub] on_app_deploy: delegated catalog version=%s created=%s",
            result.version,
            result.created,
        )

    async def person_data(self, context: Any) -> Any:
        """What Connection Hub keeps of one person, for the platform's command that deletes it."""
        from .services import person_removal

        # This process didn't load the Hub as a server does, and without the rows it would change the Cards' files only.
        if not await _activate_card_rows(self, context.pool):
            raise RuntimeError("Connection Hub's Cards have no rows here (card_rows), so nothing leads from a person to "
                               "their Cards' secrets")
        config = _delegated_authority_config(self)
        persistence = await _delegated_card_persistence(self, context.redis)
        if persistence is None or not config.uses_postgresql:
            raise RuntimeError("Connection Hub's Cards can't be reached, so nobody knows what it keeps of the person")
        return person_removal.part(context, persistence=persistence, root=self.bundle_storage_root(),
                                   secrets=_durable_authority(self).card_handles.resident_secrets,
                                   edges=_edge_runtime_cache(self))

    async def on_bundle_load(self, **kwargs: Any) -> None:
        # BaseEntrypoint.on_bundle_load (via super) publishes named-service
        # discovery from _named_service_providers().
        await super().on_bundle_load(**kwargs)
        if _project_accounts_config(self).mail_settings_incomplete:
            LOGGER.warning("[connection-hub] Project Mail is off. Set mail:read in both project account rights lists.")
        # Consent deep links ship absolute from every surface, including those
        # that never construct a delegated client. Seeding here binds the value
        # once per loaded bundle rather than as a side effect of an unrelated
        # construction, and a reload re-reads a changed descriptor.
        base = public_base_url_from_hub_props(getattr(self, "bundle_props", None) or {})
        set_connection_hub_public_base_url(base)
        if not base:
            LOGGER.warning(
                "[connection-hub] on_bundle_load: %s is unset; consent deep links "
                "stay relative and external clients cannot open them",
                PUBLIC_BASE_URL_CONFIG_KEY,
            )
        pg_pool = self.pg_pool or kwargs.get("pg_pool")
        if pg_pool is not None:
            self.pg_pool = pg_pool
            await launch_consent_store(self, *_runtime_tenant_project(self)).ensure_schema()
            if card_succession_store is not None:
                await card_succession_store(self, *_runtime_tenant_project(self)).ensure_schema()
            for store in (*_project_account_stores(self), _project_account_switch(self), _project_server_loans(self),
                          _application_rights(self),
                          _service_names(self), _mail_recipients(self), _waiting_calls(self), _upload_acts(self), _lent_app_store(self),
                          _server_traffic_receipts(self)):
                await store.ensure_schema()
            rights_config = _project_servers_config(self)
            issuance, (application, _) = rights_config.reusable_access, _project_account_authority(self)
            if issuance is not None and rights_config.all_calls_from_here:
                issuance = application_rights.IssuanceSettings(issuance.generation, False, False)
            _ACCEPTED_ISSUANCE.pop(_runtime_tenant_project(self), None)
            if application and await _application_rights(self).set_issuance(application=application, settings=issuance):
                if issuance is not None:
                    _ACCEPTED_ISSUANCE[_runtime_tenant_project(self)] = issuance
            core = _application_rights_core(self)
            existing_dispatcher = getattr(self, "_application_rights_dispatcher", None)
            if core is not None and (existing_dispatcher is None or existing_dispatcher.done()):
                publisher, change_from_record = core
                deliveries = functools.partial(
                    _application_rights(self).watch_deliveries,
                    publisher=publisher, change_from_record=change_from_record, maximum_silence=45,
                    empty_outcome_wait=rights_config.empty_rights_outcome_wait,
                    recover=functools.partial(_recover_connector_rights_changes, self),
                )
                # It keeps a connection of the pool for as long as it runs: the platform ends it with this load, else each
                # reload would leave one more behind, with the program of before still at work.
                self._application_rights_dispatcher = start_bundle_background_task(
                    lambda _scope: deliveries(), name="connection-hub.application-rights")
        authority_config = _delegated_authority_config(self)
        if authority_config.backend == AUTHORITY_BACKEND_POSTGRESQL:
            if pg_pool is None:
                raise RuntimeError(
                    "Connection Hub PostgreSQL authority requires pg_pool"
                )
            durable_authority = _durable_authority(self)
            await durable_authority.prepare()
            if card_transactions_enabled(_connections_config(self)):
                from .surfaces.oauth_original_exchange_host import prepare_original_exchange_metadata
                tenant, project = _runtime_tenant_project(self)
                await prepare_original_exchange_metadata(pg_pool=pg_pool, tenant=tenant, project=project)
            LOGGER.info(
                "[connection-hub] durable authority activated generation_id=%s",
                authority_config.generation_id,
            )
        elif authority_config.backend == AUTHORITY_BACKEND_REDIS_MIGRATION_SOURCE:
            LOGGER.warning(
                "[connection-hub] Redis is explicitly selected as the "
                "pre-cutover migration source"
            )
        # The Card pointer/marker rows, before any Card store is built (fail closed if configured
        # without pg_pool; one-way once activated).
        if await _activate_card_rows(self, pg_pool):
            LOGGER.info("[connection-hub] on_bundle_load: Card pointer/marker rows active")
        if pg_pool is not None:
            bootstrapped = await _ensure_request_authenticators(self)
            LOGGER.info(
                "[connection-hub] on_bundle_load: bootstrapped request authenticators count=%s",
                bootstrapped,
            )
        else:
            LOGGER.warning("[connection-hub] on_bundle_load: no pg_pool; request authenticator metadata store unavailable")
        # Bind legacy project Cards the way new Cards are bound, once, on reload.
        # Idempotent; logs counts only; a failure never blocks the bundle load.
        try:
            await _repair_legacy_project_bindings(self)
        except Exception as exc:  # noqa: BLE001 - class only, never values
            LOGGER.warning("[connection-hub] on_bundle_load: legacy project binding repair failed: %s",
                           type(exc).__name__)

    def configuration_defaults(self) -> Dict[str, Any]:
        return {
            "surfaces": {
                "as_provider": {
                    "api": {
                        "operations": {
                            "named_service": {"visibility": {"user_types": []}},
                            "connections_catalog": {"visibility": {"user_types": []}},
                            "connections_start_oauth": {"visibility": {"user_types": []}},
                            "connections_disconnect": {"visibility": {"user_types": []}},
                            "connection_edges_list": {"visibility": {"user_types": []}},
                            "connection_edge_remove": {"visibility": {"user_types": []}},
                            "connection_edge_challenge_create": {"visibility": {"user_types": []}},
                            "connection_edge_challenge_claim": {"visibility": {"user_types": []}},
                            "connection_edge_challenge_status": {"visibility": {"user_types": []}},
                            "authority_provider_resolve": {"visibility": {"user_types": []}},
                            "authority_provider_entrypoint_resolve": {"visibility": {"user_types": []}},
                            "identity_family_resolve": {"visibility": {"user_types": []}},
                            "delegated_identity_scope_resolve": {"visibility": {"user_types": []}},
                            "delegated_access_list": {"visibility": {"user_types": []}},
                            "delegated_access_create": {"visibility": {"user_types": []}},
                            "control_card_get": {"visibility": {"user_types": []}},
                            "control_card_create": {"visibility": {"user_types": []}},
                            "descriptor_controls_migrate": {"visibility": {"user_types": []}},
                            "control_cards_list": {"visibility": {"user_types": []}},
                            "control_card_update": {"visibility": {"user_types": []}},
                            "project_control_card_get": {"visibility": {"user_types": []}},
                            "project_control_card_update": {"visibility": {"user_types": []}},
                            "project_control_card_attach": {"visibility": {"user_types": []}},
                            "project_control_card_detach": {"visibility": {"user_types": []}},
                            "project_person_control_get": {"visibility": {"user_types": []}},
                            "project_person_controls_get": {"visibility": {"user_types": []}},
                            "project_agent_card_get": {"visibility": {"user_types": []}},
                            "project_agent_card_update": {"visibility": {"user_types": []}},
                            "project_agent_card_apply_profile": {"visibility": {"user_types": []}},
                            "project_agent_card_add_operations": {"visibility": {"user_types": []}},
                            "agent_card_share": {"visibility": {"user_types": []}},
                            "agent_card_unshare": {"visibility": {"user_types": []}},
                            "agent_card_shares": {"visibility": {"user_types": []}},
                            "agent_card_shared_with_me": {"visibility": {"user_types": []}},
                            "project_person_control_create": {"visibility": {"user_types": []}},
                            "project_person_control_update": {"visibility": {"user_types": []}},
                            "project_person_control_revoke": {"visibility": {"user_types": []}},
                            "project_person_control_bind_invitation": {"visibility": {"user_types": []}},
                            "project_invitation_pending_revision": {"visibility": {"user_types": []}},
                            "project_person_control_bind_project": {"visibility": {"user_types": []}},
                            "project_person_my_card_seed": {"visibility": {"user_types": []}},
                            "project_person_github_key_link": {"visibility": {"user_types": []}},
                            "project_person_github_key_unlink": {"visibility": {"user_types": []}},
                            "project_person_github_key_status": {"visibility": {"user_types": []}},
                            "project_person_commit_email_set": {"visibility": {"user_types": []}},
                            "project_operation_authorize": {"visibility": {"user_types": []}},
                            "project_operations_authorize": {"visibility": {"user_types": []}},
                            "control_card_attach": {"visibility": {"user_types": []}},
                            "control_card_detach": {"visibility": {"user_types": []}},
                            "control_card_revoke": {"visibility": {"user_types": []}},
                            "delegated_access_project_control_basis": {"visibility": {"user_types": []}},
                            "delegated_access_project_control_attach": {"visibility": {"user_types": []}},
                            "delegated_access_project_control_detach": {"visibility": {"user_types": []}},
                            "delegated_invocation_policy_set": {"visibility": {"user_types": []}},
                            "delegated_invocation_policies_read": {"visibility": {"user_types": []}},
                            "delegated_access_revoke": {"visibility": {"user_types": []}},
                            "delegated_to_kdcube_catalog": {"visibility": {"user_types": []}},
                            "delegated_to_kdcube_start_oauth": {"visibility": {"user_types": []}},
                            "delegated_to_kdcube_connect_credential": {"visibility": {"user_types": []}},
                            "delegated_to_kdcube_disconnect": {"visibility": {"user_types": []}},
                            "delegated_to_kdcube_reach": {"visibility": {"user_types": []}},
                            "delegated_to_kdcube_create_repository": {"visibility": {"user_types": []}},
                            "delegated_to_kdcube_resolve": {"visibility": {"user_types": []}},
                            "identity_resolve": {"visibility": {"user_types": []}},
                            "authenticators_list": {"visibility": {"user_types": []}},
                            "authenticators_upsert": {"visibility": {"user_types": []}},
                            "authenticators_remove": {"visibility": {"user_types": []}},
                            "dcr_allowlist_get": {"visibility": {"user_types": []}},
                            "dcr_allowlist_set": {"visibility": {"user_types": []}},
                            "request_authenticate": {"visibility": {"user_types": []}},
                            "email_accounts_status": {"visibility": {"user_types": []}},
                            "email_connect_app_password": {"visibility": {"user_types": []}},
                            "email_disconnect_account": {"visibility": {"user_types": []}},
                            "connections_settings": {"visibility": {"user_types": []}},
                            "oauth": {"visibility": {"user_types": []}},
                            "delegated_admission": {"visibility": {"user_types": []}},
                            "remote_mcp_connectors_list": {"visibility": {"user_types": []}},
                            "remote_mcp_connector_create": {"visibility": {"user_types": []}},
                            "remote_mcp_connector_refresh": {"visibility": {"user_types": []}},
                            "remote_mcp_connector_accept_descriptor": {"visibility": {"user_types": []}},
                            "remote_mcp_connector_rename": {"visibility": {"user_types": []}},
                            "remote_mcp_connector_set_enabled": {"visibility": {"user_types": []}},
                            "remote_mcp_connector_start_oauth": {"visibility": {"user_types": []}},
                            "remote_mcp_connector_update_credential": {"visibility": {"user_types": []}},
                            "remote_mcp_connector_delete": {"visibility": {"user_types": []}},
                            "remote_a2a_connectors_list": {"visibility": {"user_types": []}},
                            "remote_a2a_connector_create": {"visibility": {"user_types": []}},
                            "remote_a2a_connector_refresh": {"visibility": {"user_types": []}},
                            "remote_a2a_connector_accept_descriptor": {"visibility": {"user_types": []}},
                            "remote_a2a_connector_set_enabled": {"visibility": {"user_types": []}},
                            "remote_a2a_connector_update_credential": {"visibility": {"user_types": []}},
                            "remote_a2a_connector_delete": {"visibility": {"user_types": []}},
                            "delegated_mcp_gateway_access": {"visibility": {"user_types": []}},
                        },
                    },
                    "mcp": {
                        "delegated_mcp_gateway": {
                            "auth": {
                                "mode": "delegated_proxy",
                                "authority_id": "delegated_client",
                            },
                        },
                        "remote_mcp_proxy": {
                            "auth": {
                                "mode": "delegated_proxy",
                                "authority_id": "delegated_client",
                            },
                        },
                    },
                    "widget": {
                        "connections_settings": {"visibility": {"user_types": []}},
                    },
                },
            },
            "project_membership": {
                "provider": {
                    "bundle_id": "",
                    "operation": "",
                },
                "administrative_roles": [],
            },
            "project_invitation_binding": {
                "provider": {
                    "bundle_id": "",
                    "operation": "",
                },
            },
            # No provider is hardcoded here. The set of available providers is
            # DYNAMIC — driven by the connection registry (any registered
            # `ConnectionProvider` = OAuth mechanics, no credentials).
            #
            # The middle level — CONNECTOR APPS (the OAuth clients or credential
            # classes that carry operator credentials) — is populated by deploy
            # config, MANY per provider:
            #   connections.delegated_to_kdcube.providers.<provider>.connector_apps
            # with secrets supplied separately (never in config/metadata):
            #   secret: connections.delegated_to_kdcube.providers.<provider>.connector_apps.<connector_app_id>.client_secret
            #   secret: connections.delegated_to_kdcube.oauth_state_secret
            #
            # A user account is connected THROUGH one connector app and records
            # its `connector_app_id`. OAuth providers share the delegated
            # integrations OAuth callback.
            "connections": {
                "oauth": {
                    # Public base for Connection Hub browser callbacks when a
                    # flow does not have a more specific public_base_url.
                    # Empty → derived from the request host at runtime.
                    "public_base_url": "",
                },
                "delegated_credentials": {
                    "authority": {
                        "backend": "redis-migration-source",
                    },
                    "gateway": {
                        "requestable_discovery": {
                            "caller_types": ["resident"],
                        },
                    },
                    "oauth": {
                        "enabled": False,
                        "brand": "KDCube",
                        "issuer": "",
                        "public_clients": [
                            {
                                "client_id": "claude",
                                "redirect_uris": list(DEFAULT_CLAUDE_REDIRECT_URIS),
                            },
                        ],
                        "dynamic_client_registration": {
                            "enabled": True,
                            "allowed_redirect_uris": list(DEFAULT_DCR_REDIRECT_URIS),
                        },
                        "client_id_metadata_documents": {
                            "enabled": True,
                            "allowed_domains": [],
                            "allow_subdomains": True,
                            "fetch_timeout_seconds": 5.0,
                            "max_document_bytes": 5120,
                            "cache_ttl_seconds": 3600,
                            "cache_max_ttl_seconds": 86400,
                        },
                        "capabilities": [
                            {
                                "grant": "kdcube:role:registered",
                                "label": "Use APIs as a registered user",
                                "description": "Run selected platform and application operations with registered-user authority.",
                                "delegable_roles": [
                                    "kdcube:role:registered",
                                    "kdcube:role:paid",
                                    "kdcube:role:privileged",
                                    "kdcube:role:super-admin",
                                ],
                            },
                            {
                                "grant": "kdcube:role:paid",
                                "label": "Use APIs as a paid user",
                                "description": "Run selected platform and application operations with paid-user authority.",
                                "delegable_roles": [
                                    "kdcube:role:paid",
                                    "kdcube:role:privileged",
                                    "kdcube:role:super-admin",
                                ],
                            },
                            {
                                "grant": "kdcube:role:privileged",
                                "label": "Use APIs as a privileged user",
                                "description": "Run selected platform and application operations with privileged-user authority.",
                                "delegable_roles": [
                                    "kdcube:role:privileged",
                                    "kdcube:role:super-admin",
                                ],
                            },
                            {
                                "grant": "kdcube:role:super-admin",
                                "label": "Use all platform and application APIs",
                                "description": "Admin-only delegated automation access to platform and application APIs.",
                                "delegable_roles": ["kdcube:role:super-admin"],
                            },
                            {
                                "grant": "kdcube.management.deployment.inspect",
                                "label": "Inspect KDCube deployment",
                                "description": "Read bounded readiness and application status for one running KDCube deployment.",
                                "delegable_roles": ["kdcube:role:super-admin"],
                            },
                            {
                                "grant": "kdcube.management.application.surfaces.read",
                                "label": "Discover KDCube application surfaces",
                                "description": "Read the declared surfaces of one exact KDCube application.",
                                "delegable_roles": ["kdcube:role:super-admin"],
                            },
                            {
                                "grant": "kdcube.management.application.reload",
                                "label": "Reload KDCube application",
                                "description": "Re-read descriptor authority and reload one exact KDCube application.",
                                "delegable_roles": ["kdcube:role:super-admin"],
                            },
                            {
                                "grant": "kdcube.management.secret.metadata.read",
                                "label": "Inspect KDCube secret metadata",
                                "description": "Check whether one exact deployment or application secret exists without returning its value.",
                                "delegable_roles": ["kdcube:role:super-admin"],
                            },
                            {
                                "grant": "kdcube.management.secret.value.read",
                                "label": "Reveal KDCube secret value",
                                "description": "Return one exact deployment or application secret value to the delegated caller.",
                                "delegable_roles": ["kdcube:role:super-admin"],
                            },
                            {
                                "grant": "kdcube.management.secret.value.write",
                                "label": "Store KDCube secret value",
                                "description": "Set or replace one exact deployment or application secret through the configured provider.",
                                "delegable_roles": ["kdcube:role:super-admin"],
                            },
                            {
                                "grant": "kdcube.management.secret.delete",
                                "label": "Delete KDCube secret",
                                "description": "Delete one exact deployment or application secret through the configured provider.",
                                "delegable_roles": ["kdcube:role:super-admin"],
                            },
                            {
                                "grant": "kdcube.management.user_props.import",
                                "label": "Import KDCube user props",
                                "description": "Insert exported user props into the deployment, never overwriting a stored one.",
                                "delegable_roles": ["kdcube:role:super-admin"],
                            },
                            {
                                "grant": "conversations:read",
                                "label": "Read your conversations",
                                "description": "Read the approving user's own KDCube conversations through delegated named-service tools.",
                                "delegable_roles": [
                                    "kdcube:role:registered",
                                    "kdcube:role:paid",
                                    "kdcube:role:privileged",
                                    "kdcube:role:super-admin",
                                ],
                                "delegable_permissions": ["kdcube:*:conversations:*;read"],
                            },
                            {
                                "grant": "conversations:read:any_user",
                                "label": "Read any user's conversations",
                                "description": "Admin: read a selected user's conversations through the conv named service.",
                                "delegable_roles": ["kdcube:role:super-admin"],
                                "delegable_permissions": ["kdcube:*:conversations:*;read:any_user"],
                            },
                            {
                                "grant": "memories:read",
                                "label": "Read memories",
                                "description": "Read memory notes visible to the KDCube user who approves the connection.",
                                "delegable_roles": [
                                    "kdcube:role:registered",
                                    "kdcube:role:paid",
                                    "kdcube:role:privileged",
                                    "kdcube:role:super-admin",
                                ],
                                "delegable_permissions": ["memories:read"],
                            },
                            {
                                "grant": "knowledge:read",
                                "label": "Read KDCube knowledge",
                                "description": "Read KDCube knowledge notes through delegated MCP tools.",
                                "delegable_roles": [
                                    "kdcube:role:registered",
                                    "kdcube:role:paid",
                                    "kdcube:role:privileged",
                                    "kdcube:role:super-admin",
                                ],
                                "delegable_permissions": ["knowledge:read"],
                            },
                            {
                                "grant": "external_mcp:use",
                                "label": "Use connected external MCP tools",
                                "description": "Call only the external MCP tools selected on this delegated access card.",
                                "delegable_roles": [
                                    "kdcube:role:registered",
                                    "kdcube:role:paid",
                                    "kdcube:role:privileged",
                                    "kdcube:role:super-admin",
                                ],
                            },
                        ],
                        "resources": [
                            {
                                "resource": "*",
                                "label": "All platform and application APIs",
                                "admin_only": True,
                                "grants": [
                                    "kdcube:role:registered",
                                    "kdcube:role:paid",
                                    "kdcube:role:privileged",
                                    "kdcube:role:super-admin",
                                ],
                            },
                            {
                                "resource": "urn:kdcube:management:deployment:*:*",
                                "label": "KDCube deployment management",
                                "admin_only": True,
                                "resource_selection": True,
                                "operations": {
                                    "kdcube.management.deployment.inspect": {
                                        "label": "Inspect deployment",
                                        "description": "Read bounded release, readiness, and application status.",
                                        "grants": [
                                            "kdcube.management.deployment.inspect"
                                        ],
                                    },
                                    "kdcube.management.application.surfaces.read": {
                                        "label": "Discover application surfaces",
                                        "description": "Read declared surfaces for one exact application.",
                                        "grants": [
                                            "kdcube.management.application.surfaces.read"
                                        ],
                                    },
                                    "kdcube.management.application.reload": {
                                        "label": "Reload application",
                                        "description": "Reload one exact application from descriptor authority.",
                                        "grants": [
                                            "kdcube.management.application.reload"
                                        ],
                                    },
                                },
                            },
                            {
                                "resource": "urn:kdcube:management:secret:*:*:*:*:*",
                                "label": "KDCube secret management",
                                "description": "Manage explicitly selected deployment and application secret keys through the configured provider.",
                                "admin_only": True,
                                "resource_selection": True,
                                "selector_type": "kdcube_secret",
                                "operations": {
                                    "kdcube.management.secret.metadata.read": {
                                        "label": "Inspect secret metadata",
                                        "description": "Check whether the exact secret exists without revealing its value.",
                                        "grants": [
                                            "kdcube.management.secret.metadata.read"
                                        ],
                                    },
                                    "kdcube.management.secret.value.read": {
                                        "label": "Reveal secret value",
                                        "description": "Return the exact secret value to this delegated caller.",
                                        "grants": [
                                            "kdcube.management.secret.value.read"
                                        ],
                                    },
                                    "kdcube.management.secret.value.write": {
                                        "label": "Store secret value",
                                        "description": "Set or replace the exact secret through the configured provider.",
                                        "grants": [
                                            "kdcube.management.secret.value.write"
                                        ],
                                    },
                                    "kdcube.management.secret.delete": {
                                        "label": "Delete secret",
                                        "description": "Delete the exact secret through the configured provider.",
                                        "grants": [
                                            "kdcube.management.secret.delete"
                                        ],
                                    },
                                },
                            },
                            {
                                "resource": "urn:kdcube:management:user-props:*:*",
                                "label": "KDCube user props",
                                "description": "Import exported user props into the deployment.",
                                "admin_only": True,
                                "resource_selection": True,
                                "operations": {
                                    "kdcube.management.user_props.import": {
                                        "label": "Import user props",
                                        "description": "Insert exported user props, never overwriting; counts only.",
                                        "grants": [
                                            "kdcube.management.user_props.import"
                                        ],
                                    },
                                },
                            },
                            {
                                "resource": "*/api/integrations/bundles/*/*/user-memories@2026-06-26/public/mcp/memories*",
                                "label": "User memories MCP",
                                "tools": {
                                    "memory_search": {
                                        "label": "Search memories",
                                        "description": "Search the user's memory notes.",
                                        "grants": ["memories:read"],
                                    },
                                    "memory_get": {
                                        "label": "Read memory",
                                        "description": "Read one memory note by id.",
                                        "grants": ["memories:read"],
                                    },
                                },
                            },
                            {
                                "resource": "*/api/integrations/bundles/*/*/knowledge@1-0/public/mcp/knowledge_managed*",
                                "label": "KDCube knowledge MCP",
                                "tools": {
                                    "get_access_context": {
                                        "label": "Get access context",
                                        "description": "Inspect the current knowledge access context.",
                                        "grants": ["knowledge:read"],
                                    },
                                    "about": {
                                        "label": "About KDCube knowledge",
                                        "description": "Explain when and how to use the KDCube knowledge server.",
                                        "grants": ["knowledge:read"],
                                    },
                                    "search": {
                                        "label": "Search knowledge",
                                        "description": "Search KDCube knowledge visible to this delegated connection.",
                                        "grants": ["knowledge:read"],
                                    },
                                    "read_refs": {
                                        "label": "Read references",
                                        "description": "Read exact knowledge or source references returned by search.",
                                        "grants": ["knowledge:read"],
                                    },
                                },
                            },
                            {
                                "resource": "*/api/integrations/bundles/*/*/connection-hub@1-0/public/mcp/delegated_mcp_gateway*",
                                "label": "Connection Hub delegated MCP gateway",
                                "identity_scope": "grantor",
                                "resource_selection": True,
                            },
                            {
                                "resource": "*/api/integrations/bundles/*/*/connection-hub@1-0/public/mcp/remote_mcp_proxy*",
                                "label": "My MCP connectors",
                                "identity_scope": "grantor",
                                "grants": ["external_mcp:use"],
                                "resource_selection": True,
                            },
                        ],
                    },
                    "admission": {
                        "enabled": False,
                        "identity_projection_secret_ref": "connections.delegated_credentials.admission.identity_projection_secret",
                        "max_clock_skew_seconds": 300,
                        "nonce_ttl_seconds": 600,
                        "services": {
                            "kdcube-management": {
                                "label": "KDCube management service",
                                "enabled": True,
                                "secret_ref": "connections.delegated_credentials.admission.services.kdcube-management.signing_secret",
                                "resources": [
                                    "urn:kdcube:management:deployment:*:*",
                                    "urn:kdcube:management:secret:*:*:*:*:*",
                                    "urn:kdcube:management:user-props:*:*",
                                ],
                                "request_bound_operations": [
                                    "kdcube.management.application.reload",
                                    "kdcube.management.user_props.import",
                                ],
                                "request_permit_ttl_seconds": 600,
                            }
                        },
                    },
                },
                "delegated_to_kdcube": {
                    "enabled": False,
                    "oauth": {
                        # Public base for delegated to KDCube OAuth callbacks.
                        # Empty means derive from the inbound request.
                        "public_base_url": "",
                    },
                    "providers": {
                        # Example:
                        # google:
                        #   label: Google
                        #   adapter: google.oauth
                        #   enabled: true
                        #   claims:
                        #     gmail:read:
                        #       label: Read Gmail
                        #       provider_scopes:
                        #         - https://www.googleapis.com/auth/gmail.readonly
                        #   connector_apps:
                        #     gmail:
                        #       label: Gmail
                        #       client_id: ""
                        #       client_secret_ref: connections.delegated_to_kdcube.providers.google.connector_apps.gmail.client_secret
                        #       allowed_claims:
                        #         - gmail:read
                    },
                },
                "remote_mcp": {
                    "read_timeout_seconds": 60.0,
                    "max_result_bytes": 2 * 1024 * 1024,
                    # for each person, whatever service they add by its address
                    "limits": {"services": 20, "tries_an_hour": 30, "calls_at_once": 15, "calls_at_once_in_a_project": 5},
                    "oauth": {
                        "enabled": True,
                        "client_name": "KDCube Connection Hub",
                        "public_base_url": "",
                        "state_ttl_seconds": 900,
                        "expiry_leeway_seconds": 60,
                    },
                    "outbound": {
                        "allow_http": False,
                        "allow_private_networks": False,
                        "allowed_hosts": [],
                    },
                },
                # Legacy deploy config for older integrations/connections
                # providers. Delegated user account credentials are configured
                # in connections.delegated_to_kdcube above.
                "providers": {},
            },
            "identity": {
                "enabled": True,
                # Development fixture only. The target architecture is:
                # verified external identity -> Connection Hub edge -> platform
                # principal/role resolver. Connection Hub should not decide
                # final roles itself.
                "role_resolver": {
                    "mode": "platform",
                },
                "role_bindings": {},
                "authenticators": [
                    {
                        "id": "telegram.kdcube_ref",
                        "provider": "telegram",
                        "authority_id": "telegram.kdcube_ref",
                        "where": "built-in",
                        "definition": {
                            "label": "KDCube Ref Telegram bot",
                            "web_app_auth_max_age_seconds": 86400,
                        },
                        "secret_ref": "identity.authenticators.telegram_kdcube_ref.bot_token",
                        "enabled": True,
                    }
                ],
                "link_flows": {
                    "telegram": {
                        "enabled": True,
                        "challenge_ttl_seconds": 600,
                        # Optional URL used by Telegram-first flows after
                        # Telegram proof is created. Empty -> derived as
                        # public/widgets/connections_settings.
                        # Supported replacement: {challenge_id}.
                        "platform_claim_url": "",
                    },
                },
            },
            "integrations": {
                "email": {
                    "enabled": False,
                    "google": {
                        "client_id": "",
                        "scopes": [
                            "openid",
                            "email",
                            "profile",
                            "https://www.googleapis.com/auth/gmail.readonly",
                        ],
                    },
                    "oauth": {
                        "public_base_url": "",
                        "redirect_uri": "",
                    },
                },
            },
            "ui": {
                "widgets": {
                    "connections_settings": {
                        "enabled": True,
                        "src_folder": "ui/widgets/connections",
                        "build_command": "npm install --no-package-lock && OUTDIR=<VI_BUILD_DEST_ABSOLUTE_PATH> npm run build",
                    },
                },
                # The standalone site shell (ui/main): page chrome, signed-out
                # state, and the connections widget in an iframe served from
                # its own bundle route. Registered as an application site when
                # ui.main_view.site.enabled is true; reachable at
                # /sites/<alias>/ and at any host listed in site.hosts.
                "main_view": {
                    "src_folder": "ui/main",
                    "build_command": SITE_BUILD_COMMAND,
                    "site": {
                        "enabled": False,
                        "alias": "connections",
                        "default": False,
                        "hosts": [],
                        "title": "Connection Hub",
                    },
                },
            },
        }

    # ── Card projection sweep after Redis data loss ──────────────────────────

    @cron(
        alias="card-projection-reconcile",
        cron_expression="* * * * *",
        timezone="UTC",
        span="system",
    )
    async def reconcile_card_projections(self) -> Dict[str, Any]:
        """Own the projection sweep, so readers without a durable store recover.

        Why: after Redis restarts from an older snapshot, cache-only readers
        (the data bus, live sessions) fail closed until the current Redis run
        is swept against durable Cards, and they cannot sweep themselves. This
        job is the guaranteed owner: a no-op check while the run is recorded,
        one sweep after a restart. See cards/reconcile.py.
        """
        storage_root = self.bundle_storage_root()
        if storage_root is None:
            return {"ok": False, "reason": "bundle_storage_unavailable"}
        redis = getattr(self, "redis", None) or get_async_redis_client(get_settings().REDIS_URL)
        tenant, project = _runtime_tenant_project(self)
        report = await CardProjectionReconciler(
            cache=DelegatedCardRuntimeCache(redis, tenant=tenant, project=project),
            store=_guarded_card_store(storage_root, entrypoint=self),
        ).reconcile()
        if report is None:
            return {"ok": True, "swept": False}
        return {
            "ok": report.completed,
            "swept": True,
            "checked": report.checked,
            "repaired": report.repaired,
            "failed": report.failed,
        }

    @cron(
        alias="card-transaction-recover",
        cron_expression="* * * * *",
        timezone="UTC",
        span="system",
    )
    async def recover_card_transactions_cron(self) -> Dict[str, Any]:
        """Finish or presume-abort Card transactions a crash left in doubt.

        Why: after a crash between prepare and finish the Card reads
        card_transaction_undecided until its transaction is finished or its
        expiry passes and recovery records the ABORT; nothing else drives
        that. A no-op unless connections.card_transactions.enabled.
        """
        if not card_transactions_enabled(_connections_config(self)):
            return {"ok": True, "enabled": False}
        config = _delegated_authority_config(self)
        pg_pool = getattr(self, "pg_pool", None)
        redis = getattr(self, "redis", None) or get_async_redis_client(get_settings().REDIS_URL)
        persistence = await _delegated_card_persistence(self, redis)
        if not config.uses_postgresql or pg_pool is None or persistence is None:
            return {"ok": False, "enabled": True, "reason": "card_transactions_unavailable"}
        decisions = await _card_decision_store(self, pg_pool)
        coordinator, _ = card_transaction_coordinator(
            persistence=persistence, decisions=decisions, grant_store=await _oauth_grant_store(self),
            policies=_invocation_policy_service(self),
            authorities=(await _card_participant_callers(self, persistence)).authorities,
            catalog_store=_delegated_catalog_store(self),
            accounts_for=lambda owner: _delegated_to_kdcube_store(self, owner),
            issuance_store=_durable_authority(self).oauth,
            credential_handles=_durable_authority(self).card_handles,
            resident_credentials=_resident_credential_provider())
        # The cron runs on one process per tick, not always the same one, so the
        # page cursor is shared in Redis; a missing or unreadable one restarts at "".
        tenant, project = _runtime_tenant_project(self)
        catalog_store = _delegated_catalog_store(self)
        stale_marker_age = None
        if catalog_store is not None:
            # A crashed publisher's marker would block every catalog reservation
            # until the next publication run: clear it past the bound.
            from connection_hub.delegated_credentials.catalog.reservations import CatalogReservations
            stale_marker_age = await CatalogReservations(catalog_store).clear_stale_publication()
            if stale_marker_age is not None:
                LOGGER.warning("[connection-hub.card-transactions] cleared a stale catalog publication marker "
                               "age_seconds=%s", stale_marker_age)
        cursor_key = f"connection-hub:card-transactions:recovery-cursor:{tenant}:{project}"
        try:
            stored = await redis.get(cursor_key)
            after = stored.decode("utf-8") if isinstance(stored, bytes) else (stored or "")
        except Exception:  # noqa: BLE001 - a lost cursor only restarts the scan
            after = ""
        report = await recover_card_transactions(coordinator, limit=100, after=after, max_pages=5)
        try:
            await redis.set(cursor_key, report["next_after"])
        except Exception:  # noqa: BLE001
            LOGGER.warning("[connection-hub.card-transactions] recovery cursor not saved")
        # Resident originals can be prepared after BEGIN but before STAGE.
        # abort_unstaged has no effect release; authenticate their actual
        # ABORTs in one bounded plan page after the ordinary recovery pass.
        resident_originals = None
        resident_cursor_key = f"connection-hub:card-transactions:resident-originals:{tenant}:{project}"
        try:
            from connection_hub.delegated_credentials.descriptor_resident_issuance import recover_resident_originals

            try:
                value = await redis.get(resident_cursor_key)
                resident_after = value.decode("utf-8") if isinstance(value, bytes) else (value or "")
            except Exception:
                resident_after = ""
            resident_originals = await recover_resident_originals(
                await _automation_access_service(self, None), after=resident_after, limit=50)
            await redis.set(resident_cursor_key, resident_originals["next_after"])
            report["ok"] = report["ok"] and resident_originals["failed"] == 0
        except Exception:
            report["ok"] = False
            LOGGER.warning("[connection-hub.card-transactions] resident original cleanup pending")
        # After recovery finished what it could, delete the sealed read collections whose
        # deadline passed and that no in-flight transaction names; bounded per tick.
        collections = None
        card_service = getattr(persistence, "card_service", None)
        if callable(getattr(card_service, "sweep_expired_collections", None)):
            try:
                collections = await card_service.sweep_expired_collections(now=int(time.time()))
            except Exception as exc:  # noqa: BLE001 - retention retries next tick; recovery's report stands
                LOGGER.warning("[connection-hub.card-transactions] collection retention failed reason=%s",
                               type(exc).__name__)
        candidates = None
        if callable(getattr(card_service, "candidate_set_section", None)):
            try:
                from connection_hub.delegated_credentials.cards.candidate_custody import CandidateCustody
                candidates = await CandidateCustody(store=persistence.card_store, service=card_service).sweep_unadopted()
            except Exception as exc:
                LOGGER.warning("[connection-hub.card-transactions] candidate custody sweep failed reason=%s",
                               type(exc).__name__)
        return {"enabled": True, **report, "stale_catalog_marker_cleared": stale_marker_age is not None,
                "collections": collections, "candidate_sets": candidates, "resident_originals": resident_originals}

    # ── named-service over HTTP (serves the whole contract) ──────────────────

    @api(
        method="POST",
        alias="named_service",
        route="operations",
        csrf=True,
        **_api_visibility("named_service"),
    )
    async def named_service(self, data: Optional[Dict[str, Any]] = None, **kwargs: Any) -> Any:
        payload = _payload(data, **kwargs)
        LOGGER.info(
            "[connection-hub] named_service request: namespace=%s operation=%s provider=%s",
            payload.get("namespace") or "",
            payload.get("operation") or "",
            (payload.get("payload") or {}).get("provider") if isinstance(payload.get("payload"), Mapping) else payload.get("provider"),
        )
        return await dispatch_named_service_api_request(self._named_services(), payload)

    # ── public OAuth callback (browser redirect) ─────────────────────────────

    @api(method="GET", alias="connection_oauth_callback", route="public")
    async def connection_oauth_callback(
        self,
        request: Any = None,
        code: str = "",
        state: str = "",
        error: str = "",
        error_description: str = "",
        **kwargs: Any,
    ):
        del kwargs
        if state:
            try:
                require_person_who_started(started_by=_signed_state_person(state), signed_in=_returning_session_user(self, request))
            except ConnectReturnRefused as exc:
                return _connect_return_refused(exc, request=request, state=state)
        return await connections_settings.callback(
            self,
            request=request,
            code=code,
            state=state,
            error=error,
            error_description=error_description,
        )

    # ── delegated credential OAuth adapter ─────────────────────────────────

    @api(method="GET", alias="oauth", route="public")
    async def oauth_get(
        self,
        request: Any = None,
        path_tail: str = "",
        **kwargs: Any,
    ):
        cfg = await _bind_delegated_client_request_config(self, request)
        if not _bool(cfg.get("enabled"), default=False):
            LOGGER.warning("[connection-hub.oauth] rejected disabled GET path=%s", path_tail)
            return JSONResponse(
                status_code=404,
                content={"error": "delegated_credentials_oauth_disabled"},
            )
        if cfg.get("original_exchange_unavailable"):
            return JSONResponse(status_code=503, content={"error": "oauth_original_exchange_unavailable"})

        path = str(path_tail or "").strip("/")
        public_base = _oauth_public_base_url(request)
        issuer = str(cfg.get("issuer") or public_base).rstrip("/")
        LOGGER.info("[connection-hub.oauth] GET path=%s issuer=%s", path or ".", issuer)

        if path in {
            "",
            ".well-known/oauth-authorization-server",
            ".well-known/openid-configuration",
            "metadata",
            "authorization-server",
        }:
            parsed_cfg = oauth_delegated_config(request)
            icon = kdcube_icon_descriptor(request=request, public_base_url=issuer)
            return JSONResponse(
                authorization_server_metadata(
                    issuer,
                    authorization_endpoint=f"{public_base}/authorize",
                    device_authorization_endpoint=f"{public_base}/device_authorization",
                    token_endpoint=f"{public_base}/token",
                    revocation_endpoint=f"{public_base}/revoke",
                    registration_endpoint=f"{public_base}/register",
                    jwks_uri=f"{public_base}/jwks",
                    scopes_supported=parsed_cfg.supported_scopes(),
                    service_name=parsed_cfg.brand or "KDCube",
                    logo_uri=kdcube_icon_url(request=request, public_base_url=issuer),
                    client_uri=kdcube_website_url(request=request, public_base_url=issuer),
                    icons=[icon] if icon else None,
                    dynamic_client_registration_supported=(
                        parsed_cfg.dynamic_client_registration.enabled
                    ),
                    client_id_metadata_document_supported=(
                        parsed_cfg.client_id_metadata_documents.enabled
                    ),
                    device_succession_supported=_succeeding_device_approval(self) is not None,
                )
            )
        if path in {".well-known/oauth-protected-resource", "protected-resource"}:
            resource = ""
            if request is not None:
                resource = str(request.query_params.get("resource") or "").strip()
            if not resource:
                resource = str(kwargs.get("resource") or "").strip()
            parsed_cfg = oauth_delegated_config(request)
            admission_cfg = AdmissionConfig.from_connections(
                _connections_config(self)
            )
            admission_endpoint = ""
            if admission_cfg.enabled:
                admission_endpoint = (
                    f"{public_base.rsplit('/', 1)[0]}/delegated_admission"
                )
            resource_cfg = parsed_cfg.resource_config(resource or None)
            icon = kdcube_icon_descriptor(request=request, public_base_url=issuer)
            return JSONResponse(
                protected_resource_metadata(
                    issuer,
                    resource=resource or None,
                    resource_name=(
                        resource_cfg.label
                        if resource_cfg is not None and resource_cfg.label
                        else parsed_cfg.brand or "KDCube"
                    ),
                    scopes_supported=parsed_cfg.supported_scopes(resource),
                    capabilities=_delegated_client_capability_payload(request, resource=resource or None),
                    tools=[
                        {
                            "name": tool.name,
                            "label": tool.label,
                            "description": tool.description,
                            "grants": list(tool.grants),
                        }
                        for tool in parsed_cfg.resource_tool_catalog(resource)
                    ],
                    named_services=resource_cfg.named_services if resource_cfg is not None else {},
                    delegated_admission_endpoint=admission_endpoint or None,
                    logo_uri=kdcube_icon_url(request=request, public_base_url=issuer),
                    website_url=kdcube_website_url(request=request, public_base_url=issuer),
                    icons=[icon] if icon else None,
                )
            )
        if path == "authorize":
            return await oauth_authorize(request)
        if path == "authorize/consent/draft":
            return await _with_project_accounts_word(self, await oauth_authorize_consent_draft(request))
        if path == "device":
            return await oauth_verify_device(request)
        if path == "device/complete":
            return await oauth_device_complete(request)
        if path in {"jwks", ".well-known/jwks.json"}:
            # Empty and permanent: kst1 tokens are opaque, so there is no
            # public key to publish. The document exists because discovery
            # advertises jwks_uri.
            return JSONResponse({"keys": []})

        return JSONResponse(status_code=404, content={"error": "oauth_route_not_found", "path": path})

    @api(method="POST", alias="oauth", route="public")
    async def oauth_post(
        self,
        request: Any = None,
        path_tail: str = "",
        **kwargs: Any,
    ):
        del kwargs
        cfg = await _bind_delegated_client_request_config(self, request)
        if not _bool(cfg.get("enabled"), default=False):
            LOGGER.warning("[connection-hub.oauth] rejected disabled POST path=%s", path_tail)
            return JSONResponse(
                status_code=404,
                content={"error": "delegated_credentials_oauth_disabled"},
            )
        if cfg.get("original_exchange_unavailable"):
            return JSONResponse(status_code=503, content={"error": "oauth_original_exchange_unavailable"})

        path = str(path_tail or "").strip("/")
        LOGGER.info(
            "[connection-hub.oauth] POST path=%s issuer=%s",
            path or ".",
            str(cfg.get("issuer") or "").rstrip("/"),
        )
        if path in {"authorize/consent", "authorize/consent/decision"} and person_press.by_an_application(f"oauth/{path}"):
            return JSONResponse(status_code=403, content={"error": person_press.REFUSED})
        if path == "register":
            return await oauth_register_client(request)
        if path == "device_authorization":
            return await oauth_device_authorization(request)
        if path == "authorize/consent":
            return await oauth_authorize_consent(request)
        if path == "authorize/consent/decision":
            return await oauth_authorize_consent_decision(request)
        if path == "logout":
            return await oauth_logout(request)
        if path == "token":
            return await oauth_token(request)
        if path == "revoke":
            return await oauth_revoke(request)

        return JSONResponse(status_code=404, content={"error": "oauth_route_not_found", "path": path})

    @api(method="POST", alias="project_agent_launch_consent", route="operations", csrf=True,
         **_api_visibility("project_agent_launch_consent"))
    async def project_agent_launch_consent(
        self, data: Optional[Dict[str, Any]] = None, request: Any = None, **kwargs: Any,
    ) -> Dict[str, Any]:
        owner = _protected_lifecycle_actor(self)
        if not owner:
            return {"ok": False, "error": "agent_launch_consent_requires_person", "status": 403}

        async def approval_profile(resource: str) -> dict[str, Any]:
            from .services.project_membership import project_membership_config

            if request is None:
                return {"ok": False, "error": "agent_launch_approval_profile_unavailable", "status": 503}
            await _bind_delegated_client_request_config(self, request)
            return await person_device_approval.prepare(
                request, owner=_platform_user_payload(self), resource=resource,
                application=project_membership_config(self).provider_bundle_id)

        return await agent_launch_consent(
            self, _payload(data, **kwargs), owner=owner, tenant_project=_runtime_tenant_project(self),
            approval_profile=approval_profile,
        )

    async def _launch_owner_cards(
        self, request: Any, owner: str, project_ref: str, resource: str, required_grants: list[str],
        operation: str = "project.link_worker",
    ) -> bool:
        answer = await (await _automation_access_service(self, request)).project_operation_authorize(
            {"user_id": owner}, project_ref=project_ref, resource=resource, operation=operation,
            required_grants=required_grants, surface="application",
        )
        if answer.get("allowed") is not True and answer.get("retryable") is True:
            raise OwnerCardsUnavailable("card_unreadable")   # a Card nobody can read now is not a missing one
        return answer.get("ok") is True and answer.get("allowed") is True

    # Accounts a project may use (services/project_accounts.py). Each operation takes the person from the session.
    async def _project_accounts(self, act: Any, *, takes_back: bool = False) -> Dict[str, Any]:
        """``act(operations, owner)`` for a signed-in person, while this is switched on; taking back works always."""
        if not takes_back and not _project_accounts_config(self).enabled:
            return {"ok": False, "error": "project_accounts_off", "status": 403}
        owner = _protected_lifecycle_actor(self)
        if not owner:
            return project_accounts.refused("project_account_requires_person")
        if self.pg_pool is None:
            return project_accounts.unavailable("project_accounts_unavailable")
        return await project_accounts.answered(act(_project_accounts_for_people(self), owner))

    @api(method="POST", alias="project_account_loans_read", route="operations",
         **_api_visibility("project_account_loans_read"))
    async def project_account_loans_read(self, data: Optional[Dict[str, Any]] = None, request: Any = None,
                                         **kwargs: Any) -> Dict[str, Any]:
        asked = _payload(data, **kwargs)
        return await self._project_accounts(
            lambda accounts, owner: accounts.read(owner=owner, project_ref=str(asked.get("project_ref") or "")),
            takes_back=True)   # an owner or admin finds here what to end

    @api(method="POST", alias="project_account_loans_mine", route="operations",
         **_api_visibility("project_account_loans_mine"))
    async def project_account_loans_mine(self, data: Optional[Dict[str, Any]] = None, request: Any = None,
                                         **kwargs: Any) -> Dict[str, Any]:
        shown = await self._project_accounts(lambda accounts, owner: accounts.mine(owner=owner), takes_back=True)
        if shown.get("ok") is True and not _project_accounts_config(self).enabled:
            # Applications ask here whether accounts are switched on, so "off" stays the answer; the list comes with it.
            return {**shown, "ok": False, "error": "project_accounts_off", "status": 403}
        return shown

    @api(method="POST", alias="project_account_loan_uses", route="operations",
         **_api_visibility("project_account_loan_uses"))
    async def project_account_loan_uses(self, data: Optional[Dict[str, Any]] = None, request: Any = None,
                                        **kwargs: Any) -> Dict[str, Any]:
        asked = _payload(data, **kwargs)
        return await self._project_accounts(lambda accounts, owner: accounts.trace(
            owner=owner, project_ref=str(asked.get("project_ref") or ""), loan_id=str(asked.get("loan_id") or "")))

    @api(method="POST", alias="project_account_loan_open", route="operations", csrf=True,
         **_api_visibility("project_account_loan_open"))
    async def project_account_loan_open(self, data: Optional[Dict[str, Any]] = None, request: Any = None,
                                        **kwargs: Any) -> Dict[str, Any]:
        asked = _payload(data, **kwargs)

        async def open_question(accounts: Any, owner: str) -> Dict[str, Any]:
            kept = await accounts.open(owner=owner, session=_browser_session(self), wanted=asked.get("loans"),
                                       project_ref=str(asked.get("project_ref") or ""))
            return {"ok": True, "url": _project_question_page(self, project_accounts.PAGE_PARAMETER, kept["question"])}

        return await self._project_accounts(open_question)

    @api(method="POST", alias="project_account_question_read", route="operations",
         **_api_visibility("project_account_question_read"))
    async def project_account_question_read(self, data: Optional[Dict[str, Any]] = None, request: Any = None,
                                            **kwargs: Any) -> Dict[str, Any]:
        asked = _payload(data, **kwargs)
        return await self._project_accounts(lambda accounts, owner: accounts.question(
            owner=owner, session=_browser_session(self), name=str(asked.get("question") or "")))

    @api(method="POST", alias="project_account_question_answer", route="operations", csrf=True,
         **_api_visibility("project_account_question_answer"))
    async def project_account_question_answer(self, data: Optional[Dict[str, Any]] = None, request: Any = None,
                                              **kwargs: Any) -> Dict[str, Any]:
        asked = _payload(data, **kwargs)
        return await self._project_accounts(lambda accounts, owner: accounts.answer(
            owner=owner, session=_browser_session(self), name=str(asked.get("question") or ""),
            allow=asked.get("allow") is True))

    @api(method="POST", alias="project_account_loan_lower", route="operations", csrf=True,
         **_api_visibility("project_account_loan_lower"))
    async def project_account_loan_lower(self, data: Optional[Dict[str, Any]] = None, request: Any = None,
                                         **kwargs: Any) -> Dict[str, Any]:
        asked = _payload(data, **kwargs)
        return await self._project_accounts(lambda accounts, owner: accounts.lower(
            owner=owner, project_ref=str(asked.get("project_ref") or ""), loan_id=str(asked.get("loan_id") or ""),
            rights=asked.get("rights")), takes_back=True)

    @api(method="POST", alias="project_account_loan_end", route="operations", csrf=True,
         **_api_visibility("project_account_loan_end"))
    async def project_account_loan_end(self, data: Optional[Dict[str, Any]] = None, request: Any = None,
                                       **kwargs: Any) -> Dict[str, Any]:
        asked = _payload(data, **kwargs)
        return await self._project_accounts(lambda accounts, owner: accounts.end(
            owner=owner, project_ref=str(asked.get("project_ref") or ""), loan_id=str(asked.get("loan_id") or "")),
            takes_back=True)

    @api(method="POST", alias="project_account_switch_choose", route="operations", csrf=True,
         **_api_visibility("project_account_switch_choose"))
    async def project_account_switch_choose(self, data: Optional[Dict[str, Any]] = None, request: Any = None,
                                            **kwargs: Any) -> Dict[str, Any]:
        """One agent of this person (``client_id``), or all of theirs in a project (``project_ref``): in or out."""
        asked = {**_payload(data, **kwargs)}
        on, switch = asked.get("on"), _project_account_switch(self)
        named = [name for name in ("client_id", "project_ref") if asked.get(name)]

        async def choose(_accounts: Any, owner: str) -> Dict[str, Any]:
            if (len(named) != 1 or type(on) is not bool or not isinstance(asked[named[0]], str)
                    or len(asked[named[0]]) > 512):
                return project_accounts.refused("project_account_switch_invalid")
            save = switch.choose if named == ["client_id"] else switch.choose_for_project
            await save(owner=owner, on=on, **{named[0]: asked[named[0]]})
            return {"ok": True, "on": on}

        return await self._project_accounts(choose, takes_back=on is False)

    @api(method="POST", alias="project_account_switch_read", route="operations",
         **_api_visibility("project_account_switch_read"))
    async def project_account_switch_read(self, data: Optional[Dict[str, Any]] = None, request: Any = None,
                                          **kwargs: Any) -> Dict[str, Any]:
        """For a person with an agent in the project: what it may use, who allowed it, and whether they left it in."""
        project_ref = str(_payload(data, **kwargs).get("project_ref") or "")

        async def read(accounts: Any, owner: str) -> Dict[str, Any]:
            service = await _automation_access_service(self, request)
            listed = await service.list_access(_platform_user_payload(self))
            if not project_ref or not any(item.get("grantor_subject") == owner and _project_of_listed(item) == project_ref
                                          for item in listed.get("items") or []):
                return project_accounts.refused("project_account_no_agent_here")
            servers = (await _project_servers_for_people(self).for_agents_owner(project_ref=project_ref)
                       if _project_servers_config(self).enabled else [])
            return {"ok": True, "on": await _project_account_switch(self).of_project(owner=owner, project_ref=project_ref),
                    "accounts": await accounts.for_agents_owner(project_ref=project_ref, owner=owner), "servers": servers}

        return await self._project_accounts(read)

    @api(method="POST", alias="project_account_use", route="operations")
    async def project_account_use(self, data: Optional[Dict[str, Any]] = None, request: Any = None,
                                  **kwargs: Any) -> Dict[str, Any]:
        """For the configured services on this server: whose account a call opens, decided anew each time."""
        if not _project_accounts_config(self).enabled or self.pg_pool is None:
            return {"ok": False, "error": "project_accounts_off", "status": 403}
        return await project_accounts.use_account(
            _project_account_door(self), _project_accounts_config(self), _payload(data, **kwargs))

    # Outside MCP servers a project may use (services/project_servers.py), the same way.
    async def _project_servers(self, act: Any, *, takes_back: bool = False) -> Dict[str, Any]:
        """``act(operations, owner)`` for a signed-in person, while this is switched on; taking back works always."""
        if not takes_back and not _project_servers_config(self).enabled:
            return {"ok": False, "error": "project_servers_off", "status": 403}
        owner = _protected_lifecycle_actor(self)
        if not owner:
            return project_accounts.refused("project_account_requires_person")
        if self.pg_pool is None:
            return project_accounts.unavailable("project_servers_unavailable")
        return await project_accounts.answered(act(_project_servers_for_people(self), owner))

    @api(method="POST", alias="project_server_loan_open", route="operations", csrf=True,
         **_api_visibility("project_server_loan_open"))
    async def project_server_loan_open(self, data: Optional[Dict[str, Any]] = None, request: Any = None,
                                       **kwargs: Any) -> Dict[str, Any]:
        asked = _payload(data, **kwargs)

        async def open_question(servers: Any, owner: str) -> Dict[str, Any]:
            kept = await servers.open(
                owner=owner, session=_browser_session(self), project_ref=str(asked.get("project_ref") or ""),
                connector_id=asked.get("connector_id"), tools=asked.get("tools"),
                own_agents=asked.get("own_agents") is True, replaces=str(asked.get("replaces") or ""),
                purpose=asked.get("purpose"), always=asked.get("always"), may_write_to=asked.get("may_write_to"))
            return {"ok": True, "url": _project_question_page(self, project_servers.PAGE_PARAMETER, kept["question"])}

        return await self._project_servers(open_question)

    @api(method="POST", alias="project_server_loans_read", route="operations",
         **_api_visibility("project_server_loans_read"))
    async def project_server_loans_read(self, data: Optional[Dict[str, Any]] = None, request: Any = None,
                                 **kwargs: Any) -> Dict[str, Any]:
        asked = _payload(data, **kwargs)
        return await self._project_servers(lambda servers, owner: servers.read(
            owner=owner, project_ref=str(asked.get("project_ref") or "")))

    @api(method="POST", alias="project_server_loans_shared", route="operations",
         **_api_visibility("project_server_loans_shared"))
    async def project_server_loans_shared(self, data: Optional[Dict[str, Any]] = None, request: Any = None,
                                          **kwargs: Any) -> Dict[str, Any]:
        """For every member: what the project shares, to read."""
        asked = _payload(data, **kwargs)
        return await self._project_servers(lambda servers, member: servers.shared(
            member=member, project_ref=str(asked.get("project_ref") or "")))

    @api(method="POST", alias="project_server_loans_mine", route="operations",
         **_api_visibility("project_server_loans_mine"))
    async def project_server_loans_mine(self, data: Optional[Dict[str, Any]] = None, request: Any = None,
                                 **kwargs: Any) -> Dict[str, Any]:
        asked = _payload(data, **kwargs)

        async def mine(servers: Any, owner: str) -> Dict[str, Any]:
            await _end_links_left_behind(self, owner)
            project_ref = str(asked.get("project_ref") or "")
            found = await servers.mine(owner=owner, project_ref=project_ref)
            if not project_ref:
                return {**found, "settings_uses": await _accounts_in_settings(self, request, owner)}
            if not (project_ref and asked.get("control_id") and _project_servers_config(self).enabled):
                return found   # a page from before names no Card, and while servers are off there is no yes to renew
            old = await _project_yes(self, request).read(project_ref=project_ref, control_id=str(asked["control_id"]))
            return found if old is None else {**found, "project_yes": old}

        shown = await self._project_servers(mine, takes_back=True)
        if shown.get("ok") is True and not _project_servers_config(self).enabled:   # as with accounts above
            return {**shown, "ok": False, "error": "project_servers_off", "status": 403}
        return shown

    @api(method="POST", alias="project_server_loans_before", route="operations",
         **_api_visibility("project_server_loans_before"))
    async def project_server_loans_before(self, data: Optional[Dict[str, Any]] = None, request: Any = None,
                                         **kwargs: Any) -> Dict[str, Any]:
        """For owners and admins: how many people's own accounts end when a kind is shared or switched off."""
        asked = _payload(data, **kwargs)
        return await self._project_servers(lambda servers, owner: servers.used_before(
            owner=owner, project_ref=str(asked.get("project_ref") or "")))

    @api(method="POST", alias="project_server_loan_uses", route="operations",
         **_api_visibility("project_server_loan_uses"))
    async def project_server_loan_uses(self, data: Optional[Dict[str, Any]] = None, request: Any = None,
                                 **kwargs: Any) -> Dict[str, Any]:
        asked = _payload(data, **kwargs)
        return await self._project_servers(lambda servers, owner: servers.trace(
            owner=owner, project_ref=str(asked.get("project_ref") or ""), loan_id=str(asked.get("loan_id") or "")))

    @_APPLICATION_RIGHTS_PEER
    async def application_rights_changed(self, data: Optional[Dict[str, Any]] = None, request: Any = None,
                                         **kwargs: Any) -> Dict[str, Any]:
        """Only the configured lending bundle can notify the Hub of a committed change."""
        from kdcube_ai_app.apps.chat.sdk.infra.bundle_operations import current_peer_caller_bundle_id

        unavailable = {"ok": False, "error": {"code": "application_rights_unavailable"}}
        application, secret_ref = _project_account_authority(self)
        if not application or not secret_ref or getattr(self, "pg_pool", None) is None:
            return unavailable
        if current_peer_caller_bundle_id() != application:
            return {"ok": False, "error": {"code": "application_rights_peer_invalid"}}
        tenant, project = _runtime_tenant_project(self)

        async def claim_nonce(**proof: Any) -> bool:
            claims = await _admission_replay_claims(self)
            redis = None if claims is not None else (getattr(self, "redis", None) or get_async_redis_client(get_settings().REDIS_URL))
            return await claim_admission_nonce(replay_claims=claims, redis=redis, tenant=tenant, project=project, **proof)

        try:
            # The lending application signs the request and its scope. Signature, time and nonce checks
            # precede any change to rights or work sent to client machines.
            return await application_rights.receive_changes(
                _payload(data, **kwargs), store=_application_rights(self), application=application,
                signer_id=application.partition("@")[0], bundle_id=BUNDLE_ID, tenant=tenant, project=project,
                secret=await _project_account_secret(self), claim_nonce=claim_nonce,
            )
        except Exception as exc:  # noqa: BLE001 - a peer retries until its changes commit
            LOGGER.warning("[connection-hub.application-rights] receiver unavailable: %s", type(exc).__name__)
            return unavailable

    @api(method="POST", alias="project_server_question_read", route="operations",
         **_api_visibility("project_server_question_read"))
    async def project_server_question_read(self, data: Optional[Dict[str, Any]] = None, request: Any = None,
                                 **kwargs: Any) -> Dict[str, Any]:
        asked = _payload(data, **kwargs)

        async def read(servers: Any, owner: str) -> Dict[str, Any]:
            said = await servers.question(
                owner=owner, session=_browser_session(self), name=str(asked.get("question") or ""),
                **({"project_yes": lambda project_ref, own_agents: _project_yes(self, request).read(
                    project_ref=project_ref, control_id=str(asked["control_id"]), own_agents=own_agents)}
                   if asked.get("control_id") else {}))
            # The person's own name for the service, beside the one they gave the account
            names = await _names_of_services(self, owner)
            said["server"]["service"] = names.get(remote_mcp_names.address_of(said["server"].pop("known_as")), "")
            return said

        return await self._project_servers(read)

    @api(method="POST", alias="project_server_question_answer", route="operations", csrf=True,
         **_api_visibility("project_server_question_answer"))
    async def project_server_question_answer(self, data: Optional[Dict[str, Any]] = None, request: Any = None,
                                 **kwargs: Any) -> Dict[str, Any]:
        asked = _payload(data, **kwargs)

        async def renew(project_ref: str, service: str, own_agents: bool) -> None:
            await _project_yes(self, request).renew(project_ref=project_ref, control_id=str(asked.get("control_id") or ""),
                                                    service=service, tools=asked.get("project_tools"), own_agents=own_agents)

        return await self._project_servers(lambda servers, owner: servers.answer(
            owner=owner, session=_browser_session(self), name=str(asked.get("question") or ""),
            allow=asked.get("allow") is True, ends=asked.get("ends"), renew=renew if asked.get("project_tools") else None))

    @api(method="POST", alias="project_server_project_yes", route="operations", csrf=True,
         **_api_visibility("project_server_project_yes"))
    async def project_server_project_yes(self, data: Optional[Dict[str, Any]] = None, request: Any = None,
                                         **kwargs: Any) -> Dict[str, Any]:
        """An owner or admin says the project's own yes to a service again, for the tools the page showed. No account is touched."""
        asked = _payload(data, **kwargs)

        async def renew(_servers: Any, _owner: str) -> Dict[str, Any]:
            if not _browser_session(self):   # never for a Card: an agent would say yes to itself
                return project_accounts.refused("project_account_requires_person")
            await _project_yes(self, request).renew(
                project_ref=str(asked.get("project_ref") or ""), control_id=str(asked.get("control_id") or ""),
                service=str(asked.get("service") or ""), tools=asked.get("tools"))
            return {"ok": True}

        return await self._project_servers(renew)

    @api(method="POST", alias=UPLOAD_ACT_STAGE, route="public")
    async def upload_act_stage_file(self, request: Any = None, **_: Any) -> Any:
        if request is None or self.pg_pool is None or not _project_servers_config(self).enabled:
            return JSONResponse(status_code=404, content={"error": "project_upload_act_unavailable"})
        try:
            said = await _upload_act_files(self).stage(request.query_params.get("object_ref", ""),
                                                      request.query_params.get("upload_token", ""), request.stream(), _upload_acts(self).claim_slot)
        except project_accounts.ProjectAccountRefused:
            return JSONResponse(status_code=403, content={"error": "project_upload_act_invalid"})
        return JSONResponse(content=said, headers={"Cache-Control": "no-store"})

    @api(method="GET", alias=UPLOAD_ACT_FETCH, route="public")
    async def upload_act_checked_file(self, request: Any = None, **_: Any) -> Any:
        if request is None or self.pg_pool is None or not _project_servers_config(self).enabled:
            return JSONResponse(status_code=404, content={"error": "project_upload_act_unavailable"})
        ref = request.query_params.get("object_ref", "")
        files = _upload_act_files(self)
        try:
            claim = await files.token_claims(ref, request.query_params.get("download_token", ""), writes=False)
            owner, key = claim["user_id"], claim.get("conversation_id", "")
            tools = _project_server_tools(self)
            if not key or tools is None:
                return JSONResponse(status_code=403, content={"error": "project_upload_act_over"})
            _name, content = await file_staging.load_staged_a(files._root(), ref, owner=files.owner(owner))
            await tools.claim_checked_upload(owner, ref, key, content)
        except project_accounts.ProjectAccountRefused as refusal:
            return JSONResponse(status_code=403, content={"error": refusal.reason})
        except (FileNotFoundError, ValueError):
            return JSONResponse(status_code=403, content={"error": "project_upload_act_invalid"})
        return Response(content, media_type="application/octet-stream", headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    async def _waiting_calls_of(self, act: Any) -> Dict[str, Any]:
        """``act(calls, owner)`` for the person in their own browser, never for a Card: that would say yes to itself."""
        owner = _protected_lifecycle_actor(self)
        if not owner or not _browser_session(self):
            return project_accounts.refused("project_account_requires_person")
        if self.pg_pool is None or not _project_servers_config(self).enabled:
            return project_accounts.unavailable("project_waiting_unavailable")
        return await project_accounts.answered(act(_waiting_calls_for_people(self), owner))

    @api(method="POST", alias="waiting_calls_list", route="operations", **_api_visibility("waiting_calls_list"))
    async def waiting_calls_list(self, data: Optional[Dict[str, Any]] = None, request: Any = None, **kwargs: Any) -> Dict[str, Any]:
        """Every agent's calls that wait for this person, over all projects, and what was answered within a day."""
        return await self._waiting_calls_of(lambda calls, owner: calls.list(owner=owner))

    @api(method="POST", alias="waiting_call_look", route="operations", **_api_visibility("waiting_call_look"))
    async def waiting_call_look(self, data: Optional[Dict[str, Any]] = None, request: Any = None, **kwargs: Any) -> Dict[str, Any]:
        asked = _payload(data, **kwargs)
        return await self._waiting_calls_of(lambda calls, owner: calls.look(
            owner=owner, name=str(asked.get("id") or ""), arguments=asked.get("arguments")))

    @api(method="POST", alias="waiting_call_file", route="operations", **_api_visibility("waiting_call_file"))
    async def waiting_call_file(self, data: Optional[Dict[str, Any]] = None, request: Any = None, **kwargs: Any) -> Dict[str, Any]:
        """One file of a call that waits for this person, for the window in which they decide."""
        asked = _payload(data, **kwargs)
        return await self._waiting_calls_of(lambda calls, owner: calls.file(
            owner=owner, name=str(asked.get("id") or ""), mark=asked.get("mark"), staged_ref=asked.get("staged_ref")))

    @api(method="POST", alias="waiting_call_answer", route="operations", csrf=True, **_api_visibility("waiting_call_answer"))
    async def waiting_call_answer(self, data: Optional[Dict[str, Any]] = None, request: Any = None, **kwargs: Any) -> Dict[str, Any]:
        asked = _payload(data, **kwargs)
        return await self._waiting_calls_of(lambda calls, owner: calls.answer(
            owner=owner, name=str(asked.get("id") or ""), answer=asked.get("answer"), mark=asked.get("mark"),
            arguments=asked.get("arguments"), remember_upload=asked.get("remember_upload") is True))

    @api(method="POST", alias="project_server_loan_lower", route="operations", csrf=True,
         **_api_visibility("project_server_loan_lower"))
    async def project_server_loan_lower(self, data: Optional[Dict[str, Any]] = None, request: Any = None,
                                 **kwargs: Any) -> Dict[str, Any]:
        asked = _payload(data, **kwargs)
        return await self._project_servers(lambda servers, owner: servers.lower(
            owner=owner, project_ref=str(asked.get("project_ref") or ""), loan_id=str(asked.get("loan_id") or ""),
            tools=asked.get("tools")), takes_back=True)

    @api(method="POST", alias="project_server_loan_end", route="operations", csrf=True,
         **_api_visibility("project_server_loan_end"))
    async def project_server_loan_end(self, data: Optional[Dict[str, Any]] = None, request: Any = None,
                                 **kwargs: Any) -> Dict[str, Any]:
        asked = _payload(data, **kwargs)
        return await self._project_servers(lambda servers, owner: servers.end(
            owner=owner, project_ref=str(asked.get("project_ref") or ""), loan_id=str(asked.get("loan_id") or "")),
            takes_back=True)

    async def _lent_app_act(self, act: Any, *, takes_back: bool = False) -> Dict[str, Any]:
        """``act(apps, person)`` for a signed-in person, never for an agent's Card; taking back works always."""
        if not takes_back and not _project_servers_config(self).enabled:
            return {"ok": False, "error": "project_servers_off", "status": 403}
        person = _protected_lifecycle_actor(self)
        if not person:
            return project_accounts.refused("project_account_requires_person")
        apps = _lent_apps(self)
        if apps is None:
            return project_accounts.unavailable("project_servers_unavailable")
        try:
            return await act(apps, person)
        except Exception as exc:
            return _remote_mcp_failure(exc)

    @api(method="POST", alias="project_server_app_lend", route="operations", csrf=True,
         **_api_visibility("project_server_app_lend"))
    async def project_server_app_lend(self, data: Optional[Dict[str, Any]] = None, request: Any = None,
                                      **kwargs: Any) -> Dict[str, Any]:
        """The app of this account, for the members of one project. Never the account."""
        asked = _payload(data, **kwargs)
        return await self._lent_app_act(lambda apps, person: apps.lend(
            owner=person, project_ref=str(asked.get("project_ref") or ""), connector_id=str(asked.get("connector_id") or "")))

    @api(method="POST", alias="project_server_app_end", route="operations", csrf=True,
         **_api_visibility("project_server_app_end"))
    async def project_server_app_end(self, data: Optional[Dict[str, Any]] = None, request: Any = None,
                                     **kwargs: Any) -> Dict[str, Any]:
        asked = _payload(data, **kwargs)
        return await self._lent_app_act(lambda apps, person: apps.take_back(
            person=person, project_ref=str(asked.get("project_ref") or ""), endpoint=str(asked.get("endpoint") or "")), takes_back=True)

    @api(method="POST", alias="project_server_loan_describe", route="operations", csrf=True,
         **_api_visibility("project_server_loan_describe"))
    async def project_server_loan_describe(self, data: Optional[Dict[str, Any]] = None, request: Any = None,
                                           **kwargs: Any) -> Dict[str, Any]:
        asked = _payload(data, **kwargs)
        return await self._project_servers(lambda servers, owner: servers.describe(
            owner=owner, project_ref=str(asked.get("project_ref") or ""), loan_id=str(asked.get("loan_id") or ""),
            purpose=asked.get("purpose")))

    @api(method="POST", alias="project_server_loan_write_to", route="operations", csrf=True,
         **_api_visibility("project_server_loan_write_to"))
    async def project_server_loan_write_to(self, data: Optional[Dict[str, Any]] = None, request: Any = None,
                                           **kwargs: Any) -> Dict[str, Any]:
        asked = _payload(data, **kwargs)
        return await self._project_servers(lambda servers, owner: servers.write_to(
            owner=owner, project_ref=str(asked.get("project_ref") or ""), loan_id=str(asked.get("loan_id") or ""),
            everyone=asked.get("everyone"), recipients=asked.get("recipients"), was=asked.get("was")))

    @cron(alias="project-upload-file-retention", cron_expression="* * * * *", timezone="UTC", span="system")
    async def prune_project_upload_files(self) -> Dict[str, Any]:
        """Remove a copy when the act ends or the owner can no longer answer it."""
        if self.pg_pool is None or not _project_servers_config(self).enabled:
            return {"ok": True, "dropped": 0}
        calls, uploads, files = _waiting_calls(self), _upload_acts(self), _staged_files(self)
        count = 0
        for row in await calls.expired_uploads():
            if await files.drop(row["lender_subject"], staged_of_row(row)):
                await calls.upload_files_dropped(row["id"], row["staged"])
                count += 1
        for row in await uploads.due():
            if await files.drop(row["lender_subject"], [{"staged_ref": row["staged_ref"]}]):
                await uploads.dropped(id=row["id"], access_id=row["access_id"])
                count += 1
        await uploads.prune()
        return {"ok": True, "dropped": count}

    @cron(alias="project-account-trace-prune", cron_expression="17 3 * * *", timezone="UTC", span="system")
    async def prune_project_account_trace(self) -> Dict[str, Any]:
        """Once a day: drop what the trace has kept long enough."""
        if self.pg_pool is None:
            return {"ok": True, "dropped": 0}
        return {"ok": True, "dropped": await _project_account_stores(self)[2].prune()}

    @api(method="POST", alias="project_agent_launch_authorize", route="operations")
    async def project_agent_launch_authorize(
        self, data: Optional[Dict[str, Any]] = None, request: Any = None, **kwargs: Any,
    ) -> Dict[str, Any]:
        async def owner_cards(owner: str, project_ref: str, resource: str, required_grants: list[str], **asked: str) -> bool:
            return await self._launch_owner_cards(request, owner, project_ref, resource, required_grants, **asked)

        return await agent_launch_permission(
            self, _payload(data, **kwargs), tenant_project=_runtime_tenant_project(self), owner_cards=owner_cards,
        )

    @api(method="POST", alias="project_agent_launch_pool", route="operations")
    async def project_agent_launch_pool(
        self, data: Optional[Dict[str, Any]] = None, request: Any = None, **kwargs: Any,
    ) -> Dict[str, Any]:
        """The launch consents in force for the people the project host names; read-only, for that host."""
        return await agent_launch_pool(self, _payload(data, **kwargs), tenant_project=_runtime_tenant_project(self))

    def _launch_peer_request(self, request: Any) -> Any:
        if request is not None:
            return request
        # The local bundle bridge has a platform actor but no HTTP request. This
        # carrier supplies OAuth configuration and stores. It carries no credentials.
        # The OAuth helpers read ``request.app.state`` for the services the
        # serving process installed (the delegated serving readers, the stores), and
        # Starlette's ``Request.app`` is ``scope["app"]``. The carrier names the app
        # of the process it runs in, so every such read finds what a real request
        # finds; only a process without one gets an empty state.
        from starlette.requests import Request
        from .surfaces.oauth_original_exchange_host import configured_issuer

        delegated = _connections_config(self).get("delegated_credentials") or {}
        issuer = urlsplit(configured_issuer((delegated.get("oauth") or {}).get("issuer")))
        return Request({
            "type": "http", "method": "POST", "scheme": issuer.scheme, "path": issuer.path or "/",
            "root_path": "", "headers": [], "query_string": b"", "app": _serving_process_app(),
            "server": (issuer.hostname, issuer.port or (443 if issuer.scheme == "https" else 80)),
        })

    async def _bind_launch_serving_resolvers(self, request: Any) -> None:
        """Give the in-process carrier the delegated serving readers.

        chat-proc installs these readers on its own web app's state; the carrier's
        empty app has none, so the approve read the active catalog as "" and refused
        every request with ``consent_catalog_changed``. The readers are built by the
        SDK's own builder, once per entrypoint, and read the catalog fresh each time.
        A request that already resolves them (a real HTTP request) is left alone.
        """
        from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.serving import (
            SERVING_RESOLVERS_ATTR,
            build_delegated_serving_resolvers,
            delegated_serving_resolvers,
        )

        if delegated_serving_resolvers(request) is not None:
            return
        resolvers = getattr(self, "_launch_serving_resolvers", None)
        if resolvers is None:
            tenant, project = _runtime_tenant_project(self)
            resolvers = await build_delegated_serving_resolvers(
                redis=getattr(self, "redis", None) or get_async_redis_client(get_settings().REDIS_URL),
                tenant=tenant, project=project,
            )
            if resolvers is None:
                return
            self._launch_serving_resolvers = resolvers
        setattr(request.state, SERVING_RESOLVERS_ATTR, resolvers)

    async def _launch_consent_catalog(self, request: Any, profile: Mapping[str, Any], resource: str) -> Dict[str, Any]:
        """The catalog version a delegated approve may use for this consent, and what it may give at most.

        The consent stands until the person withdraws it, and it covers what they approved. It names the catalog
        version it was saved under. When another version serves now, both are read and the standard worker profile they
        give the resource is compared without prose. Equal: the approve goes on under the active version. Different: it
        goes on too, with ``within``, the approved rights that still stand; what is new is left out. It is refused,
        naming the change, only when the saved version is gone, when nothing that was approved can be told to stand, or
        when the platform under this app cannot keep a Card within a limit.

        The platform's general approval always gets ``within``: without a change it is the whole approved profile.
        """
        import inspect

        from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth.http.routes import (
            approve_board_launch_device,
        )
        from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.serving import (
            delegated_serving_resolvers,
        )

        # The general call always takes a limit: without a change it is the whole of what was approved.
        general = person_device_approval.general_calls() is not None
        unavailable = {"ok": False, "error": "agent_launch_approval_unavailable", "status": 503}
        name = str(profile.get("profile") or person_device_approval.EARLIER_PROFILE)
        saved = str(profile.get("catalog_version") or "")
        resolvers = delegated_serving_resolvers(request)
        if not saved or resolvers is None:
            return unavailable if general else {"ok": True, "catalog_version": saved}
        try:
            active = await resolvers.catalog.resolve_active()
            if not active or not getattr(active, "version", ""):
                return unavailable if general else {"ok": True, "catalog_version": saved}
            if active.version == saved:
                if not general:
                    return {"ok": True, "catalog_version": saved}
                return self._whole_launch_profile(active, profile, resource, name)
            baseline = await resolvers.catalog.resolve_version(saved)
        except Exception:  # noqa: BLE001 - an unreadable catalog decides nothing; the approve is not made
            LOGGER.warning("launch consent catalog unreadable saved=%s", saved, exc_info=True)
            return unavailable
        change = launch_profile_change(
            saved=getattr(baseline, "connections", None) if baseline is not None else None,
            active=getattr(active, "connections", None), resource=resource, permissions=profile.get("permissions"),
            profile=name,
        )
        if change:
            within = launch_profile_within(
                saved=getattr(baseline, "connections", None) if baseline is not None else None,
                active=getattr(active, "connections", None), resource=resource, permissions=profile.get("permissions"),
                profile=name,
            )
            keeps_within = general or "within" in inspect.signature(approve_board_launch_device).parameters
            LOGGER.info("launch consent catalog changed saved=%s active=%s kept=%s change=%s", saved, active.version,
                        within is not None and keeps_within, json.dumps(change, sort_keys=True))
            if within is not None and keeps_within:
                return {"ok": True, "catalog_version": str(active.version), "within": within}
            return {"ok": False, "error": "consent_catalog_changed", "status": 409, "change": change,
                    "saved_catalog_version": saved, "active_catalog_version": active.version}
        LOGGER.info("launch consent kept across a wording-only catalog change saved=%s active=%s",
                    saved, active.version)
        if general:
            return self._whole_launch_profile(active, profile, resource, name)
        return {"ok": True, "catalog_version": str(active.version)}

    @staticmethod
    def _whole_launch_profile(active: Any, profile: Mapping[str, Any], resource: str, name: str) -> Dict[str, Any]:
        within = launch_profile_whole(active=getattr(active, "connections", None), resource=resource,
                                      permissions=profile.get("permissions"), profile=name)
        if within is None:
            return {"ok": False, "error": "board_launch_worker_profile_unavailable", "status": 409}
        return {"ok": True, "catalog_version": str(active.version), "within": within}

    @api(method="POST", alias="project_agent_launch_approve", route="operations")
    async def project_agent_launch_approve(
        self, data: Optional[Dict[str, Any]] = None, request: Any = None, **kwargs: Any,
    ) -> Dict[str, Any]:
        """Decide the new agent's exact machine-attested device request."""
        from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth.http.routes import (
            approve_board_launch_device,
        )
        from kdcube_ai_app.apps.chat.sdk.infra.bundle_operations import current_peer_caller_bundle_id
        from .services.project_membership import project_membership_config

        payload = _payload(data, **kwargs)
        provider = project_membership_config(self)
        if not provider.provider_bundle_id or current_peer_caller_bundle_id() != provider.provider_bundle_id:
            return {"ok": False, "error": "agent_launch_consent_project_host_required", "status": 403}
        from .surfaces.oauth_original_exchange_host import OriginalExchangeHostingUnavailable

        try:
            request = self._launch_peer_request(request)
        except (OriginalExchangeHostingUnavailable, ValueError):
            return {"ok": False, "error": "agent_launch_approval_unavailable", "status": 503}
        fields = ("project_ref", "owner_subject", "resource", "machine", "runtime", "runtime_session_id",
                  "run_request_id", "account_fingerprint", "user_code")
        if any(not isinstance(payload.get(key), str) or not payload[key] or len(payload[key]) > 512 for key in fields):
            return {"ok": False, "error": "agent_launch_consent_request_invalid", "status": 400}

        async def owner_cards(owner: str, project_ref: str, resource: str, required_grants: list[str]) -> bool:
            return await self._launch_owner_cards(request, owner, project_ref, resource, required_grants)

        await _bind_delegated_client_request_config(self, request)
        await self._bind_launch_serving_resolvers(request)
        general = person_device_approval.general_calls()
        succeeds, approve, succession = payload.get("succeeds"), approve_board_launch_device, None
        if succeeds is not None:
            # The new agent takes over from another of the same person in this project: its Card is no wider than that
            # one's, and the person allowed this act by its own name.
            approve = _succeeding_device_approval(self)
            if approve is None:
                return {"ok": False, "error": "agent_launch_approval_unavailable", "status": 503}
            names = ("proof_access_id", "predecessor_access_id")
            if (payload.get("delegated") is not True or not isinstance(succeeds, Mapping) or set(succeeds) != set(names)
                    or any(not isinstance(succeeds[name], str) or not 0 < len(succeeds[name]) <= 256 for name in names)):
                return {"ok": False, "error": "agent_launch_consent_request_invalid", "status": 400}
            claims = card_succession_store(self, *_runtime_tenant_project(self))
            if general is not None:
                succession = person_device_approval.CardSuccession(
                    request=request, claims=claims, access=await _automation_access_service(self, request),
                    owner=payload["owner_subject"], launch=payload, **succeeds)
            else:
                approve = functools.partial(approve, **succeeds, claims=claims)
        # The Card of the agent this one replaces, also where the new one starts like any other. It gives nothing: it can
        # only carry the owner's no.
        earlier = payload.get("replaces_access_id", "") if succeeds is None else succeeds["predecessor_access_id"]
        if not isinstance(earlier, str) or len(earlier) > 256:
            return {"ok": False, "error": "agent_launch_consent_request_invalid", "status": 400}
        owner, resource = payload["owner_subject"], payload["resource"]
        principal_ref = payload.get("actor_principal")
        if payload.get("delegated") is True:
            if not isinstance(principal_ref, str) or not principal_ref.startswith("card:") or not 5 < len(principal_ref) <= 256:
                return {"ok": False, "error": "agent_launch_consent_request_invalid", "status": 400}
            grant = await agent_launch_permission(
                self, {**payload, "action": "approve" if succeeds is None else ROTATE_SHARED},
                tenant_project=_runtime_tenant_project(self),
                owner_cards=owner_cards, include_approval_profile=True,
            )
            if grant.get("ok") is not True:
                return grant
            profile = grant.get("approval_profile")
            if not isinstance(profile, Mapping) or profile.get("resource") != resource:
                return {"ok": False, "error": "agent_launch_approval_requires_updated_consent", "status": 409}
            if general is not None and person_device_approval.kept_terms(profile) is None:
                return {"ok": False, "error": "agent_launch_approval_requires_updated_consent", "status": 409}
            # The stored grant contains only the catalog-pinned worker grants the
            # person selected. The live owner Cards and launch grant stood above.
            principal = {"user_id": owner, "permissions": profile.get("permissions") or []}
            grant_version = grant["grant_version"]
            # A catalog change never withdraws the consent: the new Card gets what was approved and still stands.
            current = await self._launch_consent_catalog(request, profile, resource)
            if current.get("ok") is not True:
                return current
            profile = {**profile, "catalog_version": current["catalog_version"]}
            limit = {"within": current["within"]} if "within" in current else {}
        else:
            required = payload.get("required_grants")
            try:
                held = (principal_ref == f"user:{owner}" and _protected_lifecycle_actor(self) == owner
                        and isinstance(required, list)
                        and await owner_cards(owner, payload["project_ref"], resource, required))
            except OwnerCardsUnavailable:
                return {"ok": False, "error": "agent_launch_consent_unavailable", "status": 503}
            if not held:
                return {"ok": False, "error": "agent_launch_consent_owner_card_required", "status": 403}
            principal = _platform_user_payload(self)
            profile = await person_device_approval.prepare(
                request, owner=principal, application=provider.provider_bundle_id, resource=resource)
            if profile.get("ok") is not True:
                return profile
            grant_version, limit = "", {}
            if general is not None:
                current = await self._launch_consent_catalog(request, profile, resource)
                if current.get("ok") is not True:
                    return current
                limit = {"within": current["within"]}
        if earlier:
            # Nobody approves the new Card by hand, so the owner's no to the old agent is written down for it first.
            try:
                await _keep_project_account_no(self, request, owner, earlier, payload["user_code"])
            except Exception as exc:  # noqa: BLE001 - a choice that may be lost is no ground for a new Card
                LOGGER.warning("[connection-hub.project-accounts] a no can't be kept: %s", type(exc).__name__)
                return {"ok": False, "error": "agent_launch_approval_unavailable", "status": 503}
        if general is not None:
            name, match = person_device_approval.kept_terms(profile)
            response = await general[1](
                request, owner=principal, application=provider.provider_bundle_id, resource=resource, profile=name,
                facts={key: payload[key] for key in person_device_approval.DEVICE_FACTS},
                limited_to=person_device_approval.limited_to(match, payload),
                receipt_facts=(payload["project_ref"], payload["run_request_id"]), user_code=payload["user_code"],
                catalog_version=str(profile["catalog_version"]), actor_principal=principal_ref, grant_version=grant_version,
                succession=succession, **limit,
            )
        else:
            response = await approve(
                request, owner=principal, board_bundle=provider.provider_bundle_id, resource=resource,
                catalog_version=str(profile.get("catalog_version") or ""),
                actor_principal=principal_ref, grant_version=grant_version, **limit,
                **{key: payload[key] for key in fields if key not in ("owner_subject", "resource")},
            )
        result = json.loads(response.body)
        if result.get("ok") is not True and general is not None:
            return person_device_approval.present_refusal(result, response.status_code)
        if result.get("ok") is not True:
            return {"ok": False, "error": result.get("error") or "agent_launch_approval_unavailable",
                    "status": response.status_code}
        return result

    # ── an attending agent's GitHub token ────────────────────────────

    @api(method="POST", alias="project_owner_github_link_state", route="operations")
    async def project_owner_github_link_state(
        self, data: Optional[Dict[str, Any]] = None, request: Any = None, **kwargs: Any,
    ) -> Dict[str, Any]:
        """The configured project host supplies the verified grantor from its serving Card; nobody else may ask."""
        from kdcube_ai_app.apps.chat.sdk.infra.bundle_operations import current_peer_caller_bundle_id
        from .services.project_membership import project_membership_config

        provider = project_membership_config(self)
        if not provider.provider_bundle_id or current_peer_caller_bundle_id() != provider.provider_bundle_id:
            return {"ok": False, "error": "project_github_link_state_project_host_required", "status": 403}
        payload = _payload(data, **kwargs)
        owner = str(payload.get("owner_subject") or "").strip()
        project_ref = str(payload.get("project_ref") or "").strip()
        if not owner or not project_ref or is_application_authority_subject(owner):
            return {"ok": False, "error": "project_github_link_state_requires_owner"}
        key = await _project_github_key(self, request, {"user_id": owner})
        return await key.link_state(project_ref=project_ref, request_id=_audit_request_id(request))

    @api(method="POST", alias="project_agent_github_token_issue", route="public")
    async def project_agent_github_token_issue(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        **kwargs: Any,
    ) -> Any:
        """Give an attending agent its owner's GitHub token for one repository.

        The agent's Card bearer authenticates the call (the relay attaches it
        from the host's native store); the owner and the Card come from its
        verified facts. The project host decides attendance, the Card's
        GitHub use and the repository; then the owner's My Card link issues.
        """

        payload = _payload(data, **kwargs)
        await _bind_delegated_client_request_config(self, request)
        # Older clients use the dedicated header. Authorization clients need
        # the exact issuer operation on their Card before reaching this route.
        # The project host decides whether to release a key on either path.
        token = card_bearer(request)
        if token:
            denial = await authenticate_card_bearer(request, token)
        else:
            denial = await authorize_delegated_mcp_proxy_request(
                request=request,
                body=b"{}",
                auth=_delegated_gateway_auth_config(self),
            )
        if denial is not None:
            return denial
        view = DelegatedCredentialView.from_request(request)
        if not (view.present and view.grantor_user_id and view.registry_access_id and view.client_id):
            return {"ok": False, "error": "agent_credential_missing", "status": 401}
        # Its own service, not the request's: that one reads the card's policies, and nothing here looks at them.
        access = await _automation_access_service_for(self, oauth_delegated_config(request), with_policies=False)
        card = await access.card_for_access_id(
            grantor_subject=view.grantor_user_id,
            access_id=view.registry_access_id,
        )
        if card is None or card.client_id != view.client_id:
            return {"ok": False, "error": "agent_card_not_found", "status": 403}
        # From here Connection Hub acts as itself: the board is asked with the
        # peer proof, never under the agent's Card (surfaces/card_bearer.py).
        forget_card_bearer(request)

        async def _resolve_secret(secret_path: str) -> str:
            return await _bundle_secret_value(
                self,
                secret_path=secret_path,
                trace_scope="project_membership.peer_proof",
                warn_missing=True,
            )

        async def _client_secret_resolver(*, provider_id: str, connector_app_id: str, connector_app: Any) -> str:
            return await _delegated_to_kdcube_client_secret(
                self,
                provider_id=provider_id,
                connector_app_id=connector_app_id,
                connector_app=connector_app,
            )

        def _audit(event: Dict[str, Any]) -> None:
            LOGGER.info("[connection-hub.github] %s", json.dumps(event, sort_keys=True))

        issuer = AgentGitHubTokenIssuer(
            access=access,
            config=delegated_to_kdcube_config(getattr(self, "bundle_props", {}) or {}),
            store_for=lambda owner: _delegated_to_kdcube_store(self, owner),
            authorize=descriptor_github_authorizer(self, resolve_secret=_resolve_secret),
            client_secret_resolver=_client_secret_resolver,
            refresh_lock=_delegated_to_kdcube_refresh_lock(self),
            audit=_audit,
        )
        return await issuer.issue(
            grantor_subject=view.grantor_user_id,
            access_id=view.registry_access_id,
            project_ref=str(payload.get("project_ref") or "").strip(),
            repository=str(payload.get("repository") or "").strip(),
            request_id=_audit_request_id(request),
        )

    # ── direct protected-service admission ──────────────────────────────────

    @api(method="POST", alias="card_transaction_participant", route="public", **_PROVED_BY_THE_PEERS_SIGNATURE)
    @request_counters.counted("card_transaction_participant")
    async def card_transaction_participant(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        **kwargs: Any,
    ) -> Any:
        """The Hub's Card participant, driven by another application's coordinator.

        Platform and browser session values never establish this authority:
        the caller is the admission proof's service id, configured under
        connections.card_transactions.callers. Every authenticated answer is
        signed (card-transaction-participant-receipt.v1); anything that cannot
        be authenticated or served is an unsigned refusal, which the caller
        treats as unavailable. Disabled refuses only a new prepare.
        """
        del request
        payload = _payload(data, **kwargs)
        unavailable = {"ok": False, "status": 503, "error": {"code": "card_participant_unavailable"}}
        config = _delegated_authority_config(self)
        pg_pool = getattr(self, "pg_pool", None)
        redis = getattr(self, "redis", None) or get_async_redis_client(get_settings().REDIS_URL)
        persistence = await _delegated_card_persistence(self, redis)
        if not config.uses_postgresql or pg_pool is None or persistence is None:
            return unavailable
        try:
            # Caller secrets are needed to verify the proof; nothing else is built yet.
            built = await _card_participant_callers(self, persistence)
        except Exception:  # noqa: BLE001 - never internal text to a peer
            LOGGER.exception("[connection-hub.card-transactions] participant callers unavailable")
            return unavailable
        if not built.callers:
            return unavailable

        async def compose_after_authentication() -> None:
            # Only an authenticated, fresh request reaches the decision store.
            try:
                decisions = await _card_decision_store(self, pg_pool)
                card_transaction_coordinator(
                    persistence=persistence, decisions=decisions, grant_store=await _oauth_grant_store(self),
                    policies=_invocation_policy_service(self), authorities=built.authorities,
                    catalog_store=_delegated_catalog_store(self),
                    accounts_for=lambda owner: _delegated_to_kdcube_store(self, owner),
                    issuance_store=_durable_authority(self).oauth,
                    credential_handles=_durable_authority(self).card_handles,
                    resident_credentials=_resident_credential_provider())
            except Exception:
                LOGGER.exception("[connection-hub.card-transactions] participant operation unavailable")
                raise

        tenant, project = _runtime_tenant_project(self)
        operation = CardTransactionParticipantOperation(
            callers=built.callers, card_store=persistence.card_store, nonces=redis,
            enabled=card_transactions_enabled(_connections_config(self)), clock=time.time,
            nonce_prefix=f"connection-hub:{tenant}:{project}:card-participant:nonce:",
            after_authentication=compose_after_authentication)
        return await operation.answer(payload)

    @api(method="POST", alias="card_invitation_census_read", route="public")
    @request_counters.counted("card_invitation_census_read")
    async def card_invitation_census_read(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        **kwargs: Any,
    ) -> Any:
        """A signed read of ONE managed project's invitation Controls, enumerated by the Hub.

        Same peer authentication and scope entitlement as card_census_read. The caller names only the
        scope; the Hub lists the project's partition and answers every invitation Control with its exact
        revision and state, or refuses the whole read (a staged Card, an invalid identity).
        """
        del request
        payload = _payload(data, **kwargs)
        unavailable = {"ok": False, "status": 503, "error": {"code": "card_participant_unavailable"}}
        redis = getattr(self, "redis", None) or get_async_redis_client(get_settings().REDIS_URL)
        persistence = await _delegated_card_persistence(self, redis)
        if persistence is None:
            return unavailable
        try:
            built = await _card_participant_callers(self, persistence)
        except Exception:  # noqa: BLE001 - never internal text to a peer
            LOGGER.exception("[connection-hub.card-transactions] invitation census callers unavailable")
            return unavailable
        if not built.callers:
            return unavailable
        tenant, project = _runtime_tenant_project(self)
        from connection_hub.delegated_credentials.cards.invitation_census_read import (
            CardInvitationCensusReadOperation,
        )
        operation = CardInvitationCensusReadOperation(
            callers=built.callers, card_store=persistence.card_store, nonces=redis, clock=time.time,
            nonce_prefix=f"connection-hub:{tenant}:{project}:card-invitation-census:nonce:")
        return await operation.answer(payload)

    @api(method="POST", alias="card_census_read", route="public", **_PROVED_BY_THE_PEERS_SIGNATURE)
    @request_counters.counted("card_census_read")
    async def card_census_read(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        **kwargs: Any,
    ) -> Any:
        """A signed, optimistic read of one project's person Cards, chains and the active catalog.

        Same peer authentication as card_transaction_participant (the caller
        descriptor under connections.card_transactions.callers). The answer is
        never a census by itself: the caller supplies the persons and owns
        completeness; prepare re-verifies every revision it then reserves.
        """
        del request
        payload = _payload(data, **kwargs)
        unavailable = {"ok": False, "status": 503, "error": {"code": "card_participant_unavailable"}}
        redis = getattr(self, "redis", None) or get_async_redis_client(get_settings().REDIS_URL)
        persistence = await _delegated_card_persistence(self, redis)
        if persistence is None:
            return unavailable
        try:
            built = await _card_participant_callers(self, persistence)
        except Exception:  # noqa: BLE001 - never internal text to a peer
            LOGGER.exception("[connection-hub.card-transactions] census callers unavailable")
            return unavailable
        if not built.callers:
            return unavailable
        tenant, project = _runtime_tenant_project(self)
        operation = CardCensusReadOperation(
            callers=built.callers, card_store=persistence.card_store, catalog_store=_delegated_catalog_store(self),
            nonces=redis, clock=time.time, nonce_prefix=f"connection-hub:{tenant}:{project}:card-census:nonce:",
            project_families=_project_resource_families(_connections_config(self)))
        return await operation.answer(payload)

    @api(method="POST", alias="card_read_collection_register", route="public")
    @request_counters.counted("card_read_collection_register")
    async def card_read_collection_register(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        **kwargs: Any,
    ) -> Any:
        """Seal a project-wide Card read collection; answer its bounded reference.

        Same peer authentication and scope entitlement as card_census_read. The
        caller names the persons and owns completeness; the Hub derives their
        Cards itself and seals them once, so the caller's decision intent holds
        only the reference (card_read_collection_operation.py).
        """
        del request
        payload = _payload(data, **kwargs)
        unavailable = {"ok": False, "status": 503, "error": {"code": "card_participant_unavailable"}}
        redis = getattr(self, "redis", None) or get_async_redis_client(get_settings().REDIS_URL)
        persistence = await _delegated_card_persistence(self, redis)
        if persistence is None:
            return unavailable
        try:
            built = await _card_participant_callers(self, persistence)
        except Exception:  # noqa: BLE001 - never internal text to a peer
            LOGGER.exception("[connection-hub.card-transactions] collection callers unavailable")
            return unavailable
        if not built.callers:
            return unavailable
        tenant, project = _runtime_tenant_project(self)
        card_service = getattr(persistence, "card_service", None)
        if not callable(getattr(card_service, "collection_section", None)):
            return unavailable  # Never seal without the collection lock retention takes
        operation = CardReadCollectionOperation(
            callers=built.callers, card_store=persistence.card_store, catalog_store=_delegated_catalog_store(self),
            nonces=redis, clock=time.time, nonce_prefix=f"connection-hub:{tenant}:{project}:card-collection:nonce:",
            collection_lock=card_service.collection_section)
        return await operation.answer(payload)

    @api(method="POST", alias="card_candidate_set_register", route="public")
    @request_counters.counted("card_candidate_set_register")
    async def card_candidate_set_register(
        self, data: Optional[Dict[str, Any]] = None, request: Any = None, **kwargs: Any,
    ) -> Any:
        """Seal the exact authenticated lifecycle plan for an admitted peer."""
        del request
        return await self._candidate_set_operation(_payload(data, **kwargs), read_prepared=False)

    @api(method="POST", alias="card_candidate_set_read_prepared", route="public", **_PROVED_BY_THE_PEERS_SIGNATURE)
    @request_counters.counted("card_candidate_set_read_prepared")
    async def card_candidate_set_read_prepared(
        self, data: Optional[Dict[str, Any]] = None, request: Any = None, **kwargs: Any,
    ) -> Any:
        """Read the already adopted versions for the exact admitted transaction."""
        del request
        return await self._candidate_set_operation(_payload(data, **kwargs), read_prepared=True)

    async def _candidate_set_operation(self, payload, *, read_prepared: bool) -> Any:
        from connection_hub.delegated_credentials.cards.candidate_custody import CandidateCustody
        from connection_hub.delegated_credentials.cards.candidate_registration import CandidateRegistration

        config = _connections_config(self)
        options = config.get("card_transactions")
        if (not card_transactions_enabled(config) or not isinstance(options, Mapping)
                or (not read_prepared and options.get("candidate_registration_enabled") is not True)):
            return {"ok": False, "status": 503, "error": {"code": "candidate_custody_registration_disabled"}}
        unavailable = {"ok": False, "status": 503, "error": {"code": "candidate_custody_unavailable"}}
        attestation_secret = "" if read_prepared else await _candidate_attestation_secret(self)
        if not read_prepared and not attestation_secret:
            return unavailable
        redis = getattr(self, "redis", None) or get_async_redis_client(get_settings().REDIS_URL)
        persistence = await _delegated_card_persistence(self, redis)
        if persistence is None:
            return unavailable
        card_service = getattr(persistence, "card_service", None)
        if not callable(getattr(card_service, "candidate_set_section", None)):
            return unavailable
        try:
            built = await _card_participant_callers(self, persistence)
        except Exception as exc:
            LOGGER.warning("[connection-hub.card-transactions] candidate registration unavailable reason=%s",
                           type(exc).__name__)
            return unavailable
        tenant, project = _runtime_tenant_project(self)
        operation = CandidateRegistration(
            callers=built.callers, custody=CandidateCustody(store=persistence.card_store, service=card_service),
            nonces=redis, nonce_prefix=f"connection-hub:{tenant}:{project}:card-candidates:nonce:",
            tenant=tenant, app=f"{project}/connection-hub@1-0", attestation_secret=attestation_secret,
        )
        if read_prepared:
            return await operation.read_prepared(payload)
        return await operation.answer(payload)

    @api(method="POST", alias="card_lifecycle_plan", route="public")
    @request_counters.counted("card_lifecycle_plan")
    async def card_lifecycle_plan(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        **kwargs: Any,
    ) -> Any:
        """A signed, non-writing plan of one Card lifecycle change for a peer.

        Same peer authentication as card_census_read. The caller's own project
        host authorizes every step of the plan (its descriptor's
        project_lifecycle_plan_authorize), then the generic planner builds the
        Card candidates; nothing is written, reserved or issued.
        """
        del request
        payload = _payload(data, **kwargs)
        unavailable = {"ok": False, "status": 503, "error": {"code": "card_participant_unavailable"}}
        redis = getattr(self, "redis", None) or get_async_redis_client(get_settings().REDIS_URL)
        persistence = await _delegated_card_persistence(self, redis)
        if persistence is None:
            return unavailable
        try:
            built = await _card_participant_callers(self, persistence)
        except Exception:  # noqa: BLE001 - never internal text to a peer
            LOGGER.exception("[connection-hub.card-transactions] plan callers unavailable")
            return unavailable
        if not built.callers:
            return unavailable
        tenant, project = _runtime_tenant_project(self)
        operation = CardLifecyclePlanOperation(
            callers=built.callers, authorization=None, planner=plan_card_lifecycle,
            host=await _automation_access_service(self, None), nonces=redis, clock=time.time,
            nonce_prefix=f"connection-hub:{tenant}:{project}:card-plan:nonce:",
            candidate_attestation_secret=await _candidate_attestation_secret(self))
        # The PLAN hop of a Card save is traced by the plan's own request id
        # (the project logged its pairing with the save); a refusal names the Hub's fixed code.
        from connection_hub.card_save_trace import answer_outcome, hop, trace_scope
        started = time.monotonic()
        with trace_scope(payload.get("request_id")):
            hop("hub.lifecycle_plan", "entry")
            try:
                answer = await operation.answer(payload)
            except Exception:
                hop("hub.lifecycle_plan", "error", started=started)
                raise
            outcome, code = answer_outcome(answer)
            hop("hub.lifecycle_plan", outcome, code=code, started=started)
            return answer

    @api(method="POST", alias="card_version", route="public")
    @request_counters.counted("card_version")
    async def card_version(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        **kwargs: Any,
    ) -> Any:
        """The project host's STAGE / PUBLISH / ROLLBACK of one Card save.

        Same peer authentication and scope entitlement as card_lifecycle_plan.
        the project host authorized the save by role before STAGE; the Hub calls nothing
        back. The Card store (piece 1) writes each version once under the
        Card's lock. An opted-in STAGE can also carry Board drift evidence.
        """
        del request
        payload = _payload(data, **kwargs)
        unavailable = {"ok": False, "status": 503, "error": {"code": "card_participant_unavailable"}}
        redis = getattr(self, "redis", None) or get_async_redis_client(get_settings().REDIS_URL)
        persistence = await _delegated_card_persistence(self, redis)
        if persistence is None:
            return unavailable
        try:
            store = _card_version_store(self, persistence)
            built = await _card_participant_callers(self, persistence)
        except Exception:  # noqa: BLE001 - never internal text to a peer
            LOGGER.exception("[connection-hub.card-version] store or callers unavailable")
            return unavailable
        if store is None:
            return unavailable
        if not built.callers:
            return unavailable
        tenant, project = _runtime_tenant_project(self)
        host = await _automation_access_service(self, None)
        operation = CardVersionOperation(
            callers=built.callers, store=store, planner=plan_card_lifecycle, host=host,
            credential_handles=getattr(host, "_card_credential_handles", None), nonces=redis, clock=time.time,
            nonce_prefix=f"connection-hub:{tenant}:{project}:card-version:nonce:")
        return await operation.answer(payload)

    @api(method="POST", alias="delegated_admission", route="public")
    async def delegated_admission(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        **kwargs: Any,
    ) -> JSONResponse:
        """Decide one external service operation against live delegated state."""

        tenant, project = _runtime_tenant_project(self)
        redis = getattr(self, "redis", None) or get_async_redis_client(
            get_settings().REDIS_URL
        )

        async def _resolve_secret(secret_path: str, trace_scope: str) -> str:
            return await _bundle_secret_value(
                self,
                secret_path=secret_path,
                trace_scope=trace_scope,
                warn_missing=True,
            )

        await _bind_delegated_client_request_config(self, request)
        replay_claims = await _admission_replay_claims(self)

        return await handle_delegated_admission(
            context=AdmissionHostContext(
                connections=_connections_config(self),
                redis=redis,
                tenant=tenant,
                project=project,
                resolve_secret=_resolve_secret,
                bind_delegated_request=lambda _req: None,
                invocation_policies=_invocation_policy_service(self),
                invocation_recovery_url_builder=lambda view, admission: (
                    connection_hub_invocation_policy_url(
                        tenant=tenant,
                        project=project,
                        access_id=view.registry_access_id,
                        resource=admission.resource,
                        operation=admission.operation,
                    )
                ),
                request_permit_recovery_url_builder=(
                    lambda view, admission, card_revision, authority_revision, _ttl, approval_ticket: (
                        connection_hub_grant_url(
                            tenant=tenant,
                            project=project,
                            client_id=view.client_id,
                            access_id=view.registry_access_id,
                            resource=admission.resource,
                            claims=[],
                            outer_operation=admission.operation,
                            invocation_policy="choose",
                            invocation_change_id=admission.invocation_id,
                            request_bound=True,
                            request_digest=admission.request_digest,
                            request_card_revision=card_revision,
                            request_authority_revision=authority_revision,
                            request_approval_ticket=approval_ticket,
                            approval_context=admission.approval_context,
                            conversation_id=_agent_conversation(request, view.client_id),
                        )
                    )
                ),
                operation_grant_url_builder=lambda view, admission, change_id: (
                    connection_hub_grant_url(
                        tenant=tenant,
                        project=project,
                        client_id=view.client_id,
                        access_id=view.registry_access_id,
                        resource=admission.resource,
                        claims=[],
                        outer_operation=admission.operation,
                        invocation_policy="choose",
                        invocation_change_id=change_id,
                        conversation_id=_agent_conversation(request, view.client_id),
                    )
                ),
                replay_claims=replay_claims,
            ),
            payload=_payload(data, **kwargs),
            request=request,
        )

    # ── user-owned remote MCP connectors and delegated proxy ──────────────

    @api(
        method="GET",
        alias="remote_mcp_connectors_list",
        route="operations",
        **_api_visibility("remote_mcp_connectors_list"),
    )
    async def remote_mcp_connectors_list(
        self, user_id: Optional[str] = None, request: Any = None, project_refs: Any = None, **kwargs: Any
    ) -> Dict[str, Any]:
        del kwargs
        owner = _platform_user_id(self, user_id=user_id)
        if not owner:
            return {"ok": False, "error": "remote_mcp_requires_authenticated_user"}
        try:
            connectors = await _remote_mcp_service(self).list(owner_subject=owner)
            refused = await _sign_ins_refused(self, owner, connectors)
            names, naming = await _names_of_services(self, owner), await _service_naming(self)
            say = ServersSay(_own_server_says)
            own, kinds = await shown_or_none(owner, lambda: _platform_servers(self, say))   # This deployment's own
            apps = _lent_apps(self)
            of_app = dict(zip((one.connector_id for one in connectors), await asyncio.gather(
                *(apps.about(owner, one) for one in connectors)))) if apps is not None else {}
            project_servers = _project_servers_for_people(self) if (
                getattr(self, "pg_pool", None) is not None and _project_servers_config(self).shared_connectors_on_machines
            ) else None
            return {
                "ok": True,
                # its services can't be named then: without this word the page would show them as if they weren't there
                **({"services_not_answering": True} if say.silent or kinds is None else {}),
                "lent_apps": await apps.shown(owner, _named_projects(project_refs)) if apps is not None else [],
                **await _new_app_return(self, request),
                "describes_sign_in": True,
                "own_services": kinds or [],   # what "Manage project access" and a new project offer: said by the servers too
                "items": [
                    {**await _shown_connector(self, connector, naming), "sign_in_refused": connector.connector_id in refused,
                     **(await project_servers.teammates_hours(owner, connector) if project_servers is not None else {}),
                     **_known_app_return(self, request, of_app.get(connector.connector_id, {})),
                     "service_label": names.get(remote_mcp_names.address_of(connector.endpoint), "")}
                    for connector in connectors
                ] + own,
            }
        except Exception as exc:
            return _remote_mcp_failure(exc)

    @api(
        method="POST",
        alias="remote_mcp_connector_create",
        route="operations",
        csrf=True,
        **_api_visibility("remote_mcp_connector_create"),
    )
    async def remote_mcp_connector_create(
        self,
        data: Optional[Dict[str, Any]] = None,
        user_id: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        owner = _platform_user_id(self, user_id=user_id)
        if not owner:
            return {"ok": False, "error": "remote_mcp_requires_authenticated_user"}
        payload = _payload(data, **kwargs)
        try:
            credential_mode = str(
                payload.get("credential_mode") or "none"
            ).strip().lower()
            if credential_mode == "oauth":
                raise RemoteMCPOAuthFlowError(
                    "remote_mcp_oauth_requires_browser_flow"
                )
            await _outside_limits(self).tried(owner)
            label, service_label = await _new_connection_named(self, owner, payload)
            connector = await _remote_mcp_service(self).create(
                owner_subject=owner,
                label=label,
                endpoint=str(payload.get("endpoint") or ""),
                credential_mode=credential_mode,
                credential_header=str(payload.get("credential_header") or ""),
                credential_value=str(payload.get("credential_value") or ""),
            )
            await _keep_new_service_name(self, owner, connector.endpoint, service_label)
            return {"ok": True, "connector": await _shown_connector(self, connector)}
        except Exception as exc:
            return _remote_mcp_failure(exc)

    @api(method="POST", alias="remote_mcp_connector_rename", route="operations", csrf=True,
         **_api_visibility("remote_mcp_connector_rename"))
    async def remote_mcp_connector_rename(self, data: Optional[Dict[str, Any]] = None, user_id: Optional[str] = None,
                                          **kwargs: Any) -> Dict[str, Any]:
        """Another name for one connection (``label``), for its service with all connections to it (``service_label``), or both."""
        owner = _platform_user_id(self, user_id=user_id)
        if not owner:
            return {"ok": False, "error": "remote_mcp_requires_authenticated_user"}
        payload = _payload(data, **kwargs)
        try:
            service, connector_id = _remote_mcp_service(self), str(payload.get("connector_id") or "")
            label = remote_mcp_names.checked_name(payload["label"]) if "label" in payload else ""
            service_label = remote_mcp_names.checked_name(payload["service_label"]) if "service_label" in payload else None
            connector = await service.get(owner_subject=owner, connector_id=connector_id)
            if label and label != connector.label:
                connector = await remote_mcp_names.rename(
                    service, owner=owner, connector_id=connector_id, label=label,
                    expected_revision=_expected_remote_mcp_revision(payload))
            await _keep_service_name(self, owner, connector.endpoint, service_label)
            names = await _names_of_services(self, owner)
            return {"ok": True, "connector": {
                **await _shown_connector(self, connector), "service_label": names.get(remote_mcp_names.address_of(connector.endpoint), "")}}
        except Exception as exc:
            return _remote_mcp_failure(exc)

    @api(
        method="POST",
        alias="remote_mcp_connector_start_oauth",
        route="operations",
        csrf=True,
        **_api_visibility("remote_mcp_connector_start_oauth"),
    )
    async def remote_mcp_connector_start_oauth(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        user_id: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        owner = _platform_user_id(self, user_id=user_id)
        if not owner:
            return {"ok": False, "error": "remote_mcp_requires_authenticated_user"}
        payload = _payload(data, **kwargs)
        # The revision precondition guards a connector mutation. Starting OAuth
        # without a connector id creates one, so no revision applies.
        connector_id = str(payload.get("connector_id") or "")
        describe_only = payload.get("describe_only", False)
        if type(describe_only) is not bool:
            return {"ok": False, "error": "oauth_describe_only_invalid", "status": 400}
        if describe_only and (_protected_lifecycle_actor(self) != owner or not _browser_session(self)):
            return {"ok": False, "error": "oauth_description_requires_person", "status": 403}
        # Refused here, before the shared catch: that one writes the address's host into the log, and the host can hold the key.
        if describe_only and connector_id:
            return {"ok": False, "error": "oauth_description_requires_new_address", "status": 400}
        if describe_only and holds_a_key(str(payload.get("endpoint") or "")):
            return {"ok": False, "error": "oauth_description_requires_public_address", "status": 400}
        agreed = payload.get("agreed_sign_in")
        if agreed is not None and (_protected_lifecycle_actor(self) != owner or not _browser_session(self)):
            # Never for a Card: an agent would agree in its person's place to who gets their access.
            return {"ok": False, "error": "oauth_sign_in_agreement_requires_person", "status": 403}
        try:
            if describe_only:
                return await _describe_remote_mcp_sign_in(
                    self, request, owner=owner, endpoint=str(payload.get("endpoint") or ""),
                )
            expected = _expected_remote_mcp_revision(payload) if connector_id else 0   # refused before anything is read
            await (limits := _outside_limits(self)).tried(owner)
            if not connector_id:   # before they are sent to sign in for nothing
                await limits.has_room(lambda: _remote_mcp_service(self).count(owner))
            label, service_label = (str(payload.get("label") or ""), None) if connector_id else (
                await _new_connection_named(self, owner, payload))
            endpoint = str(payload.get("endpoint") or "")
            if connector_id:
                kept = await _remote_mcp_service(self).get(owner_subject=owner, connector_id=connector_id)
                if kept.address_missing:   # never a sign-in at the host alone
                    raise RemoteMCPConnectorConflict("connector_address_unavailable")
                if endpoint in {"", address_for_others(kept.endpoint), (await _service_naming(self)).of(kept)}:
                    endpoint = kept.endpoint   # the page was told no more of it than this
            # a connection that is there keeps its address, whatever the request says: the app is for exactly that service
            payload = await _with_lent_app(self, owner, kept.endpoint if connector_id else endpoint, payload)
            agreed = payload.get("agreed_sign_in")
            started = await _begin_remote_mcp_sign_in(
                self, request,
                owner_subject=owner,
                label=label,
                endpoint=endpoint,
                callback_url=await _remote_mcp_return_address(
                    self, request, owner=owner, connector_id=connector_id, payload=payload),
                return_hint=str(payload.get("return_hint") or ""),
                connector_id=connector_id,
                expected_revision=expected,
                oauth_client_mode=str(payload.get("oauth_client_mode") or ""),
                oauth_client=payload.get("oauth_client"),
                **({"agreed_sign_in": agreed} if agreed is not None else {}),
            )
            await _keep_new_service_name(self, owner, str(payload.get("endpoint") or ""), service_label)
            return {"ok": True, **started, **({"endpoint": address_for_others(started["endpoint"])} if "endpoint" in started else {})}
        except Exception as exc:
            return await _remote_mcp_start_failed(exc, endpoint=str(payload.get("endpoint") or ""), entrypoint=self, request=request,
                                                  owner=owner, connector_id=connector_id)

    @api(
        method="GET",
        alias="remote_mcp_oauth_client_metadata",
        route="public",
    )
    async def remote_mcp_oauth_client_metadata(
        self,
        request: Any = None,
        **kwargs: Any,
    ) -> JSONResponse:
        """Who we are, for services that read it instead of registering us. Its own address is our client ID there.

        A response of its own: the usual answer would wrap it, and a service finds nothing in the wrapping.
        """
        del kwargs
        described = _remote_mcp_oauth_service(self).client_metadata(
            callback_url=_remote_mcp_oauth_site_callback_url(self, request) or _remote_mcp_oauth_callback_url(self, request)
        )
        return JSONResponse({"client_id": _remote_mcp_oauth_client_metadata_url(self, request), **described})

    @api(method="GET", alias="remote_mcp_oauth_callback", route="public")
    async def remote_mcp_oauth_callback(
        self,
        request: Any = None,
        code: str = "",
        state: str = "",
        error: str = "",
        iss: str = "",
        **kwargs: Any,
    ) -> Any:
        del kwargs
        if not state:
            return _remote_mcp_return_failed({"error": "oauth_state_absent"}, request=request, state="", provider_error=error)
        returning_owner = False
        try:
            returning_owner = await _require_remote_mcp_starter(self, request, state)
            short = _remote_mcp_returned_to_short_address(self, request) and _remote_mcp_oauth_site_callback_url(self, request)
            completed = await _remote_mcp_oauth_service(self, **({"returned_to": short} if short else {})).complete(
                state=state,
                code=code,
                callback_url=short or _remote_mcp_oauth_callback_url(self, request),
                issuer=iss,
                provider_error=error,
            )
            connector = completed["connector"]
            origin = _request_origin(request)
            return_link = _same_origin_return_link(
                origin=origin,
                candidate=str(completed.get("return_hint") or ""),
            )
            return _delegated_to_kdcube_html_done(
                title="Connection complete",
                body=f"Connected {connector.label}. You can close this tab.",
                link=return_link or origin,
                notify={
                    "type": "remote_mcp.connector.connected",
                    "connector_id": str(connector.connector_id),
                },
            )
        except ConnectReturnRefused as exc:
            return _connect_return_refused(exc, request=request, state=state)
        except Exception as exc:
            # The same return loaded twice: the one that came too late says nothing to the board, the other may still connect it.
            claimed = getattr(exc, "reason", "") != "oauth_state_missing_or_used"
            return _remote_mcp_return_failed(
                _remote_mcp_failure(exc), request=request, state=state, provider_error=error, notify_board=returning_owner and claimed,
            )

    @api(
        method="POST",
        alias="remote_mcp_connector_refresh",
        route="operations",
        csrf=True,
        **_api_visibility("remote_mcp_connector_refresh"),
    )
    async def remote_mcp_connector_refresh(
        self,
        data: Optional[Dict[str, Any]] = None,
        user_id: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        owner = _platform_user_id(self, user_id=user_id)
        if not owner:
            return {"ok": False, "error": "remote_mcp_requires_authenticated_user"}
        payload = _payload(data, **kwargs)
        try:
            await _outside_limits(self).tried(owner)
            connector = await _remote_mcp_service(self).refresh(
                owner_subject=owner,
                connector_id=str(payload.get("connector_id") or ""),
                expected_revision=_expected_remote_mcp_revision(payload),
            )
            return {"ok": True, "connector": await _shown_connector(self, connector)}
        except Exception as exc:
            return _remote_mcp_failure(exc)

    @api(
        method="POST",
        alias="remote_mcp_connector_accept_descriptor",
        route="operations",
        csrf=True,
        **_api_visibility("remote_mcp_connector_accept_descriptor"),
    )
    async def remote_mcp_connector_accept_descriptor(
        self,
        data: Optional[Dict[str, Any]] = None,
        user_id: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        owner = _platform_user_id(self, user_id=user_id)
        if not owner:
            return {"ok": False, "error": "remote_mcp_requires_authenticated_user"}
        payload = _payload(data, **kwargs)
        try:
            connector = await _remote_mcp_service(self).accept_descriptor(
                owner_subject=owner,
                connector_id=str(payload.get("connector_id") or ""),
                expected_revision=_expected_remote_mcp_revision(payload),
            )
            return {"ok": True, "connector": await _shown_connector(self, connector)}
        except Exception as exc:
            return _remote_mcp_failure(exc)

    @api(
        method="POST",
        alias="remote_mcp_connector_set_enabled",
        route="operations",
        csrf=True,
        **_api_visibility("remote_mcp_connector_set_enabled"),
    )
    async def remote_mcp_connector_set_enabled(
        self,
        data: Optional[Dict[str, Any]] = None,
        user_id: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        owner = _platform_user_id(self, user_id=user_id)
        if not owner:
            return {"ok": False, "error": "remote_mcp_requires_authenticated_user"}
        payload = _payload(data, **kwargs)
        try:
            connector = await _remote_mcp_service(self).set_enabled(
                owner_subject=owner,
                connector_id=str(payload.get("connector_id") or ""),
                enabled=_bool(payload.get("enabled"), True),
                expected_revision=_expected_remote_mcp_revision(payload),
            )
            return {"ok": True, "connector": await _shown_connector(self, connector)}
        except Exception as exc:
            return _remote_mcp_failure(exc)

    @api(
        method="POST",
        alias="remote_mcp_connector_update_credential",
        route="operations",
        csrf=True,
        **_api_visibility("remote_mcp_connector_update_credential"),
    )
    async def remote_mcp_connector_update_credential(
        self,
        data: Optional[Dict[str, Any]] = None,
        user_id: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        owner = _platform_user_id(self, user_id=user_id)
        if not owner:
            return {"ok": False, "error": "remote_mcp_requires_authenticated_user"}
        payload = _payload(data, **kwargs)
        try:
            credential_mode = str(
                payload.get("credential_mode") or "none"
            ).strip().lower()
            if credential_mode == "oauth":
                raise RemoteMCPOAuthFlowError(
                    "remote_mcp_oauth_requires_browser_flow"
                )
            await _outside_limits(self).tried(owner)   # another key is another sign-in
            connector = await _remote_mcp_service(self).replace_credential(
                owner_subject=owner,
                connector_id=str(payload.get("connector_id") or ""),
                expected_revision=_expected_remote_mcp_revision(payload),
                credential_mode=credential_mode,
                credential_header=str(payload.get("credential_header") or ""),
                credential_value=str(payload.get("credential_value") or ""),
            )
            return {"ok": True, "connector": await _shown_connector(self, connector)}
        except Exception as exc:
            return _remote_mcp_failure(exc)

    @api(
        method="POST",
        alias="remote_mcp_connector_delete",
        route="operations",
        csrf=True,
        **_api_visibility("remote_mcp_connector_delete"),
    )
    async def remote_mcp_connector_delete(
        self,
        data: Optional[Dict[str, Any]] = None,
        user_id: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        owner = _platform_user_id(self, user_id=user_id)
        if not owner:
            return {"ok": False, "error": "remote_mcp_requires_authenticated_user"}
        payload = _payload(data, **kwargs)
        kept = await _end_server_loans(self, owner, str(payload.get("connector_id") or ""))
        if kept is not None:
            return kept
        apps = _lent_apps(self)
        if apps is not None:   # an app lent from here ends first, while its secret can still withdraw what it was given
            try:
                await apps.end_of_account(owner, str(payload.get("connector_id") or ""))
            except Exception as exc:  # noqa: BLE001 - its kind only
                LOGGER.warning("[connection-hub.lent-apps] an app's loan not ended: %s", type(exc).__name__)
                return {"ok": False, "error": "project_use_not_ended", "status": 503, "retryable": True}
        try:
            connector, access = await _remote_mcp_service(self).remove(
                owner_subject=owner,
                connector_id=str(payload.get("connector_id") or ""),
                expected_revision=_expected_remote_mcp_revision(payload),
            )
            await _forget_service_name(self, owner, connector)
            return {"ok": True, "removed": True, "connector": await _shown_connector(self, connector),
                    **({"provider_access": access} if access else {})}
        except Exception as exc:
            return _remote_mcp_failure(exc)

    @api(
        method="GET",
        alias="remote_a2a_connectors_list",
        route="operations",
        **_api_visibility("remote_a2a_connectors_list"),
    )
    async def remote_a2a_connectors_list(
        self,
        data: Optional[Dict[str, Any]] = None,
        user_id: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        owner = _platform_user_id(self, user_id=user_id)
        if not owner:
            return {"ok": False, "error": "remote_a2a_requires_authenticated_user"}
        payload = _payload(data, **kwargs)
        try:
            del payload
            connectors = await _remote_a2a_service(self).list(owner_subject=owner)
            return {"ok": True, "items": [connector.to_public_dict() for connector in connectors]}
        except Exception as exc:
            return _remote_a2a_failure(exc)

    @api(
        method="POST",
        alias="remote_a2a_connector_create",
        route="operations",
        csrf=True,
        **_api_visibility("remote_a2a_connector_create"),
    )
    async def remote_a2a_connector_create(
        self,
        data: Optional[Dict[str, Any]] = None,
        user_id: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        owner = _platform_user_id(self, user_id=user_id)
        if not owner:
            return {"ok": False, "error": "remote_a2a_requires_authenticated_user"}
        payload = _payload(data, **kwargs)
        try:
            connector = await _remote_a2a_service(self).create(
                owner_subject=owner,
                label=str(payload.get("label") or ""),
                card_url=str(payload.get("card_url") or ""),
                credential_mode=str(payload.get("credential_mode") or "none").strip().lower(),
                credential_header=str(payload.get("credential_header") or ""),
                credential_value=str(payload.get("credential_value") or ""),
            )
            return {"ok": True, "connector": connector.to_public_dict()}
        except Exception as exc:
            return _remote_a2a_failure(exc)

    @api(
        method="POST",
        alias="remote_a2a_connector_refresh",
        route="operations",
        csrf=True,
        **_api_visibility("remote_a2a_connector_refresh"),
    )
    async def remote_a2a_connector_refresh(
        self,
        data: Optional[Dict[str, Any]] = None,
        user_id: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        owner = _platform_user_id(self, user_id=user_id)
        if not owner:
            return {"ok": False, "error": "remote_a2a_requires_authenticated_user"}
        payload = _payload(data, **kwargs)
        try:
            connector = await _remote_a2a_service(self).refresh(
                owner_subject=owner,
                connector_id=str(payload.get("connector_id") or ""),
                expected_revision=_expected_remote_mcp_revision(payload),
            )
            return {"ok": True, "connector": connector.to_public_dict()}
        except Exception as exc:
            return _remote_a2a_failure(exc)

    @api(
        method="POST",
        alias="remote_a2a_connector_accept_descriptor",
        route="operations",
        csrf=True,
        **_api_visibility("remote_a2a_connector_accept_descriptor"),
    )
    async def remote_a2a_connector_accept_descriptor(
        self,
        data: Optional[Dict[str, Any]] = None,
        user_id: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        owner = _platform_user_id(self, user_id=user_id)
        if not owner:
            return {"ok": False, "error": "remote_a2a_requires_authenticated_user"}
        payload = _payload(data, **kwargs)
        try:
            connector = await _remote_a2a_service(self).accept_descriptor(
                owner_subject=owner,
                connector_id=str(payload.get("connector_id") or ""),
                expected_revision=_expected_remote_mcp_revision(payload),
            )
            return {"ok": True, "connector": connector.to_public_dict()}
        except Exception as exc:
            return _remote_a2a_failure(exc)

    @api(
        method="POST",
        alias="remote_a2a_connector_set_enabled",
        route="operations",
        csrf=True,
        **_api_visibility("remote_a2a_connector_set_enabled"),
    )
    async def remote_a2a_connector_set_enabled(
        self,
        data: Optional[Dict[str, Any]] = None,
        user_id: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        owner = _platform_user_id(self, user_id=user_id)
        if not owner:
            return {"ok": False, "error": "remote_a2a_requires_authenticated_user"}
        payload = _payload(data, **kwargs)
        try:
            connector = await _remote_a2a_service(self).set_enabled(
                owner_subject=owner,
                connector_id=str(payload.get("connector_id") or ""),
                enabled=_bool(payload.get("enabled"), True),
                expected_revision=_expected_remote_mcp_revision(payload),
            )
            return {"ok": True, "connector": connector.to_public_dict()}
        except Exception as exc:
            return _remote_a2a_failure(exc)

    @api(
        method="POST",
        alias="remote_a2a_connector_update_credential",
        route="operations",
        csrf=True,
        **_api_visibility("remote_a2a_connector_update_credential"),
    )
    async def remote_a2a_connector_update_credential(
        self,
        data: Optional[Dict[str, Any]] = None,
        user_id: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        owner = _platform_user_id(self, user_id=user_id)
        if not owner:
            return {"ok": False, "error": "remote_a2a_requires_authenticated_user"}
        payload = _payload(data, **kwargs)
        try:
            connector = await _remote_a2a_service(self).replace_credential(
                owner_subject=owner,
                connector_id=str(payload.get("connector_id") or ""),
                expected_revision=_expected_remote_mcp_revision(payload),
                credential_mode=str(payload.get("credential_mode") or "none").strip().lower(),
                credential_header=str(payload.get("credential_header") or ""),
                credential_value=str(payload.get("credential_value") or ""),
            )
            return {"ok": True, "connector": connector.to_public_dict()}
        except Exception as exc:
            return _remote_a2a_failure(exc)

    @api(
        method="POST",
        alias="remote_a2a_connector_delete",
        route="operations",
        csrf=True,
        **_api_visibility("remote_a2a_connector_delete"),
    )
    async def remote_a2a_connector_delete(
        self,
        data: Optional[Dict[str, Any]] = None,
        user_id: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        owner = _platform_user_id(self, user_id=user_id)
        if not owner:
            return {"ok": False, "error": "remote_a2a_requires_authenticated_user"}
        payload = _payload(data, **kwargs)
        try:
            connector = await _remote_a2a_service(self).delete(
                owner_subject=owner,
                connector_id=str(payload.get("connector_id") or ""),
                expected_revision=_expected_remote_mcp_revision(payload),
            )
            return {"ok": True, "removed": True, "connector": connector.to_public_dict()}
        except Exception as exc:
            return _remote_a2a_failure(exc)

    @mcp(
        alias="remote_mcp_proxy",
        route="public",
        transport="streamable-http",
        auth_config="surfaces.as_provider.mcp.remote_mcp_proxy.auth",
    )
    async def remote_mcp_proxy(self, request: Any = None, **kwargs: Any) -> Any:
        del kwargs
        tenant, project = _runtime_tenant_project(self)
        service = _remote_mcp_service(self)

        async def why_not(view: DelegatedCredentialView) -> str:
            return await why_left_to_the_project(
                view=view, access_service=await _automation_access_service(self, request), connections=_connections_config(self))
        return await build_remote_mcp_proxy_app(
            request=request,
            service=_noted(request, service, _project_server_tools(self)),
            one_call=service.one_call,
            why_not=why_not,
            invocation_policies=_invocation_policy_service(self),
            recovery_url_builder=lambda view, decision: (
                connection_hub_invocation_policy_url(
                    tenant=tenant,
                    project=project,
                    access_id=view.registry_access_id,
                    resource=decision.resource,
                    operation=decision.tool.name,
                )
            ),
            grant_url_builder=lambda view, decision, invocation_id: (
                connection_hub_grant_url(
                    tenant=tenant,
                    project=project,
                    client_id=view.client_id,
                    access_id=view.registry_access_id,
                    resource=decision.resource,
                    claims=[EXTERNAL_MCP_GRANT],
                    outer_operation=decision.tool.name,
                    invocation_policy="choose",
                    invocation_change_id=invocation_id,
                    conversation_id=_agent_conversation(request, view.client_id),
                )
            ),
        )

    @mcp(
        alias="delegated_mcp_gateway",
        route="public",
        transport="streamable-http",
        auth_config="surfaces.as_provider.mcp.delegated_mcp_gateway.auth",
    )
    async def delegated_mcp_gateway(
        self, request: Any = None, **kwargs: Any
    ) -> Any:
        started = asyncio.get_running_loop().time()
        del kwargs
        tenant, project = _runtime_tenant_project(self)
        servers, service = _project_server_tools(self), _remote_mcp_service(self)
        if servers is not None:
            servers.request_started_at = started
        a2a = _remote_a2a_service(self)
        binding = await build_hosted_gateway_binding(
            request=request,
            access_service=await _automation_access_service(self, request),
            remote_mcp_service=_noted(request, service, servers), one_call=service.one_call,
            remote_a2a_service=_noted(request, a2a, servers), a2a_limits=a2a,
            invocation_policy_service=_invocation_policy_service(self),
            tenant=tenant,
            project=project,
            connections=_connections_config(self),
            project_accounts=_project_account_tools(self),
            project_servers=servers,
        )
        return await build_delegated_mcp_gateway_app(
            request=request,
            gateway=binding.gateway,
            caller_resolver=binding.resolve_caller,
        )

    @api(
        method="GET",
        alias="delegated_mcp_gateway_access",
        route="public",
        **_api_visibility("delegated_mcp_gateway_access"),
    )
    async def delegated_mcp_gateway_access(
        self,
        request: Any = None,
        include_requestable: Any = False,
        **kwargs: Any,
    ) -> Any:
        del kwargs
        await _bind_delegated_client_request_config(self, request)
        denial = await authorize_delegated_mcp_proxy_request(
            request=request,
            body=b"{}",
            auth=_delegated_gateway_auth_config(self),
        )
        if denial is not None:
            return denial
        tenant, project = _runtime_tenant_project(self)
        a2a = _remote_a2a_service(self)
        binding = await build_hosted_gateway_binding(
            request=request,
            access_service=await _automation_access_service(self, request),
            remote_mcp_service=_remote_mcp_service(self),
            remote_a2a_service=a2a, a2a_limits=a2a,
            invocation_policy_service=_invocation_policy_service(self),
            tenant=tenant,
            project=project,
            connections=_connections_config(self),
            project_accounts=_project_account_tools(self),
            project_servers=_project_server_tools(self),
        )
        return await describe_delegated_gateway_access(
            request=request,
            gateway=binding.gateway,
            caller_resolver=binding.resolve_caller,
            include_requestable=_bool(include_requestable, default=False),
        )

    # ── delegated access map (admin, read-only) ────────────────────────────

    @api(method="GET", alias="delegated_access_map", route="operations", **_api_visibility("delegated_access_map"))
    async def delegated_access_map(self, **kwargs: Any) -> Dict[str, Any]:
        """The named-services <-> grants mapping, resolved from live config:
        grant vocabulary (`delegated_credentials.oauth.capabilities`),
        resource exposure with per-namespace operation grants
        (`...oauth.resources`), and the provider-backed claim vocabulary
        (`delegated_to_kdcube.providers`). Read-only operator view — the
        admin reviews which named services are exposed, under which
        resources, with which grants."""
        del kwargs
        denied = _platform_admin_denied(self)
        if denied:
            return {
                **denied,
                "message": "The delegated access map is available to platform administrators only.",
            }
        return {"ok": True, **build_delegated_access_map(_connections_config(self))}

    # ── user-created delegated access for automation ───────────────────────

    @api(method="GET", alias="delegated_access_list", route="operations", **_api_visibility("delegated_access_list"))
    async def delegated_access_list(
        self,
        request: Any = None,
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        invocation_policies: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """The person's Cards. ``invocation_policies=omit`` leaves out how often each operation may run, which is
        one file per operation of every Card; ``delegated_invocation_policies_read`` answers it for the Cards
        a page shows."""
        del fingerprint, kwargs
        user = _platform_user_payload(self, user_id=user_id)
        if not user:
            return {"ok": False, "error": "delegated_access_requires_authenticated_user"}
        with timing_phases() as timer:
            try:
                return await _delegated_access_listing(
                    self, request, user, timer, policies_omitted=str(invocation_policies or "") == "omit"
                )
            finally:
                if timer.total_ms >= _SLOW_LISTING_MS:
                    LOGGER.info(
                        "[connection-hub.delegated_access_list] slow phases %s",
                        timer.summary(),
                    )

    @api(
        method="POST",
        alias="delegated_invocation_policies_read",
        route="operations",
        csrf=True,
        **_api_visibility("delegated_invocation_policies_read"),
    )
    async def delegated_invocation_policies_read(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """How often each operation of the named Cards may run. Only the signed-in person's own policies are read:
        another person's Card answers with none, like a Card that has none."""

        del fingerprint, request
        user = _platform_user_payload(self, user_id=user_id)
        owner = _subject_from_user(user) if user else ""
        if not owner:
            return {"ok": False, "error": "delegated_access_requires_authenticated_user"}
        named = _payload(data, **kwargs).get("access_ids")
        if not isinstance(named, list) or not all(isinstance(value, str) and value.strip() for value in named):
            return {"ok": False, "error": "access_ids_invalid", "status": 400}
        access_ids = list(dict.fromkeys(value.strip() for value in named))
        if len(access_ids) > _INVOCATION_POLICY_READ_LIMIT:
            return {
                "ok": False,
                "error": "access_ids_too_many",
                "limit": _INVOCATION_POLICY_READ_LIMIT,
                "status": 400,
            }
        try:
            policies = await _invocation_policy_service(self).list_for_cards(
                owner_subject=owner, access_ids=access_ids
            )
        except Exception as exc:
            return _invocation_policy_failure(exc)
        return {
            "ok": True,
            "invocation_policies": {
                access_id: [policy.to_public_dict() for policy in policies[access_id]]
                for access_id in access_ids
            },
        }

    @api(
        method="POST",
        alias="control_card_get",
        route="operations",
        csrf=True,
        **_api_visibility("control_card_get"),
    )
    async def control_card_get(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        del fingerprint
        payload = _payload(data, **kwargs)
        user = _platform_user_payload(self, user_id=user_id)
        if not user:
            return {"ok": False, "error": "delegated_access_requires_authenticated_user"}
        service = await _automation_access_service(self, request)
        control_id = str(payload.get("control_id") or "").strip()
        holder_subject = str(payload.get("holder_subject") or "").strip()
        publication = await _publish_descriptor_control_first(
            self, service, user, control_id=control_id, holder_subject=holder_subject, debounce=True)
        result = await service.control_card_get(user, control_id=control_id, holder_subject=holder_subject)
        return await _with_descriptor_publication(
            service, result, publication, control_id=control_id, holder_subject=holder_subject)

    @api(
        method="POST",
        alias="control_card_create",
        route="operations",
        csrf=True,
        **_api_visibility("control_card_create"),
    )
    async def control_card_create(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        del fingerprint
        payload = _payload(data, **kwargs)
        user = _platform_user_payload(self, user_id=user_id)
        if not user:
            return {"ok": False, "error": "delegated_access_requires_authenticated_user"}
        return await (await _automation_access_service(self, request)).control_card_create(
            user,
            initial_selection_access_id=str(
                payload.get("initial_selection_access_id")
                or payload.get("basis_access_id")
                or ""
            ).strip(),
            initial_profile=str(payload.get("initial_profile") or "").strip(),
            issuer_ref=str(payload.get("issuer_ref") or "").strip(),
            issuer_kind=str(payload.get("issuer_kind") or "").strip(),
            issuer_label=str(payload.get("issuer_label") or "").strip(),
            manage_url=str(payload.get("manage_url") or "").strip(),
            properties=(
                dict(payload.get("properties") or {})
                if isinstance(payload.get("properties"), Mapping)
                else None
            ),
            composition_mode=str(payload.get("composition_mode") or "and").strip(),
        )

    @api(
        method="POST",
        alias="control_card_update",
        route="operations",
        csrf=True,
        **_api_visibility("control_card_update"),
    )
    async def control_card_update(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        del fingerprint
        payload = _payload(data, **kwargs)
        user = _platform_user_payload(self, user_id=user_id)
        if not user:
            return {"ok": False, "error": "delegated_access_requires_authenticated_user"}
        return await (await _automation_access_service(self, request)).control_card_update(
            user,
            control_id=str(payload.get("control_id") or "").strip(),
            holder_subject=str(payload.get("holder_subject") or "").strip(),
            _screen_save=True,
            **_control_card_changes(payload),
        )

    @api(
        method="POST",
        alias="descriptor_controls_migrate",
        route="operations",
        csrf=True,
        **_api_visibility("descriptor_controls_migrate"),
    )
    async def descriptor_controls_migrate(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """List, and with ``apply`` migrate, per-user descriptor Control copies.

        A platform administrator runs it in the deployment window: first a dry
        run (the default) whose report is reviewed, then ``{"apply": true,
        "expected_digest": <the dry run's report_digest>}``. The apply acts only
        on the reviewed state: without the digest it is refused
        (``migration_digest_required``), and when the state changed since the
        dry run it is refused too (``migration_state_changed``); neither
        writes anything. Cards are written only in chat-proc.
        """

        del fingerprint
        payload = _payload(data, **kwargs)
        user = _platform_user_payload(self, user_id=user_id)
        if not user:
            return {"ok": False, "error": "delegated_access_requires_authenticated_user"}
        if not authority_has_platform_privilege(user.get("roles") or []):
            return {"ok": False, "error": "platform_admin_required", "status": 403}
        apply = payload.get("apply") is True
        from connection_hub.delegated_credentials.cards.locks import CARD_WRITER_ROLE, current_process_role
        from connection_hub.delegated_credentials.descriptor_control_migration import migrate_descriptor_controls

        if apply and current_process_role() != CARD_WRITER_ROLE:
            return {"ok": False, "error": "card_writer_process_required", "status": 409}
        expected_digest = str(payload.get("expected_digest") or "").strip()
        if apply and not expected_digest:
            return {"ok": False, "error": "migration_digest_required", "status": 400}
        storage_root = self.bundle_storage_root()
        if storage_root is None:
            return {"ok": False, "error": "card_store_unavailable", "status": 503}
        store = _guarded_card_store(storage_root, entrypoint=self, lifecycle_lock_scope=_lifecycle_lock_scope(self))
        host = await _automation_access_service(self, request)
        if not apply:
            return await migrate_descriptor_controls(host, store, apply=False,
                                                     publish_shared=_shared_control_publisher(self))
        answer = await migrate_descriptor_controls(host, store, apply=True,
                                                   publish_shared=_shared_control_publisher(self),
                                                   expected_digest=expected_digest)
        # The decision, recorded: who applied which reviewed report, and what it did.
        LOGGER.info(
            "[connection-hub.descriptor_controls_migrate] actor=%s digest=%s outcome=%s copies=%s counts=%s",
            user.get("user_id"), expected_digest,
            "applied" if answer.get("ok") is True else str(answer.get("error") or "refused"),
            answer.get("per_user_copies"), answer.get("counts"),
        )
        return answer

    @api(method="GET", alias="control_cards_list", route="operations", **_api_visibility("control_cards_list"))
    async def control_cards_list(
        self,
        request: Any = None,
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """The Control cards tab: KDCube native Control Cards (platform administrators only) and the
        Control Cards managed by apps that this viewer may read. Ids, labels and counts only."""

        del fingerprint, kwargs
        user = _platform_user_payload(self, user_id=user_id)
        if not user:
            return {"ok": False, "error": "delegated_access_requires_authenticated_user"}
        storage_root = self.bundle_storage_root()
        if storage_root is None:
            return {"ok": False, "error": "card_store_unavailable", "status": 503}
        from connection_hub.delegated_credentials.control_cards_overview import list_control_cards

        store = _guarded_card_store(storage_root, entrypoint=self, lifecycle_lock_scope=_lifecycle_lock_scope(self))
        return await list_control_cards(
            store,
            viewer_subject=str(user.get("user_id") or ""),
            platform_admin=authority_has_platform_privilege(user.get("roles") or []),
        )

    async def _project_control_card_access(self, request: Any) -> ProjectControlCardAccess:
        """The project path to a project's Control Card: the project host authorizes."""

        port = getattr(self, "control_card_authorization_port", None)
        host = await _automation_access_service(self, request)
        agent_port = getattr(self, "agent_card_authorization_port", None)
        return ProjectControlCardAccess(
            host,
            port if port is not None else descriptor_control_card_port(self),
            # An attach also asks the agent question.
            agent_access=ProjectAgentCardAccess(
                host,
                agent_port if agent_port is not None else descriptor_agent_card_port(self),
                shares=self._agent_card_shares(),
            ),
        )

    async def _project_control_card_binding(
        self,
        method: str,
        data: Optional[Dict[str, Any]],
        request: Any,
        user_id: Optional[str],
        kwargs: Dict[str, Any],
    ) -> Dict[str, Any]:
        payload = _payload(data, **kwargs)
        user = _platform_user_payload(self, user_id=user_id)
        if not user:
            return {"ok": False, "error": "delegated_access_requires_authenticated_user"}
        # The payload names the Cards only. The holder of the Control Card is
        # whoever the project host names; no field of the request can set it.
        values: Dict[str, Any] = {
            "control_id": str(payload.get("control_id") or "").strip(),
            "project_ref": str(payload.get("project_ref") or "").strip(),
            "access_id": str(payload.get("access_id") or "").strip(),
            "expected_card_revision": _expected_card_revision(payload),
            "request_id": _audit_request_id(request),
        }
        if method == "attach":
            values["replace_control_id"] = str(payload.get("replace_control_id") or "").strip()
        access = await self._project_control_card_access(request)
        return await getattr(access, method)(user, **values)

    @api(
        method="POST",
        alias="project_control_card_attach",
        route="operations",
        csrf=True,
        **_api_visibility("project_control_card_attach"),
    )
    async def project_control_card_attach(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """Attach a project's Control Card to an agent's Card through the project."""

        del fingerprint
        return await self._project_control_card_binding("attach", data, request, user_id, kwargs)

    @api(
        method="POST",
        alias="project_control_card_detach",
        route="operations",
        csrf=True,
        **_api_visibility("project_control_card_detach"),
    )
    async def project_control_card_detach(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """Detach a project's Control Card from an agent's Card through the project."""

        del fingerprint
        return await self._project_control_card_binding("detach", data, request, user_id, kwargs)

    @api(
        method="POST",
        alias="project_control_card_get",
        route="operations",
        csrf=True,
        **_api_visibility("project_control_card_get"),
    )
    async def project_control_card_get(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """Open a project's Control Card as its owner, an editor or a member (read)."""

        del fingerprint
        payload = _payload(data, **kwargs)
        user = _platform_user_payload(self, user_id=user_id)
        if not user:
            return {"ok": False, "error": "delegated_access_requires_authenticated_user"}
        return await (await self._project_control_card_access(request)).get(
            user,
            control_id=str(payload.get("control_id") or "").strip(),
            project_ref=str(payload.get("project_ref") or "").strip(),
        )

    @api(
        method="POST",
        alias="project_control_card_update",
        route="operations",
        csrf=True,
        **_api_visibility("project_control_card_update"),
    )
    async def project_control_card_update(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """Change a project's Control Card under its creator's key, audited and bounded by the actor."""

        del fingerprint
        payload = _payload(data, **kwargs)
        user = _platform_user_payload(self, user_id=user_id)
        if not user:
            return {"ok": False, "error": "delegated_access_requires_authenticated_user"}
        return await (await self._project_control_card_access(request)).update(
            user,
            control_id=str(payload.get("control_id") or "").strip(),
            project_ref=str(payload.get("project_ref") or "").strip(),
            request_id=_audit_request_id(request),
            _screen_save=True,
            **_control_card_changes(payload),
        )

    @api(
        method="POST",
        alias="project_person_control_get",
        route="operations",
        csrf=True,
        **_api_visibility("project_person_control_get"),
    )
    async def project_person_control_get(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """Read a live-person or pending-invitation project Control Card."""

        del fingerprint
        payload = _payload(data, **kwargs)
        user = _platform_user_payload(self, user_id=user_id)
        if not user:
            return {"ok": False, "error": "delegated_access_requires_authenticated_user"}
        return await (
            await _automation_access_service(self, request)
        ).project_person_control_get(
            user,
            project_ref=str(payload.get("project_ref") or "").strip(),
            target_subject=str(payload.get("target_subject") or "").strip(),
            invitation_ref=str(payload.get("invitation_ref") or "").strip(),
            control_id=str(
                payload.get("control_id") or payload.get("control_card_id") or ""
            ).strip(),
            request_id=_audit_request_id(request),
        )

    @api(
        method="POST",
        alias="project_person_controls_get",
        route="operations",
        csrf=True,
        **_api_visibility("project_person_controls_get"),
    )
    async def project_person_controls_get(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """Several live people's project Control Cards in one read, against one read of the catalog."""

        del fingerprint
        payload = _payload(data, **kwargs)
        user = _platform_user_payload(self, user_id=user_id)
        if not user:
            return {"ok": False, "error": "delegated_access_requires_authenticated_user"}
        subjects = payload.get("target_subjects")
        if not isinstance(subjects, list) or not all(isinstance(subject, str) for subject in subjects):
            return {"ok": False, "error": "project_person_controls_targets_invalid", "status": 400}
        return await (
            await _automation_access_service(self, request)
        ).project_person_controls_get(
            user,
            project_ref=str(payload.get("project_ref") or "").strip(),
            target_subjects=subjects,
            request_id=_audit_request_id(request),
        )

    async def _project_agent_card_access(self, request: Any) -> ProjectAgentCardAccess:
        """The project path to an agent's Card: the project host authorizes."""

        port = getattr(self, "agent_card_authorization_port", None)
        return ProjectAgentCardAccess(
            await _automation_access_service(self, request),
            port if port is not None else descriptor_agent_card_port(self),
            shares=self._agent_card_shares(),
        )

    def _agent_card_shares(self) -> AgentCardShares | None:
        """An owner's shares of agent Cards, stored next to the Cards."""

        storage_root = self.bundle_storage_root()
        if storage_root is None:
            return None
        return AgentCardShares(_guarded_card_store(storage_root, entrypoint=self))

    async def _agent_card_share_call(self, user_id: Optional[str], run: Any) -> Dict[str, Any]:
        user = _platform_user_payload(self, user_id=user_id)
        if not user:
            return {"ok": False, "error": "delegated_access_requires_authenticated_user"}
        shares = self._agent_card_shares()
        if shares is None:
            return {"ok": False, "error": "agent_card_shares_unavailable", "reason": "bundle_storage_unavailable",
                    "retryable": True, "status": 503}
        return await run(shares, user)

    @api(method="POST", alias="agent_card_share", route="operations", csrf=True,
         **_api_visibility("agent_card_share"))
    async def agent_card_share(self, data: Optional[Dict[str, Any]] = None, request: Any = None,
                               user_id: Optional[str] = None, fingerprint: Optional[str] = None,
                               **kwargs: Any) -> Dict[str, Any]:
        """The owner shares an agent with a named person, at view or edit."""

        del request, fingerprint
        payload = _payload(data, **kwargs)
        return await self._agent_card_share_call(user_id, lambda shares, user: shares.share(
            user,
            access_id=str(payload.get("access_id") or "").strip(),
            grantee_subject=str(payload.get("grantee_subject") or "").strip(),
            level=str(payload.get("level") or "").strip(),
        ))

    @api(method="POST", alias="agent_card_unshare", route="operations", csrf=True,
         **_api_visibility("agent_card_unshare"))
    async def agent_card_unshare(self, data: Optional[Dict[str, Any]] = None, request: Any = None,
                                 user_id: Optional[str] = None, fingerprint: Optional[str] = None,
                                 **kwargs: Any) -> Dict[str, Any]:
        """The owner stops sharing an agent; it takes effect at once."""

        del request, fingerprint
        payload = _payload(data, **kwargs)
        return await self._agent_card_share_call(user_id, lambda shares, user: shares.unshare(
            user,
            access_id=str(payload.get("access_id") or "").strip(),
            grantee_subject=str(payload.get("grantee_subject") or "").strip(),
        ))

    @api(method="POST", alias="agent_card_shares", route="operations", csrf=True,
         **_api_visibility("agent_card_shares"))
    async def agent_card_shares(self, data: Optional[Dict[str, Any]] = None, request: Any = None,
                                user_id: Optional[str] = None, fingerprint: Optional[str] = None,
                                **kwargs: Any) -> Dict[str, Any]:
        """The owner lists who an agent is shared with."""

        del request, fingerprint
        payload = _payload(data, **kwargs)
        return await self._agent_card_share_call(user_id, lambda shares, user: shares.shares(
            user, access_id=str(payload.get("access_id") or "").strip(),
        ))

    @api(method="POST", alias="agent_card_shared_with_me", route="operations",
         **_api_visibility("agent_card_shared_with_me"))
    async def agent_card_shared_with_me(self, data: Optional[Dict[str, Any]] = None, request: Any = None,
                                        user_id: Optional[str] = None, fingerprint: Optional[str] = None,
                                        **kwargs: Any) -> Dict[str, Any]:
        """The agents shared with this person, and the shares their owners revoked."""

        del data, request, fingerprint, kwargs
        return await self._agent_card_share_call(user_id, lambda shares, user: shares.shared_with_me(user))

    @api(
        method="POST",
        alias="project_agent_card_get",
        route="operations",
        csrf=True,
        **_api_visibility("project_agent_card_get"),
    )
    async def project_agent_card_get(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """Open an agent's Card as its owner, a project admin, or a platform admin (read)."""

        del fingerprint
        payload = _payload(data, **kwargs)
        user = _platform_user_payload(self, user_id=user_id)
        if not user:
            return {"ok": False, "error": "delegated_access_requires_authenticated_user"}
        return await (await self._project_agent_card_access(request)).get(
            user,
            access_id=str(payload.get("access_id") or "").strip(),
            project_ref=str(payload.get("project_ref") or "").strip(),
        )

    @api(
        method="POST",
        alias="project_agent_card_update",
        route="operations",
        csrf=True,
        **_api_visibility("project_agent_card_update"),
    )
    async def project_agent_card_update(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """Change an agent's Card as a project admin, under the owner's key, audited."""

        del fingerprint
        payload = _payload(data, **kwargs)
        user = _platform_user_payload(self, user_id=user_id)
        if not user:
            return {"ok": False, "error": "delegated_access_requires_authenticated_user"}
        try:
            changes: Dict[str, Any] = {
                # Omitted stays omitted (an Accept-only save changes no selection).
                "resource_grants": (
                    dict(payload.get("resource_grants") or {})
                    if "resource_grants" in payload
                    else None
                ),
                "resource_operations": (
                    dict(payload.get("resource_operations") or {})
                    if "resource_operations" in payload
                    else None
                ),
                "operations": _safe_list(payload.get("operations")) if "operations" in payload else (),
                "named_service_operations": (
                    payload.get("named_service_operations")
                    if "named_service_operations" in payload
                    else None
                ),
                "account_scope": (
                    dict(payload.get("account_scope") or {}) if "account_scope" in payload else None
                ),
                "label": str(payload.get("label") or "").strip() or None,
                "expected_card_revision": _expected_card_revision(payload),
                "invocation_modes": payload.get("invocation_modes"),
                "_screen_save": True,
                "expected_catalog_version": str(payload.get("expected_catalog_version") or "").strip() or None,
                "accepted_operations": (
                    dict(payload.get("accepted_operations") or {})
                    if "accepted_operations" in payload
                    else None
                ),
                "properties": (
                    dict(payload.get("properties") or {})
                    if isinstance(payload.get("properties"), Mapping)
                    else None
                ),
                "composition_mode": (
                    str(payload.get("composition_mode") or "").strip()
                    if "composition_mode" in payload
                    else None
                ),
            }
        except ValueError as exc:
            return {"ok": False, "error": "invalid_delegated_access_request", "message": str(exc)}
        return await (await self._project_agent_card_access(request)).update(
            user,
            access_id=str(payload.get("access_id") or "").strip(),
            project_ref=str(payload.get("project_ref") or "").strip(),
            request_id=_audit_request_id(request),
            **changes,
        )

    @api(
        method="POST",
        alias="project_agent_card_add_operations",
        route="operations",
        csrf=True,
        **_api_visibility("project_agent_card_add_operations"),
    )
    @request_counters.counted("project_agent_card_add_operations")
    async def project_agent_card_add_operations(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """Add operations to an agent's Card as an admin of its project, keeping the rest."""

        del fingerprint
        payload = _payload(data, **kwargs)
        user = _platform_user_payload(self, user_id=user_id)
        if not user:
            return {"ok": False, "error": "delegated_access_requires_authenticated_user"}
        try:
            expected = _expected_card_revision(payload)
        except ValueError as exc:
            return {"ok": False, "error": "invalid_delegated_access_request", "message": str(exc)}
        return await (await self._project_agent_card_access(request)).add_operations(
            user,
            access_id=str(payload.get("access_id") or "").strip(),
            project_ref=str(payload.get("project_ref") or "").strip(),
            operations=_safe_list(payload.get("operations")),
            expected_card_revision=expected,
            request_id=_audit_request_id(request),
        )

    @api(
        method="POST",
        alias="project_agent_card_apply_profile",
        route="operations",
        csrf=True,
        **_api_visibility("project_agent_card_apply_profile"),
    )
    async def project_agent_card_apply_profile(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """Apply an authorization profile to an agent's Card as a project admin."""

        del fingerprint
        payload = _payload(data, **kwargs)
        user = _platform_user_payload(self, user_id=user_id)
        if not user:
            return {"ok": False, "error": "delegated_access_requires_authenticated_user"}
        try:
            expected = _expected_card_revision(payload)
            scope = _profile_resource_scope(payload)
        except ValueError as exc:
            return {"ok": False, "error": "invalid_delegated_access_request", "message": str(exc)}
        return await (await self._project_agent_card_access(request)).apply_profile(
            user,
            access_id=str(payload.get("access_id") or "").strip(),
            project_ref=str(payload.get("project_ref") or "").strip(),
            profile=str(payload.get("profile") or "").strip(),
            expected_card_revision=expected,
            request_id=_audit_request_id(request),
            resources=scope,
        )

    @api(
        method="POST",
        alias="project_person_control_create",
        route="operations",
        csrf=True,
        **_api_visibility("project_person_control_create"),
    )
    async def project_person_control_create(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """Create a live-person or pending-invitation project Control Card."""

        del fingerprint
        payload = _payload(data, **kwargs)
        user = _platform_user_payload(self, user_id=user_id)
        if not user:
            return {"ok": False, "error": "delegated_access_requires_authenticated_user"}
        return await (
            await _automation_access_service(self, request)
        ).project_person_control_create(
            user,
            project_ref=str(payload.get("project_ref") or "").strip(),
            target_subject=str(payload.get("target_subject") or "").strip(),
            invitation_ref=str(payload.get("invitation_ref") or "").strip(),
            target_email=str(payload.get("target_email") or "").strip(),
            request_id=_audit_request_id(request),
            resource_grants=(
                dict(payload.get("resource_grants") or {})
                if "resource_grants" in payload
                else None
            ),
            resource_operations=(
                dict(payload.get("resource_operations") or {})
                if "resource_operations" in payload
                else None
            ),
            named_service_operations=(
                payload.get("named_service_operations")
                if "named_service_operations" in payload
                else None
            ),
            account_scope=(
                dict(payload.get("account_scope") or {})
                if "account_scope" in payload
                else None
            ),
            properties=(
                dict(payload.get("properties") or {})
                if isinstance(payload.get("properties"), Mapping)
                else None
            ),
            composition_mode=str(
                payload.get("composition_mode") or "and"
            ).strip(),
            label=str(payload.get("label") or "").strip(),
            manage_url=str(payload.get("manage_url") or "").strip(),
            migration=payload.get("migration") is True,
            project_creation=payload.get("project_creation") is True,
        )

    @api(
        method="POST",
        alias="project_person_control_update",
        route="operations",
        csrf=True,
        **_api_visibility("project_person_control_update"),
    )
    async def project_person_control_update(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """Replace one live-person or pending-invitation Card selection."""

        del fingerprint
        payload = _payload(data, **kwargs)
        user = _platform_user_payload(self, user_id=user_id)
        if not user:
            return {"ok": False, "error": "delegated_access_requires_authenticated_user"}
        # One trace id for the whole Card save (the UI request's own audit id); the
        # forward to the project carries it, so every later hop logs under the same id.
        from connection_hub.card_save_trace import answer_outcome, hop, trace_scope
        started = time.monotonic()
        # Read the request id ONCE: without a host id, _audit_request_id draws a fresh one per call, and
        # the trace and the forwarded request_id would then name two different saves.
        request_id = _audit_request_id(request)
        with trace_scope(request_id):
            hop("hub.person_control_update", "entry")
            try:
                answer = await self._person_control_update(payload, user, request, request_id=request_id)
            except Exception:
                hop("hub.person_control_update", "error", started=started)
                raise
            outcome, code = answer_outcome(answer)
            hop("hub.person_control_update", outcome, code=code, started=started)
            return answer

    async def _person_control_update(
        self, payload: Dict[str, Any], user: Any, request: Any, *, request_id: str
    ) -> Dict[str, Any]:
        return await (
            await _automation_access_service(self, request)
        ).project_person_control_update(
            user,
            project_ref=str(payload.get("project_ref") or "").strip(),
            target_subject=str(payload.get("target_subject") or "").strip(),
            invitation_ref=str(payload.get("invitation_ref") or "").strip(),
            control_id=str(
                payload.get("control_id") or payload.get("control_card_id") or ""
            ).strip(),
            request_id=request_id,
            _screen_save=True,
            resource_grants=(
                dict(payload.get("resource_grants") or {})
                if "resource_grants" in payload
                else None
            ),
            resource_operations=(
                dict(payload.get("resource_operations") or {})
                if "resource_operations" in payload
                else None
            ),
            named_service_operations=(
                payload.get("named_service_operations")
                if "named_service_operations" in payload
                else None
            ),
            account_scope=(
                dict(payload.get("account_scope") or {})
                if "account_scope" in payload
                else None
            ),
            properties=(
                dict(payload.get("properties") or {})
                if "properties" in payload
                and isinstance(payload.get("properties"), Mapping)
                else None
            ),
            composition_mode=(
                str(payload.get("composition_mode") or "").strip()
                if "composition_mode" in payload
                else None
            ),
            label=str(payload.get("label") or "").strip() or None,
            expected_card_revision=_expected_card_revision(payload),
            expected_catalog_version=str(
                payload.get("expected_catalog_version") or ""
            ).strip()
            or None,
            accepted_operations=(
                dict(payload.get("accepted_operations") or {})
                if "accepted_operations" in payload
                else None
            ),
        )

    @api(
        method="POST",
        alias="project_person_control_revoke",
        route="operations",
        csrf=True,
        **_api_visibility("project_person_control_revoke"),
    )
    async def project_person_control_revoke(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """Revoke one live-person or pending-invitation project Card."""

        del fingerprint
        payload = _payload(data, **kwargs)
        user = _platform_user_payload(self, user_id=user_id)
        if not user:
            return {"ok": False, "error": "delegated_access_requires_authenticated_user"}
        return await (
            await _automation_access_service(self, request)
        ).project_person_control_revoke(
            user,
            project_ref=str(payload.get("project_ref") or "").strip(),
            target_subject=str(payload.get("target_subject") or "").strip(),
            invitation_ref=str(payload.get("invitation_ref") or "").strip(),
            control_id=str(
                payload.get("control_id") or payload.get("control_card_id") or ""
            ).strip(),
            request_id=_audit_request_id(request),
        )

    @api(
        method="POST",
        alias="project_person_control_bind_project",
        route="operations",
        csrf=True,
        **_api_visibility("project_person_control_bind_project"),
    )
    async def project_person_control_bind_project(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """Bind one person's project Control under the project's Control Card.

        The project host decides and names the Control Card; the request names
        only the project and the person.
        """

        del fingerprint
        payload = _payload(data, **kwargs)
        user = _platform_user_payload(self, user_id=user_id)
        if not user:
            return {"ok": False, "error": "delegated_access_requires_authenticated_user"}
        return await (
            await _automation_access_service(self, request)
        ).project_person_control_bind_project(
            user,
            project_ref=str(payload.get("project_ref") or "").strip(),
            target_subject=str(payload.get("target_subject") or "").strip(),
            request_id=_audit_request_id(request),
        )

    @api(
        method="POST",
        alias="project_invitation_pending_revision",
        route="operations",
        csrf=False,
        **_api_visibility("project_invitation_pending_revision"),
    )
    async def project_invitation_pending_revision(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """The signed-in invitee's pending invitation Card revision and state."""

        del fingerprint
        payload = _payload(data, **kwargs)
        user = _platform_user_payload(self, user_id=user_id)
        if not user:
            return {"ok": False, "error": "delegated_access_requires_authenticated_user"}
        return await (
            await _automation_access_service(self, request)
        ).project_invitation_pending_revision(
            user,
            project_ref=str(payload.get("project_ref") or "").strip(),
            invitation_ref=str(payload.get("invitation_ref") or "").strip(),
            control_id=str(payload.get("control_id") or "").strip(),
        )

    @api(
        method="POST",
        alias="project_person_control_bind_invitation",
        route="operations",
        csrf=True,
        **_api_visibility("project_person_control_bind_invitation"),
    )
    async def project_person_control_bind_invitation(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """Bind one provider-verified invitation Card to the signed-in person."""

        del fingerprint
        payload = _payload(data, **kwargs)
        user = _platform_user_payload(self, user_id=user_id)
        if not user:
            return {"ok": False, "error": "delegated_access_requires_authenticated_user"}
        return await (
            await _automation_access_service(self, request)
        ).project_person_control_bind_invitation(
            user,
            project_ref=str(payload.get("project_ref") or "").strip(),
            invitation_ref=str(payload.get("invitation_ref") or "").strip(),
            control_id=str(payload.get("control_id") or "").strip(),
            request_id=_audit_request_id(request),
        )

    @api(
        method="POST",
        alias="project_person_my_card_seed",
        route="operations",
        csrf=True,
        **_api_visibility("project_person_my_card_seed"),
    )
    async def project_person_my_card_seed(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """Seed an existing person's untouched My Card during migration."""

        del fingerprint
        payload = _payload(data, **kwargs)
        user = _platform_user_payload(self, user_id=user_id)
        if not user:
            return {"ok": False, "error": "delegated_access_requires_authenticated_user"}
        return await (
            await _automation_access_service(self, request)
        ).project_person_my_card_seed(
            user,
            project_ref=str(payload.get("project_ref") or "").strip(),
            target_subject=str(payload.get("target_subject") or "").strip(),
            request_id=_audit_request_id(request),
            resource_grants=dict(payload.get("resource_grants") or {}),
            resource_operations=dict(payload.get("resource_operations") or {}),
            named_service_operations=payload.get("named_service_operations", {}),
            account_scope=dict(payload.get("account_scope") or {}),
        )

    @api(
        method="POST",
        alias="project_person_github_key_link",
        route="operations",
        csrf=True,
        **_api_visibility("project_person_github_key_link"),
    )
    async def project_person_github_key_link(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """Link the signed-in person's GitHub connection to their My Card for a project."""

        del fingerprint
        payload = _payload(data, **kwargs)
        user = _platform_user_payload(self, user_id=user_id)
        if not user:
            return {"ok": False, "error": "delegated_access_requires_authenticated_user"}
        return await (await _project_github_key(self, request, user)).link(
            project_ref=str(payload.get("project_ref") or "").strip(),
            account_id=str(payload.get("account_id") or "").strip(),
            request_id=_audit_request_id(request),
        )

    @api(
        method="POST",
        alias="project_person_github_key_unlink",
        route="operations",
        csrf=True,
        **_api_visibility("project_person_github_key_unlink"),
    )
    async def project_person_github_key_unlink(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """Remove the GitHub link from the person's My Card; the connection itself stays."""

        del fingerprint
        payload = _payload(data, **kwargs)
        user = _platform_user_payload(self, user_id=user_id)
        if not user:
            return {"ok": False, "error": "delegated_access_requires_authenticated_user"}
        return await (await _project_github_key(self, request, user)).unlink(
            project_ref=str(payload.get("project_ref") or "").strip(),
            request_id=_audit_request_id(request),
        )

    @api(
        method="POST",
        alias="project_person_github_key_status",
        route="operations",
        csrf=True,
        **_api_visibility("project_person_github_key_status"),
    )
    async def project_person_github_key_status(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """connected | needs_reconnect | not_connected, and the App's coverage of the given repositories."""

        del fingerprint
        payload = _payload(data, **kwargs)
        user = _platform_user_payload(self, user_id=user_id)
        if not user:
            return {"ok": False, "error": "delegated_access_requires_authenticated_user"}
        return await (await _project_github_key(self, request, user)).status(
            project_ref=str(payload.get("project_ref") or "").strip(),
            repositories=payload.get("repositories") if isinstance(payload.get("repositories"), list) else (),
            request_id=_audit_request_id(request),
        )

    @api(
        method="POST",
        alias="project_person_commit_email_set",
        route="operations",
        csrf=True,
        **_api_visibility("project_person_commit_email_set"),
    )
    async def project_person_commit_email_set(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """Set a person's commit email on their My Card; a project admin may set another person's."""

        del fingerprint
        payload = _payload(data, **kwargs)
        user = _platform_user_payload(self, user_id=user_id)
        if not user:
            return {"ok": False, "error": "delegated_access_requires_authenticated_user"}
        return await (await _project_github_key(self, request, user)).commit_email_set(
            project_ref=str(payload.get("project_ref") or "").strip(),
            email=str(payload.get("email") or "").strip(),
            target_subject=str(payload.get("target_subject") or "").strip(),
            request_id=_audit_request_id(request),
        )

    @api(
        method="POST",
        alias="project_operation_authorize",
        route="operations",
        csrf=False,
        **_api_visibility("project_operation_authorize"),
    )
    @request_counters.counted("project_operation_authorize")
    async def project_operation_authorize(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """Authorize one exact project operation for the signed-in person."""

        del fingerprint
        payload = _payload(data, **kwargs)
        user = _platform_user_payload(self, user_id=user_id)
        if not user:
            return {"ok": False, "error": "delegated_access_requires_authenticated_user"}
        del request
        return await _timed_project_authorize(self, 1, lambda service: service.project_operation_authorize(
            user,
            project_ref=str(payload.get("project_ref") or "").strip(),
            resource=str(payload.get("resource") or "").strip(),
            operation=str(payload.get("operation") or "").strip(),
            required_grants=payload.get("required_grants", ()),
            request_resource=str(payload.get("request_resource") or "").strip(),
            surface=str(payload.get("surface") or "application").strip(),
        ))

    @api(
        method="POST",
        alias="project_operations_authorize",
        route="operations",
        csrf=False,
        **_api_visibility("project_operations_authorize"),
    )
    @request_counters.counted("project_operations_authorize")
    async def project_operations_authorize(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """Authorize many project operations for the signed-in person in one exchange."""

        del fingerprint
        payload = _payload(data, **kwargs)
        user = _platform_user_payload(self, user_id=user_id)
        if not user:
            return {"ok": False, "error": "delegated_access_requires_authenticated_user"}
        del request
        operations = payload.get("operations")
        return await _timed_project_authorize(
            self, len(operations) if isinstance(operations, (list, tuple)) else 0,
            lambda service: service.project_operations_authorize(
                user,
                project_ref=str(payload.get("project_ref") or "").strip(),
                resource=str(payload.get("resource") or "").strip(),
                operations=operations,
                surface=str(payload.get("surface") or "application").strip(),
            ))

    @api(
        method="POST",
        alias="control_card_attach",
        route="operations",
        csrf=True,
        **_api_visibility("control_card_attach"),
    )
    async def control_card_attach(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        del fingerprint
        payload = _payload(data, **kwargs)
        user = _platform_user_payload(self, user_id=user_id)
        if not user:
            return {"ok": False, "error": "delegated_access_requires_authenticated_user"}
        return await (await _automation_access_service(self, request)).attach_control_card(
            user,
            access_id=str(payload.get("access_id") or "").strip(),
            control_id=str(payload.get("control_id") or "").strip(),
            expected_card_revision=_expected_card_revision(payload),
            replace_control_id=str(payload.get("replace_control_id") or "").strip(),
        )

    @api(
        method="POST",
        alias="control_card_detach",
        route="operations",
        csrf=True,
        **_api_visibility("control_card_detach"),
    )
    async def control_card_detach(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        del fingerprint
        payload = _payload(data, **kwargs)
        user = _platform_user_payload(self, user_id=user_id)
        if not user:
            return {"ok": False, "error": "delegated_access_requires_authenticated_user"}
        return await (await _automation_access_service(self, request)).detach_control_card(
            user,
            access_id=str(payload.get("access_id") or "").strip(),
            control_id=str(payload.get("control_id") or "").strip(),
            expected_card_revision=_expected_card_revision(payload),
        )

    @api(
        method="POST",
        alias="control_card_revoke",
        route="operations",
        csrf=True,
        **_api_visibility("control_card_revoke"),
    )
    async def control_card_revoke(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        del fingerprint
        payload = _payload(data, **kwargs)
        user = _platform_user_payload(self, user_id=user_id)
        if not user:
            return {"ok": False, "error": "delegated_access_requires_authenticated_user"}
        return await (await _automation_access_service(self, request)).control_card_revoke(
            user,
            control_id=str(payload.get("control_id") or "").strip(),
        )

    # Compatibility operations for the project host bundles staged before the
    # generic Control Card API shipped.
    @api(
        method="POST",
        alias="delegated_access_project_control_basis",
        route="operations",
        csrf=True,
        **_api_visibility("delegated_access_project_control_basis"),
    )
    async def delegated_access_project_control_basis(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """Return caller Card values used to seed a Control Card editor."""

        del fingerprint
        payload = _payload(data, **kwargs)
        user = _platform_user_payload(self, user_id=user_id)
        if not user:
            return {"ok": False, "error": "delegated_access_requires_authenticated_user"}
        return await (await _automation_access_service(self, request)).project_control_basis(
            user,
            access_id=str(payload.get("access_id") or "").strip(),
        )

    @api(
        method="POST",
        alias="delegated_access_project_control_attach",
        route="operations",
        csrf=True,
        **_api_visibility("delegated_access_project_control_attach"),
    )
    async def delegated_access_project_control_attach(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """Link one credentialless Control Card to a caller Card."""

        del fingerprint
        payload = _payload(data, **kwargs)
        user = _platform_user_payload(self, user_id=user_id)
        if not user:
            return {"ok": False, "error": "delegated_access_requires_authenticated_user"}
        return await (await _automation_access_service(self, request)).attach_project_control(
            user,
            access_id=str(payload.get("access_id") or "").strip(),
            control_id=str(payload.get("control_id") or "").strip(),
            expected_card_revision=_expected_card_revision(payload),
        )

    @api(
        method="POST",
        alias="delegated_access_project_control_detach",
        route="operations",
        csrf=True,
        **_api_visibility("delegated_access_project_control_detach"),
    )
    async def delegated_access_project_control_detach(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """Unlink one Control Card so the caller Card applies on its own."""

        del fingerprint
        payload = _payload(data, **kwargs)
        user = _platform_user_payload(self, user_id=user_id)
        if not user:
            return {"ok": False, "error": "delegated_access_requires_authenticated_user"}
        return await (await _automation_access_service(self, request)).detach_project_control(
            user,
            access_id=str(payload.get("access_id") or "").strip(),
            control_id=str(payload.get("control_id") or "").strip(),
            expected_card_revision=_expected_card_revision(payload),
        )

    @api(
        method="POST",
        alias="delegated_invocation_policy_set",
        route="operations",
        csrf=True,
        **_api_visibility("delegated_invocation_policy_set"),
    )
    async def delegated_invocation_policy_set(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """Set repeated or next-invocation use for one granted operation."""

        del fingerprint
        payload = _payload(data, **kwargs)
        user = _platform_user_payload(self, user_id=user_id)
        if not user:
            return {
                "ok": False,
                "error": "delegated_access_requires_authenticated_user",
            }
        access_id = str(payload.get("access_id") or "").strip()
        resource = str(payload.get("resource") or "").strip()
        operation = str(payload.get("operation") or "").strip()
        mode = str(payload.get("mode") or "").strip().lower()
        listing = await (await _automation_access_service(self, request)).list_access(user)
        if listing.get("ok") is not True:
            return listing
        card = next(
            (
                item
                for item in listing.get("items") or []
                if str(item.get("access_id") or "") == access_id
            ),
            None,
        )
        if card is None:
            return {"ok": False, "error": "delegated_card_not_found", "status": 404}
        selected = {
            str(value or "").strip()
            for value in dict(card.get("resource_operations") or {}).get(resource, [])
            if str(value or "").strip()
        }
        if operation not in selected:
            return {
                "ok": False,
                "error": "invocation_policy_operation_not_granted",
                "status": 409,
            }
        account = payload.get("account")
        account = account if isinstance(account, Mapping) else {}
        provider_id = str(account.get("provider_id") or "").strip()
        account_id = str(account.get("account_id") or "").strip()
        if provider_id or account_id:
            bound = dict(card.get("account_scope") or {}).get(provider_id, {})
            if account_id not in dict(bound or {}):
                return {
                    "ok": False,
                    "error": "invocation_policy_account_not_granted",
                    "status": 409,
                }
        if mode not in {POLICY_ALWAYS, POLICY_ONCE}:
            return {"ok": False, "error": "policy_mode_invalid", "status": 400}
        try:
            _validate_secret_invocation_mode(resource=resource, mode=mode)
            policy = await _invocation_policy_service(self).set_policy(
                owner_subject=str(listing.get("platform_user_id") or ""),
                authority=InvocationAuthority(
                    access_id=access_id,
                    resource=resource,
                    surface=SURFACE_OUTER,
                    operation=operation,
                    provider_id=provider_id,
                    account_id=account_id,
                ),
                mode=mode,
                expected_revision=_expected_invocation_policy_revision(payload),
            )
            return {"ok": True, "policy": policy.to_public_dict()}
        except Exception as exc:
            return _invocation_policy_failure(exc)

    @api(
        method="POST",
        alias="delegated_access_create",
        route="operations",
        csrf=True,
        **_api_visibility("delegated_access_create"),
    )
    async def delegated_access_create(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        del fingerprint
        payload = _payload(data, **kwargs)
        user = _platform_user_payload(self, user_id=user_id)
        if not user:
            return {"ok": False, "error": "delegated_access_requires_authenticated_user"}
        try:
            resource_operations = (
                dict(payload.get("resource_operations") or {})
                if "resource_operations" in payload
                else None
            )
            invocation_modes = _invocation_modes(
                payload.get("invocation_policies")
                if "invocation_policies" in payload
                else None
            )
            requested_resources = {
                str(resource or "").strip()
                for resource in dict(payload.get("resource_grants") or {})
                if str(resource or "").strip()
            }
            if resource_operations is None and (
                invocation_modes
                or any(
                    resource.startswith(SECRET_RESOURCE_PREFIX)
                    for resource in requested_resources
                )
            ):
                raise ValueError(
                    "secret or policy-bearing access requires explicit resource_operations"
                )
            if resource_operations is not None:
                _validate_create_invocation_modes(
                    resource_operations=resource_operations,
                    invocation_modes=invocation_modes,
                )
            access_service = await _automation_access_service(self, request)
            result = await access_service.create_access(
                user,
                label=str(payload.get("label") or "").strip(),
                resource_grants=dict(payload.get("resource_grants") or {}),
                operations=_safe_list(payload.get("operations")),
                resource_operations=resource_operations,
                # Both preserve absent vs empty. An omitted selection keeps the
                # record's own state; "*" is the full policy of the saved
                # catalog, and {} allows no named-service operation.
                named_service_operations=(
                    payload.get("named_service_operations")
                    if "named_service_operations" in payload
                    else None
                ),
                account_scope=(
                    dict(payload.get("account_scope") or {})
                    if "account_scope" in payload
                    else None
                ),
                properties=(
                    dict(payload.get("properties") or {})
                    if "properties" in payload
                    and isinstance(payload.get("properties"), Mapping)
                    else None
                ),
                ttl_seconds=payload.get("ttl_seconds"),
            )
            if result.get("ok") is not True or not invocation_modes:
                return result

            access_id = str(result.get("access_id") or "").strip()
            if not access_id:
                access = result.get("access")
                access_id = str(
                    (access or {}).get("access_id")
                    if isinstance(access, Mapping)
                    else ""
                ).strip()
            if not access_id:
                raise InvocationPolicyRecordError("access_id_missing")
            owner_subject = str(
                user.get("user_id") or user.get("sub") or ""
            ).strip()
            policy_service = _invocation_policy_service(self)
            policies = []
            try:
                for resource, operations in sorted(invocation_modes.items()):
                    for operation, mode in sorted(operations.items()):
                        policy = await policy_service.set_policy(
                            owner_subject=owner_subject,
                            authority=InvocationAuthority(
                                access_id=access_id,
                                resource=resource,
                                surface=SURFACE_OUTER,
                                operation=operation,
                            ),
                            mode=mode,
                            expected_revision=0,
                        )
                        policies.append(policy.to_public_dict())
            except Exception:
                await access_service.revoke_access(user, access_id=access_id)
                raise
            result["invocation_policies"] = policies
            if isinstance(result.get("access"), dict):
                result["access"]["invocation_policies"] = policies
            return result
        except ValueError as exc:
            return {"ok": False, "error": "invalid_delegated_access_request", "message": str(exc)}
        except Exception as exc:
            return _invocation_policy_failure(exc)

    @api(
        method="POST",
        alias="delegated_access_update",
        route="operations",
        csrf=True,
        **_api_visibility("delegated_access_update"),
    )
    async def delegated_access_update(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """Edit an existing manual automation access IN PLACE: the submitted grants
        REPLACE the record, the token is kept, and the change applies on the
        credential's next call (the card is the guard's live authority)."""
        del fingerprint
        payload = _payload(data, **kwargs)
        user = _platform_user_payload(self, user_id=user_id)
        if not user:
            return {"ok": False, "error": "delegated_access_requires_authenticated_user"}
        # DIAGNOSTIC 2026-09-12: a card edit reports success in the browser and
        # writes no revision. The refusal is returned inside an HTTP 200, so it
        # is invisible from outside. Log what was asked and what came back.
        _access_id_for_log = str(payload.get("access_id") or "").strip()
        LOGGER.info(
            "[automation-access.update] request access_id=%s resources=%s ops=%s "
            "expected_card_revision=%s expected_catalog_version=%s accepted_operations=%s",
            _access_id_for_log,
            sorted((payload.get("resource_grants") or {}).keys()),
            len(_safe_list(payload.get("operations")) or []),
            payload.get("expected_card_revision"),
            payload.get("expected_catalog_version"),
            sorted((payload.get("accepted_operations") or {}).keys()),
        )
        try:
            access_service = await _automation_access_service(self, request)
            if "return_to_descriptor" in payload:
                # The administrator hands a descriptor Control back to its descriptor.
                if payload.get("return_to_descriptor") is not True:
                    raise ValueError("return_to_descriptor must be true")
                _result = await access_service.return_control_to_descriptor(
                    user,
                    access_id=_access_id_for_log,
                    # An application's shared descriptor Control (verified by the Hub).
                    holder_subject=str(payload.get("holder_subject") or "").strip(),
                    expected_card_revision=_expected_card_revision(payload),
                    expected_catalog_version=str(payload.get("expected_catalog_version") or "").strip() or None,
                )
            elif "reset_to_control_defaults" in payload:
                if payload.get("reset_to_control_defaults") is not True:
                    raise ValueError("reset_to_control_defaults must be true")
                if "revoke" in payload:
                    raise ValueError("reset_to_control_defaults cannot include revoke")
                if "selected_capabilities" in payload:
                    raise ValueError(
                        "reset_to_control_defaults cannot include selected_capabilities"
                    )
                async def _reset_save() -> Any:
                    return await access_service.update_agent_capability_selection(
                        user,
                        access_id=_access_id_for_log,
                        selected_capabilities=None,
                        expected_card_revision=_expected_card_revision(payload),
                        reset_to_control_defaults=True,
                    )

                _result = await _owner_save_after_publication(
                    self, access_service, user, await _reset_save(), access_id=_access_id_for_log,
                    holder_subject="", save=_reset_save)
            elif "selected_capabilities" in payload:
                selected_capabilities = payload.get("selected_capabilities")
                if not isinstance(selected_capabilities, Mapping):
                    raise ValueError("selected_capabilities must be an object")
                async def _selection_save() -> Any:
                    return await access_service.update_agent_capability_selection(
                        user,
                        access_id=_access_id_for_log,
                        selected_capabilities=dict(selected_capabilities),
                        expected_card_revision=_expected_card_revision(payload),
                        revoke=_revoke_requested(payload),
                    )

                _result = await _owner_save_after_publication(
                    self, access_service, user, await _selection_save(), access_id=_access_id_for_log,
                    holder_subject="", save=_selection_save)
            else:
                async def authorize_agent_card(access_id: str, project_ref: str) -> Any:
                    # The owner's Save of a bound agent Card changes it only as its project allows.
                    agent_cards = await self._project_agent_card_access(request)
                    return await agent_cards.authorize_write(user, access_id=access_id, project_ref=project_ref)

                _publication = await _publish_descriptor_control_first(
                    self, access_service, user, control_id=_access_id_for_log,
                    holder_subject=str(payload.get("holder_subject") or "").strip(), debounce=False)
                if _publication is not None and _publication.changed:
                    # The Save would edit the older descriptor: the administrator reviews the new Control first.
                    return descriptor_control_changed_refusal(_publication)
                try:
                    await _keep_project_account_limit(self, access_service, user, _access_id_for_log,
                                                      payload.get("resource_grants"))
                except Exception as exc:  # noqa: BLE001 - a limit that can't be kept is not saved as if it were
                    LOGGER.warning("[connection-hub.project-accounts] a limit was not kept: %s", type(exc).__name__)
                    return project_accounts.unavailable("project_accounts_unavailable")

                async def _owner_save() -> Any:
                    return await access_service.update_access(
                        user,
                        access_id=_access_id_for_log,
                        holder_subject=str(payload.get("holder_subject") or "").strip(),
                        _authorize_agent_card=authorize_agent_card,
                        # The owner's Save of an Agent Card's selection keeps what was
                        # granted, so older conversations keep their choices; with
                        # ``revoke`` it withdraws every permission left unticked.
                        _keep_grants=not _revoke_requested(payload),
                        # Omitted stays omitted (an Accept-only save changes no selection).
                        resource_grants=(
                            dict(payload.get("resource_grants") or {})
                            if "resource_grants" in payload
                            else None
                        ),
                        resource_operations=(
                            dict(payload.get("resource_operations") or {})
                            if "resource_operations" in payload
                            else None
                        ),
                        operations=(
                            _safe_list(payload.get("operations"))
                            if "operations" in payload
                            else ()
                        ),
                        named_service_operations=(
                            payload.get("named_service_operations")
                            if "named_service_operations" in payload
                            else None
                        ),
                        account_scope=(
                            dict(payload.get("account_scope") or {})
                            if "account_scope" in payload
                            else None
                        ),
                        label=str(payload.get("label") or "").strip() or None,
                        invocation_modes=payload.get("invocation_modes"),
                        _screen_save=True,
                        expected_card_revision=_expected_card_revision(payload),
                        expected_catalog_version=str(
                            payload.get("expected_catalog_version") or ""
                        ).strip()
                        or None,
                        accepted_operations=(
                            dict(payload.get("accepted_operations") or {})
                            if "accepted_operations" in payload
                            else None
                        ),
                        properties=(
                            dict(payload.get("properties") or {})
                            if "properties" in payload
                            and isinstance(payload.get("properties"), Mapping)
                            else None
                        ),
                        composition_mode=(
                            str(payload.get("composition_mode") or "").strip()
                            if "composition_mode" in payload
                            else None
                        ),
                        # Held choices outside the Control the owner removes explicitly.
                        removed_outside_control=_removed_outside_control(payload),
                    )

                _result = await _owner_save()
                _result = await _owner_save_after_publication(
                    self, access_service, user, _result, access_id=_access_id_for_log,
                    holder_subject=str(payload.get("holder_subject") or "").strip(), save=_owner_save)
            LOGGER.info(
                "[automation-access.update] result access_id=%s ok=%s error=%s status=%s mismatched=%s message=%s",
                _access_id_for_log,
                (_result or {}).get("ok"),
                (_result or {}).get("error"),
                (_result or {}).get("status"),
                (_result or {}).get("mismatched")
                or (_result or {}).get("dimensions"),
                str((_result or {}).get("message") or "")[:400],
            )
            return _result
        except ValueError as exc:
            LOGGER.warning(
                "[automation-access.update] rejected access_id=%s reason=%s",
                _access_id_for_log,
                exc,
            )
            return {"ok": False, "error": "invalid_delegated_access_request", "message": str(exc)}

    @api(
        method="POST",
        alias="delegated_access_add_operations",
        route="operations",
        csrf=True,
        **_api_visibility("delegated_access_add_operations"),
    )
    @request_counters.counted("delegated_access_add_operations")
    async def delegated_access_add_operations(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """Add operations to the owner's OAuth Card in place, keeping everything else."""

        del fingerprint
        payload = _payload(data, **kwargs)
        user = _platform_user_payload(self, user_id=user_id)
        if not user:
            return {"ok": False, "error": "delegated_access_requires_authenticated_user"}
        try:
            expected = _expected_card_revision(payload)
        except ValueError as exc:
            return {"ok": False, "error": "invalid_delegated_access_request", "message": str(exc)}
        access_service = await _automation_access_service(self, request)
        return await access_service.add_operations(
            user,
            access_id=str(payload.get("access_id") or "").strip(),
            operations=_safe_list(payload.get("operations")),
            expected_card_revision=expected,
            request_id=_audit_request_id(request),
        )

    @api(
        method="POST",
        alias="delegated_access_apply_profile",
        route="operations",
        csrf=True,
        **_api_visibility("delegated_access_apply_profile"),
    )
    async def delegated_access_apply_profile(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """Re-apply a descriptor authorization profile to an OAuth Card in place.

        The Card lever: ``profile`` names a profile the Card's
        resource declares (``coordinator`` raises an agent to the coordinator
        set, ``worker`` returns it to the default worker set). The Card keeps
        its access id and credential; the change applies on its next call, and
        the new revision records who applied which profile.
        """
        del fingerprint
        payload = _payload(data, **kwargs)
        user = _platform_user_payload(self, user_id=user_id)
        if not user:
            return {"ok": False, "error": "delegated_access_requires_authenticated_user"}
        access_id = str(payload.get("access_id") or "").strip()
        profile = str(payload.get("profile") or "").strip()
        LOGGER.info(
            "[automation-access.apply-profile] request access_id=%s profile=%s expected_card_revision=%s resources=%s",
            access_id,
            profile,
            payload.get("expected_card_revision"),
            payload.get("resources"),
        )
        try:
            access_service = await _automation_access_service(self, request)
            result = await access_service.apply_authorization_profile(
                user,
                access_id=access_id,
                profile=profile,
                expected_card_revision=_expected_card_revision(payload),
                request_id=_audit_request_id(request),
                resources=_profile_resource_scope(payload),
            )
        except ValueError as exc:
            LOGGER.warning(
                "[automation-access.apply-profile] rejected access_id=%s reason=%s",
                access_id,
                exc,
            )
            return {"ok": False, "error": "invalid_delegated_access_request", "message": str(exc)}
        LOGGER.info(
            "[automation-access.apply-profile] result access_id=%s profile=%s ok=%s error=%s status=%s",
            access_id,
            profile,
            (result or {}).get("ok"),
            (result or {}).get("error"),
            (result or {}).get("status"),
        )
        return result

    @api(
        method="POST",
        alias="delegated_agent_grant_create",
        route="operations",
        csrf=True,
        **_api_visibility("delegated_agent_grant_create"),
    )
    async def delegated_agent_grant_create(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """Grant a hosted agent (a "Delegated By KDCube" entity) access to a
        resource under the current user's authority — the consent action behind a
        pending agent MCP demand. Keyed to the agent's deterministic
        ``kdcube-agent:<app>:<agent>`` client_id, so it dedupes and shows/revokes
        in the "Delegated by KDCube" tab like any delegated grant."""
        del fingerprint
        payload = _payload(data, **kwargs)
        user = _platform_user_payload(self, user_id=user_id)
        if not user:
            return {"ok": False, "error": "delegated_access_requires_authenticated_user"}
        client_id = str(payload.get("client_id") or "").strip()
        resource = str(payload.get("resource") or "").strip()
        claims = _safe_list(payload.get("claims") or payload.get("scopes"))
        resource_operations = _resource_operations_for(payload, resource)
        named_service_operations = _named_service_operations_for(payload, resource)
        access_service = await _automation_access_service(self, request)
        invocation_mode = str(payload.get("invocation_mode") or "").strip().lower()
        invocation_access_id = str(payload.get("access_id") or "").strip()
        invocation_change_id = str(
            payload.get("invocation_change_id")
            or payload.get("demand_id")
            or ""
        ).strip()
        request_bound = _bool(payload.get("request_bound"), default=False)
        request_digest = str(payload.get("request_digest") or "").strip().lower()
        request_approval_ticket = str(
            payload.get("request_approval_ticket") or ""
        ).strip()
        try:
            request_card_revision = int(payload.get("request_card_revision") or 0)
        except (TypeError, ValueError):
            return {
                "ok": False,
                "error": "request_approval_card_revision_invalid",
                "status": 400,
            }
        request_authority_revision = str(
            payload.get("request_authority_revision") or ""
        ).strip()
        raw_approval_context = payload.get("approval_context")
        if raw_approval_context is not None and not isinstance(
            raw_approval_context, Mapping
        ):
            return {
                "ok": False,
                "error": "request_approval_context_invalid",
                "status": 400,
            }
        approval_context = {
            str(key or "").strip(): str(value or "").strip()
            for key, value in dict(raw_approval_context or {}).items()
            if str(key or "").strip() and str(value or "").strip()
        }
        invocation_policy_service = None
        invocation_authority = None
        invocation_change = None
        invocation_owner = ""
        # Per-account claim binding: {provider_id: {account_id: [claims]}} (the
        # legacy list form {provider_id: [account_ids]} is also accepted and
        # migrated). create_access/extend_client_access normalize it.
        raw_scope = payload.get("account_scope")
        account_scope = dict(raw_scope) if isinstance(raw_scope, Mapping) else None
        try:
            # The Card revision the screen last saw; required only when the Card is project-managed.
            expected_card_revision = _expected_card_revision(payload)
        except ValueError as exc:
            return {"ok": False, "error": "invalid_delegated_access_request", "message": str(exc), "status": 400}
        if not resource or (
            not claims
            and resource_operations is None
            and account_scope is None
            and named_service_operations is None
        ):
            return {"ok": False, "error": "delegated_agent_grant_requires_resource_and_claims"}
        if invocation_mode:
            if invocation_mode not in {POLICY_ALWAYS, POLICY_ONCE}:
                return {"ok": False, "error": "policy_mode_invalid", "status": 400}
            try:
                _validate_secret_invocation_mode(
                    resource=resource,
                    mode=invocation_mode,
                )
            except Exception as exc:
                return _invocation_policy_failure(exc)
            selected_outer_operations = _resource_operations_for_resource(
                resource_operations,
                resource,
            )
            if len(selected_outer_operations) != 1:
                return {
                    "ok": False,
                    "error": "invocation_policy_requires_one_outer_operation",
                    "status": 400,
                }
            if not invocation_access_id or not invocation_change_id:
                return {
                    "ok": False,
                    "error": "invocation_policy_change_identity_required",
                    "status": 400,
                }
            if request_bound and (
                not request_digest
                or not request_approval_ticket
                or request_card_revision < 1
                or not request_authority_revision
            ):
                return {
                    "ok": False,
                    "error": "request_permit_identity_required",
                    "status": 400,
                }
            listing = await access_service.list_access(user)
            if listing.get("ok") is not True:
                return listing
            card = next(
                (
                    item
                    for item in listing.get("items") or []
                    if str(item.get("access_id") or "") == invocation_access_id
                ),
                None,
            )
            if card is None:
                return {
                    "ok": False,
                    "error": "delegated_card_not_found",
                    "status": 404,
                }
            if str(card.get("client_id") or "") != client_id:
                return {
                    "ok": False,
                    "error": "invocation_policy_client_mismatch",
                    "status": 409,
                }
            requested_operation = selected_outer_operations[0]
            catalog_resource = str(
                dict(card.get("catalog_row_by_resource") or {}).get(resource)
                or resource
            ).strip()
            resource_option = next(
                (
                    item
                    for item in listing.get("resources") or []
                    if str(item.get("resource") or "") == catalog_resource
                ),
                None,
            )
            if resource not in dict(card.get("resource_grants") or {}):
                # A resource the Card does not hold yet (the admission's
                # resource_not_consented consent, e.g. one concrete secret) is
                # added by this same focused grant when a catalog row offers
                # it, so the grant and its policy still commit together. The
                # all-resource selector never stands in for a concrete request.
                resource_option = resource_option or next(
                    (
                        item
                        for item in listing.get("resources") or []
                        if str(item.get("resource") or "").strip() not in {"", "*"}
                        and resource_matches(str(item.get("resource") or ""), resource)
                    ),
                    None,
                )
                if resource_option is None:
                    return {
                        "ok": False,
                        "error": "invocation_policy_resource_not_granted",
                        "status": 409,
                    }
            offered_operations = {
                str(item.get("name") or "").strip()
                for item in (resource_option or {}).get("operations") or []
                if isinstance(item, Mapping)
            }
            if requested_operation not in offered_operations:
                return {
                    "ok": False,
                    "error": "invocation_policy_operation_not_available",
                    "status": 409,
                }
            invocation_owner = str(
                listing.get("platform_user_id")
                or user.get("user_id")
                or user.get("sub")
                or ""
            ).strip()
            invocation_authority = InvocationAuthority(
                access_id=invocation_access_id,
                resource=resource,
                surface=SURFACE_OUTER,
                operation=requested_operation,
            )
            invocation_policy_service = _invocation_policy_service(self)
            try:
                if request_bound:
                    await _validated_request_approval(
                        self,
                        access_service=access_service,
                        invocation_policy_service=invocation_policy_service,
                        owner_subject=invocation_owner,
                        authority=invocation_authority,
                        approval_ticket=request_approval_ticket,
                        client_id=client_id,
                        access_id=invocation_access_id,
                        resource=resource,
                        operation=requested_operation,
                        invocation_id=invocation_change_id,
                        request_digest=request_digest,
                        request_card_revision=request_card_revision,
                        request_authority_revision=request_authority_revision,
                        approval_context=approval_context,
                        invocation_mode=invocation_mode,
                        card=card,
                    )
                invocation_change = (
                    await invocation_policy_service.prepare_policy_change(
                        owner_subject=invocation_owner,
                        authority=invocation_authority,
                        mode=invocation_mode,
                        change_id=invocation_change_id,
                        expected_revision=(
                            _expected_invocation_policy_revision(
                                {
                                    "expected_revision": payload.get(
                                        "expected_invocation_policy_revision"
                                    )
                                }
                            )
                            if "expected_invocation_policy_revision" in payload
                            else None
                        ),
                    )
                )
                if invocation_change.state == POLICY_CHANGE_COMMITTED:
                    policy = await invocation_policy_service.get(
                        owner_subject=invocation_owner,
                        authority=invocation_authority,
                    )
                    if policy is None:
                        raise InvocationPolicyConflict(
                            "invocation_policy_change_commit_moved"
                        )
                    replay_result = {
                        "ok": True,
                        "access_id": invocation_access_id,
                        "access": card,
                        "invocation_policy": policy.to_public_dict(),
                        "replay": True,
                    }
                    if request_bound and invocation_mode == POLICY_ONCE:
                        try:
                            permit = await invocation_policy_service.issue_request_permit(
                                owner_subject=invocation_owner,
                                authority=invocation_authority,
                                invocation_id=invocation_change_id,
                                request_digest=request_digest,
                                card_revision=int(card.get("card_revision") or 0),
                                authority_revision=str(
                                    card.get("catalog_version") or ""
                                ).strip(),
                            )
                            replay_result["request_permit"] = (
                                permit.to_public_dict()
                            )
                        except Exception as exc:
                            return _invocation_policy_failure(exc)
                    # A retry can arrive after the durable card+policy commit
                    # but before the passive conversation event was authored.
                    # Re-run the idempotent completion step; already-satisfied
                    # demand records have been removed and emit nothing.
                    await self._author_agent_grant_events(
                        user_id=str(user.get("sub") or ""),
                        client_id=client_id,
                        resource=resource,
                        fallback_claims=claims,
                        fallback_resource_operations=resource_operations,
                        fallback_named_service_operations=named_service_operations,
                        access=card,
                        invocation_policy=replay_result["invocation_policy"],
                        invocation_change_id=invocation_change_id,
                    )
                    return replay_result
            except Exception as exc:
                return _invocation_policy_failure(exc)

        async def authorize_agent_card(access_id: str, project_ref: str) -> Any:
            # A bound agent Card changes only as its project's policy allows this person.
            agent_cards = await self._project_agent_card_access(request)
            return await agent_cards.authorize_write(user, access_id=access_id, project_ref=project_ref)

        async def release_prepared_change() -> None:
            # A Card write that did not happen leaves no PREPARED marker behind, so this
            # attempt never blocks the next one. Only this exact change's PREPARED marker goes.
            if invocation_change is None or invocation_change.state != POLICY_CHANGE_PREPARED:
                return
            try:
                await invocation_policy_service.release_policy_change(
                    owner_subject=invocation_owner, authority=invocation_authority,
                    change_id=invocation_change_id)
            except Exception:  # noqa: BLE001 - best effort; a later change supersedes it
                LOGGER.warning("[delegated_agent_grant] prepared policy change release failed", exc_info=True)

        try:
            if client_id and not client_id.startswith(("kdcube-agent:", LOAN_CLIENT_PREFIX)):   # a link's Card changes with its link
                # An EXTERNAL delegated client (an OAuth app — Claude Code): the
                # user EDITS its existing card here (born at its own OAuth consent;
                # never created from this operation). `replace: true` is the
                # edit-in-place semantics (the submitted set becomes the record —
                # narrowing allowed); default merges. account_scope edits which
                # connected account(s) the client may use per provider. The guard
                # resolves the card live, so the change carries on the bearer the
                # client already holds.
                result = await access_service.extend_client_access(
                    user,
                    client_id=client_id,
                    access_id=(invocation_access_id or None),
                    resource=resource,
                    claims=claims,
                    resource_operations=resource_operations,
                    account_scope=account_scope,
                    named_service_operations=named_service_operations,
                    replace=bool(payload.get("replace")),
                    # Optional rename: a DCR client registers one fixed name, so the
                    # user may label the card. Empty keeps the existing name.
                    label=str(payload.get("label") or "").strip() or None,
                    expected_card_revision=expected_card_revision,
                    _authorize_agent_card=authorize_agent_card,
                )
            elif not client_id.startswith("kdcube-agent:"):
                result = {"ok": False, "error": "delegated_agent_grant_invalid_client"}
            else:
                # Optional named-service narrowing for THIS resource (namespace -> exact
                # operations), same selector the manual create flow sends — so extending
                # an agent's access from the hub can include named-service resources.
                # Default = MERGE (a one-click grant accumulates). `replace: true` is
                # (the user unchecked something). Removing everything is a revoke, not
                # an edit — the UI calls delegated_access_revoke for that.
                replace = bool(payload.get("replace"))
                try:
                    if payload.get("extras") is not None and replace:
                        # An invocation policy stays keyed to the request's own
                        # operation, so extras may join a once/always grant; a
                        # replacing edit has no review to join.
                        raise ValueError("extras join only a merging grant")
                    grants, merged_operations, merged_named = _merge_consent_extras(
                        payload, resource=resource, claims=claims, resource_operations=resource_operations,
                        named_service_operations=named_service_operations)
                    result = await access_service.create_access(
                        user,
                        label=str(payload.get("label") or "").strip() or client_id,
                        resource_grants=grants,
                        resource_operations=merged_operations,
                        named_service_operations=merged_named,
                        account_scope=account_scope,
                        ttl_seconds=payload.get("ttl_seconds") or AGENT_GRANT_DEFAULT_TTL_SECONDS,
                        client_id=client_id,
                        merge_existing=not replace,
                        expected_card_revision=expected_card_revision,
                        _authorize_agent_card=authorize_agent_card,
                        # The conversation the consent demand was raised in; the Hub checks it.
                        **_consent_conversation(payload),
                    )
                except ValueError as exc:
                    result = {"ok": False, "error": "invalid_delegated_access_request", "message": str(exc)}
        except BaseException:
            await release_prepared_change()
            raise
        if not result.get("ok"):
            await release_prepared_change()
            return result
        if result.get("ok") and invocation_change is not None:
            access = result.get("access")
            actual_access_id = str(
                (access or {}).get("access_id")
                if isinstance(access, Mapping)
                else result.get("access_id")
            ).strip()
            if actual_access_id != invocation_access_id:
                return {
                    "ok": False,
                    "error": "invocation_policy_card_identity_moved",
                    "status": 409,
                    "retryable": True,
                }
            try:
                policy = await invocation_policy_service.commit_policy_change(
                    owner_subject=invocation_owner,
                    authority=invocation_authority,
                    change_id=invocation_change_id,
                )
                # Which policy a consent committed, so the chosen Once or Always can be checked afterwards.
                LOGGER.info(
                    "[delegated_agent_grant] policy committed access_id=%s resource=%s operation=%s mode=%s "
                    "revision=%s change_id=%s",
                    invocation_access_id, resource, requested_operation, policy.mode, policy.revision,
                    invocation_change_id,
                )
                result = {
                    **result,
                    "invocation_policy": policy.to_public_dict(),
                }
                if request_bound and invocation_mode == POLICY_ONCE:
                    access = result.get("access")
                    access = access if isinstance(access, Mapping) else {}
                    permit = await invocation_policy_service.issue_request_permit(
                        owner_subject=invocation_owner,
                        authority=invocation_authority,
                        invocation_id=invocation_change_id,
                        request_digest=request_digest,
                        card_revision=int(access.get("card_revision") or 0),
                        authority_revision=str(
                            access.get("catalog_version") or ""
                        ).strip(),
                    )
                    result["request_permit"] = permit.to_public_dict()
            except Exception as exc:
                # The prepared marker remains. The card write committed, so
                # invocation enforcement stays closed until this exact change
                # is retried and the policy commit completes. The answer
                # says so, never a plain failure the screen reads as "nothing saved".
                access = result.get("access")
                return {
                    **_invocation_policy_failure(exc),
                    "outcome": "card_committed_policy_pending",
                    "access_id": actual_access_id,
                    **({"access": access} if isinstance(access, Mapping) else {}),
                    "message": (
                        "The Card change was saved, but its invocation policy was not. "
                        "Retry this exact change to finish it."
                    ),
                }
        if result.get("ok"):
            # Close the consent loop the same way connected-account consent
            # does: author `connections.consent.granted` events into every
            # conversation whose pending demand this grant now covers. Claims
            # come from the RESULTING record (post-merge), so a grant that
            # completes an earlier partial one still satisfies the demand.
            await self._author_agent_grant_events(
                user_id=str(user.get("sub") or ""),
                client_id=client_id,
                resource=resource,
                fallback_claims=claims,
                fallback_resource_operations=resource_operations,
                fallback_named_service_operations=named_service_operations,
                access=result.get("access"),
                invocation_policy=result.get("invocation_policy"),
                invocation_change_id=invocation_change_id,
            )
        return result

    async def _author_agent_grant_events(
        self,
        *,
        user_id: str,
        client_id: str,
        resource: str,
        fallback_claims: list,
        fallback_resource_operations: Any,
        fallback_named_service_operations: Any,
        access: Any,
        invocation_policy: Any = None,
        invocation_change_id: str = "",
    ) -> None:
        """Best-effort granted-event authoring for a per-agent grant."""
        try:
            from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_to_kdcube.consent_demand import (
                author_consent_granted_events,
            )

            redis = getattr(self, "redis", None)
            if redis is None or not user_id:
                return
            record = access if isinstance(access, Mapping) else {}
            resource_grants = record.get("resource_grants")
            granted = (
                list(resource_grants.get(resource) or [])
                if isinstance(resource_grants, Mapping)
                else []
            ) or list(fallback_claims or [])
            granted_named_service_operations = _named_service_operations_for_resource(
                record.get("named_service_operations"), resource
            ) or _named_service_operations_for_resource(
                fallback_named_service_operations, resource
            )
            granted_resource_operations = _resource_operations_for_resource(
                record.get("resource_operations"), resource
            ) or _resource_operations_for_resource(
                fallback_resource_operations, resource
            )
            # The account binding the grant left on the Card. A demand for a
            # per-account claim closes only when that account is covered; the matcher
            # decides from this scope. `account_id` names a provider account only:
            # the Card's own id is not one (it closed account-binding demands that
            # were still unbound). An SDK whose matcher cannot take the scope is
            # not called at all: its scope-blind match is the false completion
            # this avoids. The approval itself has already committed.
            if not _accepts_keyword(author_consent_granted_events, "granted_account_scope"):
                LOGGER.warning(
                    "[connection-hub.agent_grant] granted event not authored: "
                    "sdk_completion_without_account_scope client=%s resource=%s",
                    client_id,
                    resource,
                )
                return
            raw_scope = record.get("account_scope")
            granted_account_scope = {
                str(provider): {
                    str(account): [str(claim) for claim in (claims or []) if str(claim)]
                    for account, claims in dict(accounts or {}).items()
                    if isinstance(claims, (list, tuple))
                }
                for provider, accounts in dict(raw_scope or {}).items()
                if isinstance(accounts, Mapping)
            } if isinstance(raw_scope, Mapping) else {}
            await author_consent_granted_events(
                redis=redis,
                user_id=user_id,
                provider_id="kdcube",
                connector_app_id=client_id,
                granted_claims=granted,
                granted_named_service_operations=granted_named_service_operations,
                granted_resource_operations={
                    resource: granted_resource_operations
                } if granted_resource_operations else {},
                granted_resource=resource,
                account_id="",
                granted_account_scope=granted_account_scope,
                invocation_policy_mode=str(
                    (invocation_policy or {}).get("mode")
                    if isinstance(invocation_policy, Mapping)
                    else ""
                ),
                invocation_policy_revision=int(
                    (invocation_policy or {}).get("revision") or 0
                    if isinstance(invocation_policy, Mapping)
                    else 0
                ),
                invocation_change_id=invocation_change_id,
                connection_hub_bundle_id=BUNDLE_ID,
            )
        except Exception:
            LOGGER.warning(
                "[connection-hub.agent_grant] granted event authoring failed (non-fatal): client=%s resource=%s",
                client_id, resource, exc_info=True,
            )

    @api(
        method="POST",
        alias="delegated_access_renew",
        route="operations",
        csrf=True,
        **_api_visibility("delegated_access_renew"),
    )
    async def delegated_access_renew(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """Issue a fresh token on an existing manual automation card, expired
        or not, keeping every grant, selection, account binding and policy it
        holds. The previous token is retired. The new token is returned once,
        as at creation. Optional ``ttl_seconds``; default is the card's
        previous lifetime. ``mode: prolong`` extends what a connected app
        holds; there ``ttl_seconds`` ends the access at that time, and is
        refused without ``connections.card_transactions.enabled``."""
        del fingerprint
        payload = _payload(data, **kwargs)
        user = _platform_user_payload(self, user_id=user_id)
        if not user:
            return {"ok": False, "error": "delegated_access_requires_authenticated_user"}
        result = await (await _automation_access_service(self, request)).renew_access(
            user,
            access_id=str(payload.get("access_id") or "").strip(),
            ttl_seconds=payload.get("ttl_seconds"),
            mode=str(payload.get("mode") or "reissue"),
        )
        if result.get("ok") is not True or not isinstance(result.get("access"), dict):
            return result
        # Policies key on the card id and survive renewal untouched; the
        # renewed card carries them so the UI need not reload the list.
        try:
            owner_subject = str(user.get("user_id") or user.get("sub") or "").strip()
            policies = [
                policy.to_public_dict()
                for policy in await _invocation_policy_service(self).list_for_card(
                    owner_subject=owner_subject,
                    access_id=str(result["access"].get("access_id") or ""),
                )
            ]
        except Exception as exc:
            return _invocation_policy_failure(exc)
        result["access"]["invocation_policies"] = policies
        return result

    @api(
        method="POST",
        alias="delegated_access_revoke",
        route="operations",
        csrf=True,
        **_api_visibility("delegated_access_revoke"),
    )
    async def delegated_access_revoke(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        del fingerprint
        payload = _payload(data, **kwargs)
        user = _platform_user_payload(self, user_id=user_id)
        if not user:
            return {"ok": False, "error": "delegated_access_requires_authenticated_user"}
        # Preserve exact caller preconditions. The portable service rejects
        # malformed types; coercing a float or bool here would change intent.
        return await (await _automation_access_service(self, request)).revoke_access(
            user,
            access_id=str(payload.get("access_id") or "").strip(),
            expected_access_id=payload.get("expected_access_id"),
            expected_card_revision=payload.get("expected_card_revision"),
        )

    @api(method="POST", alias="issuer_managed_lifecycle_apply", route="operations", csrf=True,
         user_types=["registered", "privileged"])
    async def issuer_managed_lifecycle_apply(self, data: Optional[Dict[str, Any]] = None,
            request: Any = None, user_id: Optional[str] = None, fingerprint: Optional[str] = None,
            **kwargs: Any) -> Dict[str, Any]:
        # SDK setdefault metadata is separate from the strict DTO. Even a
        # forged data.user_id/fingerprint that becomes these kwargs is ignored.
        # A nested HTTP DTO retaining such fields is rejected by the parser.
        del user_id, fingerprint
        actor = _protected_lifecycle_actor(self)
        if not actor:
            return {"ok": False, "error": "issuer_lifecycle_requires_platform_human", "status": 403}
        from connection_hub.delegated_credentials.cards.lifecycle import LifecycleRefused, LifecycleRequest
        payload = _payload(data, **kwargs)
        try:
            payload = LifecycleRequest.from_mapping(payload).to_dict()
        except LifecycleRefused as exc:
            return {"ok": False, "error": exc.reason, "status": 400}
        service = await _automation_access_service(self, request)
        # Registry was constructed from trusted, request-frozen configuration.
        service.bind_issuer_registry(service._issuers, actor_subject=actor)
        return await service.issuer_managed_lifecycle_apply(payload)

    @api(method="POST", alias="issuer_managed_lifecycle_read", route="operations", csrf=True,
         user_types=["registered", "privileged"])
    async def issuer_managed_lifecycle_read(self, data: Optional[Dict[str, Any]] = None,
            request: Any = None, user_id: Optional[str] = None, fingerprint: Optional[str] = None,
            **kwargs: Any) -> Dict[str, Any]:
        del user_id, fingerprint  # SDK metadata is never identity authority
        actor, classification, tenant, project = _protected_lifecycle_read_context(self)
        if not actor:
            return {"ok": False, "error": "issuer_read_requires_platform_human_scope", "status": 403}
        from connection_hub.delegated_credentials.issuer_read import IssuerReadQuery, IssuerReadRefused
        try:
            payload = IssuerReadQuery.from_mapping(_payload(data, **kwargs)).to_dict()
        except IssuerReadRefused as exc:
            return {"ok": False, "error": exc.reason, "status": 400}
        service = await _automation_access_service(self, request)
        service.bind_issuer_read_registry(service._issuer_reads, actor_subject=actor,
            actor_classification=classification, tenant=tenant, project=project)
        return await service.issuer_managed_lifecycle_read(payload)

    @api(method="POST", alias="issuer_managed_card_snapshots", route="operations", csrf=True,
         user_types=["registered", "privileged"])
    async def issuer_managed_card_snapshots(self, data: Optional[Dict[str, Any]] = None,
            request: Any = None, user_id: Optional[str] = None, fingerprint: Optional[str] = None,
            **kwargs: Any) -> Dict[str, Any]:
        del user_id, fingerprint  # SDK metadata cannot supply the protected actor
        host = _protected_lifecycle_read_context(self)
        if not host[0]:
            return {"ok": False, "error": "issuer_snapshot_requires_platform_human_scope", "status": 403}
        from connection_hub.delegated_credentials.issuer_read import IssuerReadQuery, IssuerReadRefused
        try:
            # Reuse coordinates only, never identity-read decisions or seals.
            payload = IssuerReadQuery.from_mapping(_payload(data, **kwargs)).to_dict()
        except IssuerReadRefused:
            return {"ok": False, "error": "issuer_snapshot_query_invalid", "status": 400}
        from connection_hub.delegated_credentials.issuer_snapshot_host import issuer_snapshot_orchestration_is_bound
        if not issuer_snapshot_orchestration_is_bound():
            return {"ok": False, "error": "issuer_snapshot_requires_internal_orchestration", "status": 403}
        service = await _automation_access_service(self, request)
        if not issuer_snapshot_orchestration_is_bound():
            return {"ok": False, "error": "issuer_snapshot_requires_internal_orchestration", "status": 403}
        if _protected_lifecycle_read_context(self) != host:
            return {"ok": False, "error": "issuer_snapshot_context_changed", "status": 409, "retryable": True}
        registry = getattr(service, "_issuer_snapshots", None)
        if registry is None:
            return {"ok": False, "error": "issuer_snapshot_host_unavailable", "status": 503, "retryable": True}
        actor, classification, tenant, project = host
        service.bind_issuer_snapshot_registry(registry, actor_subject=actor,
            actor_classification=classification, tenant=tenant, project=project)
        result = await service.issuer_managed_card_snapshots(payload)
        # An inherited task must not deliver personal data after its caller
        # has exited, nor to a changed request identity/scope after peer awaits.
        if not issuer_snapshot_orchestration_is_bound():
            return {"ok": False, "error": "issuer_snapshot_requires_internal_orchestration", "status": 403}
        if _protected_lifecycle_read_context(self) != host:
            return {"ok": False, "error": "issuer_snapshot_context_changed", "status": 409, "retryable": True}
        return result

    @api(method="POST", alias="issuer_managed_card_update", route="operations", csrf=True,
         user_types=["registered", "privileged"])
    async def issuer_managed_card_update(self, data: Optional[Dict[str, Any]] = None,
            request: Any = None, user_id: Optional[str] = None, fingerprint: Optional[str] = None,
            **kwargs: Any) -> Dict[str, Any]:
        del user_id, fingerprint
        host = _protected_lifecycle_read_context(self)
        if not host[0]:
            return {"ok": False, "error": "issuer_update_requires_platform_human_scope", "status": 403}
        from connection_hub.delegated_credentials.issuer_update import IssuerUpdateQuery, IssuerUpdateRefused
        from connection_hub.delegated_credentials.issuer_update_host import issuer_update_orchestration_is_bound
        try:
            payload = IssuerUpdateQuery.from_mapping(_payload(data, **kwargs)).to_dict()
        except IssuerUpdateRefused:
            return {"ok": False, "error": "issuer_update_query_invalid", "status": 400}

        def host_is_current():
            return issuer_update_orchestration_is_bound() and _protected_lifecycle_read_context(self) == host

        if not issuer_update_orchestration_is_bound():
            return {"ok": False, "error": "issuer_update_requires_internal_orchestration", "status": 403}
        service = await _automation_access_service(self, request)
        if not host_is_current():
            return {"ok": False, "error": "issuer_update_context_changed", "status": 409, "retryable": True}
        bind = getattr(service, "bind_issuer_update_host", None)
        apply = getattr(service, "issuer_managed_card_update", None)
        if not callable(bind) or not callable(apply):
            return {"ok": False, "error": "issuer_update_host_unavailable", "status": 503, "retryable": True}
        actor, classification, tenant, project = host
        bind(actor_subject=actor, actor_classification=classification, tenant=tenant, project=project,
             host_is_current=host_is_current)
        result = await apply(payload)
        if not host_is_current():
            # Do not erase an already committed write when delivery context
            # changes; withhold the full Card and retain recoverable outcome.
            committed = result.get("state") == "committed"
            safe = {k: v for k, v in result.items() if k not in ("authority", "authority_fingerprint")}
            return {**safe, "ok": False, "status": 202 if committed else 409,
                    "reason": "issuer_update_context_changed", "retryable": True}
        return result

    # ── delegated to KDCube (KDCube -> external provider for user) ──

    @api(method="GET", alias="delegated_to_kdcube_catalog", route="operations", **_api_visibility("delegated_to_kdcube_catalog"))
    async def delegated_to_kdcube_catalog(
        self,
        provider: str = "",
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        del fingerprint, kwargs
        platform_user_id = _platform_user_id(self, user_id=user_id)
        if not platform_user_id:
            LOGGER.warning("[connection-hub.delegated_to_kdcube] catalog rejected anonymous user provider=%s", provider)
            return {"ok": False, "error": "delegated_to_kdcube_requires_authenticated_user"}
        LOGGER.info(
            "[connection-hub.delegated_to_kdcube] catalog request user=%s provider=%s",
            platform_user_id,
            provider or "*",
        )
        catalog = await _delegated_to_kdcube_operations(self, platform_user_id, mailbox_catalog=True).catalog(
            provider_id=provider)
        mailbox = catalog["providers"].get(other_mailbox.PROVIDER)
        if mailbox is not None:
            mailbox.update(dedicated_connection=True, sign_in="form")   # typed in a window of the app itself
        return catalog

    @api(method="POST", alias="mailbox_connect", route="operations", csrf=True, **_api_visibility("mailbox_connect"))
    async def mailbox_connect(self, data: Optional[Dict[str, Any]] = None, request: Any = None,
                              **kwargs: Any) -> Dict[str, Any]:
        owner = _protected_lifecycle_actor(self)
        if not owner:
            return {"ok": False, "error": "delegated_to_kdcube_requires_authenticated_user", "status": 403}
        if (not _other_mailbox_enabled(self)
                or not delegated_to_kdcube_config(getattr(self, "bundle_props", {}) or {}).enabled):
            return {"ok": False, "error": "mailbox_unavailable", "status": 503}
        try:
            account = await _other_mailboxes(self).connect(owner, _payload(data, **kwargs))
        except other_mailbox.MailboxRefused as exc:
            LOGGER.info("[connection-hub.mailbox] connection refused: %s", exc.code)
            return _mailbox_refusal(exc)
        except Exception as exc:  # noqa: BLE001 - a provider or storage error may include the credentials
            LOGGER.warning("[connection-hub.mailbox] connection unavailable: %s", type(exc).__name__)
            return {"ok": False, "error": "mailbox_unavailable", "status": 503}
        return {"ok": True, "account": account.public_dict()}

    @api(
        method="POST",
        alias="delegated_to_kdcube_start_oauth",
        route="operations",
        csrf=True,
        **_api_visibility("delegated_to_kdcube_start_oauth"),
    )
    async def delegated_to_kdcube_start_oauth(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        provider: str = "",
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        del fingerprint
        platform_user_id = _platform_user_id(self, user_id=user_id)
        if not platform_user_id:
            LOGGER.warning("[connection-hub.delegated_to_kdcube] start OAuth rejected anonymous provider=%s", provider)
            return {"ok": False, "error": "delegated_to_kdcube_requires_authenticated_user"}
        payload = _payload(data, **kwargs)
        if provider and "provider_id" not in payload:
            payload["provider_id"] = provider
        try:
            LOGGER.info(
                "[connection-hub.delegated_to_kdcube] start OAuth route user=%s provider=%s connector=%s account=%s claims=%s mode=%s",
                platform_user_id,
                payload.get("provider_id") or "",
                payload.get("connector_app_id") or "",
                payload.get("account_id") or "<new>",
                len(payload.get("claims") or []) if isinstance(payload.get("claims"), list) else 0,
                payload.get("claims_mode") or "add",
            )
            state_store = _delegated_to_kdcube_oauth_state_store(self)
            started = await _delegated_to_kdcube_operations(self, platform_user_id).start_oauth(
                payload,
                user_id=platform_user_id,
                callback_url=_delegated_to_kdcube_oauth_callback_url(self, request),
                state_store=github_setup.ThenSetup(state_store) if payload.get("then_setup") is True else state_store,
                state_secret=await _account_connect_state_secret(self),
            )
            return await github_setup.which_account(
                started, payload, config=delegated_to_kdcube_config(getattr(self, "bundle_props", {}) or {}),
                store=_delegated_to_kdcube_store(self, platform_user_id),
            )
        except OneTimeStateUnavailable as exc:
            return {"ok": False, "error": exc.code, "message": exc.reason}
        except Exception as exc:
            return {"ok": False, "error": "invalid_delegated_to_kdcube_oauth_request", "message": _safe_failure_message("invalid_delegated_to_kdcube_oauth_request", exc)}

    @api(method="GET", alias="delegated_to_kdcube_oauth_callback", route="public")
    async def delegated_to_kdcube_oauth_callback(
        self,
        request: Any = None,
        code: str = "",
        state: str = "",
        error: str = "",
        **kwargs: Any,
    ):
        del kwargs
        LOGGER.info(
            "[connection-hub.delegated_to_kdcube] OAuth callback route received state=%s code_present=%s error=%s",
            state_digest(state) if state else "",
            bool(code),
            error or "",
        )
        if error:
            LOGGER.warning(
                "[connection-hub.delegated_to_kdcube] OAuth provider returned error state=%s error=%s",
                state_digest(state) if state else "",
                error,
            )
            return _delegated_to_kdcube_html_done(
                title="Connection failed",
                body=f"OAuth provider returned: {error}",
            )
        if not code or not state:
            LOGGER.warning(
                "[connection-hub.delegated_to_kdcube] OAuth callback missing required fields code_present=%s state_present=%s",
                bool(code),
                bool(state),
            )
            return _delegated_to_kdcube_html_done(
                title="Connection failed",
                body="The OAuth callback is missing code or state.",
            )
        verified: dict[str, Any] = {}
        try:
            state_secret = await _account_connect_state_secret(self)
            state_store = _delegated_to_kdcube_oauth_state_store(self)
            # The state names nothing: the callback consumes it (one use) to
            # learn whose store to open, and hands what it consumed to the
            # completion, which must not consume it again.
            verified = await _consumed_account_connect_state(state_store, state, state_secret)
            preview = verified
            platform_user_id = str(verified.get("user_id") or "").strip()
            LOGGER.info(
                "[connection-hub.delegated_to_kdcube] OAuth callback state preview user=%s provider=%s connector=%s claims=%s state=%s",
                platform_user_id,
                preview.get("provider_id") or "",
                preview.get("connector_app_id") or "",
                len(preview.get("claims") or []) if isinstance(preview.get("claims"), list) else 0,
                state_digest(state),
            )

            async def _client_secret_resolver(*, provider_id: str, connector_app_id: str, connector_app: Any) -> str:
                return await _delegated_to_kdcube_client_secret(
                    self,
                    provider_id=provider_id,
                    connector_app_id=connector_app_id,
                    connector_app=connector_app,
                )

            result = await _delegated_to_kdcube_operations(self, platform_user_id).complete_oauth(
                code=code,
                state=state,
                callback_url=_delegated_to_kdcube_oauth_callback_url(self, request, returned=True),
                state_store=state_store,
                state_secret=state_secret,
                client_secret_resolver=_client_secret_resolver,
                signed_in_user_id=_returning_person(self, request),
                consumed_state=verified,
                refresh_lock=_delegated_to_kdcube_refresh_lock(self),
            )
            account = result.get("account") or {}
            LOGGER.info(
                "[connection-hub.delegated_to_kdcube] OAuth callback complete user=%s provider=%s connector=%s account=%s claims=%s",
                platform_user_id,
                result.get("provider_id") or "",
                result.get("connector_app_id") or "",
                account.get("account_id") or "",
                len(account.get("claims") or []) if isinstance(account.get("claims"), list) else 0,
            )
            label = account.get("display_name") or account.get("email") or account.get("workspace") or account.get("account_id") or "account"
            origin = _request_origin(request)
            return_link = _same_origin_return_link(
                origin=origin,
                candidate=str(result.get("return_hint") or ""),
            )
            left_out = [str(item) for item in result.get("left_out") or ()]
            # what wasn't allowed is read first; then the person decides themselves
            go_on = "" if left_out else await _github_setup(self, platform_user_id).next_page(
                verified, str(account.get("account_id") or ""))
            return _delegated_to_kdcube_html_done(
                title="Connected, but not everything was allowed" if left_out else "Connection complete",
                body=(f"Connected {label}, without: {', '.join(left_out)}. To add it, start the connection once more and "
                      f"allow it at {result.get('provider_label')}." if left_out
                      else f"Connected {label}. One more step follows here." if go_on
                      else f"Connected {label}. You can close this tab and return to KDCube."),
                stays_open=bool(left_out),
                link=go_on or return_link or origin,
                go_on=go_on,
                notify={
                    "type": "delegated_to_kdcube.account.connected",
                    "account_id": str(account.get("account_id") or ""),
                    "provider_id": str(account.get("provider_id") or ""),
                },
            )
        except ConnectReturnRefused as exc:
            return _connect_return_refused(exc, request=request, state=state)
        except NothingGranted as exc:
            return _delegated_to_kdcube_html_done(
                title="Nothing was connected",
                body=(f"Not allowed at {exc.provider_label}: {', '.join(exc.left_out)}. To connect the account, start "
                      "again and allow it there."),
                link=_request_origin(request),
            )
        except OneTimeStateUnavailable as exc:
            return _delegated_to_kdcube_html_done(
                title="Connection failed",
                body=f"{exc.reason} Reason code: {exc.code}.",
                link=_request_origin(request),
            )
        except Exception as exc:
            # A verified state that expired while the exchange ran is the same
            # outcome as an expired one: the person starts again.
            if verified and int(verified.get("exp") or 0) < int(time.time()):
                unavailable = _account_connect_attempt_unavailable(state, why="expired_during_exchange")
                return _delegated_to_kdcube_html_done(
                    title="Connection failed",
                    body=f"{unavailable.reason} Reason code: {unavailable.code}.",
                    link=_request_origin(request),
                )
            # Never render or log exception text or a traceback here: it can
            # name internals (a storage mismatch, a provider client error).
            incident = _incident_id()
            LOGGER.warning(
                "[connection-hub.delegated_to_kdcube] OAuth callback failed code=%s incident=%s error=%s",
                ACCOUNT_CONNECT_FAILED,
                incident,
                type(exc).__name__,
            )
            return _delegated_to_kdcube_html_done(
                title="Connection failed",
                body=f"{_ACCOUNT_CONNECT_FAILED_REASON} Reason code: {ACCOUNT_CONNECT_FAILED} (incident {incident}).",
                link=_request_origin(request),
            )

    @api(method="GET", alias="delegated_to_kdcube_setup_return", route="public")
    async def delegated_to_kdcube_setup_return(self, request: Any = None, **kwargs: Any):
        """Where a provider sends the person back after they opened something to its app. Anybody can call this address with
        anything, so nothing that comes with it is read, kept or logged: the page only tells the open pages to look again."""
        del kwargs
        return _delegated_to_kdcube_html_done(
            title="Done",
            body="You can close this tab and go back to where you were.",
            link=_request_origin(request),
            notify={"type": "delegated_to_kdcube.reach.changed"},
        )

    @api(
        method="POST",
        alias="delegated_to_kdcube_reach",
        route="operations",
        csrf=True,
        **_api_visibility("delegated_to_kdcube_reach"),
    )
    async def delegated_to_kdcube_reach(
        self,
        data: Optional[Dict[str, Any]] = None,
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        request: Any = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        del fingerprint, request
        platform_user_id = _platform_user_id(self, user_id=user_id)
        if not platform_user_id:
            return {"ok": False, "error": "delegated_to_kdcube_requires_authenticated_user"}
        return await _github_setup(self, platform_user_id).reach(str(_payload(data, **kwargs).get("account_id") or "").strip())

    @api(
        method="POST",
        alias="delegated_to_kdcube_create_repository",
        route="operations",
        csrf=True,
        **_api_visibility("delegated_to_kdcube_create_repository"),
    )
    async def delegated_to_kdcube_create_repository(
        self,
        data: Optional[Dict[str, Any]] = None,
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        request: Any = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        del fingerprint, request
        platform_user_id = _platform_user_id(self, user_id=user_id)
        if not platform_user_id:
            return {"ok": False, "error": "delegated_to_kdcube_requires_authenticated_user"}
        payload = _payload(data, **kwargs)
        return await _github_setup(self, platform_user_id).create(
            str(payload.get("account_id") or "").strip(), str(payload.get("name") or "").strip(),
        )

    @api(
        method="POST",
        alias="delegated_to_kdcube_connect_credential",
        route="operations",
        csrf=True,
        **_api_visibility("delegated_to_kdcube_connect_credential"),
    )
    async def delegated_to_kdcube_connect_credential(
        self,
        data: Optional[Dict[str, Any]] = None,
        provider: str = "",
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        del fingerprint
        platform_user_id = _platform_user_id(self, user_id=user_id)
        if not platform_user_id:
            LOGGER.warning("[connection-hub.delegated_to_kdcube] connect credential rejected anonymous provider=%s", provider)
            return {"ok": False, "error": "delegated_to_kdcube_requires_authenticated_user"}
        payload = _payload(data, **kwargs)
        if provider and "provider_id" not in payload:
            payload["provider_id"] = provider
        if payload.get("provider_id") == other_mailbox.PROVIDER:
            return {"ok": False, "error": "mailbox_use_connect", "status": 409}
        try:
            LOGGER.info(
                "[connection-hub.delegated_to_kdcube] connect credential route user=%s provider=%s connector=%s claims=%s",
                platform_user_id,
                payload.get("provider_id") or "",
                payload.get("connector_app_id") or "",
                len(payload.get("claims") or []) if isinstance(payload.get("claims"), list) else 0,
            )
            operations = _delegated_to_kdcube_operations(self, platform_user_id)
            if operations.config.enabled:
                await _other_mailboxes(self).check(
                    platform_user_id, operations.config.provider(payload.get("provider_id")), payload)
            return await operations.connect_credential(payload)
        except other_mailbox.MailboxRefused as exc:
            LOGGER.info("[connection-hub.delegated_to_kdcube] connect credential refused: %s", exc.code)
            return {**_mailbox_refusal(exc),
                    "message": _PASSWORD_CHECK_ANSWERS.get(exc.code, "It could not be connected. Try again.")}
        except ValueError as exc:
            LOGGER.warning("[connection-hub.delegated_to_kdcube] connect credential failed: %s", _kind_and_place(exc))
            # every plain ValueError on this way is a sentence of our own; a reader's error is one by its kind only
            return {"ok": False, "error": "invalid_delegated_to_kdcube_request",
                    "message": str(exc) if type(exc) is ValueError else _ACCOUNT_CONNECT_FAILED_REASON}
        except Exception as exc:  # noqa: BLE001 - the platform would log its text and trace, and answer with the text
            LOGGER.error("[connection-hub.delegated_to_kdcube] connect credential failed: %s", _kind_and_place(exc))
            return {"ok": False, "error": ACCOUNT_CONNECT_FAILED, "status": 503, "retryable": True,
                    "message": _ACCOUNT_CONNECT_FAILED_REASON}

    @api(
        method="POST",
        alias="delegated_to_kdcube_disconnect",
        route="operations",
        csrf=True,
        **_api_visibility("delegated_to_kdcube_disconnect"),
    )
    async def delegated_to_kdcube_disconnect(
        self,
        data: Optional[Dict[str, Any]] = None,
        account_id: str = "",
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        request: Any = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        del fingerprint
        platform_user_id = _platform_user_id(self, user_id=user_id)
        if not platform_user_id:
            LOGGER.warning("[connection-hub.delegated_to_kdcube] disconnect rejected anonymous account=%s", account_id)
            return {"ok": False, "error": "delegated_to_kdcube_requires_authenticated_user"}
        payload = _payload(data, **kwargs)
        # A page that only looks names the account here and nowhere else: a version that doesn't know the word then removes nothing.
        look = payload.get("look")
        resolved_account_id = str((look if isinstance(look, str) else "") or account_id or payload.get("account_id") or "").strip()
        if not resolved_account_id:
            return {"ok": False, "error": "account_id_required"}
        LOGGER.info(
            "[connection-hub.delegated_to_kdcube] disconnect route user=%s account=%s",
            platform_user_id,
            resolved_account_id,
        )
        # Refuse before disconnect when pruning cannot be verified. Account ids
        # are deterministic: a surviving binding would revive on reconnect.
        refusal = {
            "ok": False,
            "removed": False,
            "account_id": resolved_account_id,
            "error": "account_binding_not_pruned",
            "status": 409,
            "retryable": True,
        }
        try:
            operations = _delegated_to_kdcube_operations(self, platform_user_id)
            account = await operations.store.get_account(resolved_account_id)
        except Exception:
            LOGGER.warning(
                "[connection-hub.delegated_to_kdcube] disconnect refused: account unreadable "
                "account=%s", resolved_account_id, exc_info=True,
            )
            return {**refusal, "reason": "account_unreadable"}
        if account is None:
            # Preserve the not-removed outcome without issuing a destructive
            # call against an account that might appear after this read.
            return {"ok": False, "removed": False, "account_id": resolved_account_id}
        provider_id = getattr(account, "provider_id", None)
        if not isinstance(provider_id, str) or not provider_id.strip():
            return {**refusal, "reason": "account_provider_unavailable"}
        provider_id = provider_id.strip()
        # The list the person looked at before they pressed: with its mark the account leaves their bound connections too.
        confirmed = {"uses": payload["uses"]} if isinstance(payload.get("uses"), str) else {}
        if look:   # whatever stands there, with a look nothing is removed
            try:
                access = await _automation_access_service(self, request)
                links = await _links_of_account(self, platform_user_id, provider_id, resolved_account_id)
                return {"ok": True, "look": True, "account_id": resolved_account_id, **await access.account_uses(
                    grantor_subject=platform_user_id, provider_id=provider_id, account_id=resolved_account_id, links=links)}
            except Exception as exc:  # noqa: BLE001 - its kind only
                LOGGER.warning("[connection-hub.delegated_to_kdcube] what uses the account can't be read account=%s: %s",
                               resolved_account_id, type(exc).__name__)
                return {**refusal, "reason": "account_transaction_unavailable", "status": 503}

        async def _remove() -> Dict[str, Any]:
            # The account goes first and its links to projects after it: a person whose Remove is refused or fails loses
            # nothing. When it can't be said whether it went, they end too: then no project uses what may be gone.
            result = await _take_account()
            if result.get("removed") is True or result.get("error") == "card_transaction_pending":
                if not await _end_links_of_account(self, platform_user_id, provider_id, resolved_account_id):
                    result = {**result, "links_left": True}
            return result

        async def _take_account() -> Dict[str, Any]:
            try:
                access = await _automation_access_service(self, request)
                if links := await _links_of_account(self, platform_user_id, provider_id, resolved_account_id):
                    confirmed["links"] = links
                kept = await access.account_disconnect_refusal(
                    grantor_subject=platform_user_id, provider_id=provider_id, account_id=resolved_account_id, **confirmed)
            except Exception as exc:  # noqa: BLE001 - its kind only
                LOGGER.warning("[connection-hub.delegated_to_kdcube] disconnect refused: what keeps the account can't be read "
                               "account=%s: %s", resolved_account_id, type(exc).__name__)
                return {**refusal, "reason": "account_transaction_unavailable", "status": 503}
            if kept is not None:
                return {**kept, "account_id": resolved_account_id}
            # With Card transactions on, the bindings and the account go
            # under ONE durable decision (a Card group, or the effects-only input
            # when no Card binds the account); None keeps this ordered path, only
            # while transactions are off.
            try:
                in_transaction = getattr(access, "disconnect_account_in_transaction", None)
                transactional = (await in_transaction(grantor_subject=platform_user_id, provider_id=provider_id,
                                                      account_id=resolved_account_id, **confirmed)
                                 if callable(in_transaction) else None)
            except Exception:
                LOGGER.warning(
                    "[connection-hub.delegated_to_kdcube] disconnect refused: account transaction unavailable "
                    "account=%s provider=%s", resolved_account_id, provider_id, exc_info=True,
                )
                return {**refusal, "reason": "account_transaction_unavailable", "status": 503}
            if transactional is not None:
                return {**transactional, "account_id": resolved_account_id}
            try:
                pruned = await access.prune_account_from_grants(
                    grantor_subject=platform_user_id,
                    provider_id=provider_id,
                    account_id=resolved_account_id,
                )
            except Exception:
                LOGGER.warning(
                    "[connection-hub.delegated_to_kdcube] disconnect refused: binding pruning unavailable "
                    "account=%s provider=%s", resolved_account_id, provider_id, exc_info=True,
                )
                return {**refusal, "reason": "binding_pruning_unavailable"}
            # Require the complete package contract; an older response without ok
            # or not_pruned cannot certify that all bindings were removed.
            if not isinstance(pruned, Mapping):
                return {**refusal, "reason": "binding_pruning_response_invalid"}
            count = pruned.get("pruned")
            grants = pruned.get("grants")
            if (pruned.get("ok") is not True or pruned.get("not_pruned") != []
                    or type(count) is not int or count < 0
                    or not isinstance(grants, list)
                    or any(not isinstance(grant, str) or not grant.strip() for grant in grants)
                    or count != len(grants) or len(set(grants)) != len(grants)):
                return {**refusal, "reason": "binding_pruning_incomplete"}
            # Ordering hardening only: the generalized participant protocol must
            # still fence new bindings and account changes across this boundary.
            result = await operations.disconnect(account_id=resolved_account_id)
            if result.get("removed") and count:
                result["bindings_cleared"] = count
                result["bindings_cleared_grants"] = grants
            return result

        if not operations.ends_access(account):
            from connection_hub.delegated_to_kdcube.store import AccountLockUnavailable

            try:
                return await _remove()
            except AccountLockUnavailable:
                return operations.disconnect_not_now()

        async def _client_secret_resolver(*, provider_id: str, connector_app_id: str, connector_app: Any) -> str:
            return await _delegated_to_kdcube_client_secret(
                self,
                provider_id=provider_id,
                connector_app_id=connector_app_id,
                connector_app=connector_app,
            )

        return await operations.disconnect_ending_access(
            account,
            remove=_remove,
            client_secret_resolver=_client_secret_resolver,
            refresh_lock=_delegated_to_kdcube_refresh_lock(self),
        )

    @api(method="POST", alias="delegated_to_kdcube_resolve", route="operations", **_api_visibility("delegated_to_kdcube_resolve"))
    async def delegated_to_kdcube_resolve(
        self,
        data: Optional[Dict[str, Any]] = None,
        provider: str = "",
        claim: str = "",
        connector_app_id: str = "",
        account_id: str = "",
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        del fingerprint
        platform_user_id = _platform_user_id(self, user_id=user_id)
        if not platform_user_id:
            LOGGER.warning("[connection-hub.delegated_to_kdcube] resolve rejected anonymous provider=%s claim=%s", provider, claim)
            return {"ok": False, "error": "delegated_to_kdcube_requires_authenticated_user"}
        payload = _payload(data, **kwargs)
        LOGGER.info(
            "[connection-hub.delegated_to_kdcube] resolve route user=%s provider=%s connector=%s claim=%s account=%s",
            platform_user_id,
            str(provider or payload.get("provider_id") or "").strip(),
            str(connector_app_id or payload.get("connector_app_id") or "").strip(),
            str(claim or payload.get("claim") or "").strip(),
            str(account_id or payload.get("account_id") or "").strip(),
        )
        return await _delegated_to_kdcube_operations(self, platform_user_id).resolve(
            provider_id=str(provider or payload.get("provider_id") or "").strip(),
            connector_app_id=str(connector_app_id or payload.get("connector_app_id") or "").strip(),
            claim=str(claim or payload.get("claim") or "").strip(),
            account_id=str(account_id or payload.get("account_id") or "").strip(),
        )

    # ── thin widget helper ops (Settings UI) ─────────────────────────────────

    @api(method="GET", alias="connections_catalog", route="operations", **_api_visibility("connections_catalog"))
    async def connections_catalog(
        self,
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        del kwargs
        return await connections_settings.catalog(self, user_id=user_id, fingerprint=fingerprint)

    @api(
        method="POST",
        alias="connections_start_oauth",
        route="operations",
        csrf=True,
        **_api_visibility("connections_start_oauth"),
    )
    async def connections_start_oauth(
        self,
        request: Any = None,
        provider: str = "",
        app_id: str = "",
        scopes: Any = None,
        tiers: Any = None,
        return_hint: str = "",
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        del kwargs

        # `scopes` / `tiers` (optional): per-connect narrowing. `tiers` names the
        # provider's claim tiers (see ConnectionProvider.claim_tiers) and wins by
        # being resolved server-side; `scopes` remains the raw escape hatch.
        # Both accept a list or a space/comma-separated string.
        def _as_list(value: Any) -> Optional[list[str]]:
            if isinstance(value, (list, tuple)):
                return [str(s).strip() for s in value if str(s).strip()]
            if isinstance(value, str) and value.strip():
                return [s.strip() for s in value.replace(",", " ").split() if s.strip()]
            return None

        return await connections_settings.start_oauth(
            self,
            request=request,
            provider=provider,
            app_id=app_id or None,
            scopes=_as_list(scopes),
            tiers=_as_list(tiers),
            return_hint=return_hint,
            user_id=user_id,
            fingerprint=fingerprint,
        )

    @api(
        method="POST",
        alias="connections_disconnect",
        route="operations",
        csrf=True,
        **_api_visibility("connections_disconnect"),
    )
    async def connections_disconnect(
        self,
        provider: str = "",
        account_id: str = "",
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        del kwargs
        return await connections_settings.disconnect(
            self,
            provider=provider,
            account_id=account_id,
            user_id=user_id,
            fingerprint=fingerprint,
        )

    # ── authority registry (descriptor-backed authority/provider metadata) ────

    @api(method="POST", alias="authority_provider_resolve", route="operations", **_api_visibility("authority_provider_resolve"))
    async def authority_provider_resolve(
        self,
        data: Optional[Dict[str, Any]] = None,
        authority_id: str = "",
        provider_id: str = "",
        provider_type: str = "",
        host_bundle_id: str = "",
        host_route: str = "",
        host_operation: str = "",
        **kwargs: Any,
    ) -> Dict[str, Any]:
        payload = _payload(
            data,
            authority_id=authority_id,
            provider_id=provider_id,
            provider_type=provider_type,
            host_bundle_id=host_bundle_id,
            host_route=host_route,
            host_operation=host_operation,
            **kwargs,
        )
        tenant, project = _runtime_tenant_project(self)
        result = await AuthorityRegistryClient(
            self,
            tenant=tenant,
            project=project,
            registry=_authority_registry_config(self),
        ).resolve_provider(
            authority_id=str(payload.get("authority_id") or "").strip(),
            provider_id=str(payload.get("provider_id") or "").strip(),
            provider_type=str(payload.get("provider_type") or "").strip(),
            host_bundle_id=str(payload.get("host_bundle_id") or "").strip(),
            host_route=str(payload.get("host_route") or "").strip(),
            host_operation=str(payload.get("host_operation") or "").strip(),
        )
        if result.get("ok"):
            LOGGER.info(
                "[connection-hub.authority_provider_resolve] authority=%s provider=%s type=%s host=%s/%s",
                result.get("authority_id"),
                result.get("provider_id"),
                result.get("provider_type"),
                str((result.get("provider") or {}).get("host") or {}),
                str(payload.get("host_operation") or "").strip(),
            )
        return result

    @api(method="POST", alias="authority_provider_entrypoint_resolve", route="public", **_api_visibility("authority_provider_entrypoint_resolve"))
    async def authority_provider_entrypoint_resolve(
        self,
        request: Any = None,
        data: Optional[Dict[str, Any]] = None,
        authority_id: str = "",
        provider_id: str = "",
        provider_type: str = "",
        entrypoint: str = "login",
        **kwargs: Any,
    ) -> Dict[str, Any]:
        payload = _payload(
            data,
            authority_id=authority_id,
            provider_id=provider_id,
            provider_type=provider_type,
            entrypoint=entrypoint,
            **kwargs,
        )
        entrypoint_name = str(payload.get("entrypoint") or "login").strip() or "login"
        tenant, project = _runtime_tenant_project(self)
        result = await AuthorityRegistryClient(
            self,
            tenant=tenant,
            project=project,
            registry=_authority_registry_config(self),
        ).resolve_provider_entrypoint(
            authority_id=str(payload.get("authority_id") or "").strip(),
            provider_id=str(payload.get("provider_id") or "").strip(),
            provider_type=str(payload.get("provider_type") or "").strip(),
            entrypoint=entrypoint_name,
            request=request,
        )
        return result

    # ── connection edges (external identity -> delegated platform principal) ─

    @api(method="GET", alias="connection_edges_list", route="operations", **_api_visibility("connection_edges_list"))
    async def connection_edges_list(
        self,
        platform_user_id: str = "",
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        del kwargs
        current_user = _platform_user_id(self, user_id=user_id)
        if not current_user or current_user == "anonymous":
            return {"ok": False, "error": "connection_edges_require_authenticated_user"}
        requested_user = str(platform_user_id or current_user).strip()
        if not requested_user or requested_user == "anonymous":
            return {"ok": False, "error": "connection_edges_require_authenticated_user"}
        if requested_user != current_user:
            return {"ok": False, "error": "connection_edges_cross_user_access_denied"}
        return {
            "ok": True,
            "platform_user_id": requested_user,
            "edges": _edge_store(self).list_edges(target_user_id=requested_user),
        }

    @api(
        method="POST",
        alias="connection_edge_remove",
        route="operations",
        csrf=True,
        **_api_visibility("connection_edge_remove"),
    )
    async def connection_edge_remove(
        self,
        data: Optional[Dict[str, Any]] = None,
        provider: str = "",
        authority_id: str = "",
        provider_subject: str = "",
        subject: str = "",
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        payload = _payload(
            data,
            provider=provider,
            authority_id=authority_id,
            provider_subject=provider_subject or subject,
            **kwargs,
        )
        current_user = _platform_user_id(self, user_id=user_id)
        if not current_user or current_user == "anonymous":
            return {"ok": False, "error": "connection_edge_requires_authenticated_user"}
        try:
            async with _edge_mutation(self):
                store = _edge_store(self)
                source_authority = str(payload.get("authority_id") or "")
                source_provider = str(payload.get("provider") or "")
                source_subject = str(payload.get("provider_subject") or payload.get("subject") or "")
                matching_edges = store.list_edges(
                    target_user_id=current_user,
                    source_authority_id=source_authority,
                    source_provider=source_provider,
                    source_subject=source_subject,
                )
                # A cache miss waits on this same lock before consulting the
                # durable store, so no worker can republish the old edge here.
                await _remove_connection_edge_projection(self, matching_edges)
                result = store.remove_edge(
                    from_authority_id=source_authority,
                    from_provider=source_provider,
                    from_subject=source_subject,
                    target_user_id=current_user,
                )
        except ConnectionEdgeRuntimeCacheError as exc:
            return _edge_coordination_unavailable(exc)
        except ValueError as exc:
            return {"ok": False, "error": "invalid_connection_edge", "message": str(exc)}
        return result

    @api(
        method="POST",
        alias="connection_edge_challenge_create",
        route="operations",
        csrf=True,
        **_api_visibility("connection_edge_challenge_create"),
    )
    async def connection_edge_challenge_create(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        provider: str = "telegram",
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        payload = _payload(data, provider=provider, **kwargs)
        current_user = _platform_user_id(self, user_id=user_id)
        if not current_user or current_user == "anonymous":
            comm = getattr(self, "comm", None)
            LOGGER.info(
                "[connection-hub.identity] challenge_create rejected: authenticated platform user required comm_user_type=%s user_id_arg_present=%s",
                getattr(comm, "user_type", None),
                bool(str(user_id or "").strip()),
            )
            return {"ok": False, "error": "connection_edge_challenge_requires_authenticated_user"}
        provider_value = str(payload.get("provider") or "telegram").strip()
        if provider_value != "telegram":
            return {"ok": False, "error": "connection_edge_challenge_provider_not_supported", "provider": provider_value}
        cfg = _telegram_link_flow_config(self)
        ttl_seconds = int(cfg.get("challenge_ttl_seconds") or 600)
        try:
            async with _edge_mutation(self):
                challenge = _edge_store(self).create_edge_challenge(
                    provider=provider_value,
                    target_user_id=current_user,
                    created_by=current_user,
                    ttl_seconds=ttl_seconds,
                    metadata={"source": "connection_hub.widget"},
                )
        except ConnectionEdgeRuntimeCacheError as exc:
            return _edge_coordination_unavailable(exc)
        except ValueError as exc:
            return {"ok": False, "error": "invalid_connection_edge_challenge", "message": str(exc)}
        return {
            "ok": True,
            "challenge": challenge,
            "message": (
                "Challenge created. Open the provider-specific host surface to "
                "prove the external identity. The platform user stays server-side "
                "on this challenge."
            ),
        }

    @api(
        method="POST",
        alias="connection_edge_challenge_claim",
        route="operations",
        csrf=True,
        **_api_visibility("connection_edge_challenge_claim"),
    )
    async def connection_edge_challenge_claim(
        self,
        data: Optional[Dict[str, Any]] = None,
        challenge_id: str = "",
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        payload = _payload(data, challenge_id=challenge_id, **kwargs)
        confirmed = bool(payload.get("confirmed") or payload.get("confirm"))
        if not confirmed:
            return {
                "ok": False,
                "error": "connection_edge_challenge_confirmation_required",
                "message": "Confirm this connection before claiming the challenge.",
            }
        current_user = _platform_user_id(self, user_id=user_id)
        if not current_user or current_user == "anonymous":
            comm = getattr(self, "comm", None)
            LOGGER.info(
                "[connection-hub.identity] challenge_claim rejected: authenticated platform user required challenge_id=%s comm_user_type=%s user_id_arg_present=%s",
                str(payload.get("challenge_id") or ""),
                getattr(comm, "user_type", None),
                bool(str(user_id or "").strip()),
            )
            return {"ok": False, "error": "connection_edge_challenge_claim_requires_authenticated_user"}
        selected_grants = _dedupe(_safe_list(payload.get("grants")))
        grant_options = _platform_delegation_grant_options(self, current_user)
        allowed_grants = {str(item.get("grant") or "").strip() for item in grant_options if str(item.get("grant") or "").strip()}
        invalid_grants = sorted(set(selected_grants) - allowed_grants)
        if invalid_grants:
            return {
                "ok": False,
                "error": "connection_edge_challenge_invalid_grants",
                "message": "Some selected delegation grants are not available to the signed-in KDCube user.",
                "invalid_grants": invalid_grants,
                "delegation_options": grant_options,
            }
        if not selected_grants:
            return {
                "ok": False,
                "error": "connection_edge_challenge_requires_delegation_grants",
                "message": "Select at least one delegated capability for this connection.",
                "delegation_options": grant_options,
            }
        try:
            async with _edge_mutation(self):
                result = _edge_store(self).claim_provider_challenge(
                    challenge_id=str(payload.get("challenge_id") or ""),
                    target_user_id=current_user,
                    claimed_by=current_user,
                    grants=selected_grants,
                )
                if result.get("ok"):
                    edge = result.get("edge") if isinstance(result.get("edge"), Mapping) else {}
                    await _project_connection_edge(self, edge)
        except ConnectionEdgeRuntimeCacheError as exc:
            return _edge_coordination_unavailable(exc)
        except ValueError as exc:
            return {"ok": False, "error": "invalid_connection_edge_challenge_claim", "message": str(exc)}
        if not result.get("ok"):
            return result
        edge = result.get("edge") if isinstance(result.get("edge"), Mapping) else {}
        principal = resolve_principal_roles(
            platform_user_id=_edge_platform_user_id(edge) or current_user,
            identity_config=_identity_config(self),
        )
        challenge = result.get("challenge") if isinstance(result.get("challenge"), Mapping) else {}
        live_event = _challenge_live_event(challenge)
        LOGGER.info(
            "[connection-hub.identity] challenge_claim linked challenge_id=%s provider=%s provider_subject=%s platform_user_id=%s live_event_session=%s",
            challenge.get("challenge_id"),
            _edge_provider(edge, challenge),
            _edge_subject(edge, challenge),
            _edge_platform_user_id(edge) or current_user,
            live_event.get("session_id") or "",
        )
        await _emit_connection_edge_changed(
            self,
            challenge=challenge,
            edge=edge,
            action="linked",
        )
        return {
            "ok": True,
            "challenge": result.get("challenge"),
            "edge": edge,
            "principal": principal,
            "delegation_options": grant_options,
            "message": "Telegram identity proof connected to the authenticated platform user.",
        }

    @api(method="POST", alias="connection_edge_challenge_status", route="operations", **_api_visibility("connection_edge_challenge_status"))
    async def connection_edge_challenge_status(
        self,
        data: Optional[Dict[str, Any]] = None,
        challenge_id: str = "",
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        payload = _payload(data, challenge_id=challenge_id, **kwargs)
        current_user = _platform_user_id(self, user_id=user_id)
        if not current_user or current_user == "anonymous":
            return {"ok": False, "error": "connection_edge_challenge_requires_authenticated_user"}
        challenge = _edge_store(self).get_edge_challenge(challenge_id=str(payload.get("challenge_id") or ""))
        if not challenge:
            return {"ok": False, "error": "connection_edge_challenge_not_found"}
        challenge_user = str(challenge.get("target_user_id") or "").strip()
        if challenge_user and challenge_user != current_user:
            return {"ok": False, "error": "connection_edge_challenge_cross_user_access_denied"}
        response: Dict[str, Any] = {
            "ok": True,
            "challenge": challenge,
            "platform_user_id": current_user,
            "delegation_options": _platform_delegation_grant_options(self, current_user),
            "claimable_by_current_user": (
                not challenge_user
                and str(challenge.get("status") or "") == "pending_target_claim"
            ),
        }
        provider_subject = str(challenge.get("provider_subject") or "").strip()
        if provider_subject:
            challenge_metadata = (
                challenge.get("metadata")
                if isinstance(challenge.get("metadata"), Mapping)
                else {}
            )
            edge = _edge_store(self).resolve_edge(
                from_authority_id=str(challenge_metadata.get("authority_id") or ""),
                from_provider=str(challenge.get("provider") or ""),
                from_subject=provider_subject,
            )
            if edge:
                response["edge"] = edge
        return response

    @api(method="POST", alias="federated_data_bus_claim", route="public")
    async def federated_data_bus_claim(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        payload = _payload(data, **kwargs)
        auth = _authenticated_platform_request_context(self)
        if not auth:
            auth = await _authenticate_request_context(
                self,
                request=request,
                payload=payload,
                trace_scope="connection_hub_federated_data_bus_claim",
            )
        if not auth.get("ok") or not auth.get("authenticated"):
            LOGGER.warning(
                "[connection-hub.data_bus] claim rejected provider=%s authority_id=%s authenticator=%s error=%s",
                auth.get("provider") or "",
                auth.get("authority_id") or "",
                auth.get("selected_authenticator") or "",
                auth.get("error") or "not_authenticated",
            )
            return {
                "ok": False,
                "error": auth.get("error") or "request_not_authenticated",
                "message": auth.get("message") or "Connection Hub could not authenticate this request.",
            }

        tenant, project = _runtime_tenant_project(self)
        authority = auth.get("identity_authority") if isinstance(auth.get("identity_authority"), Mapping) else {}
        roles = list(authority.get("platform_roles") or [])
        permissions = list(authority.get("platform_permissions") or [])
        actor_user_id = str(auth.get("actor_user_id") or "").strip()
        platform_user_id = str(authority.get("platform_user_id") or auth.get("platform_user_id") or "").strip()
        runtime_user_type = "registered" if platform_user_id else "external"
        provider = str(auth.get("provider") or "").strip()
        provider_subject = str(auth.get("provider_subject") or "").strip()
        if not actor_user_id or not provider or not provider_subject:
            return {
                "ok": False,
                "error": "authenticated_request_missing_identity",
                "message": "Connection Hub authenticated the request but did not receive a stable subject.",
            }

        grant = await issue_federated_data_bus_token(
            request=request,
            tenant=tenant,
            project=project,
            bundle_id=BUNDLE_ID,
            user_id=actor_user_id,
            user_type=runtime_user_type,
            username=actor_user_id,
            roles=roles,
            permissions=permissions,
            identity_authority=authority,
        )
        LOGGER.info(
            "[connection-hub.data_bus] claim issued provider=%s authority_id=%s authenticator=%s actor_user_id=%s session_id=%s linked=%s",
            provider,
            auth.get("authority_id") or "",
            auth.get("selected_authenticator") or "",
            actor_user_id,
            grant.session.session_id,
            bool(auth.get("linked")),
        )
        # Register this live data-bus session for the user so delegated-access
        # registry mutations (OAuth grants landing out-of-band, revocations)
        # are pushed to the open widget in real time. Never fails the claim.
        try:
            live_subject = platform_user_id or actor_user_id
            if live_subject:
                await (await _automation_access_service(self, request)).register_live_session(
                    live_subject, grant.session.session_id, grant.expires_at
                )
        except Exception:
            LOGGER.exception("[connection-hub.data_bus] live-session registration failed")
        return {
            "ok": True,
            "schema": "kdcube.federated_token_claim.v1",
            "federated_token": grant.token,
            "session_id": grant.session.session_id,
            "expires_at": grant.expires_at,
            "bundle_id": BUNDLE_ID,
        }

    @api(method="POST", alias="telegram_connection_edge_start", route="public")
    async def telegram_connection_edge_start(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        telegram_init_data: str = "",
        **kwargs: Any,
    ) -> Dict[str, Any]:
        payload = _payload(data, telegram_init_data=telegram_init_data, **kwargs)
        cfg = _telegram_link_flow_config(self)
        LOGGER.info(
            "[connection-hub.telegram] link_start requested enabled=%s request_present=%s init_data_payload_present=%s",
            cfg.get("enabled") is not False,
            request is not None,
            bool(str(payload.get("telegram_init_data") or "").strip()),
        )
        if cfg.get("enabled") is False:
            LOGGER.warning("[connection-hub.telegram] link_start rejected: linking disabled")
            return {"ok": False, "error": "telegram_connection_edges_disabled"}
        init_data = str(payload.get("telegram_init_data") or "").strip() or extract_telegram_init_data_from_request(request)
        if not init_data:
            LOGGER.warning("[connection-hub.telegram] link_start rejected: init data missing")
            return {"ok": False, "error": "telegram_init_data_required"}
        hints = _auth_selector_hints_from_request_payload(request, payload)
        authority_id = hints.get("authority_id", "")
        authenticator_id = hints.get("authenticator_id", "")
        verified, selected_authenticator, selected_connection_id, selected_authority_id, auth_error = await _validate_telegram_init_data_any(
            self,
            init_data=init_data,
            authority_id=authority_id,
            authenticator_id=authenticator_id,
            trace_scope="telegram_connection_edge_start",
        )
        resolved_authority_id = selected_authority_id or authority_id
        if verified is None:
            code = "telegram_bot_token_not_configured" if auth_error == "telegram_bot_token_not_configured" else "telegram_init_data_invalid"
            LOGGER.warning("[connection-hub.telegram] link_start rejected: init data invalid error=%s", auth_error)
            return {"ok": False, "error": code, "message": auth_error}
        user = verified.user
        telegram_user_id = str(user.get("id") or "").strip()
        username = str(user.get("username") or "").strip()
        live_event_session_id = str(
            payload.get("live_event_session_id")
            or payload.get("event_session_id")
            or payload.get("data_bus_session_id")
            or ""
        ).strip()
        LOGGER.info(
            "[connection-hub.telegram] link_start verified telegram_user_id=%s username_present=%s live_event_session=%s",
            telegram_user_id,
            bool(username),
            bool(live_event_session_id),
        )
        existing_edge = _edge_store(self).resolve_edge(
            from_authority_id=resolved_authority_id,
            from_provider="telegram",
            from_subject=telegram_user_id,
        )
        if existing_edge:
            principal = resolve_principal_roles(
                platform_user_id=_edge_platform_user_id(existing_edge),
                identity_config=_identity_config(self),
            )
            return {
                "ok": True,
                "provider": "telegram",
                "authority_id": resolved_authority_id,
                "connection_id": selected_connection_id,
                "provider_subject": telegram_user_id,
                "linked": True,
                "edge": existing_edge,
                "principal": principal,
                "message": "This Telegram account is already linked to a KDCube user.",
            }
        display_name = (
            username
            or " ".join(str(user.get(key) or "").strip() for key in ("first_name", "last_name") if str(user.get(key) or "").strip())
            or telegram_user_id
        )
        ttl_seconds = int(cfg.get("challenge_ttl_seconds") or 600)
        try:
            metadata: Dict[str, Any] = {
                "telegram": {
                    "id": telegram_user_id,
                    "username": username,
                    "first_name": str(user.get("first_name") or "").strip(),
                    "last_name": str(user.get("last_name") or "").strip(),
                },
                "source": "telegram_miniapp",
                "selected_authenticator": selected_authenticator,
                "authority_id": resolved_authority_id,
                "connection_id": selected_connection_id,
            }
            if live_event_session_id:
                metadata["live_event"] = {
                    "transport": "socketio.chat_service",
                    "session_id": live_event_session_id,
                    "bundle_id": BUNDLE_ID,
                    "event_type": "connection_hub.edge.changed",
                }
            async with _edge_mutation(self):
                challenge = _edge_store(self).create_provider_claim_challenge(
                    provider="telegram",
                    provider_subject=telegram_user_id,
                    label=display_name,
                    created_by=f"telegram:{telegram_user_id}",
                    ttl_seconds=ttl_seconds,
                    metadata=metadata,
                )
        except ConnectionEdgeRuntimeCacheError as exc:
            return _edge_coordination_unavailable(exc)
        except ValueError as exc:
            LOGGER.warning("[connection-hub.telegram] link_start challenge creation failed error=%s", exc)
            return {"ok": False, "error": "invalid_telegram_connection_edge_start", "message": str(exc)}
        LOGGER.info(
            "[connection-hub.telegram] link_start created provider claim challenge_id=%s telegram_user_id=%s live_event_session=%s authority_id=%s authenticator=%s",
            challenge.get("challenge_id"),
            telegram_user_id,
            live_event_session_id,
            resolved_authority_id,
            selected_authenticator,
        )
        return {
            "ok": True,
            "provider": "telegram",
            "authority_id": resolved_authority_id,
            "connection_id": selected_connection_id,
            "provider_subject": telegram_user_id,
            "challenge": challenge,
            "platform_claim_url": _platform_claim_url(
                self,
                request=request,
                challenge_id=str(challenge.get("challenge_id") or ""),
                request_origin=str(payload.get("request_origin") or ""),
            ),
            "message": "Telegram account verified. Open KDCube to claim this identity as a platform user.",
        }

    @api(method="GET", alias="telegram_connection_edge_status", route="public")
    async def telegram_connection_edge_status(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        telegram_init_data: str = "",
        **kwargs: Any,
    ) -> Dict[str, Any]:
        payload = _payload(data, telegram_init_data=telegram_init_data, **kwargs)
        cfg = _telegram_link_flow_config(self)
        if cfg.get("enabled") is False:
            return {"ok": False, "error": "telegram_connection_edges_disabled"}
        init_data = str(payload.get("telegram_init_data") or "").strip() or extract_telegram_init_data_from_request(request)
        if not init_data:
            return {"ok": False, "error": "telegram_init_data_required"}
        hints = _auth_selector_hints_from_request_payload(request, payload)
        authority_id = hints.get("authority_id", "")
        authenticator_id = hints.get("authenticator_id", "")
        verified, selected_authenticator, selected_connection_id, selected_authority_id, auth_error = await _validate_telegram_init_data_any(
            self,
            init_data=init_data,
            authority_id=authority_id,
            authenticator_id=authenticator_id,
            trace_scope="telegram_connection_edge_status",
        )
        resolved_authority_id = selected_authority_id or authority_id
        if verified is None:
            code = "telegram_bot_token_not_configured" if auth_error == "telegram_bot_token_not_configured" else "telegram_init_data_invalid"
            return {"ok": False, "error": code, "message": auth_error}
        user = verified.user
        telegram_user_id = str(user.get("id") or "").strip()
        edge = _edge_store(self).resolve_edge(
            from_authority_id=resolved_authority_id,
            from_provider="telegram",
            from_subject=telegram_user_id,
        )
        response: Dict[str, Any] = {
            "ok": True,
            "provider": "telegram",
            "authority_id": resolved_authority_id,
            "connection_id": selected_connection_id,
            "provider_subject": telegram_user_id,
            "linked": bool(edge),
            "selected_authenticator": selected_authenticator,
        }
        if edge:
            response["edge"] = edge
            response["principal"] = resolve_principal_roles(
                platform_user_id=_edge_platform_user_id(edge),
                identity_config=_identity_config(self),
            )
        return response

    @api(method="POST", alias="telegram_connection_edge_remove", route="public")
    async def telegram_connection_edge_remove(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        telegram_init_data: str = "",
        **kwargs: Any,
    ) -> Dict[str, Any]:
        payload = _payload(data, telegram_init_data=telegram_init_data, **kwargs)
        cfg = _telegram_link_flow_config(self)
        if cfg.get("enabled") is False:
            return {"ok": False, "error": "telegram_connection_edges_disabled"}
        init_data = str(payload.get("telegram_init_data") or "").strip() or extract_telegram_init_data_from_request(request)
        if not init_data:
            return {"ok": False, "error": "telegram_init_data_required"}
        hints = _auth_selector_hints_from_request_payload(request, payload)
        authority_id = hints.get("authority_id", "")
        authenticator_id = hints.get("authenticator_id", "")
        verified, selected_authenticator, selected_connection_id, selected_authority_id, auth_error = await _validate_telegram_init_data_any(
            self,
            init_data=init_data,
            authority_id=authority_id,
            authenticator_id=authenticator_id,
            trace_scope="telegram_connection_edge_remove",
        )
        resolved_authority_id = selected_authority_id or authority_id
        if verified is None:
            code = "telegram_bot_token_not_configured" if auth_error == "telegram_bot_token_not_configured" else "telegram_init_data_invalid"
            return {"ok": False, "error": code, "message": auth_error}
        user = verified.user
        telegram_user_id = str(user.get("id") or "").strip()
        try:
            async with _edge_mutation(self):
                store = _edge_store(self)
                matching_edges = store.list_edges(
                    source_authority_id=resolved_authority_id,
                    source_provider="telegram",
                    source_subject=telegram_user_id,
                )
                await _remove_connection_edge_projection(self, matching_edges)
                result = store.remove_edge(
                    from_authority_id=resolved_authority_id,
                    from_provider="telegram",
                    from_subject=telegram_user_id,
                )
        except ConnectionEdgeRuntimeCacheError as exc:
            return _edge_coordination_unavailable(exc)
        except ValueError as exc:
            return {"ok": False, "error": "invalid_telegram_connection_edge_remove", "message": str(exc)}
        if not result.get("ok"):
            return result
        removed_edge = {}
        removed_edges = result.get("edges") if isinstance(result.get("edges"), list) else []
        if removed_edges and isinstance(removed_edges[0], Mapping):
            removed_edge = dict(removed_edges[0])
        return {
            "ok": True,
            "provider": "telegram",
            "authority_id": resolved_authority_id,
            "connection_id": selected_connection_id,
            "provider_subject": telegram_user_id,
            "selected_authenticator": selected_authenticator,
            "linked": False,
            "removed": bool(result.get("removed")),
            "edge": removed_edge or None,
            "message": "Telegram account link removed." if result.get("removed") else "This Telegram account was not linked.",
        }

    @api(method="POST", alias="telegram_connection_edge_complete", route="public")
    async def telegram_connection_edge_complete(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        challenge_id: str = "",
        telegram_init_data: str = "",
        **kwargs: Any,
    ) -> Dict[str, Any]:
        payload = _payload(data, challenge_id=challenge_id, telegram_init_data=telegram_init_data, **kwargs)
        cfg = _telegram_link_flow_config(self)
        LOGGER.info(
            "[connection-hub.telegram] link_complete requested enabled=%s request_present=%s challenge_present=%s init_data_payload_present=%s",
            cfg.get("enabled") is not False,
            request is not None,
            bool(str(payload.get("challenge_id") or "").strip()),
            bool(str(payload.get("telegram_init_data") or "").strip()),
        )
        if cfg.get("enabled") is False:
            LOGGER.warning("[connection-hub.telegram] link_complete rejected: linking disabled")
            return {"ok": False, "error": "telegram_connection_edges_disabled"}
        init_data = str(payload.get("telegram_init_data") or "").strip() or extract_telegram_init_data_from_request(request)
        if not init_data:
            LOGGER.warning("[connection-hub.telegram] link_complete rejected: init data missing")
            return {"ok": False, "error": "telegram_init_data_required"}
        hints = _auth_selector_hints_from_request_payload(request, payload)
        authority_id = hints.get("authority_id", "")
        authenticator_id = hints.get("authenticator_id", "")
        verified, selected_authenticator, selected_connection_id, selected_authority_id, auth_error = await _validate_telegram_init_data_any(
            self,
            init_data=init_data,
            authority_id=authority_id,
            authenticator_id=authenticator_id,
            trace_scope="telegram_connection_edge_complete",
        )
        resolved_authority_id = selected_authority_id or authority_id
        if verified is None:
            code = "telegram_bot_token_not_configured" if auth_error == "telegram_bot_token_not_configured" else "telegram_init_data_invalid"
            LOGGER.warning("[connection-hub.telegram] link_complete rejected: init data invalid error=%s", auth_error)
            return {"ok": False, "error": code, "message": auth_error}
        user = verified.user
        telegram_user_id = str(user.get("id") or "").strip()
        username = str(user.get("username") or "").strip()
        LOGGER.info(
            "[connection-hub.telegram] link_complete verified telegram_user_id=%s username_present=%s",
            telegram_user_id,
            bool(username),
        )
        display_name = (
            username
            or " ".join(str(user.get(key) or "").strip() for key in ("first_name", "last_name") if str(user.get(key) or "").strip())
            or telegram_user_id
        )
        try:
            async with _edge_mutation(self):
                result = _edge_store(self).complete_edge_challenge(
                    challenge_id=str(payload.get("challenge_id") or ""),
                    provider="telegram",
                    provider_subject=telegram_user_id,
                    label=display_name,
                    completed_by=f"telegram:{telegram_user_id}",
                    metadata={
                        "telegram": {
                            "id": telegram_user_id,
                            "username": username,
                            "first_name": str(user.get("first_name") or "").strip(),
                            "last_name": str(user.get("last_name") or "").strip(),
                        },
                        "source": "telegram_miniapp",
                        "selected_authenticator": selected_authenticator,
                        "authority_id": resolved_authority_id,
                        "connection_id": selected_connection_id,
                    },
                )
                if result.get("ok"):
                    edge = result.get("edge") if isinstance(result.get("edge"), Mapping) else {}
                    await _project_connection_edge(self, edge)
        except ConnectionEdgeRuntimeCacheError as exc:
            return _edge_coordination_unavailable(exc)
        except ValueError as exc:
            return {"ok": False, "error": "invalid_telegram_connection_edge_complete", "message": str(exc)}
        if not result.get("ok"):
            LOGGER.warning(
                "[connection-hub.telegram] link_complete challenge rejected challenge_id=%s error=%s",
                payload.get("challenge_id"),
                result.get("error"),
            )
            return result
        edge = result.get("edge") if isinstance(result.get("edge"), Mapping) else {}
        principal = resolve_principal_roles(
            platform_user_id=_edge_platform_user_id(edge),
            identity_config=_identity_config(self),
        )
        LOGGER.info(
            "[connection-hub.telegram] link_complete linked telegram_user_id=%s platform_user_id=%s",
            telegram_user_id,
            _edge_platform_user_id(edge),
        )
        return {
            "ok": True,
            "provider": "telegram",
            "authority_id": resolved_authority_id,
            "connection_id": selected_connection_id,
            "provider_subject": telegram_user_id,
            "challenge": result.get("challenge"),
            "edge": edge,
            "principal": principal,
        }

    @api(method="POST", alias="identity_resolve", route="operations", **_api_visibility("identity_resolve"))
    async def identity_resolve(
        self,
        data: Optional[Dict[str, Any]] = None,
        provider: str = "",
        authority_id: str = "",
        provider_subject: str = "",
        subject: str = "",
        **kwargs: Any,
    ) -> Dict[str, Any]:
        payload = _payload(
            data,
            provider=provider,
            authority_id=authority_id,
            provider_subject=provider_subject or subject,
            **kwargs,
        )
        provider_value = str(payload.get("provider") or "").strip()
        subject_value = str(payload.get("provider_subject") or payload.get("subject") or "").strip()
        if not provider_value or not subject_value:
            return {"ok": False, "error": "identity_resolve_requires_provider_and_subject"}
        edge = _edge_store(self).resolve_edge(
            from_authority_id=str(payload.get("authority_id") or ""),
            from_provider=provider_value,
            from_subject=subject_value,
        )
        if not edge:
            return {
                "ok": False,
                "error": "identity_not_linked",
                "provider": provider_value,
                "provider_subject": subject_value,
            }
        may = await _may_sign_in(self, _edge_platform_user_id(edge))
        if not may:
            return _linked_person_refused(may, provider=provider_value, provider_subject=subject_value)
        principal = resolve_principal_roles(
            platform_user_id=_edge_platform_user_id(edge),
            identity_config=_identity_config(self),
        )
        return {
            "ok": True,
            "provider": provider_value,
            "provider_subject": subject_value,
            "connection_edge": edge,
            "principal": principal,
        }

    @api(method="POST", alias="identity_provider_subject_resolve", route="operations",
         **_api_visibility("identity_provider_subject_resolve"))
    async def identity_provider_subject_resolve(
        self,
        data: Optional[Dict[str, Any]] = None,
        platform_user_id: str = "",
        provider: str = "",
        service_proof: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """One provider subject of a platform user, for a proven admission service only."""
        payload = _payload(data, platform_user_id=platform_user_id, provider=provider,
                           service_proof=service_proof, **kwargs)
        return await _identity_provider_subject_resolve(self, payload)

    @api(method="POST", alias="action_confirmation_create", route="operations",
         **_api_visibility("action_confirmation_create"))
    async def action_confirmation_create(self, data: Optional[Dict[str, Any]] = None, **kwargs: Any) -> Dict[str, Any]:
        """A proven service asks one named person to confirm its sentences; Hub issues nothing."""
        return await _action_confirmation_create(self, _payload(data, **kwargs))

    @api(method="POST", alias="action_confirmation_poll", route="operations",
         **_api_visibility("action_confirmation_poll"))
    async def action_confirmation_poll(self, data: Optional[Dict[str, Any]] = None, **kwargs: Any) -> Dict[str, Any]:
        """The asking service reads the person's decision, once."""
        return await _action_confirmation_poll(self, _payload(data, **kwargs))

    @api(method="POST", alias="action_confirmation_read", route="operations",
         **_api_visibility("action_confirmation_read"))
    async def action_confirmation_read(self, data: Optional[Dict[str, Any]] = None, user_id: Optional[str] = None,
                                       **kwargs: Any) -> Dict[str, Any]:
        """The named person, signed in, reads what they are asked to confirm."""
        return await _action_confirmation_read(self, _payload(data, **kwargs), user_id=user_id)

    @api(method="POST", alias="action_confirmation_decide", route="operations", csrf=True,
         **_api_visibility("action_confirmation_decide"))
    async def action_confirmation_decide(self, data: Optional[Dict[str, Any]] = None, user_id: Optional[str] = None,
                                         **kwargs: Any) -> Dict[str, Any]:
        """The named person, signed in, approves or denies, once."""
        return await _action_confirmation_decide(self, _payload(data, **kwargs), user_id=user_id)

    @api(method="POST", alias="project_operation_authorize_for_person", route="operations",
         **_api_visibility("project_operation_authorize_for_person"))
    @request_counters.counted("project_operation_authorize_for_person")
    async def project_operation_authorize_for_person(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """One project operation for a person a registered service proves through their provider edge."""
        payload = _payload(data, **kwargs)
        return await _project_operation_authorize_for_person(self, payload, request=request)

    @api(method="POST", alias="identity_family_resolve", route="operations", **_api_visibility("identity_family_resolve"))
    async def identity_family_resolve(
        self,
        data: Optional[Dict[str, Any]] = None,
        input_user_id: str = "",
        actor_user_id: str = "",
        platform_user_id: str = "",
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        payload = _payload(
            data,
            input_user_id=input_user_id,
            actor_user_id=actor_user_id,
            platform_user_id=platform_user_id,
            **kwargs,
        )
        payload_authority = payload.get("identity_authority")
        if not isinstance(payload_authority, Mapping):
            payload_authority = {}
        current_platform_user = _platform_user_id(self, user_id=user_id)
        current_actor_user = _target_user_id(self, user_id=user_id, fingerprint=fingerprint)
        if not current_platform_user and (not current_actor_user or current_actor_user == "anonymous"):
            return {"ok": False, "error": "identity_family_requires_authenticated_actor"}

        requested_user = str(
            payload.get("input_user_id")
            or payload.get("target_user_id")
            or payload.get("actor_user_id")
            or payload.get("user_id")
            or current_platform_user
            or current_actor_user
            or ""
        ).strip()
        if not requested_user or requested_user == "anonymous":
            return {"ok": False, "error": "identity_family_requires_user_id"}

        projected_platform_user = str(payload_authority.get("platform_user_id") or "").strip()
        projected_grants = set(_safe_list(payload_authority.get("grants")))
        if projected_platform_user and "identity:family" in projected_grants:
            current_platform_user = current_platform_user or projected_platform_user

        result = resolve_identity_family(
            _edge_store(self),
            input_user_id=requested_user,
            actor_user_id=current_actor_user,
            platform_user_id=current_platform_user,
        )
        LOGGER.info(
            "[connection-hub.identity_family_resolve] requested_user=%s actor_user=%s platform_user=%s projected_platform_user=%s projected_grants=%s linked=%s memory_user_ids=%s",
            requested_user,
            current_actor_user,
            current_platform_user,
            projected_platform_user,
            sorted(projected_grants),
            result.get("linked") if isinstance(result, Mapping) else None,
            result.get("memory_user_ids") if isinstance(result, Mapping) else None,
        )
        family_platform_user = str(result.get("platform_user_id") or "").strip()
        if current_platform_user:
            if family_platform_user and family_platform_user != current_platform_user:
                return {"ok": False, "error": "identity_family_cross_user_access_denied"}
            if not family_platform_user and requested_user not in {current_platform_user, current_actor_user}:
                return {"ok": False, "error": "identity_family_cross_actor_access_denied"}
        elif requested_user != current_actor_user:
            return {"ok": False, "error": "identity_family_cross_actor_access_denied"}

        if family_platform_user:
            result["principal"] = resolve_principal_roles(
                platform_user_id=family_platform_user,
                identity_config=_identity_config(self),
            )
        result["context"] = {
            "actor_user_id": current_actor_user,
            "platform_user_id": current_platform_user,
        }
        return result

    @api(method="POST", alias="delegated_identity_scope_resolve", route="operations", **_api_visibility("delegated_identity_scope_resolve"))
    async def delegated_identity_scope_resolve(
        self,
        data: Optional[Dict[str, Any]] = None,
        credential: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        payload = _payload(data, credential=credential, **kwargs)
        raw_credential = payload.get("credential") or {}
        if not isinstance(raw_credential, Mapping) or not raw_credential:
            return {"ok": False, "error": "delegated_identity_scope_requires_credential"}
        # This public operation resolves data-owner scope. Payload fields are
        # not platform authority; managed admission supplies economics locally
        # to trusted consumers from the grantor's current platform record.
        return resolve_delegated_identity_scope(
            _edge_store(self),
            credential=raw_credential,
        )

    @api(method="GET", alias="authorities_describe", route="operations", **_api_visibility("authorities_describe"))
    async def authorities_describe(self, **kwargs: Any) -> Dict[str, Any]:
        """The deployment's sign-in authorities, for an administrator: the
        platform's own sign-in as assembly.yaml selects it and as the runtime
        built it, every authenticator and login lane of every authority in this
        app's registry, including the pools each Cognito authenticator trusts,
        and the authority-provider components apps registered when they loaded.
        Read-only: these rows are owned by
        the descriptors, and each says where it lives."""
        del kwargs
        denied = _platform_admin_denied(self)
        if denied:
            return {**denied, "message": "The sign-in authorities are available to platform administrators only."}
        return await _describe_authorities(self)

    @api(method="POST", alias="authority_provider_validate", route="operations", **_api_visibility("authority_provider_validate"))
    async def authority_provider_validate(
        self,
        data: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """The editing buffer, checked before it is applied: the submitted
        YAML parsed, merged with the file's secret-bearing keys where it says
        <unchanged>, validated as a provider the platform can resolve, and
        rendered the way the pane shows a provider. Nothing is written."""
        denied = _platform_admin_denied(self)
        if denied:
            return {**denied, "message": "The sign-in authorities are available to platform administrators only."}
        payload = _payload(data, **kwargs)
        parsed = _parse_provider_yaml(payload.get("yaml"))
        if not parsed.get("ok"):
            return parsed
        from kdcube_ai_app.infra.descriptors.edit import validate_authority_provider

        provider = parsed["provider"]
        problems = validate_authority_provider(provider)
        rendered = _render_provider_row(
            str(payload.get("authority_id") or ""),
            str(payload.get("provider_id") or ""),
            provider,
            bundle=_entrypoint_bundle_id(self),
        )
        return {"ok": True, "valid": not problems, "problems": problems, "rendered": rendered}

    @api(
        method="POST",
        alias="authority_provider_set",
        route="operations",
        csrf=True,
        **_api_visibility("authority_provider_set"),
    )
    async def authority_provider_set(
        self,
        data: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """Apply one provider edit and notify live settings consumers."""
        denied = _platform_admin_denied(self)
        if denied:
            return {**denied, "message": "The sign-in authorities are available to platform administrators only."}
        payload = _payload(data, **kwargs)
        parsed = _parse_provider_yaml(payload.get("yaml"))
        if not parsed.get("ok"):
            return parsed
        from kdcube_ai_app.infra.descriptors.edit import DescriptorEditRefused, edit_bundle_authority_provider

        try:
            edit = edit_bundle_authority_provider(
                bundle_id=_entrypoint_bundle_id(self),
                authority_id=str(payload.get("authority_id") or "").strip(),
                provider_id=str(payload.get("provider_id") or "").strip(),
                provider=parsed["provider"],
                allow_secret_removal=bool(payload.get("allow_secret_removal")),
                create=bool(payload.get("create")),
            )
        except DescriptorEditRefused as refused:
            return refused.to_dict()
        publication: Dict[str, Any]
        try:
            publication = await _publish_platform_settings_edit(
                self,
                edit=edit,
                reason="connection-hub.authority-provider-set",
            )
        except Exception as exc:
            LOGGER.exception("[connection-hub.platform-settings] provider update publication failed")
            publication = {
                "ok": False,
                "error": "platform_settings_notification_failed",
                "message": "The descriptor was saved, but the runtime notification failed. Refresh the runtime to activate it.",
                "subscribers": 0,
            }
        activation = "none" if not edit.changed else (
            "live" if publication.get("ok") and int(publication.get("subscribers") or 0) > 0 else "refresh"
        )
        described = await _describe_authorities(self)
        return {**described, "edit": edit.to_dict(), "publication": publication, "activation": activation}

    @api(
        method="POST",
        alias="platform_sign_in_set",
        route="operations",
        csrf=True,
        **_api_visibility("platform_sign_in_set"),
    )
    async def platform_sign_in_set(
        self,
        data: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """Point the platform at another sign-in provider of its authority:
        the two lines auth.type and auth.connection_hub.provider_id in the
        staged assembly.yaml, changed together through the platform's
        descriptor editor. The lane applies on a runtime refresh, by design."""
        denied = _platform_admin_denied(self)
        if denied:
            return {**denied, "message": "The sign-in authorities are available to platform administrators only."}
        payload = _payload(data, **kwargs)
        from kdcube_ai_app.infra.descriptors.edit import DescriptorEditRefused, edit_assembly_platform_sign_in

        try:
            edit = edit_assembly_platform_sign_in(
                provider_id=str(payload.get("provider_id") or "").strip(),
                bundle_id=_entrypoint_bundle_id(self),
            )
        except DescriptorEditRefused as refused:
            return refused.to_dict()
        try:
            publication = await _publish_platform_settings_edit(
                self,
                edit=edit,
                reason="connection-hub.platform-sign-in-set",
            )
        except Exception as exc:
            LOGGER.exception("[connection-hub.platform-settings] sign-in update publication failed")
            publication = {
                "ok": False,
                "error": "platform_settings_notification_failed",
                "message": "The descriptor was saved, but the runtime notification failed. Refresh the runtime to activate it.",
                "subscribers": 0,
            }
        described = await _describe_authorities(self)
        return {**described, "edit": edit.to_dict(), "publication": publication, "activation": edit.activation}

    @api(method="GET", alias="authenticators_list", route="operations", **_api_visibility("authenticators_list"))
    async def authenticators_list(
        self,
        provider: str = "",
        include_secret_status: bool = True,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        del kwargs
        denied = _platform_admin_denied(self)
        if denied:
            return denied
        provider_filter = str(provider or "").strip().lower()
        items = [
            dict(row)
            for row in merged_authenticator_rows(
                _identity_config(self),
                stored_rows=await _authenticator_store(self).list_rows(),
            )
            if not provider_filter or str(row.get("provider") or "").strip().lower() == provider_filter
        ]
        for item in items:
            item.setdefault("source", "config")
            item.setdefault("implemented", str(item.get("provider") or "").strip().lower() == "telegram")
            item.setdefault("authority_id", str(item.get("authority_id") or item.get("authenticator_id") or "").strip())
            item.pop("integration_id", None)
            item.pop("connection_id", None)
            if include_secret_status:
                item["secret_configured"] = await _authenticator_secret_configured(
                    self,
                    secret_ref=str(item.get("secret_ref") or "").strip(),
                    authenticator_id=str(item.get("authenticator_id") or "").strip(),
                    trace_scope=f"authenticators_list.{item.get('authenticator_id') or item.get('provider') or 'authenticator'}",
                )
        return {
            "ok": True,
            "items": items,
            "count": len(items),
            "supported_providers": supported_authenticator_providers(),
            "providers": sorted({str(item.get("provider") or "") for item in items if item.get("provider")}),
        }

    @api(
        method="POST",
        alias="authenticators_upsert",
        route="operations",
        csrf=True,
        **_api_visibility("authenticators_upsert"),
    )
    async def authenticators_upsert(
        self,
        data: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        denied = _platform_admin_denied(self)
        if denied:
            return denied
        payload = _payload(data, **kwargs)
        if _contains_authenticator_secret_value(payload):
            return {
                "ok": False,
                "error": "secret_values_not_accepted",
                "message": (
                    "Authenticator operations store metadata only. Put secret values in "
                    "bundles.secrets.yaml or the configured bundle secrets provider and pass "
                    "only secret_ref here."
                ),
            }
        authenticator_id = str(payload.get("authenticator_id") or payload.get("id") or "").strip()
        provider = str(payload.get("provider") or "").strip().lower()
        properties = dict(payload.get("properties") or {}) if isinstance(payload.get("properties"), Mapping) else {}
        definition = payload.get("definition") if isinstance(payload.get("definition"), Mapping) else None
        if definition is not None and "definition" not in properties:
            properties["definition"] = dict(definition)
        where = str(payload.get("where") or properties.get("where") or "").strip()
        if where:
            properties["where"] = where
        try:
            row = await _authenticator_store(self).upsert_row(
                authenticator_id=authenticator_id,
                provider=provider,
                authority_id=str(
                    payload.get("authority_id")
                    or payload.get("authorityId")
                    or payload.get("authority")
                    or ""
                ).strip(),
                connection_id="",
                label=str(payload.get("label") or "").strip(),
                enabled=payload.get("enabled") is not False,
                role_providing=_bool(
                    payload.get("role_providing") if "role_providing" in payload else payload.get("roleProviding"),
                    default=False,
                ),
                subject_namespace=str(payload.get("subject_namespace") or "").strip(),
                secret_ref=str(payload.get("secret_ref") or "").strip(),
                selector=payload.get("selector") if isinstance(payload.get("selector"), Mapping) else None,
                verifier=payload.get("verifier") if isinstance(payload.get("verifier"), Mapping) else None,
                properties=properties,
            )
        except ValueError as exc:
            return {"ok": False, "error": "invalid_authenticator", "message": str(exc)}
        row["secret_configured"] = await _authenticator_secret_configured(
            self,
            secret_ref=str(row.get("secret_ref") or "").strip(),
            authenticator_id=str(row.get("authenticator_id") or "").strip(),
            trace_scope=f"authenticators_upsert.{row.get('authenticator_id') or row.get('provider')}",
        )
        await _invalidate_authenticator_selector_cache(self)
        return {"ok": True, "authenticator": row}

    @api(
        method="POST",
        alias="authenticators_remove",
        route="operations",
        csrf=True,
        **_api_visibility("authenticators_remove"),
    )
    async def authenticators_remove(
        self,
        data: Optional[Dict[str, Any]] = None,
        authenticator_id: str = "",
        **kwargs: Any,
    ) -> Dict[str, Any]:
        denied = _platform_admin_denied(self)
        if denied:
            return denied
        payload = _payload(data, authenticator_id=authenticator_id, **kwargs)
        result = await _authenticator_store(self).remove_row(
            authenticator_id=str(payload.get("authenticator_id") or "").strip(),
        )
        await _invalidate_authenticator_selector_cache(self)
        return result

    @api(method="GET", alias="dcr_allowlist_get", route="operations", **_api_visibility("dcr_allowlist_get"))
    async def dcr_allowlist_get(
        self,
        request: Any = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        del kwargs
        denied = _platform_admin_denied(self)
        if denied:
            return denied
        cfg = _oauth_adapter_config(self, request)
        dcr = cfg.get("dynamic_client_registration")
        dcr_node = dcr if isinstance(dcr, Mapping) else {}
        raw = dcr_node.get("allowed_redirect_uris")
        configured = (
            [str(item).strip() for item in raw if str(item or "").strip()]
            if isinstance(raw, (list, tuple))
            else []
        )
        return {
            "ok": True,
            # An empty configured list is not "deny all": the OAuth adapter falls
            # back to the built-in defaults, so report the effective list too.
            "allowed_redirect_uris": configured,
            "effective_redirect_uris": configured or list(DEFAULT_DCR_REDIRECT_URIS),
            "defaults": list(DEFAULT_DCR_REDIRECT_URIS),
        }

    @api(
        method="POST",
        alias="dcr_allowlist_set",
        route="operations",
        csrf=True,
        **_api_visibility("dcr_allowlist_set"),
    )
    async def dcr_allowlist_set(
        self,
        data: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        denied = _platform_admin_denied(self)
        if denied:
            return denied
        payload = _payload(data, **kwargs)
        raw = payload.get("allowed_redirect_uris")
        if not isinstance(raw, (list, tuple)):
            return {
                "ok": False,
                "error": "invalid_allowlist",
                "message": "allowed_redirect_uris must be a list of redirect URIs.",
            }
        uris: list[str] = []
        for item in raw:
            uri = str(item or "").strip()
            if not uri:
                continue
            parts = urlsplit(uri)
            if not parts.scheme:
                return {
                    "ok": False,
                    "error": "invalid_redirect_uri",
                    "message": f"Not an absolute redirect URI: {uri}",
                }
            if parts.scheme == "http" and parts.hostname not in ("localhost", "127.0.0.1", "::1"):
                return {
                    "ok": False,
                    "error": "insecure_redirect_uri",
                    "message": f"http redirects are allowed for loopback hosts only: {uri}",
                }
            if uri not in uris:
                uris.append(uri)
        await set_bundle_prop(
            "connections.delegated_credentials.oauth.dynamic_client_registration.allowed_redirect_uris",
            uris,
        )
        return {
            "ok": True,
            "allowed_redirect_uris": uris,
            "effective_redirect_uris": uris or list(DEFAULT_DCR_REDIRECT_URIS),
            "defaults": list(DEFAULT_DCR_REDIRECT_URIS),
        }

    @api(method="POST", alias="request_authenticate", route="public")
    async def request_authenticate(
        self,
        data: Optional[Dict[str, Any]] = None,
        request: Any = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        payload = _payload(data, **kwargs)
        if isinstance(request, Mapping):
            envelope = request
        elif isinstance(payload.get("request"), Mapping):
            envelope = payload.get("request")
        else:
            envelope = payload
        return await _authenticate_linked_request(
            self,
            request_envelope=envelope,
            edge_store=_edge_store(self),
            identity_config=_identity_config(self),
            stored_authenticators=await _cached_authenticator_rows(self),
            secret_resolver=lambda **kw: _authenticator_secret_value(self, **kw),
        )

    # ── email integration ops (iCloud app-password only; Gmail is a connections
    #    provider — see connections_* ops + connection_oauth_callback) ─────────

    @api(method="GET", alias="email_accounts_status", route="operations", **_api_visibility("email_accounts_status"))
    async def email_accounts_status(
        self,
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        del kwargs
        return await email_settings.status(self, user_id=user_id, fingerprint=fingerprint)

    @api(
        method="POST",
        alias="email_connect_app_password",
        route="operations",
        csrf=True,
        **_api_visibility("email_connect_app_password"),
    )
    async def email_connect_app_password(
        self,
        provider: str = "icloud",
        email: str = "",
        app_password: str = "",
        display_name: str = "",
        username: str = "",
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        del kwargs
        return await email_settings.connect_app_password(
            self,
            provider=provider,
            email=email,
            app_password=app_password,
            display_name=display_name,
            username=username,
            user_id=user_id,
            fingerprint=fingerprint,
        )

    @api(
        method="POST",
        alias="email_disconnect_account",
        route="operations",
        csrf=True,
        **_api_visibility("email_disconnect_account"),
    )
    async def email_disconnect_account(
        self,
        account_id: str = "",
        user_id: Optional[str] = None,
        fingerprint: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        del kwargs
        return await email_settings.disconnect(
            self,
            account_id=account_id,
            user_id=user_id,
            fingerprint=fingerprint,
        )

    # ── Settings widget (stub) ───────────────────────────────────────────────

    @api(method="GET", alias="connections_settings", route="operations", **_api_visibility("connections_settings"))
    @ui_widget(
        alias="connections_settings",
        icon={"lucide": "PlugZap", "tailwind": "heroicons-outline:link"},
        **_widget_visibility("connections_settings"),
    )
    def connections_settings_widget(self, **kwargs: Any) -> list[str]:
        del kwargs
        return [
            "<div style=\"font-family:system-ui,sans-serif;padding:12px\">"
            "The Connections settings widget is served from ui/widgets/connections after build."
            "</div>"
        ]

    # ── Standalone site shell configuration (public) ─────────────────────────

    @api(method="GET", alias="site_config", route="public")
    async def site_config(self, **kwargs: Any) -> Dict[str, Any]:
        """What the ui/main shell needs before any user is signed in.

        Public by design: it carries only the application's own identity
        (tenant, project, application id, site alias, widget alias) and the
        platform endpoints the shell bootstraps from. Nothing user-specific.
        """
        del kwargs
        identity = self.runtime_identity()
        spec = getattr(self.config, "ai_bundle_spec", None)
        application_id = str(getattr(spec, "id", None) or "").strip()
        site = self.bundle_prop("ui.main_view.site", {}) or {}
        if not isinstance(site, dict):
            site = {}
        return {
            "application_id": application_id,
            "site_alias": str(site.get("alias") or "connections").strip(),
            "title": str(site.get("title") or "Connection Hub").strip(),
            "widget_alias": "connections_settings",
            # The platform sign-in page the shell sends a signed-out visitor to,
            # with `next` appended. Defaults to the page the platform's own
            # widget bounce uses; a deployment without it names its own.
            "sign_in_url": str(site.get("sign_in_url") or "/signin/").strip(),
            "tenant": str(identity.get("tenant") or "").strip(),
            "project": str(identity.get("project") or "").strip(),
            "platform_config_url": "/api/cp-frontend-config",
            "profile_url": "/profile",
        }
