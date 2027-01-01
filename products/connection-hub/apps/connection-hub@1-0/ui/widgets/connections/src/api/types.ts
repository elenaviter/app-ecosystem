// Response shapes the Connections widget reads (only the fields it uses).

export interface ConnectionEdgeEndpoint {
  authority_id?: string;
  provider?: string;
  subject?: string;
  user_id?: string;
  label?: string;
}

export interface ConnectionEdge {
  edge_id?: string;
  relationship?: string;
  from?: ConnectionEdgeEndpoint;
  to?: ConnectionEdgeEndpoint;
  grants?: string[];
  status?: string;
  verified_at?: number;
  updated_at?: number;
  metadata?: Record<string, unknown>;
}

export interface ConnectionEdgesResult {
  ok?: boolean;
  platform_user_id?: string;
  edges?: ConnectionEdge[];
  error?: string;
}

export interface ConnectionEdgeMutationResult {
  ok?: boolean;
  edge?: ConnectionEdge;
  error?: string;
  message?: string;
}

export interface ConnectionEdgeChallenge {
  challenge_id: string;
  provider: string;
  target_user_id?: string;
  target_authority_id?: string;
  status: 'pending' | 'completed' | 'expired' | string;
  created_at?: number;
  expires_at?: number;
  completed_at?: number;
  provider_subject?: string;
  label?: string;
  grants?: string[];
}

export interface DelegationGrantOption {
  grant: string;
  kind?: string;
  label?: string;
  description?: string;
  default?: boolean;
}

export interface DelegatedAccessGrantOption {
  authority_id?: string;
  identity_ref?: string;
  grant: string;
  label?: string;
  description?: string;
  source?: string;
  matched_permissions?: string[];
  matched_roles?: string[];
}

export interface DelegatedAccessOperationOption {
  name: string;
  label?: string;
  description?: string;
  grants?: string[];
  /** The group the service declares for this operation. */
  group?: string;
  /** False when the service decides this operation for a person by role alone. */
  person_card?: boolean;
  /** Listed on a person's Control Card as the Card holds it, never editable there. */
  managed?: boolean;
  /** On a person's Card, an operation that Card does not decide: not shown, kept as the Card holds it. */
  hidden?: boolean;
  /** An operation a person's Card does not decide, shown managed and disabled; Save keeps its grants. */
  person_undecided?: boolean;
  /** For such an operation, whether it is in effect for the person (a membership operation); absent when
   *  the application declares no membership operations (the tick then shows what the Card holds). */
  in_effect?: boolean;
  /** On a person's Card, an operation only an agent's own channel calls (the application's
   *  `person_agent_operations`): folded under "Agent-only tools (not for people)", never warned about. */
  agent_only?: boolean;
}

/** One operation group a service declares, in display order. */
export interface DelegatedAccessOperationGroup {
  group: string;
  label?: string;
  order?: number;
}

export interface DelegatedAccessNamedServiceOperationOption {
  /** The group the service declares for this operation. */
  group?: string;
  /** False when the service decides this operation for a person by role alone. */
  person_card?: boolean;
  /** Shown on a person's Card although that Card does not decide it: disabled, never sent by Save. */
  person_undecided?: boolean;
  /** Whether that operation is in effect for the person (see DelegatedAccessOperationOption.in_effect). */
  in_effect?: boolean;
  label?: string;
  description?: string;
  authority_id?: string;
  grants?: string[];
}

export interface DelegatedAccessNamedServiceToolOption extends DelegatedAccessNamedServiceOperationOption {
  operation?: string;
  operations?: Record<string, DelegatedAccessNamedServiceOperationOption>;
}

export interface DelegatedAccessConnectedAccountRequirement {
  provider_id?: string;
  connector_app_id?: string;
  provider_label?: string;
  claims?: string[];
  claim_labels?: Record<string, string>;
  claims_by_operation?: Record<string, string[]>;
  [key: string]: unknown;
}

export interface DelegatedAccessNamedServiceNamespaceOption {
  namespace: string;
  operation_groups?: DelegatedAccessOperationGroup[];
  label?: string;
  description?: string;
  authority_id?: string;
  tools?: Record<string, DelegatedAccessNamedServiceToolOption>;
  connected_accounts?: DelegatedAccessConnectedAccountRequirement[];
}

export interface DelegatedAccessResourceOption {
  resource: string;
  operation_groups?: DelegatedAccessOperationGroup[];
  label?: string;
  kind?: string;
  provider_id?: string;
  identity_scope?: string;
  grants?: string[];
  admin_only?: boolean;
  /** Grants only the owning application sets; shown, never editable or sent as a change. */
  managed_grants?: string[];
  /** The operations a person's Card decides, as the application declares them; absent = all shown. */
  person_card_operations?: string[];
  /** The operations every member holds by membership, whatever their Card holds (shown ticked, disabled). */
  person_member_operations?: string[];
  /** The operations only an agent's own channel calls; a person's Card folds them away. */
  person_agent_operations?: string[];
  resource_selection?: boolean;
  selectable_resources?: string[];
  selector_type?: string;
  selector_context?: {
    tenant: string;
    project: string;
  };
  operations?: DelegatedAccessOperationOption[];
  named_services?: DelegatedAccessNamedServiceNamespaceOption[];
}

export type DelegatedAccessNamedServiceOperations = Record<string, Record<string, string[]>>;
export type DelegatedAccessResourceOperations = Record<string, string[]>;

export interface DelegatedInvocationAuthority {
  access_id: string;
  resource: string;
  surface: string;
  operation: string;
  account?: {
    provider_id: string;
    account_id: string;
  };
}

export interface DelegatedInvocationPolicy {
  policy_id: string;
  authority: DelegatedInvocationAuthority;
  mode: 'always' | 'once';
  revision: number;
  state: 'available' | 'consumed';
  remaining: number | null;
  consumed_invocation_id?: string;
  consumed_at?: number;
  updated_at?: number;
}

/** The stored selection as the server returns it, verbatim. `"*"` means every
 *  operation the acknowledged catalog offers; a map is an exact choice; an
 *  empty map is an explicit "nothing". Agent grants carry the wildcard. */
export type DelegatedAccessStoredNamedServices = '*' | DelegatedAccessNamedServiceOperations;

export interface DelegatedControlCardBinding {
  control_id: string;
  issuer_ref: string;
  issuer_kind?: string;
  issuer_label?: string;
  manage_url?: string;
  control_revision?: number;
  /** The application's holder of a shared descriptor Control. */
  holder_subject?: string;
}

export interface DelegatedControlCardAuthority {
  operations?: string[];
  resource_operations?: DelegatedAccessResourceOperations;
  resource_grants?: Record<string, string[]>;
  named_service_operations?: DelegatedAccessStoredNamedServices;
  effective_named_service_operations?: DelegatedAccessNamedServiceOperations;
  account_scope?: Record<string, Record<string, string[]>>;
  properties?: Record<string, unknown>;
}

/** What a Card keeps that its Control no longer allows. The choices stay
 *  on the Card as provenance, grant nothing, and apply again once allowed. */
export interface DelegatedOutsideControl {
  by?: 'administrator' | 'descriptor' | string;
  named_service_operations?: Record<string, Record<string, string[]>>;
  outer_operations?: Record<string, string[]>;
  claims?: Record<string, string[]>;
}

/** The last refused descriptor sync; it changed no Card. */
export interface DelegatedAgentSyncRefusal {
  error: string;
  reason?: string;
  retryable?: boolean;
  at?: number;
  descriptor_revision?: string;
}

/** What the agent's application answered when asked to publish its descriptor
 *  before an administrator opened or saved its shared descriptor Control. */
export interface DelegatedDescriptorPublication {
  state: 'published' | 'unchanged' | 'recent' | 'busy' | 'unavailable' | 'not_bound' | 'failed' | string;
  /** The Control shown carries the application's current descriptor. */
  current?: boolean;
  /** Publishing first changed the Control. */
  control_changed?: boolean;
  published_revision?: number;
  published_at?: string;
}

export interface DelegatedControlCardView {
  state: 'not_controlled' | 'active' | 'unavailable' | string;
  /** False when this viewer may not open the linked Control
   *  itself (a descriptor Control opens only for a platform administrator). */
  viewer_may_open?: boolean;
  outside_control?: DelegatedOutsideControl;
  agent_sync_refusal?: DelegatedAgentSyncRefusal;
  fail_closed?: boolean;
  reason?: string;
  binding?: DelegatedControlCardBinding;
  /** Raw credentialless Control Card authority. The saved effective authority
   *  cannot preview a pending caller edit because its intersection is lossy. */
  control_authority?: DelegatedControlCardAuthority;
  authority?: DelegatedControlCardAuthority;
  composition_mode?: 'and' | 'or' | string;
  properties?: Record<string, unknown>;
  /** How the project's External MCP switch decides this Card's own
   *  MCP connectors on its project chain; absent off a project chain. */
  external_mcp_family?: 'on' | 'off' | string;
  resolution?: {
    participant_card_revision?: number;
    participant_catalog_version?: string;
    control_card_revision?: number;
    control_catalog_version?: string;
  };
}

/** How this person reached another person's agent Card: through a
 *  project the agent attends (its admin), or as a platform admin (read). */
export interface ProjectAgentCardAccess {
  via: 'owner' | 'project_admin' | 'platform_admin' | string;
  can_edit: boolean;
  project_ref: string;
  worker_name?: string;
}

/** How this person reached a project's Control Card: through the project. */
export interface ProjectControlCardAccess {
  via: 'owner' | 'project_admin' | 'project_member' | string;
  can_edit: boolean;
  project_ref: string;
}

export interface ProjectAgentCardGetResult {
  ok?: boolean;
  error?: string;
  message?: string;
  item?: DelegatedAccessRecord;
  access?: ProjectAgentCardAccess;
  grant_options?: DelegatedAccessGrantOption[];
  resources?: DelegatedAccessResourceOption[];
}

export interface DelegatedAccessRecord {
  /** Whether this agent uses the project's accounts, as the server decides it; only on a Card that has the switch. */
  project_accounts_on?: boolean;
  /** Its project uses no accounts now; the choice counts as soon as it does. */
  project_accounts_none_now?: boolean;
  /** Its owner said no, and it works in no project now: no switch here, but another approval starts with off. */
  project_accounts_no?: boolean;
  access_id: string;
  /** Set when this Card was opened through the project path, not the owner's list. */
  project_agent_card?: ProjectAgentCardAccess;
  /** Set when this Control Card was opened through its project. */
  project_control_card?: ProjectControlCardAccess;
  /** Current durable Card state. Exact-card reads include revoked Cards so a
   *  linking application can explain why its gate is closed. */
  state?: 'active' | 'revoked' | string;
  label?: string;
  client_id?: string;
  delegate_subject?: string;
  /** KDCube person whose authority created this Card. */
  grantor_subject?: string;
  operations?: string[];
  /** Exact outer MCP/REST operation selection per protected resource. */
  resource_operations?: DelegatedAccessResourceOperations;
  resource_grants?: Record<string, string[]>;
  named_service_operations?: DelegatedAccessStoredNamedServices;
  /** Derived, never authority: the selection above expanded under the catalog
   *  version the card was saved against. `"*"` and a pre-encoding record name
   *  no operations of their own, so this is the only way a surface can draw
   *  what such a card actually covers. */
  effective_named_service_operations?: DelegatedAccessNamedServiceOperations;
  /** Card resource -> the catalog row that governs it. A card key is the row's
   *  own pattern (hub-created) or a concrete URL (OAuth `resource`), so a
   *  surface may not find its row by string equality. */
  catalog_row_by_resource?: Record<string, string>;
  /** Per-account claim binding: {provider_id: {account_id: [claims]}}. For a
   *  provider, which connected account(s) this client may use AND, per account,
   *  the claims it may use there. account "*" = any account; claim "*" = any. */
  account_scope?: Record<string, Record<string, string[]>>;
  identity_scope?: string;
  created_at?: number;
  expires_at?: number;
  /** When the OAuth token endpoint last issued credentials for this card — at
   *  consent, and on each refresh rotation. Absent on a manual or agent card,
   *  which never reaches that endpoint. Not a "last used": a client holding a
   *  valid access token need not have renewed recently. Written at most once a
   *  day, so it can be up to a day old. */
  last_issued_at?: number;
  /** The server's word, against its own clock: the credential has expired.
   *  The card stays listed so its grants can be renewed. */
  expired?: boolean;
  last_four?: string;
  source?: 'agent' | 'manual' | 'oauth' | string;
  /** How the caller received the credential. This is independent of how many
   *  protected resources the credential may reach. */
  credential_delivery?: 'hosted' | 'oauth' | 'issued_token' | string;
  /** Whether the credential is bound to one entry resource or can be
   *  presented to several resources selected on the card. */
  credential_reach?: 'single_resource' | 'multi_resource' | string;
  /** Monotonic revision; sent back on save so a stale editor is refused. */
  card_revision?: number;
  /** The catalog generation this card was last saved against. */
  catalog_version?: string;
  /** Backend-computed comparison with the active catalog. */
  catalog_drift?: DelegatedCatalogDrift;
  /** The last refused descriptor sync of this agent, if any. */
  agent_sync_refusal?: DelegatedAgentSyncRefusal;
  /** An application's shared descriptor Control: what its application answered when asked to publish first. */
  descriptor_publication?: DelegatedDescriptorPublication;
  /** Invocation limits live beside card authority and are enforced immediately
   *  before the operation is admitted. An absent row means reusable; an absent list means the page has not read
   *  them yet (`invocationPolicyReads.ts`). */
  invocation_policies?: DelegatedInvocationPolicy[];
  /** Per resource: the descriptor authority (catalog row or connector), the
   *  revision and digest the card accepted at its last save, and one digest
   *  per offered operation. Absent on cards written before it existed. */
  resource_acceptance?: Record<string, DelegatedResourceAcceptance>;
  /** Non-secret lineage: legacy records folded into this card, and when. */
  provenance?: Record<string, unknown>;
  /** Bounded public metadata asserted by the OAuth client at registration.
   *  It helps the owner identify and search a caller; it is not authority. */
  client_metadata?: Record<string, unknown>;
  /** The resident profile behind an agent card (grantor, app, agent) and the
   *  stable card id that profile owns. */
  caller_profile?: DelegatedCallerProfile;
  /** False on an agent card still living under the earlier resource-dependent
   *  id; it folds into the profile's stable card on the next grant. */
  stable_identity?: boolean;
  /** The credentialless Card linked to this caller Card and the effective
   *  authority produced by their configured AND/OR composition. */
  control_card?: DelegatedControlCardView;
  /** Compatibility alias for widgets staged before the generic field name. */
  project_control?: DelegatedControlCardView;
  /** Owner-visible delegable resources that may join this card, and why the
   *  others may not. */
  resource_offers?: DelegatedResourceOffer[];
  /** Non-authority catalog routes that expose dynamic resources allowed by
   *  the linked descriptor Control Card, such as the user's MCP connectors. */
  resource_family_roots?: string[];
  /** OAuth cards only: the protected resource through which authorization
   *  began. It governs reach for single-resource clients and remains origin
   *  metadata for multi-resource clients. */
  entry_resource?: string;
  /** A credentialless Card receives its control role only when another Card
   *  links it. These are ordinary Card fields, not a second authority model. */
  issuer_ref?: string;
  issuer_kind?: string;
  issuer_label?: string;
  manage_url?: string;
  composition_mode?: 'and' | 'or' | string;
  properties?: Record<string, unknown>;
}

export interface DelegatedResourceAcceptance {
  kind: 'catalog' | 'remote_mcp' | string;
  revision: string;
  digest: string;
  grants?: string[];
  operations?: Record<string, string>;
  provider?: string;
}

export interface DelegatedCallerProfile {
  kind: 'resident';
  grantor_subject: string;
  application: string;
  agent_id: string;
  identity_scope: string;
  client_id: string;
  access_id: string;
}

export interface DelegatedResourceOffer {
  resource: string;
  label: string;
  identity_scope: string;
  compatible: boolean;
  reason: 'compatible' | 'already_on_card' | 'identity_scope_incompatible' | 'admin_only' | 'outside_client_door' | string;
  card_identity_scope?: string;
  /** Set on an OAuth card's offers: the door the client connected to. */
  client_door?: string;
}

/** Per-resource descriptor state: what changed on this resource's own
 *  authority since the card accepted it. */
export interface DelegatedResourceDriftState {
  status: 'current' | 'changed' | 'removed' | 'unknown' | string;
  kind?: string;
  accepted_revision?: string;
  current_revision?: string;
  accepted_digest?: string;
  current_digest?: string;
  changed_operations?: string[];
  /** What a changed selected operation does until accepted: suspended where
   *  the call checks the accepted digest (remote MCP), else still in effect
   *  and shown for review (a catalog row). */
  changed_effect?: 'suspended_until_accepted' | 'in_effect_review' | string;
  removed_operations?: string[];
  added_operations?: string[];
  removed_claims?: string[];
  added_claims?: string[];
}

export interface DelegatedDriftChange {
  resource: string;
  operation: string;
  was_selected?: boolean;
  effect?: 'suspended_until_accepted' | 'in_effect_review' | string;
  accepted_digest?: string;
  current_digest?: string;
}

/** A capability the card selected that the active catalog no longer offers.
 *  Already ineffective; save removes it. */
export interface DelegatedDriftRemoval {
  resource: string;
  claim?: string;
  operation?: string;
  namespace?: string;
  was_selected?: boolean;
  effect?: 'denied_immediately' | string;
}

/** A capability the catalog gained since the card was saved. Never selected. */
export interface DelegatedDriftAddition {
  resource: string;
  claim?: string;
  operation?: string;
  namespace?: string;
  selected?: boolean;
}

export interface DelegatedCatalogDrift {
  status: 'current' | 'changed' | 'no_relevant_change' | 'baseline_missing' | 'unavailable';
  saved_version?: string;
  current_version?: string;
  /** Set when the card's baseline could not be read; additions are unknown. */
  baseline_confirmed_absent?: boolean;
  /** Set on `unavailable`: editing authority is disabled. */
  reason?: string;
  removed?: {
    resources?: DelegatedDriftRemoval[];
    claims?: DelegatedDriftRemoval[];
    outer_operations?: DelegatedDriftRemoval[];
    named_service_operations?: DelegatedDriftRemoval[];
  };
  added?: {
    resources?: DelegatedDriftAddition[];
    claims?: DelegatedDriftAddition[];
    outer_operations?: DelegatedDriftAddition[];
    named_service_operations?: DelegatedDriftAddition[];
  };
  /** Selected operations whose descriptor changed: suspended until accepted
   *  (remote MCP) or still in effect for review (catalog row), per `effect`. */
  changed?: {
    outer_operations?: DelegatedDriftChange[];
  };
  /** Drift judged per resource against that resource's own accepted state. */
  resources?: Record<string, DelegatedResourceDriftState>;
}

export interface DelegatedAccessListResult {
  ok?: boolean;
  platform_user_id?: string;
  grant_options?: DelegatedAccessGrantOption[];
  resources?: DelegatedAccessResourceOption[];
  items?: DelegatedAccessRecord[];
  /** Some project can use accounts of its owners and admins here, so a new agent's approval offers the switch. */
  project_accounts?: boolean;
  /** This person took all their agents out of some project, so a new agent's approval starts with the switch off. */
  project_accounts_taken_out?: boolean;
  error?: string;
  message?: string;
}

export interface DelegatedAccessCreateResult {
  ok?: boolean;
  access?: DelegatedAccessRecord;
  /** A project-managed Card's change, made by the project's transaction. */
  managed_card_edit?: { state?: string; card_revision?: number; transaction_id?: string };
  /** 'card_committed_policy_pending' when the Card committed and its invocation policy did not. */
  outcome?: string;
  /** The whole new Card equals the stored revision; nothing was written. */
  unchanged?: boolean;
  card_revision?: number;
  access_id?: string;
  access_token?: string;
  authorization_header?: string;
  error?: string;
  message?: string;
  /** Set by save when reconciliation dropped withdrawn selections. */
  pruned?: {
    resources?: string[];
    claims?: Array<{ resource: string; claim: string }>;
    named_service_operations?: Array<{ resource: string; namespace: string; operation: string }>;
  };
  /** Set when reconciliation left no authority and the card was revoked. */
  revoked?: boolean;
  /** Set on a 409: which precondition did not hold. */
  status?: number;
  mismatched?: {
    card_revision?: { expected: number; actual: number };
    catalog_version?: { expected: string; actual: string };
  };
}

/** What the viewer may do with a project-held person Control Card.
 *  Connection Hub is its only editor: a project admin changes it here, anyone
 *  else reads it. */
export interface ProjectPersonControlViewer {
  /** null: the project's permission check could not answer just now (not a refusal). */
  can_edit: boolean | null;
  reason?: string;
  retryable?: boolean;
}

export interface ControlCardGetResult {
  ok?: boolean;
  access?: DelegatedAccessRecord;
  viewer?: ProjectPersonControlViewer;
  control_card?: DelegatedAccessRecord;
  authority?: Record<string, unknown>;
  error?: string;
  message?: string;
  status?: number;
}

/** Renewal answers like creation: the renewed card and its new token, once. */
export type DelegatedAccessRenewResult = DelegatedAccessCreateResult;

export interface DelegatedAccessRevokeResult {
  ok?: boolean;
  /** The Card as read again before Revoke, when a right changed and nothing was sent. */
  current?: DelegatedAccessRecord;
  /** The revision the page sent after reading the Card again. */
  sent_card_revision?: number;
  removed?: boolean;
  session_removed?: boolean;
  error?: string;
  message?: string;
  status?: number;
}

/** `delegated_invocation_policies_read`: the policies of the named Cards, by access id. */
export interface DelegatedInvocationPoliciesReadResult {
  ok?: boolean;
  error?: string;
  message?: string;
  invocation_policies?: Record<string, DelegatedInvocationPolicy[]>;
}

export interface DelegatedInvocationPolicyResult {
  ok?: boolean;
  policy?: DelegatedInvocationPolicy;
  error?: string;
  message?: string;
  status?: number;
  current_revision?: number;
}

// User-owned remote MCP connectors. Credential values never appear in these
// projections; the backend returns only whether a credential is present.
export interface RemoteMcpTool {
  name: string;
  proxy_name: string;
  description?: string;
  input_schema?: Record<string, unknown>;
  output_schema?: Record<string, unknown> | null;
  descriptor_digest?: string;
}

export interface RemoteMcpConnector {
  /** The return address its own app was registered with. Absent where the server can't say it. */
  oauth_callback_url?: string;
  connector_id: string;
  label: string;
  endpoint: string;
  transport: string;
  resource: string;
  revision: number;
  state: 'active' | 'disabled' | string;
  credential_mode: 'none' | 'bearer' | 'header' | 'oauth' | string;
  credential_header?: string;
  credential_present?: boolean;
  tools?: RemoteMcpTool[];
  descriptor_digest?: string;
  descriptor_revision?: number;
  descriptor_state?: 'accepted' | 'drifted' | string;
  pending_tools?: RemoteMcpTool[];
  pending_descriptor_digest?: string;
  drift?: Record<string, string[]>;
  server_name?: string;
  server_version?: string;
  protocol_version?: string;
  created_at?: number;
  updated_at?: number;
  last_checked_at?: number;
  last_error?: string;
}

export interface RemoteMcpConnectorsResult {
  ok?: boolean;
  items?: RemoteMcpConnector[];
  /** Where a sign-in with a new app of one's own returns. The page never puts it together itself. */
  oauth_callback_url?: string;
  error?: string;
  message?: string;
}

export interface RemoteMcpConnectorMutationResult {
  ok?: boolean;
  connector?: RemoteMcpConnector;
  removed?: boolean;
  current_revision?: number;
  error?: string;
  message?: string;
}

export interface RemoteMcpOAuthStartResult {
  ok?: boolean;
  authorize_url?: string;
  state_id?: string;
  expires_at?: number;
  endpoint?: string;
  authorization_server?: string;
  oauth_client_source?: 'client_metadata_document' | 'dynamic_registration' | 'provisioned' | string;
  error?: string;
  message?: string;
  details?: { secret_hosts?: string[]; before?: string; now?: string };
}

export interface ConnectionEdgeChallengeResult {
  ok?: boolean;
  challenge?: ConnectionEdgeChallenge;
  platform_user_id?: string;
  target_user_id?: string;
  claimable_by_current_user?: boolean;
  platform_claim_url?: string;
  edge?: ConnectionEdge;
  delegation_options?: DelegationGrantOption[];
  error?: string;
  message?: string;
}

export interface SupportedAuthenticatorProvider {
  provider: string;
  label?: string;
  implemented?: boolean;
  secret_label?: string;
  subject_namespace?: string;
  proofs?: string[];
}

export interface AuthenticatorRow {
  authenticator_id: string;
  provider: string;
  authority_id?: string;
  label?: string;
  enabled?: boolean;
  role_providing?: boolean;
  implemented?: boolean;
  where?: string;
  source?: 'config' | 'postgres' | string;
  subject_namespace?: string;
  secret_ref?: string;
  secret_configured?: boolean;
  selector?: Record<string, unknown>;
  verifier?: Record<string, unknown>;
  properties?: Record<string, unknown>;
}

export interface AuthenticatorsListResult {
  ok?: boolean;
  items?: AuthenticatorRow[];
  count?: number;
  providers?: string[];
  supported_providers?: SupportedAuthenticatorProvider[];
  error?: string;
  message?: string;
}

/** The deployment's sign-in authorities, as an administrator reads them. */
export interface AuthorityPoolRow {
  alias: string;
  kind?: string;
  region?: string;
  user_pool_id?: string;
  app_client_id?: string;
  hosted_ui_domain?: string;
  /** The pool the platform's own authenticator signs in against. */
  primary?: boolean;
}

export interface AuthorityProviderRow {
  authority_id: string;
  provider_id: string;
  type?: string;
  label?: string;
  enabled?: boolean;
  /** The provider assembly.yaml selects as the platform's sign-in. */
  platform?: boolean;
  authenticator?: {
    type?: string;
    region?: string;
    user_pool_id?: string;
    app_client_id?: string;
    hosted_ui_domain?: string;
    issuer?: string;
    service_client_id?: string;
  };
  /** Mixed mode: the pools this provider trusts besides its own. */
  trusted_providers?: AuthorityPoolRow[];
  /** A server-side login lane and the authenticator it uses. */
  lane?: {
    authenticator_ref?: { authority_id?: string; provider_id?: string; bundle_id?: string };
    scopes?: string[];
    groups_claim?: string;
    return_origins?: string[];
  };
  where?: string;
  /** The provider's block as YAML, secret-bearing keys shown as <unchanged>. */
  yaml?: string;
  /** What auth.type must say when this provider is the platform's sign-in. */
  auth_type?: string;
}

export interface PlatformSwitchOption {
  provider_id: string;
  type?: string;
  label?: string;
  auth_type: string;
  current?: boolean;
  /** The two-line change for assembly.yaml. */
  yaml: string;
}

export interface AuthorityRow {
  authority_id: string;
  label?: string;
  platform?: boolean;
  providers: AuthorityProviderRow[];
}

export interface DiscoveredAuthorityRow {
  authority_id: string;
  provider_id?: string;
  bundle_id?: string;
  label?: string;
  credential_kinds?: string[];
  authenticators?: string[];
  transports?: string[];
}

export interface AuthoritiesDescribeResult {
  ok?: boolean;
  platform?: {
    authority_id?: string;
    provider_id?: string;
    provider_type?: string;
    /** The runtime authenticator built from it: cognito, multi-cognito, oidc, simple. */
    authenticator?: string;
    authenticator_id?: string;
    /** Which descriptor key selected it. */
    selected_by?: string;
    server_side_login?: boolean;
    login_authenticator?: { type?: string; issuer_url?: string; client_id?: string; hosted_ui_domain?: string };
    pools?: AuthorityPoolRow[];
    where?: string;
    switch_options?: PlatformSwitchOption[];
    switch_where?: string;
  };
  authorities?: AuthorityRow[];
  discovered?: DiscoveredAuthorityRow[];
  error?: string;
  message?: string;
}

export interface DescriptorEditResult {
  path?: string;
  backup?: string;
  changed?: string[];
  scope?: string;
  activation?: string;
}

/** The buffer checked: problems as sentences, and the provider as the pane would show it. */
export interface AuthorityProviderValidateResult {
  ok?: boolean;
  valid?: boolean;
  problems?: string[];
  rendered?: AuthorityProviderRow;
  error?: string;
  reason?: string;
  message?: string;
}

/** An applied edit: the refreshed authorities, the edit made, and how it activates. */
export interface AuthorityEditResult extends AuthoritiesDescribeResult {
  edit?: DescriptorEditResult;
  activation?: string;
  publication?: {
    ok?: boolean;
    event_id?: string;
    subscribers?: number;
    error?: string;
    message?: string;
  };
  reason?: string;
  problems?: string[];
}

export interface AuthenticatorMutationResult {
  ok?: boolean;
  authenticator?: AuthenticatorRow;
  removed?: boolean;
  error?: string;
  message?: string;
}

export interface DelegatedToKdcubeClaim {
  claim_id: string;
  label?: string;
  description?: string;
  provider_scopes?: string[];
}

export interface DelegatedToKdcubeConnectorApp {
  connector_app_id: string;
  provider_id: string;
  label?: string;
  /** Operator-authored one-liner shown under the label: what connecting through this app means for the user. */
  description?: string;
  enabled?: boolean;
  client_id?: string;
  redirect_uri?: string;
  allowed_claims?: string[];
}

export interface DelegatedToKdcubeProvider {
  provider_id: string;
  label?: string;
  adapter?: string;
  enabled?: boolean;
  dedicated_connection?: boolean;
  claims?: Record<string, DelegatedToKdcubeClaim>;
  connector_apps?: Record<string, DelegatedToKdcubeConnectorApp>;
}

export interface DelegatedToKdcubeAccount {
  account_id: string;
  provider_id: string;
  connector_app_id?: string;
  external_subject?: string;
  display_name?: string;
  email?: string;
  workspace?: string;
  claims?: string[];
  status?: string;
  has_credential?: boolean;
  credential_status?: string;
  credential_kind?: string;
  credential_refreshable?: boolean;
  credential_expires_at?: number;
  reconnect_required?: boolean;
  credential_message?: string;
  credential_status_at?: string;
  last_error?: string;
  last_error_at?: string;
}

export interface DelegatedToKdcubeCatalogResult {
  ok?: boolean;
  enabled?: boolean;
  providers?: Record<string, DelegatedToKdcubeProvider>;
  accounts?: DelegatedToKdcubeAccount[];
  error?: string;
  message?: string;
}

export interface DelegatedToKdcubeMutationResult {
  ok?: boolean;
  account?: DelegatedToKdcubeAccount;
  removed?: boolean;
  account_id?: string;
  error?: string;
  message?: string;
  /** After a disconnect: whether the provider confirmed that the access it gave has ended. */
  provider_access?: 'ended' | 'not_confirmed';
  /** The provider's own page where the person ends that access. */
  provider_settings_url?: string;
}

export interface DelegatedToKdcubeOAuthStartResult {
  ok?: boolean;
  provider_id?: string;
  connector_app_id?: string;
  authorize_url?: string;
  state_id?: string;
  redirect_uri?: string;
  claims?: string[];
  provider_scopes?: string[];
  error?: string;
  message?: string;
}

// ── provider connections (connections_* ops; registry-driven OAuth) ─────────

// The connections_* ops report failures either as a plain string or as a
// structured {code, message} object — accept both.
export type ConnectionsError = string | { code?: string; message?: string; details?: Record<string, unknown> } | null;

// User-facing claim bundle a provider offers at connect time; picking tiers
// makes the OAuth ask exactly the union of the picked tiers' scopes.
export interface ConnectionsClaimTier {
  id: string;
  label?: string;
  description?: string;
  scopes?: string[];
}

export interface ConnectionsClientApp {
  app_id: string;
  provider: string;
  label?: string;
  enabled?: boolean;
  scopes?: string[]; // the per-app scope ceiling
}

export interface ConnectionsAccount {
  account_id: string;
  provider: string;
  app_id?: string;
  external_user_id?: string;
  display_name?: string;
  email?: string;
  workspace?: string;
  status?: string;
  scope?: string[]; // scopes the provider granted on the last consent
  has_token?: boolean;
  // Present when the provider declares claim_tiers: which tiers the granted
  // scopes fully cover (true = the account already holds that tier).
  tier_coverage?: Record<string, boolean>;
  connected_at?: string;
  updated_at?: string;
}

export interface ConnectionsProviderRow {
  provider: string;
  label?: string;
  enabled?: boolean;
  configured?: boolean;
  connected?: boolean;
  apps?: ConnectionsClientApp[];
  accounts?: ConnectionsAccount[];
  claim_tiers?: ConnectionsClaimTier[]; // display order; [] when the provider offers a single all-in consent
}

export interface ConnectionsCatalogResult {
  ok?: boolean;
  user_id?: string;
  providers?: ConnectionsProviderRow[];
  error?: ConnectionsError;
  message?: string;
}

export interface ConnectionsStartOAuthResult {
  ok?: boolean;
  provider?: string;
  app_id?: string;
  authorize_url?: string;
  state_id?: string;
  redirect_uri?: string;
  error?: ConnectionsError;
  message?: string;
}

export interface ConnectionsDisconnectResult {
  ok?: boolean;
  provider?: string;
  deleted?: boolean;
  accounts?: ConnectionsAccount[];
  error?: ConnectionsError;
  message?: string;
}

// ── delegated access map (admin, read-only) ────────────────────────────────

export interface AccessMapGrant {
  grant: string;
  label?: string;
  description?: string;
  admin_only?: boolean;
  delegable_roles?: string[];
  delegable_permissions?: string[];
}

export interface AccessMapToolRow {
  name: string;
  label?: string;
  description?: string;
  grants: string[];
}

export interface AccessMapNamespaceEntry {
  tool: string;
  operation: string;
  label?: string;
  description?: string;
  grants: string[];
}

export interface AccessMapNamespace {
  namespace: string;
  label?: string;
  description?: string;
  authority_id?: string;
  entries: AccessMapNamespaceEntry[];
  grants: string[];
}

export interface AccessMapResource {
  resource: string;
  label?: string;
  description?: string;
  admin_only?: boolean;
  grants: string[];
  tools: AccessMapToolRow[];
  namespaces: AccessMapNamespace[];
  grant_union: string[];
}

export interface AccessMapProvider {
  provider_id: string;
  label?: string;
  enabled?: boolean;
  connector_apps: { id: string; label?: string; enabled?: boolean; allowed_claims: string[] }[];
  claims: { claim: string; label?: string; description?: string }[];
}

export interface DelegatedAccessMapResult {
  ok?: boolean;
  error?: string;
  message?: string;
  enabled?: boolean;
  grants?: AccessMapGrant[];
  resources?: AccessMapResource[];
  providers?: AccessMapProvider[];
  unknown_grants?: string[];
}

export interface DcrAllowlistResult {
  ok?: boolean;
  error?: string;
  message?: string;
  allowed_redirect_uris?: string[];
  effective_redirect_uris?: string[];
  defaults?: string[];
}
