import { FormEvent, Fragment, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { controlNarrowingRows, controlNarrowingWording, outsideRowKey, outsideRowRemovable, removedOutsideControl, outsideOperationKey, outsideRowOfKey } from './controlNarrowing';
import { bridgeToAdd, bridgeToRemove } from './bridgeTools';
import { CONNECTORS_OWNER_ONLY_NOTE, connectorsOwnerOnly, isConnectorResource } from './connectorOwnership';
import {
  DESCRIPTOR_CONTROL_ACCOUNTS_NOTE,
  cardTakesAccountBinding,
  familyRouteResources,
  isDescriptorControlCard,
  withoutFamilyRoutes,
} from './userOwnedResources';
import { useAppDispatch, useAppSelector } from '../../app/hooks';
import { PaneGroup } from '../../components/Pane';
import { CopyButton, DoorRef } from '../../components/CopyControls';
import { operationUrl, publicMcpUrl } from '../../api/client';
import { subscribeConnectionHubEvents } from '../../api/dataBus';
import { DelegatedResourceCatalog, operationRows } from './DelegatedResourceCatalog';
import { AgentCardConsentReview } from './AgentCardConsentReview';
import { agentJoin, agentMay } from './agentJoin';
import { projectAccountsOn, startsOn } from '../projectAccounts/cardSwitch';
import { chooseProjectAccounts } from '../projectAccounts/chooseProjectAccounts';
import { ProjectAccountsSwitch } from '../projectAccounts/ProjectAccountsSwitch';
import { decisionProblem } from './consentProblem';
import {
  agentCardConsentRequest,
  agentCardResolutionMessage,
  controlNamedOperations,
  isHostedAgentClient,
  operationInControl,
  resolveAgentCard,
} from './agentCardConsent';
import { MANAGED_GRANT_NOTE, MANAGED_OPERATION_NOTE, managedGrantsOf, withManagedGrantsAsHeld } from './managedGrants';
import {
  ApplicationApiCatalog,
  useApplicationApiCatalog,
} from './ApplicationApiCatalog';
import { ConversationTargetPicker } from './ConversationTargetPicker';
import {
  cardConversationTargets,
  withConversationTargets,
} from './conversationTargets';
import {
  agentCapabilitySelectionFromMap,
  agentCapabilitySelectionMap,
  cardAgentCapabilityAuthority,
  cardAgentCapabilityDefaults,
  cardAgentDescriptorTarget,
  cardAgentCapabilityMetadata,
  cardAgentCapabilitySelection,
  isAgentDescriptorControl,
  descriptorOpenActions,
  type AgentCapabilitySelection,
} from './agentCapabilitySelection';
import { AgentCapabilityPolicyView } from './AgentCapabilityPolicyView';
import { changedEditorCardProperties } from './cardEditorProperties';
import {
  agentCapabilityCardLifecycle,
  isAgentCapabilityCard,
} from './agentCardLifecycle';
import {
  APPLICATION_API_RESOURCE,
  PLATFORM_ROLE_PREFIX,
  applicationOperationPropertiesForSelection,
  applicationOperationRolePolicy,
  changeApplicationDefaultRole,
  changeApplicationOperationRole,
  delegableApplicationRoles,
  removeApplicationOperationRole,
  seedApplicationOperationRolePolicy,
  unavailableApplicationPolicyRoles,
  unselectedApplicationOperationOverrides,
  type ApplicationOperationRolePolicy,
} from './applicationOperationRoles';
import { GrantFilterControls, GrantFilterInfo, GrantFilterSettings } from './GrantFilterBar';
import { InvocationPolicyControl, OperationInvocationChoice } from './InvocationControls';
import { FoldedChipRow } from '../../components/ChipFold';
import { ConfirmDialog } from '../../components/ConfirmDialog';
import { InfoMark } from '../../components/InfoMark';
import { ModalLayer } from '../../components/ModalLayer';
import { CARD_GROUP_OPTIONS, correlatedCardLabel, groupCards, type CardGroupBy } from './cardGroups';
import { controlCardLabel, controlCardNoun } from './controlCardKind';
import { groupClaimsByService } from '../../components/claimGroups';
import { SecretResourceSelector } from './SecretResourceSelector';
import {
  RemovedResourceStub,
  ResourceDriftReview,
  ResourceOfferPicker,
  ResourceSectionHead,
} from './ResourceEditorParts';
import {
  catalogTemplateRows,
  editedResourceKeys,
  materializeSelectionRouteGrants,
  operationHelpText,
  orderResourceSelection,
  retainOperationsWithSelectedClaims,
  resourceSelectionHasAuthority,
  resourceSelectionIndex,
  saveProblemText,
  saveProblems,
  seedEditResourceOperations,
  toggleAccepted,
} from './resourceEditing';
import {
  focusedGrantArgs,
  pendingChoiceRequested,
  pendingFocusedIdentity,
  pendingGrantAccessId,
  pendingPresetMode,
  splitEditedOperations,
  submittedInvocationModes,
  withDefaultInvocationModes,
  type InvocationMode,
  heldModeChanges,
  undecidedPolicyMessage,
} from './invocationChoice';
import {
  isBroadSecretResource,
  secretResourceLabel,
} from './secretResourceSelection';
import {
  agentGroupMatches,
  clientMetadataKeys,
  compareAgentGroups,
  compareRecords,
  DEFAULT_GRANT_FILTER,
  credentialReach,
  recordKind,
  recordState,
  isUnfiltered,
  metadataValueText,
  recordMatches,
  type GrantFilter,
  type GrantFilterContext,
} from './grantFilter';
import {
  commonOperationGrants,
  doorGrantsForOperation,
  onceUsedUp,
  pendingCatalogResource,
  pendingOuterApprovalReady,
  pendingServiceApprovalReady,
  pendingSelectionStatus,
  proposeExactAccountClaim,
  resolvePendingOuterCapability,
  resolvePendingServiceCapability,
} from './pendingGrantProjection';
import type { PendingSelectionStatus } from './pendingGrantProjection';
import { isPolicyPending } from './focusedGrantRecovery';
import type {
  DelegatedAccessNamedServiceOperations,
  DelegatedAccessRecord,
  DelegatedAccessResourceOption,
  DelegatedAccessResourceOperations,
  DelegatedAccessStoredNamedServices,
  DelegatedCatalogDrift,
  DelegatedOutsideControl,
  DelegatedAgentSyncRefusal,
  DelegatedDescriptorPublication,
  DelegatedControlCardAuthority,
  DelegatedControlCardBinding,
  DelegatedInvocationPolicy,
  DelegatedToKdcubeAccount,
} from '../../api/types';
import { CardRuntimeIdentityFields, RuntimeIdentityFields } from './CardRuntimeIdentity';
import {
  clearIssuedDelegatedAccess,
  createDelegatedAccess,
  grantAgentAccess,
  loadControlCard,
  restoreFocusedCard,
  retireControlReads,
  loadDelegatedAccess,
  readInvocationPolicies,
  retryPolicyReads,
  renewDelegatedAccess,
  revokeDelegatedAccess,
  updateAgentCapabilitySelection,
  returnControlToDescriptor,
  updateDelegatedAccess,
  loadProjectAgentCard,
} from './delegatedAccessSlice';
import {
  approveOAuthConsent,
  CONSENT_CATALOG_CHANGED_NOTICE,
  consentCatalogChanged,
  denyOAuthConsent,
  loadOAuthConsentDraft,
  oauthConsentId,
  type OAuthConsentDraft,
} from './oauthConsent';
import {
  accessCardFocusRequest,
  accessCardFocusRequestsEdit,
  controlFocusKey,
  findAccessCardFocus,
  freshestCard,
  staleEdit,
  matchesAccessCardFocus,
  PROJECT_RESTARTING_MESSAGE,
  isProjectHostRestarting,
  isRequestLimitRefusal,
  unavailableAccessCardMessage,
  linkedControlOpenOutcome,
  type LinkedControlSwitch,
  unmatchedAccessCardFocusState,
  FOCUS_PARAM_KEYS,
} from './accessCardFocus';
import { defaultsSeedRecord, grantedBeyondDefaults } from './hostedAgentDefaults';
import {
  CONTROL_OPEN_READ_SECONDS,
  CONTROL_OPEN_TIMEOUT_MESSAGE,
  catalogPinAtStart,
  controlFocusRead,
  isStaleEditRefusal,
  onPendingTooLong,
  NOTHING_TO_SAVE_MESSAGE,
  isNothingToSave,
  pinAfterRefusal,
  pinAtStart,
  withLinkedOperation,
} from './cardFreshness';
import { DESCRIPTOR_CONTROL_CHANGED, descriptorPublicationNotice } from './descriptorPublication';
import {
  linkedControlOpenTarget,
  projectPersonControlCoordinates,
  applicationHolder,
} from './projectPersonControl';
import {
  agentOnlyOnPersonCard, catalogDriftForPersonCard, hiddenHeldGrants, namedServicesShownOnPersonCard, namedServicesShownOnPersonMyCard,
  notOfferedOnPersonCard, resourcesForPersonCard, resourcesForPersonMyCard,
  splitAgentOnly, visibleOperations,
} from './personCardOperations';
import { cardDetailFacts, cardFaceTitle, cardKindWord, type CardDetailFact } from './cardFace';
import { callerEditNote, cardOwnerView, controlIssuerLabel, isPersonIssuer, personControlCardHolder, personControlCardTitle, providerAccountsSummary, readableCardLabel } from './cardLabels';
import { detailedCardOffersEdit } from './cardActions';
import { policiesToRead, policiesUnreadReason } from './invocationPolicyReads';
import {
  delegatedAccessRevokePayload,
  isRevokeLookAgain,
} from './delegatedAccessRevoke';
import {
  projectAgentCardFocus,
  projectAgentCardUpdateTarget,
} from './projectAgentCard';
import { cardPermissionUnknown, cardReadOnlyReason, cardSaveBlockedReason } from './cardEditability';
import {
  projectControlCardUpdateTarget,
} from './projectControlCard';
import {
  authorityAccountCount,
  controlKeepsCallerOperation,
  externalMcpSwitchDecides,
  authorityNamedOperationCount,
  authorityOuterOperationCount,
  authorityResourceKeys,
  compositionRowState,
  controlSnapshotMetadata,
  composeControlCardAuthority,
  outerOperationsExcludedByControl,
  type CompositionRowState,
  type ControlCompositionMode,
} from './controlCardPreview';
import { renderOperationGroups } from './OperationGroups';
import { MyCardGithubSection } from './MyCardGithubSection';
import { isMyCard, myCardProjectRef } from './myCardGithub';
import { accessCardsState, approveWaitLine as composeApproveWaitLine, consentDraftWaitLine } from '../../app/startupWait';
import { useElapsedSeconds } from '../../app/useElapsedSeconds';

interface EffectiveCompositionView {
  mode: ControlCompositionMode;
  control: DelegatedControlCardAuthority;
  effective: DelegatedControlCardAuthority;
  controlLabel: string;
}

/** Whether a resource card matches a catalog search: its label/id, its grants
 *  (tokens and their vocabulary labels), its operations, and its named-service
 *  namespaces/tools all count — matching keeps the WHOLE card so the row stays
 *  understandable in context. */
// One sentence per section of the editor, behind an info mark.
const HELP_PERMISSIONS = 'Permission groups published by this service. Each row names an API area; tick only the actions this card may use.';
const HELP_TOOLS = 'Tools published by this service. Select a tool, then choose whether it remains available or is consumed after one run.';
const HELP_RESOURCE = 'One service or API on this access card. Expand it to review its permissions, tools, service actions, and connected-account requirements.';
const KDCUBE_AGENT_CARD_CATEGORIES = [
  'tool_groups',
  'tools',
  'skills',
  'models',
  'instruction_profiles',
  'resource_families',
  'subagents',
];
function readableIdentifier(value: string): string {
  const text = String(value || '').trim();
  if (!text) return '';
  return text
    .replace(/[_:.]+/g, ' ')
    .replace(/\s+/g, ' ')
    .replace(/^\w/, (letter) => letter.toUpperCase());
}

function resourceMatchesQuery(
  item: DelegatedAccessResourceOption,
  query: string,
  grantOptionByName: Map<string, { label?: string; description?: string } | undefined>,
): boolean {
  const q = query.trim().toLowerCase();
  if (!q) return true;
  const haystack: string[] = [item.label || '', item.resource];
  (item.grants || []).forEach((grant) => {
    const option = grantOptionByName.get(grant);
    haystack.push(grant, option?.label || '', option?.description || '');
  });
  (item.operations || []).forEach((operation) => {
    haystack.push(operation.name, operation.label || '', operation.description || '', ...(operation.grants || []));
  });
  (item.named_services || []).forEach((ns) => {
    haystack.push(ns.namespace, ns.label || '', ns.description || '');
    Object.entries(ns.tools || {}).forEach(([tool, option]) => {
      haystack.push(tool, option.label || '', option.description || '', ...(option.grants || []));
    });
  });
  return haystack.some((text) => text.toLowerCase().includes(q));
}

/** Human parts of a `kdcube-agent:<app>:<agent>` client id — the agent and the
 *  app it lives in, version tag stripped from the app for display. */
function parseAgentClientId(clientId: string): { agent: string; app: string } | null {
  const parts = String(clientId || '').split(':');
  if (parts[0] !== 'kdcube-agent' || parts.length < 3) return null;
  const app = parts[1].replace(/@.+$/, '');
  return { agent: parts.slice(2).join(':'), app };
}

type PendingAgentGrant = {
  clientId: string;
  accessId?: string;
  resource: string;
  claims: string[];
  // A per-account ask (the account can do it, this agent is not bound): the
  // exact account + claim proposed by the denial. It is selected only on that
  // account and remains pending until the user submits the grant.
  accountId?: string;
  accountClaim?: string;
  // The inner capability the refused call wanted. Approval grants this one
  // operation, not everything its claims allow.
  namespace?: string;
  operation?: string;
  // The MCP/REST operation on the protected resource itself. This is
  // intentionally separate from a named-service namespace operation.
  outerOperation?: string;
  invocationPolicy?: string;
  invocationChangeId?: string;
  requestBound?: boolean;
  requestDigest?: string;
  requestApprovalTicket?: string;
  requestCardRevision?: number;
  requestAuthorityRevision?: string;
  approvalContext?: Record<string, string>;
};

function PendingStatus({ status }: { status: PendingSelectionStatus }) {
  if (!status) return null;
  const state = status === 'Already granted'
    ? 'granted'
    : status === 'Pending - not granted yet' || status === 'Used once, approve again'
      ? 'pending'
      : 'required';
  return <span className="pending-selection-status" data-state={state}>{status}</span>;
}

function invocationPolicyFor(
  item: DelegatedAccessRecord,
  resource: string,
  operation: string,
): DelegatedInvocationPolicy | undefined {
  return (item.invocation_policies || []).find((policy) => (
    policy.authority.resource === resource
    && policy.authority.surface === 'outer'
    && policy.authority.operation === operation
    && !policy.authority.account
  ));
}

function invocationPolicyRows(item: DelegatedAccessRecord): string[] {
  return (item.invocation_policies || []).map((policy) => {
    if (policy.mode === 'always') return `${policy.authority.operation}: always`;
    return `${policy.authority.operation}: ${policy.remaining === 1 ? 'once' : 'once, used'}`;
  });
}


function pendingAgentGrantFromParams(get: (key: string) => string): PendingAgentGrant | null {
  if (get('pending_agent_grant') !== '1') return null;
  // W1018 A: a request marked for the agent's own Card, or any hosted agent's
  // request (operator: "all must go via card"), opens Card consent review
  // instead; the pending pane never renders or commits for a hosted caller.
  if (['1', 'true'].includes(get('agent_card_consent').trim().toLowerCase())) return null;
  if (isHostedAgentClient(get('agent_client_id'))) return null;
  const clientId = get('agent_client_id').trim();
  const accessId = get('access_id').trim();
  const resource = get('resource').trim();
  if (!clientId || !resource) return null;
  const claims = get('claims').split(',').map((item) => item.trim()).filter(Boolean);
  const accountId = get('account_id').trim();
  const accountClaim = get('account_claim').trim();
  const namespace = get('namespace').trim();
  const operation = get('operation').trim();
  const outerOperation = get('outer_operation').trim();
  const invocationPolicy = get('invocation_policy').trim();
  const invocationChangeId = get('invocation_change_id').trim();
  const requestBound = get('request_bound').trim() === '1';
  const requestDigest = get('request_digest').trim();
  const requestApprovalTicket = get('request_approval_ticket').trim();
  const requestCardRevision = Number.parseInt(get('request_card_revision').trim(), 10);
  const requestAuthorityRevision = get('request_authority_revision').trim();
  const approvalApplicationId = get('approval_application_id').trim();
  return {
    clientId,
    accessId: accessId || undefined,
    resource,
    claims,
    accountId: accountId || undefined,
    accountClaim: accountClaim || undefined,
    namespace: namespace || undefined,
    operation: operation || undefined,
    outerOperation: outerOperation || undefined,
    invocationPolicy: invocationPolicy || undefined,
    invocationChangeId: invocationChangeId || undefined,
    requestBound,
    requestDigest: requestDigest || undefined,
    requestApprovalTicket: requestApprovalTicket || undefined,
    requestCardRevision: Number.isFinite(requestCardRevision) ? requestCardRevision : undefined,
    requestAuthorityRevision: requestAuthorityRevision || undefined,
    approvalContext: approvalApplicationId
      ? { application_id: approvalApplicationId }
      : undefined,
  };
}

/** The pending per-agent grant a chat consent card carries here — as the
 *  `connections.hub.open` command's params passed down as PROPS (an embedded
 *  frame may not allow URL mutation), or as `pending_agent_grant` URL params
 *  on a direct deep link. Props win. */
function pendingAgentGrantRequest(openParams?: Record<string, string>): PendingAgentGrant | null {
  if (openParams) {
    const fromProps = pendingAgentGrantFromParams((key) => String(openParams[key] ?? ''));
    if (fromProps) return fromProps;
  }
  try {
    const p = new URLSearchParams(window.location.search);
    return pendingAgentGrantFromParams((key) => p.get(key) ?? '');
  } catch {
    return null;
  }
}

const ttlOptions = [
  { value: 3600, label: '1 hour' },
  { value: 12 * 3600, label: '12 hours' },
  { value: 7 * 24 * 3600, label: '7 days' },
];

function formatDate(seconds?: number): string {
  if (!seconds) return '';
  try {
    return new Date(seconds * 1000).toLocaleString();
  } catch {
    return '';
  }
}

/** A DCR client registers one fixed name — every Claude Code connector arrives
 *  as "Claude". The door it is connected to is what tells two connections
 *  apart, so the card title carries a short door alias derived from the
 *  grant's resource (".../mcp/productivity" -> "productivity"). */
function doorAlias(resource?: string): string {
  if (!resource) return '';
  const path = resource.replace(/[?#].*$/, '').replace(/\*+$/, '').replace(/\/+$/, '');
  const match = path.match(/\/mcp\/([^/]+)$/);
  return match ? match[1] : '';
}

/** The governing door of a single-resource OAuth app. A multi-resource client
 *  may have entered authorization through an endpoint too, but that endpoint
 *  delivers its credential and does not limit the card to one door. */
function clientDoorFor(item: DelegatedAccessRecord): string {
  if (item.source !== 'oauth' || credentialReach(item) !== 'single_resource') return '';
  if (item.entry_resource) return item.entry_resource;
  const resources = Object.keys(item.resource_grants || {}).filter((resource) => resource !== '*');
  return resources.find((resource) => !resource.startsWith('urn:connection-hub:remote-mcp:')) || resources[0] || '';
}

function callerLabel(item: DelegatedAccessRecord): string {
  if (item.source === 'control') return controlCardLabel(item);
  const kind = recordKind(item);
  if (kind === 'agent') return 'hosted agent';
  if (kind === 'client') return 'connected client';
  if (kind === 'oauth') return 'connected app';
  return 'issued token';
}

function callerNoun(item: DelegatedAccessRecord): string {
  if (item.source === 'control') return controlCardNoun(item);
  const kind = recordKind(item);
  if (kind === 'agent') return 'this agent';
  if (kind === 'client') return 'this client';
  if (kind === 'oauth') return 'this app';
  return 'this token';
}

function callerBadgeClass(item: DelegatedAccessRecord): string {
  if (item.source === 'control') return 'badge-neutral';
  const kind = recordKind(item);
  if (kind === 'agent') return 'badge-agent';
  if (kind === 'client') return 'badge-client';
  if (kind === 'oauth') return 'badge-app';
  return 'badge-neutral';
}

/** Card resources with the client's door first, the rest in stored order. */
function orderedDoors(item: DelegatedAccessRecord, clientDoor: string): string[] {
  const resources = Object.keys(item.resource_grants || {});
  if (!clientDoor || !resources.includes(clientDoor)) return resources;
  return [clientDoor, ...resources.filter((resource) => resource !== clientDoor)];
}

/** How many granted-access cards render before "show more". */
const GRANT_PAGE_SIZE = 5;

/** One labelled row of a grant card: small-caps key on the left, value right. */
function Field({
  label,
  children,
  wide = false,
}: {
  label: string;
  children: React.ReactNode;
  wide?: boolean;
}) {
  const wideClass = wide ? ' card-field--wide' : '';
  return (
    <>
      <span className={`card-field-label${wideClass}`}>{label}</span>
      <span className={`card-field-value${wideClass}`}>{children}</span>
    </>
  );
}

function ClientMetadataDetails({ metadata }: { metadata?: Record<string, unknown> }) {
  const entries = Object.entries(metadata || {}).sort(([left], [right]) => (
    left.localeCompare(right, undefined, { sensitivity: 'base' })
  ));
  if (!entries.length) return null;
  return (
    <details className="client-metadata">
      <summary>
        Client metadata <span className="account-sub">{entries.length}</span>
      </summary>
      <div className="client-metadata__body">
        <div className="client-metadata__note">Reported by the client; not access authority.</div>
        <dl className="client-metadata__rows">
          {entries.map(([key, value]) => (
            <Fragment key={key}>
              <dt>{key}</dt>
              <dd>{metadataValueText(value)}</dd>
            </Fragment>
          ))}
        </dl>
      </div>
    </details>
  );
}

/** Read-only claim/permission tokens. */
function ChipRow({ entries, title }: { entries: string[]; title?: (entry: string) => string | undefined }) {
  return (
    <span className="chip-row">
      {entries.map((entry) => (
        <code className="claim-chip" key={entry} title={title?.(entry)}>{entry}</code>
      ))}
    </span>
  );
}

/** One request block: a labelled, copyable command. */
function ScriptBlock({ title, script, note }: { title: string; script: string; note?: string }) {
  return (
    <div className="script-block">
      <div className="script-pop-head">
        <span>{title}</span>
        <CopyButton value={script} label="Copy command" />
      </div>
      <pre className="script-pop-body">{script}</pre>
      {note ? <p className="script-pop-note">{note}</p> : null}
    </div>
  );
}

/** What this card's caller can be done TO from a script, with its identifiers
 *  already inlined. Revocation names the displayed access id and revision;
 *  a conflict requires a fresh read and human confirmation. A grant can also be
 *  EDITED in place, up or down: the card is the authority the guard resolves
 *  live, so the submitted claim set takes effect on that caller's very next
 *  call, on the credential it already holds. A caller with a stable client identity (a
 *  connected app, a hosted agent) narrows through the agent-grant op keyed on
 *  its client id; a manual automation narrows through the automation-update op
 *  keyed on its access id — same card-is-authority idea, and the token the
 *  operator copied stays valid either way. */
function RevokeScript({ item }: { item: DelegatedAccessRecord }) {
  const [open, setOpen] = useState(false);
  useEffect(() => {
    if (!open) return undefined;
    const onKey = (event: KeyboardEvent) => { if (event.key === 'Escape') setOpen(false); };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [open]);
  const accessId = item.access_id;
  const isManual = item.source === 'manual';
  const [resource, claims] = Object.entries(item.resource_grants || {})[0] || ['', []];
  const canNarrow = Boolean(resource) && (isManual || Boolean(item.client_id));
  const revoke = [
    `curl -s -X POST \\`,
    `  "${operationUrl('delegated_access_revoke')}" \\`,
    `  -H "Authorization: Bearer $TOKEN" \\`,
    `  -H 'Content-Type: application/json' \\`,
    `  -d '${JSON.stringify(delegatedAccessRevokePayload(accessId, item.card_revision))}'`,
  ].join('\n');
  // A manual automation is narrowed by rewriting its CARD (keyed on access id):
  // the whole grant map is replaced, so the token it already holds keeps working
  // with the smaller scope. A client-identified caller narrows through the
  // agent-grant op instead. Both are the same "the card is what the guard reads
  // live" idea.
  const narrowManual = [
    `curl -s -X POST \\`,
    `  "${operationUrl('delegated_access_update')}" \\`,
    `  -H "Authorization: Bearer $TOKEN" \\`,
    `  -H 'Content-Type: application/json' \\`,
    `  -d '{`,
    `    "access_id": "${accessId}",`,
    `    "resource_grants": {"${resource}": ${JSON.stringify(claims)}}`,
    `  }'`,
  ].join('\n');
  const narrowAgent = [
    `curl -s -X POST \\`,
    `  "${operationUrl('delegated_agent_grant_create')}" \\`,
    `  -H "Authorization: Bearer $TOKEN" \\`,
    `  -H 'Content-Type: application/json' \\`,
    `  -d '{`,
    `    "client_id": "${item.client_id}",`,
    `    "resource": "${resource}",`,
    `    "claims": ${JSON.stringify(claims)},`,
    `    "replace": true`,
    `  }'`,
  ].join('\n');
  const narrow = !canNarrow ? '' : isManual ? narrowManual : narrowAgent;
  const script = revoke;
  // Renewal from a script, the same two ways as the buttons: a manual token
  // is reissued (the response carries the new token once), a connected app is
  // prolonged (nothing on the client changes).
  const renewCommand = (mode: 'reissue' | 'prolong') => [
    `curl -s -X POST \\`,
    `  "${operationUrl('delegated_access_renew')}" \\`,
    `  -H "Authorization: Bearer $TOKEN" \\`,
    `  -H 'Content-Type: application/json' \\`,
    `  -d '{"access_id": "${accessId}", "mode": "${mode}"}'`,
  ].join('\n');
  const canReissue = isManual;
  const canProlong = item.source === 'oauth';
  return (
    <>
      <button
        type="button"
        className="icon-btn"
        onClick={() => setOpen((v) => !v)}
        title="Revoke from a script"
        aria-label="Revoke from a script"
        aria-expanded={open}
      >
        <svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true">
          <circle cx="8" cy="8" r="6.4" fill="none" stroke="currentColor" strokeWidth="1.4" />
          <path d="M8 7.2v4" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" />
          <circle cx="8" cy="4.9" r="0.85" fill="currentColor" />
        </svg>
      </button>
      {open ? (
        // A dialog, not inline content: the commands are wide and the card's
        // action column is narrow — rendering them in place stretched the whole
        // card. Fixed positioning keeps the layout untouched.
        <ModalLayer>
          <div
            className="script-modal"
            role="dialog"
            aria-modal="true"
            aria-label="Manage this caller from a script"
            onClick={() => setOpen(false)}
          >
            <div className="script-dialog" onClick={(event) => event.stopPropagation()}>
            <div className="script-dialog-head">
              <div>
                <div className="script-dialog-title">Manage this caller from a script</div>
                <div className="script-dialog-sub">{item.label || item.access_id}</div>
              </div>
              <button
                type="button"
                className="icon-btn"
                onClick={() => setOpen(false)}
                title="Close"
                aria-label="Close"
              >
                <svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true">
                  <path d="M4 4l8 8M12 4l-8 8" fill="none" stroke="currentColor"
                        strokeWidth="1.6" strokeLinecap="round" />
                </svg>
              </button>
            </div>
            {canNarrow ? (
              <ScriptBlock
                title="Edit this caller's access"
                script={narrow}
                note="Set the claims to exactly what you want, more or fewer. The list becomes the record and applies on this caller's next call."
              />
            ) : null}
            {canReissue ? (
              <ScriptBlock
                title="Reissue the token"
                script={renewCommand('reissue')}
                note={'Works on an expired card too. The response carries the new token once; the previous one stops working. Add "ttl_seconds" to choose a lifetime; the default is the previous one.'}
              />
            ) : null}
            {canProlong ? (
              <ScriptBlock
                title="Prolong the credential"
                script={renewCommand('prolong')}
                note={'Extends the credential the client holds, while it has not ended. Nothing on the client changes. It then stays while the client uses it. With "ttl_seconds" (7 days at most) the access ends at that time, even while the client uses it; an installation that can\'t hold such an end refuses it.'}
              />
            ) : null}
            <ScriptBlock
              title="Revoke"
              script={script}
              note="$TOKEN is a credential allowed to call this deployment's operations. A revision conflict requires a fresh Card read and confirmation; never retry this command with a replacement revision automatically."
            />
            </div>
          </div>
        </ModalLayer>
      ) : null}
    </>
  );
}

/** A copyable identifier under a card title — truncated to one line, full value
 *  on hover. The client id identifies the caller, an access id identifies an
 *  issued token, and a card id is the stable authority record across revisions. */
function ClientIdRef({ value, kind }: { value: string; kind: 'client' | 'access' | 'card' }) {
  const label = kind === 'access' ? 'access id' : kind === 'card' ? 'card id' : 'client id';
  return (
    <span className="id-ref" title={`${label}: ${value}`}>
      <span className="id-kind">{label}</span>
      <code className="id-value">{value}</code>
      <CopyButton value={value} label={`Copy ${label}`} />
    </span>
  );
}

/** W1150 (the operator, 5 Dec 2026, with the panel opened from a project): ids and addresses are for those who
 *  need them, not a card's face. A card carries them in one closed Details; nothing shows when it has none. */
function CardDetails({ ids, doors, facts = [] }: {
  ids: { value: string; kind: 'client' | 'access' | 'card' }[];
  doors: string[];
  /** W1150 part 2: what left the card's face (its reference, its reach, the runtime identity), labelled. */
  facts?: CardDetailFact[];
}) {
  const shownIds = ids.filter((id) => Boolean(id.value));
  const shownDoors = doors.filter((door) => Boolean(door) && door !== '*');
  const shownFacts = facts.filter((fact) => Boolean(fact.value));
  if (!shownIds.length && !shownDoors.length && !shownFacts.length) return null;
  return (
    <details className="card-id-details">
      <summary>Details</summary>
      {shownFacts.map((fact) => (
        <span className="id-ref" key={`${fact.label}:${fact.value}`} title={`${fact.label}: ${fact.value}`}>
          <span className="id-kind">{fact.label}</span>
          <code className="id-value">{fact.value}</code>
        </span>
      ))}
      {shownIds.map((id) => <ClientIdRef key={`${id.kind}:${id.value}`} value={id.value} kind={id.kind} />)}
      {shownDoors.map((door) => <DoorRef key={door} value={door} />)}
    </details>
  );
}

/** A service can expose hundreds of operations, so the card shows the COUNT
 *  and keeps the list folded away; opening reveals it as chips, and it folds
 *  back with the same control. */
function CountFold({ entries, noun }: { entries: string[]; noun: string }) {
  const [open, setOpen] = useState(false);
  if (!entries.length) return null;
  return (
    <span className="count-fold">
      <button type="button" className="inline-more" onClick={() => setOpen((v) => !v)}>
        {open ? '▾' : '▸'} {entries.length} {noun}{entries.length === 1 ? '' : 's'}
      </button>
      {open ? <ChipRow entries={entries} /> : null}
    </span>
  );
}

/** Shown before the choices of every device login. An agent the board starts is approved here too, so the first sentence
 *  covers what the person asked their agents to do; and not every place that starts a device login shows its code. */
export const DEVICE_LOGIN_NOTICE =
  'Approve only if you started this yourself just now, or asked your agents to. If somebody sent you this link, choose Deny.';
export const DEVICE_LOGIN_CODE_NOTICE = 'If a code is shown where you started this, it must be the same.';

function DeviceLoginNotice({ code }: { code: string }) {
  return (
    <div className="note note-warning oauth-device-notice" data-testid="device-login-notice">
      <p>{DEVICE_LOGIN_NOTICE}</p>
      <p>Code <strong><code>{code}</code></strong>. {DEVICE_LOGIN_CODE_NOTICE}</p>
    </div>
  );
}

/** Beside Approve while the list of what an agent may do isn't all in view: how much, its first groups by name, and that
 *  there is more to read. */
function agentMayMore(may: { label: string; actions: readonly string[] }[]): string {
  const actions = may.reduce((sum, row) => sum + row.actions.length, 0);
  const named = (may.length > 3 ? may.slice(0, 2) : may).map((row) => row.label).join(', ');
  const rest = may.length > 3 ? ` and ${may.length - 2} more groups` : '';
  return `It may do ${actions} ${actions === 1 ? 'thing' : 'things'}: ${named}${rest}. Scroll to read them all.`;
}

/** The row of answers at the lower edge, and whether the end of a list above it has come out from behind it. The row's
 *  real height counts: a message or large text makes it higher. */
function useAnswerRow(): { row: (node: HTMLElement | null) => void; end: (node: HTMLElement | null) => void; reached: boolean } {
  const [row, setRow] = useState<HTMLElement | null>(null);
  const [end, setEnd] = useState<HTMLElement | null>(null);
  const [reached, setReached] = useState(false);
  useEffect(() => {
    if (!row) return;
    let seen: IntersectionObserver | null = null;
    const measure = () => {
      const height = Math.ceil(row.getBoundingClientRect().height);
      row.parentElement?.style.setProperty('--answer-row', `${height}px`);
      seen?.disconnect();
      if (!end) return;
      // The page is often a frame in another page: without `root` the margin would count from the outer window's edge.
      seen = new IntersectionObserver((entries) => {
        const last = entries[entries.length - 1];
        setReached(last.isIntersecting || last.boundingClientRect.top < 0);
      }, { root: document, rootMargin: `0px 0px -${height}px 0px` });
      seen.observe(end);
    };
    const size = new ResizeObserver(measure);
    size.observe(row);
    return () => { size.disconnect(); seen?.disconnect(); };
  }, [row, end]);
  return { row: setRow, end: setEnd, reached };
}

function OAuthCardRequest({ draft }: { draft: OAuthConsentDraft }) {
  const clientName = draft.client.client_name || draft.client.client_id;
  const registration = draft.trusted ? 'registered client' : 'client-published metadata';
  const multiResource = draft.catalog_scope.mode === 'full';
  const deviceAuthorization = draft.device_authorization;
  return (
    <div className="oauth-card-request">
      <div className="oauth-card-request__head">
        <div>
          <div className="form-title">{clientName}</div>
          <p className="muted">Compose the Connection Hub card this client will receive.</p>
        </div>
        <span className="oauth-card-request__badges">
          <span className={`badge ${multiResource ? 'badge-client' : 'badge-app'}`}>
            {multiResource ? 'connected client' : 'connected app'}
          </span>
          {deviceAuthorization ? <span className="badge badge-reach">device login</span> : null}
          <span className="badge badge-reach">{multiResource ? 'multi-resource' : 'single-resource'}</span>
        </span>
      </div>
      <dl className="oauth-card-request__facts">
        <dt>Client</dt>
        <dd><code>{draft.client.client_id}</code></dd>
        {draft.client.client_uri ? (
          <>
            <dt>Client site</dt>
            <dd><a href={draft.client.client_uri} target="_blank" rel="noreferrer">{draft.client.client_uri}</a></dd>
          </>
        ) : null}
        <RuntimeIdentityFields
          clientMetadata={draft.client.client_metadata}
          owner={draft.grantor.label || draft.grantor.subject}
          ownerTitle={draft.grantor.subject}
          layout="facts"
        />
        {draft.entry_door.label || draft.entry_door.resource ? (
          <>
            <dt>{multiResource ? 'Authorization route' : 'Entry service'}</dt>
            <dd>
              <strong>{draft.entry_door.label || 'Service endpoint'}</strong>
              {draft.entry_door.resource ? <DoorRef value={draft.entry_door.resource} /> : null}
            </dd>
          </>
        ) : null}
        <dt>Requested authority</dt>
        <dd><ChipRow entries={draft.oauth.requested_scopes} /></dd>
        {deviceAuthorization ? (
          <>
            <dt>Device code</dt>
            <dd><code>{deviceAuthorization.user_code}</code></dd>
            <dt>Completion</dt>
            <dd>Returns to the requesting terminal</dd>
          </>
        ) : (
          <>
            <dt>Returns to</dt>
            <dd><code>{draft.oauth.redirect_host || draft.oauth.redirect_uri}</code></dd>
          </>
        )}
      </dl>
      <div className="oauth-card-request__registration">{registration}</div>
      <ClientMetadataDetails metadata={draft.client.client_metadata} />
      {draft.account_requirements.providers.length ? (
        <div className="oauth-card-request__requirements">
          <div className="account-title">Accounts used by the requested access</div>
          {draft.account_requirements.providers.map((provider) => (
            <div className="oauth-account-requirement" key={provider.provider_id}>
              <div>
                <strong>{provider.provider_label}</strong>
                <span className={`badge ${provider.status === 'connected' ? 'badge-ok' : 'badge-warn'}`}>
                  {provider.status === 'connected'
                    ? 'connected'
                    : provider.status === 'needs_access'
                      ? 'needs more access'
                      : 'not connected'}
                </span>
              </div>
              {provider.needed_claims.length ? <ChipRow entries={provider.needed_claims} /> : null}
              {provider.accounts.length ? (
                <div className="account-sub">
                  {provider.accounts.map((account) => account.label || account.account_id).join(', ')}
                </div>
              ) : null}
              {provider.connect_url && provider.status !== 'connected' ? (
                <a href={provider.connect_url} target="_blank" rel="noreferrer">
                  {provider.status === 'needs_access' ? 'Approve account access' : 'Connect account'}
                </a>
              ) : null}
            </div>
          ))}
        </div>
      ) : null}
    </div>
  );
}

/** The stored selection has three forms and only one of them is a map. A
 *  wildcard names no operations to list — it means whatever the acknowledged
 *  catalog offers — so it yields no rows here and the caller says so in words. */
function isWildcardNamedServices(
  selection: DelegatedAccessRecord['named_service_operations'],
): boolean {
  return typeof selection === 'string';
}

/** What the card covers, for display and for seeding the editor.
 *
 *  The stored selection answers this only when it is an exact map. A wildcard
 *  and a pre-encoding record name no operations of their own, so the server
 *  ships the expansion it saved them against; without it both draw exactly like
 *  an explicit {}. */
function cardNamedServiceOperations(
  item: DelegatedAccessRecord,
): DelegatedAccessNamedServiceOperations {
  const effective = item.effective_named_service_operations;
  if (effective && Object.keys(effective).length) return effective;
  const selection = item.named_service_operations;
  if (!selection || isWildcardNamedServices(selection)) return {};
  return selection as DelegatedAccessNamedServiceOperations;
}

/** Whether this card's doors configure named services at all.
 *
 *  Separates "covers nothing" from "there is nothing to cover". Only the first
 *  is worth a row: a card that selected no operation reaches none of them, and
 *  drawing nothing reads as if the question did not apply. */
function cardOffersNamedServices(
  item: DelegatedAccessRecord,
  resources: DelegatedAccessResourceOption[],
): boolean {
  const offered = offeredNamedServiceOperations(
    resources,
    Object.keys(item.resource_grants || {}),
    (key) => (item.catalog_row_by_resource || {})[key] || key,
  );
  return Object.keys(offered).length > 0;
}

/** One row per namespace the card covers.
 *
 *  Rows are merged across doors. A wildcard and a pre-encoding card store ONE
 *  materialized tree for the whole card, and the projection attributes that
 *  same tree to every door the card holds — printing it once per door states a
 *  per-door fact the card does not carry. */
function namedServiceRows(item: DelegatedAccessRecord): string[] {
  const merged = new Map<string, Set<string>>();
  Object.values(cardNamedServiceOperations(item)).forEach((namespaces) => {
    Object.entries(namespaces || {}).forEach(([namespace, operations]) => {
      const held = merged.get(namespace) || new Set<string>();
      (operations || []).forEach((operation) => held.add(operation));
      merged.set(namespace, held);
    });
  });
  return Array.from(merged.entries())
    .sort(([left], [right]) => left.localeCompare(right))
    .map(([namespace, operations]) => (
      `${namespace} (${Array.from(operations).sort().join(', ')})`
    ));
}

function outerOperationRows(item: DelegatedAccessRecord): string[] {
  const qualified = item.resource_operations;
  if (!qualified) return item.operations || [];
  return Object.entries(qualified).flatMap(([resource, operations]) => (
    (operations || []).map((operation) => (
      `${doorAlias(resource) || resource}: ${operation}`
    ))
  ));
}

function authorityValueSelected(values: string[] | undefined, value: string): boolean {
  return Boolean(values?.some((selected) => selected === '*' || selected === value));
}

/** Every named-service operation the ACTIVE catalog offers for these resources.
 *
 *  The same rows the picker draws, so "all of them are ticked" is a question
 *  the panel can answer without guessing. */
function offeredNamedServiceOperations(
  resources: DelegatedAccessResourceOption[],
  forResources: string[],
  // The create form picks resources FROM the options, so its keys are already
  // catalog keys; a stored card's may not be.
  rowFor: (resource: string) => string = (resource) => resource,
): DelegatedAccessNamedServiceOperations {
  const out: DelegatedAccessNamedServiceOperations = {};
  forResources.forEach((resource) => {
    const option = catalogRowFor(resources, resource, rowFor);
    if (!option) return;
    const namespaces: Record<string, string[]> = {};
    (option.named_services || []).forEach((namespace) => {
      const operations = operationRows(namespace).map((row) => row.operation);
      if (operations.length) namespaces[namespace.namespace] = operations;
    });
    // Keyed by the CARD's resource, so the selection and this map align.
    if (Object.keys(namespaces).length) out[resource] = namespaces;
  });
  return out;
}

/** The catalog row a card resource resolves to.
 *
 *  A card key is the row's own pattern (hub-created) or a concrete URL (an
 *  OAuth client's `resource`). The server resolves the two through one matcher
 *  and ships the answer as `catalog_row_by_resource`; string equality is the
 *  fallback for a record that predates the field. */
function catalogRowFor(
  resources: DelegatedAccessResourceOption[],
  resource: string,
  rowFor: (resource: string) => string,
): DelegatedAccessResourceOption | undefined {
  const key = rowFor(resource) || resource;
  return resources.find((option) => option.resource === key);
}

/** The card-level selection as the server stores it.
 *
 *  `"*"` is not a separate mode in the design: an explicitly submitted wildcard
 *  "means the operator selected all operations shown from the current catalog",
 *  which is the one case Save may keep as `"*"` against the new catalog
 *  version. So ticking every offered box encodes as `"*"`, anything less as the
 *  exact map, and nothing as an explicit {}. */
function encodeNamedServiceSelection(
  selected: DelegatedAccessNamedServiceOperations,
  offered: DelegatedAccessNamedServiceOperations,
): DelegatedAccessStoredNamedServices {
  const entries = Object.entries(offered);
  if (!entries.length) return selected;
  const everythingTicked = entries.every(([resource, namespaces]) => (
    Object.entries(namespaces).every(([namespace, operations]) => {
      const held = new Set(selected[resource]?.[namespace] || []);
      return operations.every((operation) => held.has(operation));
    })
  ));
  return everythingTicked ? '*' : selected;
}

/** The card's coverage, kept to what the picker can actually draw.
 *
 *  Operations the active catalog no longer offers have no checkbox, so seeding
 *  them would resubmit choices the operator cannot see or untick — the design
 *  is explicit that the frontend never sends a hidden stale operation back
 *  merely to reconstruct the old card. */
function seedNamedServiceOperations(
  item: DelegatedAccessRecord,
  offered: DelegatedAccessNamedServiceOperations,
): DelegatedAccessNamedServiceOperations {
  const covered = cardNamedServiceOperations(item);
  const out: DelegatedAccessNamedServiceOperations = {};
  Object.entries(offered).forEach(([resource, namespaces]) => {
    const held = covered[resource] || {};
    const kept: Record<string, string[]> = {};
    Object.entries(namespaces).forEach(([namespace, operations]) => {
      const selected = new Set(held[namespace] || []);
      const surviving = operations.filter((operation) => selected.has(operation));
      if (surviving.length) kept[namespace] = surviving;
    });
    if (Object.keys(kept).length) out[resource] = kept;
  });
  return out;
}

function driftLabel(row: { resource: string; namespace?: string; claim?: string; operation?: string }): string {
  const parts = [doorAlias(row.resource) || row.resource];
  if (row.namespace) parts.push(row.namespace);
  parts.push(row.claim || row.operation || '');
  return parts.filter(Boolean).join(' · ');
}

function DriftCatalogRow({
  row,
  removed,
  caption,
}: {
  row: { resource: string; namespace?: string; claim?: string; operation?: string };
  removed: boolean;
  /** A row outside the Control says what happens to it instead. */
  caption?: string;
}) {
  const kind = row.claim ? 'Permission' : row.namespace ? 'Service action' : row.operation ? 'Tool' : 'Service';
  const subject = readableIdentifier(row.claim || row.operation || doorAlias(row.resource) || row.resource);
  const namespace = row.namespace ? readableIdentifier(row.namespace) : '';
  return (
    <li className="catalog-drift-row">
      <span className="badge badge-neutral">{kind}</span>
      <span>
        {namespace ? <strong>{namespace}: </strong> : null}
        {subject || 'Unnamed capability'}
      </span>
      <InfoMark text={`Exact catalog identifier: ${driftLabel(row)}`} />
      <small>{caption || (removed ? 'Unavailable now; saving removes it from the card.' : 'Available now; it remains ungranted until selected.')}</small>
    </li>
  );
}

/** Backend-computed drift. The panel renders what the server decided; it never
 *  compares catalogs itself. */
function CatalogDriftNotice({ drift }: { drift?: DelegatedCatalogDrift }) {
  if (!drift) return null;
  if (drift.status === 'current' || drift.status === 'no_relevant_change') return null;

  if (drift.status === 'unavailable') {
    return (
      <div className="notice" style={{ marginTop: 10, marginBottom: 10 }}>
        <strong>Service access cannot be checked right now</strong>
        <div>Editing is unavailable until the service catalog can be read again.</div>
      </div>
    );
  }

  const removed = [
    ...(drift.removed?.resources || []),
    ...(drift.removed?.claims || []),
    ...(drift.removed?.outer_operations || []),
    ...(drift.removed?.named_service_operations || []),
  ];
  const added = [
    ...(drift.added?.resources || []),
    ...(drift.added?.claims || []),
    ...(drift.added?.outer_operations || []),
    ...(drift.added?.named_service_operations || []),
  ];
  if (!removed.length && !added.length && drift.status !== 'baseline_missing') return null;

  return (
    <div className="notice" style={{ marginTop: 10, marginBottom: 10 }}>
      <strong>Service access changed since this grant was last saved</strong>
      <details>
        <summary>What changed</summary>
        {removed.length ? (
          <div>
            <div className="card-field-label">No longer available</div>
            <ul className="catalog-drift-list">
              {removed.map((row) => (
                <DriftCatalogRow key={`removed-${driftLabel(row)}`} row={row} removed />
              ))}
            </ul>
          </div>
        ) : null}
        {added.length ? (
          <div>
            <div className="card-field-label">Newly available</div>
            <ul className="catalog-drift-list">
              {added.map((row) => (
                <DriftCatalogRow key={`added-${driftLabel(row)}`} row={row} removed={false} />
              ))}
            </ul>
          </div>
        ) : null}
        {drift.status === 'baseline_missing' ? (
          <div>
            This grant predates the recorded service catalog, so newly available options
            cannot be listed.
          </div>
        ) : null}
      </details>
    </div>
  );
}

/** Choices this Card keeps that its Control no longer allows, and a
 *  refused descriptor sync. Both come from the server; the panel only renders. */
function DescriptorPublicationBanner({ publication }: { publication?: DelegatedDescriptorPublication }) {
  const notice = descriptorPublicationNotice(publication);
  if (!notice) return null;
  return (
    <div
      className={`notice descriptor-publication-notice${notice.tone === 'warn' ? ' notice-warn' : ''}`}
      role="status"
      data-testid="descriptor-publication-notice"
      style={{ marginTop: 10, marginBottom: 10 }}
    >
      <strong>{notice.title}</strong>
      <div>{notice.body}</div>
    </div>
  );
}

/** What existing conversations keep beyond the defaults a new conversation starts from. */
function GrantedBeyondDefaultsNotice({ record }: { record: DelegatedAccessRecord }) {
  const rows = grantedBeyondDefaults(record);
  if (!rows.length) return null;
  return (
    <div className="notice granted-beyond-defaults-notice" data-testid="granted-beyond-defaults"
      style={{ marginTop: 10, marginBottom: 10 }}>
      <strong>Granted to existing conversations, not to new ones</strong>
      <div>
        The boxes below are what a new conversation starts with. These stay with the conversations that
        already chose them; the revoking Save withdraws the unticked ones from every conversation.
      </div>
      <details>
        <summary>{rows.length === 1 ? '1 permission' : `${rows.length} permissions`}</summary>
        <ul className="catalog-drift-list">
          {rows.map((row) => (
            <li key={`granted-${row.resource}-${row.namespace}-${row.operation}`}>
              {driftLabel({ resource: row.resource, namespace: row.namespace, operation: row.operation })}
            </li>
          ))}
        </ul>
      </details>
    </div>
  );
}

function ControlNarrowingNotice({
  outside,
  refusal,
  removed,
  onToggleRemove,
}: {
  outside?: DelegatedOutsideControl;
  refusal?: DelegatedAgentSyncRefusal;
  /** While editing: the outside-Control choices the owner removes with this Save. */
  removed?: ReadonlySet<string>;
  onToggleRemove?: (key: string) => void;
}) {
  const rows = controlNarrowingRows(outside);
  if (!rows.length && !refusal) return null;
  const wording = controlNarrowingWording(outside, rows.length);
  return (
    <div className="notice control-narrowing-notice" style={{ marginTop: 10, marginBottom: 10 }}>
      {refusal ? (
        <div className="control-sync-refusal">
          <strong>The last update from this agent's descriptor was refused</strong>
          <div>
            Nothing on this Card changed. Reason: <code>{refusal.error}</code>
            {refusal.at ? ` (${new Date(refusal.at * 1000).toLocaleString()})` : ''}.
            {refusal.retryable ? ' It is retried with the next message.' : ''}
          </div>
        </div>
      ) : null}
      {rows.length ? (
        <div>
          <strong>{wording.title}</strong>
          <div>{wording.body}</div>
          <details>
            <summary>{rows.length === 1 ? '1 choice' : `${rows.length} choices`}</summary>
            <ul className="catalog-drift-list">
              {rows.map((row) => {
                const key = outsideRowKey(row);
                const removing = Boolean(removed?.has(key));
                return (
                  <li key={`outside-${driftLabel(row)}`} style={{ listStyle: 'none' }}>
                    <ul className="catalog-drift-list" style={{ margin: 0, padding: 0 }}>
                      <DriftCatalogRow
                        row={row}
                        removed
                        caption={removing
                          ? 'Removed from this Card when you save.'
                          : 'Inactive now; it stays on this Card when you save and applies again once the Control allows it.'}
                      />
                    </ul>
                    {onToggleRemove && outsideRowRemovable(row) ? (
                      <button
                        className="btn btn-small"
                        type="button"
                        data-testid="remove-outside-control"
                        onClick={() => onToggleRemove(key)}
                      >
                        {removing ? 'Keep on card' : 'Remove from card'}
                      </button>
                    ) : null}
                  </li>
                );
              })}
            </ul>
          </details>
        </div>
      ) : null}
    </div>
  );
}

// W587: one wording for an edit the server version has overtaken.
const STALE_EDIT_MESSAGE = 'This Card or its service catalog changed on the server since you opened it, so your changes cannot be saved. Press Reload this Card to edit the current version.';

export function DelegatedAccessPanel({ openParams, onFocusDone }: {
  openParams?: Record<string, string>;
  /** W1150: the person left the card the panel was opened on; the host drops that request so it never comes back. */
  onFocusDone?: () => void;
} = {}) {
  const dispatch = useAppDispatch();
  const platformUserId = useAppSelector((s) => s.identity.platformUserId || s.delegatedAccess.platformUserId);
  const projectAccounts = useAppSelector((s) => s.delegatedAccess.projectAccounts);
  const projectAccountsTakenOut = useAppSelector((s) => s.delegatedAccess.projectAccountsTakenOut);
  const {
    items,
    focusedCard,
    focusedViewer,
    grantOptions,
    resources: catalogResources,
    issuedToken,
    issuedHeader,
    issuedAccess,
    loading: delegatedAccessLoading,
    catalogLoaded,
    loadRequestId: delegatedAccessLoadId,
    policyReads,
    busy,
    error: delegatedAccessError,
  } = useAppSelector((s) => s.delegatedAccess);
  // The service catalog Approve builds a Card against comes with the access-cards list. A consent card is shown before
  // that list has loaded (App.tsx), so Approve waits for it: built against an empty catalog, the Card would miss the
  // route grants of a door, keep operations the application manages and name services one by one.
  const accessCards = accessCardsState({
    catalogLoaded,
    loading: delegatedAccessLoading,
    loadRequestId: delegatedAccessLoadId,
  });
  const {
    providers,
    accounts,
    loading: delegatedAccountsLoading,
  } = useAppSelector((s) => s.delegatedToKdcube);
  const applicationApiCatalog = useApplicationApiCatalog(true);
  const knownApplicationOperations = useMemo(
    () => applicationApiCatalog.applications
      .flatMap((app) => app.apis.map((api) => api.operationRef))
      .filter(Boolean),
    [applicationApiCatalog.applications],
  );
  const [label, setLabel] = useState('Automation access');
  const [oauthDraftId] = useState(() => oauthConsentId(openParams));
  const [oauthDraft, setOAuthDraft] = useState<OAuthConsentDraft | null>(null);
  const [oauthDraftLoading, setOAuthDraftLoading] = useState(Boolean(oauthDraftId));
  const [oauthDraftError, setOAuthDraftError] = useState('');
  // Try again reloads the request in place: a person never has to restart the join because one read failed.
  const [oauthDraftAttempt, setOAuthDraftAttempt] = useState(0);
  // Approve was refused because what can be allowed changed while the page was open. The request is read again
  // with the access-cards list, so the page shows the current choices, and this says so until the next Approve.
  const [oauthCatalogChanged, setOAuthCatalogChanged] = useState(false);
  const oauthDraftSeconds = useElapsedSeconds(Boolean(oauthDraftId) && oauthDraftLoading);
  const [oauthDecisionBusy, setOAuthDecisionBusy] = useState(false);
  const [resourceGrants, setResourceGrants] = useState<Record<string, string[]>>({});
  const [resourceOperations, setResourceOperations] =
    useState<DelegatedAccessResourceOperations>(() => {
      const asked = pendingAgentGrantRequest(openParams);
      if (!asked?.resource || !asked.outerOperation) return {};
      return { [asked.resource]: [asked.outerOperation] };
    });
  const [applicationRolePolicy, setApplicationRolePolicy] =
    useState<ApplicationOperationRolePolicy>({ defaultRole: '', operationRoles: {} });
  const [createInvocationModes, setCreateInvocationModes] =
    useState<Record<string, InvocationMode>>({});
  const [createCatalogRows, setCreateCatalogRows] =
    useState<Record<string, string>>({});
  const [namedServiceOperations, setNamedServiceOperations] = useState<DelegatedAccessNamedServiceOperations>(
    // The demand names the operation it was refused; approval grants that one.
    () => {
      const asked = pendingAgentGrantRequest(openParams);
      if (!asked?.namespace || !asked.operation || !asked.resource) return {};
      return { [asked.resource]: { [asked.namespace]: [asked.operation] } };
    },
  );
  const [ttlSeconds, setTtlSeconds] = useState(ttlOptions[0].value);
  const [pendingGrant, setPendingGrant] = useState(() => pendingAgentGrantRequest(openParams));
  // The invocation policy for the ONE operation the request names: preset when
  // the link fixed it, null while the user is asked to choose. It is chosen
  // beside that operation and submitted with its grant, never beside a sibling.
  const [pendingInvocationMode, setPendingInvocationMode] =
    useState<InvocationMode | null>(() => pendingPresetMode(pendingAgentGrantRequest(openParams)));
  const accessCardFocus = useMemo(() => accessCardFocusRequest(openParams), [openParams]);
  // W1018 A: the agent's consent, reviewed on its own Card.
  const agentCardConsent = useMemo(() => agentCardConsentRequest(openParams), [openParams]);
  const [agentCardConsentOpen, setAgentCardConsentOpen] = useState(true);
  // Who is looking, and whom a Team > People link opened the Card for: a
  // person's Control Card is named by them, never by raw id (2026-09-26).
  const issuerViewer = useMemo(() => ({
    viewerSubject: platformUserId || undefined,
    targetSubject: accessCardFocus?.targetSubject,
    targetLabel: accessCardFocus?.targetLabel,
  }), [platformUserId, accessCardFocus]);
  const [accessCardFocusState, setAccessCardFocusState] =
    useState<'idle' | 'loading' | 'resolved' | 'unavailable'>(
      () => (accessCardFocus ? 'loading' : 'idle'),
    );
  useEffect(() => {
    console.info(
      '[consent-route] pending pane state on mount:',
      pendingGrant ? JSON.stringify(pendingGrant) : 'NONE',
      'openParams=', openParams ? JSON.stringify(openParams) : 'NONE',
      'location.search=', window.location.search,
    );
    // Mount-time diagnostic only — the open command remounts this panel by key.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  // Which of the ASKED claims the user keeps checked. A plain resource request
  // may be narrowed; a focused operation request remains actionable only while
  // all of that operation's prerequisites are selected.
  const [pendingClaimPicks, setPendingClaimPicks] = useState<Record<string, boolean>>(
    () => Object.fromEntries((pendingAgentGrantRequest(openParams)?.claims || []).map((c) => [c, true])),
  );
  const pendingOperationReviewRef = useRef<HTMLDivElement>(null);
  const pendingServiceGrantReviewRef = useRef<HTMLDivElement>(null);
  const pendingAccountReviewRef = useRef<HTMLDivElement>(null);
  const [pendingReviewTarget, setPendingReviewTarget] = useState<'operation' | 'service' | 'account'>(
    pendingAgentGrantRequest(openParams)?.namespace
      || pendingAgentGrantRequest(openParams)?.outerOperation
      ? 'operation'
      : 'service',
  );
  // Per-record EDIT state for granted agent rows: access_id being edited and
  // the checkbox set keyed `${resource}:${claim}`.
  const [editingAccessId, setEditingAccessId] = useState<string | null>(null);
  // W587: the Card revision the open edit started from (see saveEdit), and
  // whether the server already refused this edit as stale (409).
  const editBaseRevision = useRef<number | null>(null);
  const editBaseCatalog = useRef<string | null>(null);
  const editRequest = useRef<string | null>(null);
  const [editRefusedStale, setEditRefusedStale] = useState(false);
  // The outside-Control choices the owner removes with this Save (outsideRowKey).
  const [editRemovedOutside, setEditRemovedOutside] = useState<ReadonlySet<string>>(() => new Set());
  // Removing an outside-Control choice unticks its row too, and keeping it ticks
  // the row again, so the Save never sends as selected what the owner removed.
  const toggleRemovedOutside = (key: string) => {
    const removing = !editRemovedOutside.has(key);
    setEditRemovedOutside((current) => {
      const next = new Set(current);
      if (removing) next.add(key); else next.delete(key);
      return next;
    });
    const { resource, namespace, operation } = outsideRowOfKey(key);
    setEditNamedServiceOperations((current) => {
      const namespaces = { ...(current[resource] || {}) };
      const held = new Set(namespaces[namespace] || []);
      if (removing) held.delete(operation); else held.add(operation);
      if (held.size) namespaces[namespace] = [...held]; else delete namespaces[namespace];
      const next = { ...current };
      if (Object.keys(namespaces).length) next[resource] = namespaces; else delete next[resource];
      return next;
    });
  };
  const [openReadError, setOpenReadError] = useState('');
  // W360: while a project person's or invitation's Control Card is edited,
  // the catalog it is offered leaves out what the service marks
  // `person_card: false` (decided for a person by role alone).
  const editingPersonControl = useMemo(() => {
    if (!editingAccessId) return false;
    const record = freshestCard(items, focusedCard, editingAccessId);
    return Boolean(record && projectPersonControlCoordinates(record));
  }, [editingAccessId, focusedCard, items]);
  // W667: a person's own My Card under its project Control Card (never an agent's Card).
  const editingPersonMy = useMemo(() => {
    if (!editingAccessId || editingPersonControl) return false;
    const record = freshestCard(items, focusedCard, editingAccessId);
    const binding = record?.control_card?.binding;
    return Boolean(record && binding && !isAgentCapabilityCard(record)
      && linkedControlOpenTarget(record, binding)?.targetSubject);
  }, [editingAccessId, editingPersonControl, focusedCard, items]);
  const resources = useMemo(
    () => (editingPersonMy ? resourcesForPersonMyCard(catalogResources)
      : (editingPersonControl ? resourcesForPersonCard(catalogResources) : catalogResources)),
    [catalogResources, editingPersonControl, editingPersonMy],
  );
  // The Card-level drift notice of a project person's or invitation's Control
  // Card leaves out what that Card is not offered (W360).
  const cardCatalogDrift = (record: DelegatedAccessRecord) => (
    projectPersonControlCoordinates(record)
      ? catalogDriftForPersonCard(
        record.catalog_drift,
        (resource) => catalogRowFor(catalogResources, resource, (key) => (record.catalog_row_by_resource || {})[key] || key),
      )
      : record.catalog_drift
  );
  // Policy chosen for an operation the editor ADDS to a card, keyed
  // `${resource}:${operation}`. It travels with that operation's grant in one
  // focused transaction (see invocationChoice.ts): set afterwards, the
  // operation would run as "always" until the policy call landed.
  const [editInvocationModes, setEditInvocationModes] = useState<Record<string, InvocationMode>>({});
  // Resources this edit adds to or removes from the card, and the changed
  // descriptors it accepts. All three are submitted with Save; nothing
  // changes authority until then.
  const [editAddedResources, setEditAddedResources] = useState<string[]>([]);
  const [editRemovedResources, setEditRemovedResources] = useState<string[]>([]);
  const [editAcceptedOperations, setEditAcceptedOperations] = useState<Record<string, string[]>>({});
  // Filter + "show more" over the granted-access list (see matchedOtherItems).
  // The rules live in grantFilter.ts; the controls sit in the tab's action row.
  const [grantFilter, setGrantFilter] = useState<GrantFilter>(DEFAULT_GRANT_FILTER);
  const [grantSettingsOpen, setGrantSettingsOpen] = useState(false);
  const [grantInfoOpen, setGrantInfoOpen] = useState(false);
  const [grantLimit, setGrantLimit] = useState(GRANT_PAGE_SIZE);
  // Compact view: every matched card as one row (name, kind, doors, access
  // count, expiry) with its actions - for scanning many cards at once. The
  // detailed view stays the default.
  const [compactList, setCompactList] = useState(false);
  // A Card with a linked Control Card opens on the authority in force. The
  // owner can also inspect and edit the caller Card's direct authority.
  const [authorityViewByAccessId, setAuthorityViewByAccessId] = useState<
    Record<string, 'caller' | 'effective'>
  >({});
  // Editing happens on a workbench (rail of cards + one editor column) that
  // replaces the list; entering edit brings it into view.
  const workbenchRef = useRef<HTMLDivElement | null>(null);
  useEffect(() => {
    if (!editingAccessId) return;
    workbenchRef.current?.scrollIntoView({ block: 'start', behavior: 'smooth' });
  }, [editingAccessId]);
  const updateGrantFilter = (patch: Partial<GrantFilter>) => {
    setGrantFilter((current) => ({ ...current, ...patch }));
    setGrantLimit(GRANT_PAGE_SIZE);
  };
  // Rename of the card being edited (a DCR client always registers "Claude").
  const [editLabel, setEditLabel] = useState('');
  const [editCompositionMode, setEditCompositionMode] = useState<'and' | 'or'>('and');
  const [editConversationTargets, setEditConversationTargets] = useState<string[]>([]);
  // In the editor and at the first approval: null until the person chose it themselves.
  const [editProjectAccounts, setEditProjectAccounts] = useState<boolean | null>(null);
  const [createProjectAccounts, setCreateProjectAccounts] = useState<boolean | null>(null);
  const [editAgentCapabilities, setEditAgentCapabilities] = useState<Record<string, string[]>>({});
  const [editActionError, setEditActionError] = useState('');
  const [editSaveNotice, setEditSaveNotice] = useState('');
  // The automation-creation form is folded behind its call to action.
  const [createOpen, setCreateOpen] = useState(false);
  // Claims kept on the edited card, keyed `${resource}:${claim}`. The form
  // offers the resource's whole catalog, so only `true` counts.
  const [editPicks, setEditPicks] = useState<Record<string, boolean>>({});
  const [editResourceOperations, setEditResourceOperations] =
    useState<DelegatedAccessResourceOperations>({});
  const [editApplicationRolePolicy, setEditApplicationRolePolicy] =
    useState<ApplicationOperationRolePolicy>({ defaultRole: '', operationRoles: {} });
  const [editOpenResources, setEditOpenResources] = useState<Record<string, boolean>>({});
  const [editOpenPermissions, setEditOpenPermissions] = useState<Record<string, boolean>>({});
  const [editOpenTools, setEditOpenTools] = useState<Record<string, boolean>>({});
  // Namespace narrowing being edited: {resource: {namespace: [operation]}}.
  // Bridge tools ticked for the operations that need them, keyed
  // "<resource>\n<bridge>", so the editor can say what each one is for.
  const [addedBridges, setAddedBridges] = useState<Record<string, string[]>>({});
  // The linked Control could not be read when an operation was ticked, so no
  // bridge tool was offered beside it.
  const [bridgeControlUnavailable, setBridgeControlUnavailable] = useState(false);
  const [editNamedServiceOperations, setEditNamedServiceOperations] =
    useState<DelegatedAccessNamedServiceOperations>({});
  // Card resource -> catalog row, for the record being edited.
  const [editCatalogRows, setEditCatalogRows] = useState<Record<string, string>>({});
  const editRowFor = useCallback(
    (resource: string) => editCatalogRows[resource] || resource,
    [editCatalogRows],
  );
  // Per-account claim binding being edited: {provider_id: {account_id: [claims]}}.
  // Default-closed: a provider with nothing ticked grants NO account to this
  // client; only the ticked accounts+claims are allowed.
  const [editAccountScope, setEditAccountScope] = useState<Record<string, Record<string, string[]>>>({});
  // The same binding for the card being created.
  const [createAccountScope, setCreateAccountScope] = useState<Record<string, Record<string, string[]>>>({});
  // Catalog search: narrows the delegable-resource cards (labels, grants,
  // named-service rows) wherever the shared list renders.
  const [resourceQuery, setResourceQuery] = useState('');
  // Accordion state per resource card. Undefined = derived default: open while
  // it matches an active search or already carries a selection, else closed —
  // the list reads as compact rows in the small pane, and only what the user
  // works with takes vertical space.
  const [openResources, setOpenResources] = useState<Record<string, boolean>>({});

  useEffect(() => {
    if (!oauthDraftId) return;
    let active = true;
    setOAuthDraftLoading(true);
    setOAuthDraftError('');
    void loadOAuthConsentDraft(oauthDraftId)
      .then((draft) => {
        if (!active) return;
        if (!draft?.ok) {
          setOAuthDraftError(draft?.error_description || draft?.error || 'Authorization review is unavailable.');
          return;
        }
        setOAuthDraft(draft);
        setLabel(draft.selection.label || 'Connected client');
        setResourceGrants(draft.selection.resource_grants || {});
        setResourceOperations(draft.selection.resource_operations || {});
        setApplicationRolePolicy(seedApplicationOperationRolePolicy(
          draft.selection.properties,
          draft.selection.resource_grants,
        ));
        setCreateInvocationModes(Object.fromEntries(
          Object.entries(draft.selection.invocation_policies || {}).flatMap(([resource, operations]) => (
            Object.entries(operations || {}).map(([operation, mode]) => [
              `${resource}:${operation}`,
              mode,
            ])
          )),
        ));
        setNamedServiceOperations(
          typeof draft.selection.named_service_operations === 'string'
            ? {}
            : (draft.selection.named_service_operations || {}),
        );
        setCreateAccountScope(draft.selection.account_scope || {});
        setCreateProjectAccounts(null);
        setCreateCatalogRows(draft.selection.catalog_row_by_resource || {});
        setOpenResources((current) => ({
          ...current,
          ...Object.fromEntries(
            Object.keys(draft.selection.resource_grants || {}).map((resource) => [resource, true]),
          ),
        }));
        setCreateOpen(true);
      })
      .catch((error: unknown) => {
        if (!active) return;
        setOAuthDraftError(error instanceof Error ? error.message : String(error));
      })
      .finally(() => {
        if (active) setOAuthDraftLoading(false);
      });
    return () => {
      active = false;
    };
  }, [oauthDraftId, oauthDraftAttempt]);
  const grantOptionByName = useMemo(
    () => new Map(grantOptions.map((item) => [item.grant, item])),
    [grantOptions],
  );
  const secretSelectorOption = useMemo(
    () => catalogResources.find((item) => item.selector_type === 'kdcube_secret'),
    [catalogResources],
  );
  const createResources = useMemo(() => {
    const generated = Object.entries(createCatalogRows).flatMap(([resource, row]) => {
      if (catalogResources.some((item) => item.resource === resource)) return [];
      const option = catalogResources.find((item) => item.resource === row);
      if (!option) return [];
      return [{
        ...option,
        resource,
        label: option.selector_type === 'kdcube_secret'
          ? secretResourceLabel(resource)
          : (option.label || resource),
      }];
    });
    const templateRows = catalogTemplateRows(createCatalogRows);
    const assembled = [
      ...catalogResources.filter((item) => !templateRows.has(item.resource)),
      ...generated,
    ];
    if (!oauthDraft || oauthDraft.catalog_scope.mode === 'full') return assembled;
    const allowed = new Set([
      ...oauthDraft.catalog_scope.resources,
      ...Object.keys(resourceGrants),
    ]);
    return assembled.filter((item) => allowed.has(item.resource));
  }, [catalogResources, createCatalogRows, oauthDraft, resourceGrants]);
  const createSelectionIndex = useMemo(
    () => resourceSelectionIndex(createResources),
    [createResources],
  );
  const orderedCreateResources = useMemo(
    () => orderResourceSelection(createResources, createSelectionIndex),
    [createResources, createSelectionIndex],
  );
  const editSelectionIndex = useMemo(
    () => resourceSelectionIndex(resources),
    [resources],
  );
  const createAuthorityResources = useMemo(() => {
    const candidates = new Set([
      ...Object.keys(resourceGrants),
      ...Object.keys(resourceOperations),
      ...Object.keys(namedServiceOperations),
    ]);
    return Array.from(candidates).filter((resource) => resourceSelectionHasAuthority(
      resourceGrants[resource],
      resourceOperations[resource],
      namedServiceOperations[resource],
    ));
  }, [namedServiceOperations, resourceGrants, resourceOperations]);
  // A new Card never carries an application-managed grant: only the application sets it (W661 S5).
  const createManagedFor = (resource: string) => managedGrantsOf(createResources.find((item) => item.resource === resource));
  const effectiveResourceGrants = useMemo(
    () => withManagedGrantsAsHeld(materializeSelectionRouteGrants(
      createResources,
      createSelectionIndex,
      resourceGrants,
      (resource) => resource,
      createAuthorityResources,
    ), {}, (resource) => managedGrantsOf(createResources.find((item) => item.resource === resource))),
    [createAuthorityResources, createResources, createSelectionIndex, resourceGrants],
  );
  const selectedResourceEntries = useMemo(
    () => Object.entries(effectiveResourceGrants),
    [effectiveResourceGrants],
  );
  const oauthRequestedGrants = useMemo(() => (
    oauthDraft
      ? new Set(oauthDraft.entry_door.requested_grants.map(
        (grant) => `${oauthDraft.entry_door.resource}:${grant}`,
      ))
      : new Set<string>()
  ), [oauthDraft]);
  const createMissingInvocationChoices = useMemo(
    () => {
      const selected = new Set(selectedResourceEntries.map(([resource]) => resource));
      return Object.entries(resourceOperations).flatMap(([resource, operations]) => (
        resource !== APPLICATION_API_RESOURCE && selected.has(resource)
          ? (operations || [])
            .filter((operation) => !createInvocationModes[`${resource}:${operation}`])
            .map((operation) => ({ resource, operation }))
          : []
      ));
    },
    [createInvocationModes, resourceOperations, selectedResourceEntries],
  );
  const createApplicationRoles = useMemo(
    () => delegableApplicationRoles(
      grantOptions.map((option) => option.grant),
      createResources.find((resource) => resource.resource === APPLICATION_API_RESOURCE)?.grants,
    ),
    [createResources, grantOptions],
  );
  const createApplicationRoleMissing = Boolean(
    resourceOperations[APPLICATION_API_RESOURCE]?.length
    && !applicationRolePolicy.defaultRole
  );
  const createHasApplicationSelection = Boolean(
    selectedResourceEntries.some(([resource]) => resource === APPLICATION_API_RESOURCE)
    || resourceOperations[APPLICATION_API_RESOURCE]?.length
  );
  const createApplicationUnavailableRoles = useMemo(
    () => unavailableApplicationPolicyRoles(
      applicationRolePolicy,
      resourceOperations[APPLICATION_API_RESOURCE] || [],
      createApplicationRoles,
    ),
    [applicationRolePolicy, createApplicationRoles, resourceOperations],
  );
  const createApplicationRoleUnavailable = createHasApplicationSelection
    && createApplicationUnavailableRoles.length > 0;
  const createApplicationStaleOverrides = useMemo(() => (
    createHasApplicationSelection
      ? unselectedApplicationOperationOverrides(
          applicationRolePolicy,
          resourceOperations[APPLICATION_API_RESOURCE] || [],
        )
      : []
  ), [applicationRolePolicy, createHasApplicationSelection, resourceOperations]);
  const createSelectedApplicationOperations = resourceOperations[APPLICATION_API_RESOURCE] || [];
  const createApplicationCatalogUnavailable = Boolean(
    createSelectedApplicationOperations.length
    && applicationApiCatalog.status !== 'ready'
  );
  const createUnavailableApplicationOperations = applicationApiCatalog.status === 'ready'
    ? createSelectedApplicationOperations.filter(
        (operation) => !knownApplicationOperations.includes(operation),
      )
    : [];
  const canSubmit = selectedResourceEntries.length > 0
    && createMissingInvocationChoices.length === 0
    && !createApplicationRoleMissing
    && !createApplicationRoleUnavailable
    && createApplicationStaleOverrides.length === 0
    && !createApplicationCatalogUnavailable
    && createUnavailableApplicationOperations.length === 0
    && accessCards === 'loaded';
  // How long a disabled Approve has waited for a list, and, apart from it, how long a decision has been sending: a Deny
  // pressed during a wait counts its own seconds.
  const approveWaitSeconds = useElapsedSeconds(
    !oauthDecisionBusy && (accessCards === 'loading' || createApplicationCatalogUnavailable),
  );
  const decisionSeconds = useElapsedSeconds(oauthDecisionBusy);

  // Live delivery: a grant can land out-of-band (an OAuth consent completing
  // in another tab/app) or be revoked elsewhere — refetch when the registry
  // announces a change for this user over the data bus.
  useEffect(() => {
    return subscribeConnectionHubEvents((event) => {
      if (event.type !== 'connection_hub.delegated_access.changed') return;
      void dispatch(loadDelegatedAccess());
    });
  }, [dispatch]);

  const grantsForResource = (resource: DelegatedAccessResourceOption): string[] => {
    const grants = resource.grants?.length
      ? resource.grants
      : Array.from(new Set((resource.operations || []).flatMap((operation) => operation.grants || [])));
    return grants.filter(Boolean);
  };

  const toggleResourceGrant = (resource: string, grant: string, checked: boolean) => {
    const resourceOption = createResources.find((item) => item.resource === resource);
    const currentGrants = resourceGrants[resource] || [];
    const updatedGrants = checked
      ? Array.from(new Set([...currentGrants, grant]))
      : currentGrants.filter((item) => item !== grant);
    setResourceGrants((current) => {
      const next = { ...current };
      const existing = next[resource] || [];
      const updated = checked
        ? Array.from(new Set([...existing, grant]))
        : existing.filter((item) => item !== grant);
      if (updated.length) next[resource] = updated;
      else delete next[resource];
      return next;
    });
    if (resourceOption && resource !== APPLICATION_API_RESOURCE) {
      setResourceOperations((current) => {
        return {
          ...current,
          [resource]: retainOperationsWithSelectedClaims(
            current[resource] || [],
            resourceOption.operations || [],
            updatedGrants,
          ),
        };
      });
    }
    if (!checked) {
      setNamedServiceOperations((current) => {
        const existingNamespaces = current[resource];
        if (!existingNamespaces || !resourceOption) return current;
        const nextNamespaces: Record<string, string[]> = {};
        const removesSurfaceAccess = commonOperationGrants(resourceOption).includes(grant);
        (resourceOption.named_services || []).forEach((namespace) => {
          const disallowed = new Set(
            operationRows(namespace)
              .filter((row) => removesSurfaceAccess || doorGrantsForOperation(
                resourceOption,
                namespace,
                row.operation,
                row.grants,
              ).includes(grant))
              .map((row) => row.operation),
          );
          const remaining = (existingNamespaces[namespace.namespace] || [])
            .filter((operation) => !disallowed.has(operation));
          if (remaining.length) nextNamespaces[namespace.namespace] = remaining;
        });
        const next = { ...current };
        if (Object.keys(nextNamespaces).length) next[resource] = nextNamespaces;
        else delete next[resource];
        return next;
      });
    }
  };

  const toggleApplicationApiOperation = (operationRef: string, checked: boolean) => {
    if (!operationRef) return;
    if (!checked) {
      setApplicationRolePolicy((current) => (
        removeApplicationOperationRole(current, operationRef)
      ));
    }
    if (checked) {
      setCreateInvocationModes((current) => withDefaultInvocationModes(current, APPLICATION_API_RESOURCE, [operationRef]));
    }
    setResourceOperations((current) => {
      const selected = new Set(current[APPLICATION_API_RESOURCE] || []);
      if (checked) selected.add(operationRef);
      else selected.delete(operationRef);
      return {
        ...current,
        [APPLICATION_API_RESOURCE]: Array.from(selected),
      };
    });
  };

  const changeApplicationDefault = (role: string) => {
    setApplicationRolePolicy((current) => changeApplicationDefaultRole(current, role));
    setResourceGrants((current) => {
      const next = { ...current };
      if (role) next[APPLICATION_API_RESOURCE] = [role];
      else delete next[APPLICATION_API_RESOURCE];
      return next;
    });
  };

  const toggleResourceOperation = (
    resource: DelegatedAccessResourceOption,
    operation: string,
    grants: string[],
    checked: boolean,
  ) => {
    if (checked) {
      setResourceGrants((current) => ({
        ...current,
        [resource.resource]: Array.from(new Set([
          ...(current[resource.resource] || []),
          ...grants,
        ])),
      }));
    }
    setResourceOperations((current) => {
      const next = { ...current };
      const selected = new Set(current[resource.resource] || []);
      if (checked) selected.add(operation);
      else selected.delete(operation);
      next[resource.resource] = Array.from(selected);
      return next;
    });
    if (checked) {
      setCreateInvocationModes((current) => withDefaultInvocationModes(current, resource.resource, [operation]));
    }
    if (!checked) {
      setCreateInvocationModes((current) => {
        const next = { ...current };
        delete next[`${resource.resource}:${operation}`];
        return next;
      });
    }
  };

  const setEveryResourceOperation = (
    resource: DelegatedAccessResourceOption,
    checked: boolean,
  ) => {
    const operations = resource.operations || [];
    setResourceOperations((current) => ({
      ...current,
      [resource.resource]: checked ? operations.map((operation) => operation.name) : [],
    }));
    if (checked) {
      setResourceGrants((current) => ({
        ...current,
        [resource.resource]: Array.from(new Set([
          ...(current[resource.resource] || []),
          ...operations.flatMap((operation) => operation.grants || []),
        ])),
      }));
      setCreateInvocationModes((current) => withDefaultInvocationModes(
        current,
        resource.resource,
        operations.map((operation) => operation.name),
      ));
      return;
    }
    const operationNames = new Set(operations.map((operation) => operation.name));
    setCreateInvocationModes((current) => Object.fromEntries(
      Object.entries(current).filter(([key]) => {
        const prefix = `${resource.resource}:`;
        return !key.startsWith(prefix) || !operationNames.has(key.slice(prefix.length));
      }),
    ));
  };

  const toggleNamedServiceOperation = (
    resource: string,
    namespace: string,
    operation: string,
    grants: string[],
    checked: boolean,
  ) => {
    if (checked) {
      const resourceOption = createResources.find((item) => item.resource === resource);
      const namespaceOption = resourceOption?.named_services?.find(
        (item) => item.namespace === namespace,
      );
      const requiredGrants = resourceOption && namespaceOption
        ? doorGrantsForOperation(resourceOption, namespaceOption, operation, grants)
        : grants;
      setResourceGrants((current) => ({
        ...current,
        [resource]: Array.from(new Set([...(current[resource] || []), ...requiredGrants])),
      }));
    }
    setNamedServiceOperations((current) => {
      const next = { ...current };
      const namespaces = { ...(next[resource] || {}) };
      const existing = namespaces[namespace] || [];
      const updated = checked
        ? Array.from(new Set([...existing, operation]))
        : existing.filter((item) => item !== operation);
      if (updated.length) namespaces[namespace] = updated;
      else delete namespaces[namespace];
      if (Object.keys(namespaces).length) next[resource] = namespaces;
      else delete next[resource];
      return next;
    });
  };

  // The operations a save sends, and the ones the short page of an agent tells. A new Card never carries an operation
  // the application manages (it needs a managed grant).
  const operationsToSave = () => Object.fromEntries(
    selectedResourceEntries.map(([resource]) => {
      const managed = new Set((createResources.find((option) => option.resource === resource)?.operations || [])
        .filter((operation) => operation.managed).map((operation) => operation.name));
      return [resource, (resourceOperations[resource] || []).filter((operation) => !managed.has(operation))];
    }),
  );
  // An agent's first approval shows the switch for the project's accounts; a computer's own sign-in has none.
  const offersProjectAccounts = projectAccounts && Boolean(oauthDraft?.device_authorization)
    && machineJoinName(oauthDraft!, resourceGrants, resourceOperations) === null
    && !sameSet(oauthDraft!.oauth.requested_scopes || [], [MACHINE_PROFILE_SCOPE]);
  const newProjectAccounts = () => {
    if (createProjectAccounts !== null || !oauthDraft) return createProjectAccounts ?? true;
    const before = items.find((item) => item.client_id === oauthDraft.client.client_id && projectAccountsOn(item) !== undefined);
    if (before ? !projectAccountsOn(before) : projectAccountsTakenOut) return false;
    const managed = new Set(createResources.flatMap((option) => (option.operations || [])
      .filter((operation) => operation.managed).map((operation) => `${option.resource}\n${operation.name}`)));
    return startsOn(Object.fromEntries(Object.entries(oauthDraft.selection.resource_operations || {})
      .map(([resource, operations]) => [resource, (operations || []).filter((name) => !managed.has(`${resource}\n${name}`))])),
    operationsToSave());
  };

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (!canSubmit) return;
    const selectedNamedServiceOperations = Object.fromEntries(
      selectedResourceEntries.map(([resource]) => [
        resource,
        namedServiceOperations[resource] || {},
      ]),
    );
    const encodedNamedServiceOperations = encodeNamedServiceSelection(
      selectedNamedServiceOperations,
      offeredNamedServiceOperations(
        createResources,
        selectedResourceEntries.map(([resource]) => resource),
      ),
    );
    const selectedResourceOperations = operationsToSave();
    const includesApplicationResource = selectedResourceEntries.some(
      ([resource]) => resource === APPLICATION_API_RESOURCE,
    );
    const applicationOperationProperties = includesApplicationResource || oauthDraft
      ? applicationOperationPropertiesForSelection({
          properties: oauthDraft?.selection.properties || {},
          policy: applicationRolePolicy,
          selectedOperations: selectedResourceOperations[APPLICATION_API_RESOURCE] || [],
          resourceSelected: includesApplicationResource,
          resourcePreviouslySelected: Boolean(
            oauthDraft
            && APPLICATION_API_RESOURCE in oauthDraft.selection.resource_grants
          ),
        })
      : undefined;
    const invocationModes = submittedInvocationModes(
      selectedResourceEntries.map(([resource]) => resource),
      // The same list as sent above: the platform refuses a mode for an operation that is not on it.
      selectedResourceOperations,
      createInvocationModes,
    );
    if (oauthDraft) {
      setOAuthDraftError('');
      setOAuthCatalogChanged(false);
      setOAuthDecisionBusy(true);
      // The page showed an older catalog: nothing was approved. Read the request and the access-cards list again, so
      // the choices on the page, and the version Approve names, are the current ones.
      const showCurrentChoices = () => {
        setOAuthCatalogChanged(true);
        void dispatch(loadDelegatedAccess());
        setOAuthDraftAttempt((n) => n + 1);
      };
      try {
        if (offersProjectAccounts) await chooseProjectAccounts(oauthDraft.client.client_id, newProjectAccounts());
        const result = await approveOAuthConsent({
          draftId: oauthDraft.draft_id,
          label: label.trim() || oauthDraft.selection.label || 'Connected client',
          resourceGrants: effectiveResourceGrants,
          resourceOperations: selectedResourceOperations,
          invocationPolicies: invocationModes,
          namedServiceOperations: encodedNamedServiceOperations,
          accountScope: createAccountScope,
          properties: applicationOperationProperties,
          expectedCardRevision: oauthDraft.card_revision,
          expectedCatalogVersion: oauthDraft.catalog_version,
        });
        if (consentCatalogChanged(result)) {
          showCurrentChoices();
          return;
        }
        if (!result?.ok || !result.redirect_url) {
          setOAuthDraftError(result?.error_description || result?.message || result?.error || 'Authorization was not saved.');
          return;
        }
        window.location.assign(result.redirect_url);
      } catch (error: unknown) {
        if (consentCatalogChanged(error)) {
          showCurrentChoices();
          return;
        }
        setOAuthDraftError(decisionProblem(error));
      } finally {
        setOAuthDecisionBusy(false);
      }
      return;
    }
    try {
      await dispatch(createDelegatedAccess({
        label: label.trim() || 'Automation access',
        resourceGrants: effectiveResourceGrants,
        resourceOperations: selectedResourceOperations,
        invocationModes,
        namedServiceOperations: encodedNamedServiceOperations,
        accountScope: createAccountScope,
        properties: applicationOperationProperties,
        ttlSeconds,
      })).unwrap();
    } catch {
      // The reducer exposes the server reason. Keep this complete draft open so
      // the operator can correct or retry it without rebuilding the Card.
      return;
    }
    // Fold the form back once the credential exists — the issued token renders
    // above it, which is what the user needs to see next.
    setCreateOpen(false);
    setCreateAccountScope({});
    setResourceOperations({});
    setApplicationRolePolicy({ defaultRole: '', operationRoles: {} });
    setCreateInvocationModes({});
    setCreateCatalogRows({});
    void dispatch(loadDelegatedAccess());
  };

  const cancelOAuthConsent = async () => {
    if (!oauthDraft || oauthDecisionBusy) return;
    setOAuthDecisionBusy(true);
    setOAuthDraftError('');
    try {
      const result = await denyOAuthConsent(oauthDraft.draft_id);
      if (!result?.ok || !result.redirect_url) {
        setOAuthDraftError(result?.error_description || result?.message || result?.error || 'Authorization was not cancelled.');
        return;
      }
      window.location.assign(result.redirect_url);
    } catch (error: unknown) {
      setOAuthDraftError(decisionProblem(error));
    } finally {
      setOAuthDecisionBusy(false);
    }
  };

  // Revoke is destructive and easy to misclick, so it is a two-step inline
  // confirm (our own .btn family, never a native browser dialog): the Revoke
  // button arms a "Revoke? Confirm / Cancel" row on the same spot.
  const [confirmRevokeId, setConfirmRevokeId] = useState<string | null>(null);
  const [confirmRenew, setConfirmRenew] = useState<{ accessId: string; mode: 'prolong' | 'reissue' } | null>(null);
  const [confirmReturnToDescriptor, setConfirmReturnToDescriptor] = useState<{
    accessId: string;
    holderSubject?: string;
    cardRevision: number;
    catalogVersion: string;
    label: string;
  } | null>(null);
  const [confirmAgentReset, setConfirmAgentReset] = useState<{
    accessId: string;
    cardRevision: number;
    label: string;
  } | null>(null);
  // The Agent Card whose unticked permissions are about to be withdrawn everywhere.
  const [confirmRevokeUnselected, setConfirmRevokeUnselected] = useState<DelegatedAccessRecord | null>(null);
  const nowSeconds = Math.floor(Date.now() / 1000);
  const [railGroupBy, setRailGroupBy] = useState<CardGroupBy>('kind');
  const [pendingLeave, setPendingLeave] = useState<{ kind: 'switch'; item: DelegatedAccessRecord } | { kind: 'leave' } | null>(null);
  const revoke = async (item: DelegatedAccessRecord) => {
    setConfirmRevokeId(null);
    const projectPersonControl = projectPersonControlCoordinates(item);
    const result = await dispatch(revokeDelegatedAccess({
      accessId: item.access_id,
      expectedCardRevision: item.card_revision,
      projectPersonControl: projectPersonControl || undefined,
      shown: item,
    })).unwrap().catch(() => undefined);
    void dispatch(loadDelegatedAccess());
    if (isRevokeLookAgain(result) && focusedCard?.access_id === item.access_id) {
      // The exact-card workbench may not be in the ordinary owner list. Read
      // its existing owner/project route too; never call revoke again here.
      const projectControl = projectControlCardUpdateTarget(item);
      void dispatch(loadControlCard({
        controlId: item.access_id,
        holderSubject: applicationHolder(item) || undefined,
        projectRef: projectPersonControl?.projectRef || projectControl?.projectRef,
        targetSubject: projectPersonControl?.kind === 'person'
          ? projectPersonControl.targetSubject : undefined,
        invitationRef: projectPersonControl?.kind === 'invitation'
          ? projectPersonControl.invitationRef : undefined,
      }));
    }
  };
  // Expiry as the server saw it, else against the browser clock. An expired
  // card stays listed: its grants are the work, the token is only the key.
  const cardState = (item: DelegatedAccessRecord) => (
    item.expired ? 'expired' : recordState(item, nowSeconds)
  );
  const expiryBadge = (item: DelegatedAccessRecord) => {
    const lifecycle = agentCapabilityCardLifecycle(
      item,
      nowSeconds,
      formatDate(item.expires_at) || '',
    );
    if (lifecycle) {
      return (
        <span className={`badge ${lifecycle.state === 'awaiting_sync' ? 'badge-error' : 'badge-neutral'}`}>
          {lifecycle.badge}
        </span>
      );
    }
    const state = cardState(item);
    if (state === 'expired') return <span className="badge badge-error">expired</span>;
    if (state === 'expiring') return <span className="badge badge-warn">expires soon</span>;
    return null;
  };
  // How an expired card of each kind comes back. Only a manual token renews
  // here; the other two keep their card and renew where their credential is
  // issued.
  const expiryHint = (item: DelegatedAccessRecord) => {
    const lifecycle = agentCapabilityCardLifecycle(
      item,
      nowSeconds,
      formatDate(item.expires_at) || '',
    );
    if (lifecycle) {
      return <div className="card-expiry-hint">{lifecycle.hint}</div>;
    }
    if (cardState(item) !== 'expired') return null;
    const how = item.source === 'oauth'
      ? 'Reconnect from the client to renew it.'
      : item.source === 'agent'
        ? 'It renews itself the next time the agent is granted from the chat.'
        : 'Reissue the token to make it work again. Prolonging is for a token that has not ended yet.';
    return (
      <div className="card-expiry-hint">
        The token has expired. Every grant on this card is kept. {how}
      </div>
    );
  };
  const renew = async (accessId: string, mode: 'prolong' | 'reissue') => {
    setConfirmRenew(null);
    await dispatch(renewDelegatedAccess({ accessId, mode })).unwrap().catch(() => undefined);
  };
  const renderRenewDialog = () => {
    const pending = confirmRenew;
    const card = pending ? items.find((item) => item.access_id === pending.accessId) : undefined;
    const prolong = pending?.mode === 'prolong';
    return (
      <ConfirmDialog
        open={pending !== null}
        title={prolong ? `Prolong ${card ? cardTitle(card) : 'this credential'}?` : `Reissue the token of ${card ? cardTitle(card) : 'this card'}?`}
        body={prolong
          ? 'The access gets its full lifetime again and stays while the client uses it. Nothing on the client changes. An end that you chose before no longer applies.'
          : 'A new token is issued on this card with every grant kept. The current token stops working, and the new one shows once, at the top of this tab.'}
        confirmLabel={prolong ? 'Prolong' : 'Reissue'}
        onCancel={() => setConfirmRenew(null)}
        onConfirm={() => { if (pending) void renew(pending.accessId, pending.mode); }}
      />
    );
  };
  // Editing is about the grants, expiry about the credential: one never
  // blocks the other.
  const editButton = (item: DelegatedAccessRecord, compact = false) => (
    // W260: a Card this viewer only reads (through a project) offers no Edit.
    cardReadOnlyReason(item, focusedViewer) ? null : (
      <button className="btn" type="button" disabled={busy} onClick={() => { void beginEdit(item); }}>
        {compact ? 'Edit' : <>Edit</>}
      </button>
    )
  );
  // Two ways back for a credential: prolong keeps the one the client holds
  // and extends it (only while it still exists); reissue mints a new manual
  // token (also after expiry). An agent's credential renews itself.
  const renderRenewControl = (item: DelegatedAccessRecord) => {
    const state = cardState(item);
    if (state === 'active' || item.source === 'agent') return null;
    // Only a connected app's credential lives server-side (its refresh
    // token); a manual bearer carries its own end date and is reissued.
    const canProlong = item.source === 'oauth' && state !== 'expired';
    const canReissue = item.source === 'manual';
    if (!canProlong && !canReissue) return null;
    const accessId = item.access_id;
    return (
      <span className="action-row">
        {canProlong ? (
          <button
            className="btn"
            type="button"
            disabled={busy}
            title="Keep the credential the client holds and extend its lifetime. The client keeps working as it is."
            onClick={() => setConfirmRenew({ accessId, mode: 'prolong' })}
          >
            Prolong
          </button>
        ) : null}
        {canReissue ? (
          <button
            className="btn btn-ghost"
            type="button"
            disabled={busy}
            title="Issue a new token on this card. Every grant, selection and policy stays; the current token stops working."
            onClick={() => setConfirmRenew({ accessId, mode: 'reissue' })}
          >
            Reissue
          </button>
        ) : null}
      </span>
    );
  };

  const renderRevokeControl = (item: DelegatedAccessRecord) => {
    if (isAgentCapabilityCard(item)) return null;
    const accessId = item.access_id;
    if (confirmRevokeId === accessId) {
      return (
        <span className="revoke-confirm">
          <span className="revoke-confirm__q">
            Revoke{item.card_revision !== undefined ? ` revision ${item.card_revision}` : ''}?
          </span>
          <button className="btn btn-danger" type="button" disabled={busy} onClick={() => revoke(item)}>
            Confirm
          </button>
          <button className="btn btn-ghost" type="button" disabled={busy} onClick={() => setConfirmRevokeId(null)}>
            Cancel
          </button>
        </span>
      );
    }
    return (
      <span className="action-row">
        <button className="btn btn-danger" type="button" disabled={busy} onClick={() => setConfirmRevokeId(accessId)}>
          Revoke
        </button>
        {item.source !== 'control' ? <RevokeScript item={item} /> : null}
      </span>
    );
  };

  const pendingServiceCapability = useMemo(
    () => resolvePendingServiceCapability(pendingGrant, resources, operationRows),
    [pendingGrant, resources],
  );
  const pendingOuterCapability = useMemo(
    () => resolvePendingOuterCapability(pendingGrant, resources),
    [pendingGrant, resources],
  );
  const policiesUnread = (record: DelegatedAccessRecord): string => policiesUnreadReason(
    record.access_id, items, policyReads,
  );
  const pendingExistingRecords = pendingGrant
    ? items.filter((record) => (record.client_id || '') === pendingGrant.clientId)
    : [];
  const pendingExistingDoorGrants = new Set(
    pendingGrant
      ? pendingExistingRecords.flatMap(
        (record) => (record.resource_grants || {})[pendingGrant.resource] || [],
      )
      : [],
  );
  // Policies the card already holds for OTHER operations on the requested
  // door. Shown beside the choice so it is plain that they stay as they are.
  const pendingSiblingPolicyRows = pendingGrant?.outerOperation
    ? pendingExistingRecords.flatMap((record) => (record.invocation_policies || [])
      .filter((policy) => policy.authority.resource === pendingGrant.resource
        && policy.authority.surface === 'outer'
        && !policy.authority.account
        && policy.authority.operation !== pendingGrant.outerOperation)
      .map((policy) => `${policy.authority.operation}: ${policy.mode}`))
    : [];
  // W929: the Card holds the operation, but its Once is used up, so this consent asks again.
  const pendingOnceUsed = Boolean(pendingGrant?.outerOperation) && pendingExistingRecords.some((record) => (
    onceUsedUp(record.invocation_policies, pendingGrant?.resource || '', pendingGrant?.outerOperation || '')
  ));
  const pendingPoliciesUnread = pendingExistingRecords.some((record) => Boolean(policiesUnread(record)));
  const pendingOperationAlreadyGranted = Boolean(
    pendingGrant?.outerOperation
      ? pendingExistingRecords.some((record) => (
        record.resource_operations?.[pendingGrant.resource]
          || record.operations
          || []
      ).includes(pendingGrant.outerOperation as string))
      : pendingGrant?.namespace
        && pendingGrant.operation
        && pendingExistingRecords.some((record) => (
          cardNamedServiceOperations(record)[pendingGrant.resource]?.[pendingGrant.namespace as string]
            || []
        ).includes(pendingGrant.operation as string)),
  );
  const pendingRequestedAccountClaims = (
    pendingServiceCapability?.accountRequirements || []
  ).reduce<Record<string, string[]>>((result, requirement) => ({
    ...result,
    [requirement.providerId]: Array.from(new Set([
      ...(result[requirement.providerId] || []),
      ...requirement.claims,
    ])),
  }), {});
  const pendingRequestedClaims = Array.from(new Set([
    ...(pendingGrant?.claims || []).filter((claim) => !pendingServiceCapability?.accountRequirements
      .some((requirement) => requirement.claims.includes(claim))),
    ...(pendingServiceCapability?.requiredDoorGrants || []),
    ...(pendingOuterCapability?.operation.grants || []),
  ]));
  const pendingCheckedClaims = pendingRequestedClaims
    .filter((claim) => pendingClaimPicks[claim] !== false);
  const pendingOperationSelected = Boolean(
    pendingGrant?.outerOperation
      ? (resourceOperations[pendingGrant.resource] || []).includes(
        pendingGrant.outerOperation,
      )
      : pendingGrant?.namespace
        && pendingGrant.operation
        && (namedServiceOperations[pendingGrant.resource]?.[pendingGrant.namespace] || [])
          .includes(pendingGrant.operation),
  );
  const pendingOperationRequested = Boolean(
    pendingGrant?.outerOperation
      || (pendingGrant?.namespace && pendingGrant.operation),
  );
  // W1018: a requested operation outside the agent's Control (its Card's linked
  // Control) is shown unavailable and never preselected; a hosted agent's Card
  // refuses the whole consent otherwise (row 1, provider.capabilities).
  const pendingAgentCard = pendingGrant
    ? items.find((record) => (record.client_id || '') === pendingGrant.clientId
      && (record.state || 'active') === 'active')
    : undefined;
  const pendingOperationOutsideControl = Boolean(
    pendingGrant?.namespace && pendingGrant.operation && pendingAgentCard
    && !operationInControl(
      controlNamedOperations(pendingAgentCard.control_card || pendingAgentCard.project_control, pendingGrant.resource),
      pendingGrant.namespace,
      pendingGrant.operation,
    ),
  );
  useEffect(() => {
    if (!pendingOperationOutsideControl || !pendingGrant?.namespace || !pendingGrant.operation) return;
    const { resource, namespace, operation } = pendingGrant;
    setNamedServiceOperations((current) => {
      const held = current[resource]?.[namespace as string] || [];
      if (!held.includes(operation as string)) return current;
      const namespaces = { ...(current[resource] || {}) };
      const remaining = held.filter((item) => item !== operation);
      if (remaining.length) namespaces[namespace as string] = remaining; else delete namespaces[namespace as string];
      const next = { ...current };
      if (Object.keys(namespaces).length) next[resource] = namespaces; else delete next[resource];
      return next;
    });
  }, [pendingOperationOutsideControl, pendingGrant]);

  const setPendingOperationSelected = (checked: boolean) => {
    if (!pendingGrant) return;
    const outerOperation = pendingGrant.outerOperation;
    if (outerOperation) {
      if (checked && pendingOuterCapability?.operation.grants?.length) {
        setPendingClaimPicks((current) => ({
          ...current,
          ...Object.fromEntries(
            (pendingOuterCapability.operation.grants || []).map((claim) => [claim, true]),
          ),
        }));
      }
      setResourceOperations((current) => {
        const next = { ...current };
        const selected = new Set(next[pendingGrant.resource] || []);
        if (checked) selected.add(outerOperation);
        else selected.delete(outerOperation);
        next[pendingGrant.resource] = Array.from(selected);
        return next;
      });
      return;
    }
    if (!pendingGrant.namespace || !pendingGrant.operation) return;
    if (checked && pendingServiceCapability) {
      setPendingClaimPicks((current) => ({
        ...current,
        ...Object.fromEntries(
          pendingServiceCapability.requiredDoorGrants.map((claim) => [claim, true]),
        ),
      }));
    }
    setNamedServiceOperations((current) => {
      const next = { ...current };
      const namespaces = { ...(next[pendingGrant.resource] || {}) };
      const existing = namespaces[pendingGrant.namespace as string] || [];
      const updated = checked
        ? Array.from(new Set([...existing, pendingGrant.operation as string]))
        : existing.filter((item) => item !== pendingGrant.operation);
      if (updated.length) namespaces[pendingGrant.namespace as string] = updated;
      else delete namespaces[pendingGrant.namespace as string];
      if (Object.keys(namespaces).length) next[pendingGrant.resource] = namespaces;
      else delete next[pendingGrant.resource];
      return next;
    });
  };

  const setPendingServiceClaimSelected = (claim: string, checked: boolean) => {
    setPendingClaimPicks((current) => ({ ...current, [claim]: checked }));
    if (!checked && (
      pendingServiceCapability?.requiredDoorGrants.includes(claim)
      || pendingOuterCapability?.operation.grants?.includes(claim)
    )) {
      setPendingOperationSelected(false);
    }
  };

  const grantPending = async (invocationMode?: 'always' | 'once') => {
    if (!pendingGrant) return;
    // What the user KEPT CHECKED of the ask, PLUS anything else they picked
    // from the catalog below — merged per resource (one grant record per
    // resource, so the runtime's per-resource token lookup keys stay intact).
    const merged: Record<string, string[]> = {};
    if (pendingCheckedClaims.length) {
      merged[pendingGrant.resource] = [...pendingCheckedClaims];
    }
    selectedResourceEntries.forEach(([resource, grants]) => {
      const current = merged[resource] || [];
      merged[resource] = [...current, ...grants.filter((grant) => !current.includes(grant))];
    });
    // A per-account-only change (the deep link from a binding miss: the door
    // claim is already granted, the user only ticked a per-account permission)
    // has no new door claim to send. An operation-only ask — the card holds
    // every claim the operation declares and only its boundary excludes it —
    // has none either. Still emit the resource carrying its EXISTING claims so
    // the binding and the operation reach the record.
    const operationOnlyAsk = pendingOperationSelected;
    if ((Object.keys(pendingAccountScope).length || operationOnlyAsk) && !merged[pendingGrant.resource]) {
      const existing = items.find((record) => (record.client_id || '') === pendingGrant.clientId);
      merged[pendingGrant.resource] = [...((existing?.resource_grants || {})[pendingGrant.resource] || [])];
    }
    try {
      let first = true;
      for (const [resource, claims] of Object.entries(merged)) {
        const isRequestedResource = resource === pendingGrant.resource;
        // The account binding is per-client: send it once with the first grant.
        const accountScopeForThis = first && Object.keys(pendingAccountScope).length
          ? pendingAccountScope
          : undefined;
        const focusedIdentity = isRequestedResource && invocationMode
          ? pendingFocusedIdentity(pendingGrant)
          : null;
        const granted = await dispatch(grantAgentAccess(focusedIdentity && invocationMode
          // The policy path: exactly the requested operation with the chosen
          // mode, on the exact card and change id. The server merges that one
          // operation into the card and commits its policy in the same
          // transaction; the card's other operations are not in the payload.
          ? focusedGrantArgs(focusedIdentity, invocationMode, claims, {
            namedServiceOperations: namedServiceOperations[resource],
            accountScope: accountScopeForThis,
          })
          : {
            clientId: pendingGrant.clientId,
            accessId: pendingGrantAccessId(pendingGrant, resource),
            resource,
            claims,
            resourceOperations: resourceOperations[resource],
            namedServiceOperations: namedServiceOperations[resource],
            ...(accountScopeForThis ? { accountScope: accountScopeForThis } : {}),
          })).unwrap();
        // W727: the Card committed but the policy did not; the request stays pending and the
        // same change id finishes it.
        if (isPolicyPending(granted)) throw new Error(granted.message || granted.error || 'policy pending');
        first = false;
      }
    } catch {
      // The request is still pending. Keep its focused projection visible so
      // the user can act on the precise server error instead of losing it.
      void dispatch(loadDelegatedAccess());
      return;
    }
    setPendingGrant(null);
    setResourceGrants({});
    setPendingAccountScope({});
    setResourceOperations({});
    setNamedServiceOperations({});
    void dispatch(loadDelegatedAccess());
  };

  // Toggle one claim on one account for a provider. An account with no claims
  // drops out; a provider with no bound accounts drops out (=> nothing granted
  // there — the runtime is default-closed for delegated callers).
  const makeToggleAccountClaim = (
    setScope: React.Dispatch<React.SetStateAction<Record<string, Record<string, string[]>>>>,
  ) => (provider: string, accountId: string, claim: string, checked: boolean) => {
    setScope((current) => {
      const providerMap: Record<string, string[]> = { ...(current[provider] || {}) };
      const held = new Set(providerMap[accountId] || []);
      if (checked) held.add(claim); else held.delete(claim);
      if (held.size) providerMap[accountId] = Array.from(held); else delete providerMap[accountId];
      const next = { ...current };
      if (Object.keys(providerMap).length) next[provider] = providerMap; else delete next[provider];
      return next;
    });
  };
  const toggleEditAccount = makeToggleAccountClaim(setEditAccountScope);
  // Providers with at least one connected account — the account-binding editor
  // only shows a provider the user actually has accounts for.
  const providersWithAccounts = useMemo(() => {
    const byProvider = new Map<string, DelegatedToKdcubeAccount[]>();
    accounts.forEach((account) => {
      const list = byProvider.get(account.provider_id) || [];
      list.push(account);
      byProvider.set(account.provider_id, list);
    });
    return byProvider;
  }, [accounts]);
  // Seed a per-account claim binding {provider:{account_id:[claims]}} from a
  // stored grant record: skip account "*" (unbound), expand claim "*" to the
  // account's own approved claims, and keep only claims the account still holds.
  // Shared by the Edit flow AND the pending consent card, so a re-consent for a
  // newly-demanded door claim shows the bindings already granted — not an empty
  // picker.
  const seedAccountScopeFromRecord = useCallback((item: DelegatedAccessRecord): Record<string, Record<string, string[]>> => {
    const scope: Record<string, Record<string, string[]>> = {};
    Object.entries(item.account_scope || {}).forEach(([provider, accountsMap]) => {
      const providerAccounts = providersWithAccounts.get(provider) || [];
      const seeded: Record<string, string[]> = {};
      Object.entries(accountsMap || {}).forEach(([accountId, claims]) => {
        if (accountId === '*') return;
        const supported = providerAccounts.find((a) => a.account_id === accountId)?.claims || [];
        const list = (claims || []).includes('*')
          ? [...supported]
          : (claims || []).filter((claim) => supported.includes(claim));
        if (list.length) seeded[accountId] = list;
      });
      if (Object.keys(seeded).length) scope[provider] = seeded;
    });
    return scope;
  }, [providersWithAccounts]);
  // Dirty means the edit state differs from what startEdit seeded. Leaving a
  // clean edit asks nothing; leaving a dirty one asks once, in the widget.
  const editSnapshot = () => JSON.stringify({
    editPicks,
    editResourceOperations,
    editApplicationRolePolicy,
    editNamedServiceOperations,
    editAccountScope,
    editLabel,
    editCompositionMode,
    editConversationTargets,
    editProjectAccounts,
    editAgentCapabilities,
    editAddedResources,
    editRemovedResources,
    editInvocationModes,
    editAcceptedOperations,
  });
  const answers = useAnswerRow();
  const editSeedRef = useRef<string>('');
  const [editSeedRevision, setEditSeedRevision] = useState(0);
  const currentSnapshot = editSnapshot();
  useEffect(() => {
    editSeedRef.current = editingAccessId ? currentSnapshot : '';
    // The seed is taken once per card, when the edit opens.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [editingAccessId, editSeedRevision]);
  const editDirty = editingAccessId !== null && currentSnapshot !== editSeedRef.current;
  const startEdit = useCallback((item: DelegatedAccessRecord) => {
    editBaseRevision.current = pinAtStart(item);
    editBaseCatalog.current = catalogPinAtStart(item);
    setEditRefusedStale(false);
    setEditRemovedOutside(new Set());
    // A hosted agent's editor shows the defaults a new conversation starts
    // from; the grants existing conversations keep are listed apart.
    const seed = defaultsSeedRecord(item);
    const picks: Record<string, boolean> = {};
    Object.entries(seed.resource_grants || {}).forEach(([resource, grants]) => {
      grants.forEach((claim) => { picks[`${resource}:${claim}`] = true; });
    });
    setEditingAccessId(item.access_id);
    setEditActionError('');
    setAuthorityViewByAccessId((current) => ({
      ...current,
      [item.access_id]: 'caller',
    }));
    setEditPicks(picks);
    setEditResourceOperations(seedEditResourceOperations(seed));
    setEditApplicationRolePolicy(seedApplicationOperationRolePolicy(
      item.properties,
      item.resource_grants,
    ));
    setEditOpenResources(Object.fromEntries(
      Object.keys(item.resource_grants || {}).map((resource) => [resource, false]),
    ));
    setEditOpenPermissions(Object.fromEntries(
      Object.keys(item.resource_grants || {}).map((resource) => [resource, false]),
    ));
    setEditOpenTools(Object.fromEntries(
      Object.keys(item.resource_grants || {}).map((resource) => [resource, false]),
    ));
    setEditCatalogRows({ ...(item.catalog_row_by_resource || {}) });
    // Seeded from what the card COVERS, not from what it names: a wildcard
    // names nothing, and an empty picker is indistinguishable from an explicit
    // {} — the operator would then narrow the card with the first box they tick
    // believing they widen it.
    setEditNamedServiceOperations(
      seedNamedServiceOperations(
        seed,
        offeredNamedServiceOperations(
          resources,
          Object.keys(item.resource_grants || {}),
          (resource) => (item.catalog_row_by_resource || {})[resource] || resource,
        ),
      ),
    );
    setEditAccountScope(seedAccountScopeFromRecord(item));
    setEditLabel(item.label || '');
    setEditCompositionMode(
      projectPersonControlCoordinates(item)
        ? 'and'
        : item.composition_mode === 'or' ? 'or' : 'and',
    );
    setEditConversationTargets(cardConversationTargets(item.properties));
    setEditProjectAccounts(null);
    setEditAgentCapabilities(agentCapabilitySelectionMap(
      item.source === 'control' && isAgentDescriptorControl(item.properties)
        ? cardAgentCapabilityDefaults(item.properties)
        : cardAgentCapabilitySelection(item.properties),
    ));
    setEditAddedResources([]);
    setEditRemovedResources([]);
    setEditAcceptedOperations({});
    setEditSeedRevision((current) => current + 1);
  }, [resources, seedAccountScopeFromRecord]);
  // W587, the operator's rule (2026-10-06 13:43): "hib editor always load
  // the card when i simply open it. when i press edit it loads it again."
  // One read for every kind of Card: a Control through whoever holds it, a
  // project agent Card through its project, any other from the owner list.
  // Why the last read failed, so Edit and Reload can say the board is restarting.
  const lastReadError = useRef('');
  const readCurrentCard = useCallback(async (
    item: DelegatedAccessRecord,
  ): Promise<DelegatedAccessRecord | null> => {
    lastReadError.current = '';
    try {
      if (item.source === 'control') {
        const personControl = projectPersonControlCoordinates(item);
        const projectControl = projectControlCardUpdateTarget(item);
        const result = await dispatch(loadControlCard({
          controlId: item.access_id,
          holderSubject: applicationHolder(item) || undefined,
          projectRef: personControl?.projectRef || projectControl?.projectRef,
          targetSubject: personControl?.kind === 'person' ? personControl.targetSubject : undefined,
          invitationRef: personControl?.kind === 'invitation' ? personControl.invitationRef : undefined,
        })).unwrap();
        return result.access?.access_id === item.access_id ? result.access : null;
      }
      const projectAgent = projectAgentCardUpdateTarget(item);
      if (projectAgent) {
        const record = await dispatch(loadProjectAgentCard(projectAgent)).unwrap();
        return record.access_id === item.access_id ? record : null;
      }
      const listed = await dispatch(loadDelegatedAccess()).unwrap();
      return (listed.items || []).find((candidate) => candidate.access_id === item.access_id) || null;
    } catch (error) {
      lastReadError.current = String(error || '');
      return null;
    }
  }, [dispatch]);
  // Edit reads the Card first, then seeds the draft and pins its revision
  // from that read, never from a copy this tab loaded earlier.
  const beginEdit = useCallback(async (item: DelegatedAccessRecord): Promise<boolean> => {
    setOpenReadError('');
    editRequest.current = item.access_id;
    const current = await readCurrentCard(item);
    // A later Edit on another Card supersedes this one: its read is dropped.
    if (editRequest.current !== item.access_id) return false;
    if (!current) {
      setOpenReadError(isProjectHostRestarting(lastReadError.current)
        ? `${PROJECT_RESTARTING_MESSAGE} The editor was not opened; press Edit again.`
        : 'This Card could not be read from Connection Hub, so the editor was not opened. Try again.');
      return false;
    }
    startEdit(current);
    return true;
  }, [readCurrentCard, startEdit]);
  // Human label for one connected account (falls back to the id).
  const accountLabelById = useMemo(() => {
    const map = new Map<string, string>();
    accounts.forEach((account) => {
      map.set(account.account_id, account.email || account.display_name || account.workspace || account.account_id);
    });
    return map;
  }, [accounts]);
  // Which provider account-lists are expanded (the "+ choose" disclosure).
  const [expandedAccountProviders, setExpandedAccountProviders] = useState<Record<string, boolean>>({});
  useEffect(() => {
    const providerIds = (pendingServiceCapability?.accountRequirements || [])
      .map((requirement) => requirement.providerId);
    if (!providerIds.length) return;
    setExpandedAccountProviders((current) => {
      if (providerIds.every((provider) => current[provider])) return current;
      return {
        ...current,
        ...Object.fromEntries(providerIds.map((provider) => [provider, true])),
      };
    });
  }, [pendingServiceCapability]);
  const focusedAccessId = useRef<string | null>(null);
  // W304 finding 21: the Card a link opened, shown on its own and read only
  // until the person presses Edit; Save and Cancel come back to it.
  const [viewAccessId, setViewAccessId] = useState<string | null>(null);
  // W319: a project link to another person's agent Card, opened through the project.
  const projectAgentCardAttempt = useRef<string | null>(null);
  const projectAgentCardPending = useRef(false);
  // The Card whose linked Control Card the person is opening from it. Verified, that Control Card holds
  // the focused slot and this Card's link is done; until then the link is still loading.
  const [linkedSwitch, setLinkedSwitch] = useState<LinkedControlSwitch | null>(null);
  // W587: the focus a fresh server read has answered. A Control link always
  // reads the server, even when a copy is cached: another admin may have
  // saved since this tab loaded it, and only the read shows that revision.
  const [controlFocusReadKey, setControlFocusReadKey] = useState<string | null>(null);
  // The Card a Control link's own read just opened (its open read is done).
  const openReadDone = useRef<string | null>(null);
  // Keyed by value, not object identity, so a re-render never re-reads.
  const controlFocus = accessCardFocus?.controlOnly ? accessCardFocus : null;
  const controlFocusValue = controlFocus ? controlFocusKey(controlFocus) : null;
  // W587 C: "Try again" on a Card that did not open while the board restarted.
  const [focusRetry, setFocusRetry] = useState(0);
  // The open read did not answer within CONTROL_OPEN_READ_SECONDS: shown with "Try again".
  const [focusTimedOut, setFocusTimedOut] = useState(false);
  useEffect(() => {
    const read = controlFocusRead(accessCardFocus);
    if (!read || !accessCardFocus) return;
    let current = true;
    const key = controlFocusKey(accessCardFocus);
    setControlFocusReadKey(null);
    setFocusTimedOut(false);
    setAccessCardFocusState('loading');
    const reading = dispatch(loadControlCard(read)).unwrap()
      .then((result) => {
        if (!current) return;
        const found = Boolean(result.access && matchesAccessCardFocus(result.access, accessCardFocus));
        setFocusTimedOut(false);
        setAccessCardFocusState(found ? 'resolved' : 'unavailable');
        if (found) {
          openReadDone.current = accessCardFocus.accessId;
          setControlFocusReadKey(key);
        }
      })
      .catch(() => {
        if (!current) return;
        // A late refusal shows its own reason, not the timeout text.
        setFocusTimedOut(false);
        setAccessCardFocusState('unavailable');
      });
    const cancel = onPendingTooLong(reading, CONTROL_OPEN_READ_SECONDS * 1000, () => {
      if (!current) return;
      setFocusTimedOut(true);
      setAccessCardFocusState('unavailable');
    });
    // An explicit retry (focusRetry) or leaving the Card retires this read: it stops holding busy and its
    // late answer can no longer replace the Card the newer read opened.
    return () => { current = false; cancel(); dispatch(retireControlReads()); };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [controlFocusValue, focusRetry, dispatch]);
  // W587, the operator's rule (14:50): "i asked not to refetch! i asked only
  // when card is opened in connection hub (clicked on it for preview) and when
  // edit is pressed. only then". Opening a Card reads it ONCE; nothing re-reads
  // it while it is open (no list reload, tab return, re-render or Card update).
  // A Control link already read the Card to open it: that read is this open's.
  useEffect(() => {
    if (!viewAccessId) {
      openReadDone.current = null;
      return;
    }
    if (openReadDone.current === viewAccessId) {
      openReadDone.current = null;
      return;
    }
    const record = freshestCard(items, focusedCard, viewAccessId);
    if (record) void readCurrentCard(record);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [viewAccessId]);

  useEffect(() => {
    if (!accessCardFocus) {
      focusedAccessId.current = null;
      setAccessCardFocusState('idle');
      setViewAccessId(null);
      return;
    }
    if (accessCardFocus.controlOnly && controlFocusReadKey !== controlFocusKey(accessCardFocus)) return;
    const match = findAccessCardFocus(
      [...items, ...(focusedCard ? [focusedCard] : [])],
      accessCardFocus,
    );
    const item = match && freshestCard(items, focusedCard, match.access_id);
    if (!item) {
      if (!accessCardFocus.controlOnly) {
        setAccessCardFocusState(unmatchedAccessCardFocusState({
          loading: delegatedAccessLoading || projectAgentCardPending.current,
          linkedSwitch,
          accessId: accessCardFocus.accessId,
        }));
      }
      return;
    }
    setAccessCardFocusState('resolved');
    if (focusedAccessId.current !== accessCardFocus.accessId) {
      focusedAccessId.current = accessCardFocus.accessId;
      setViewAccessId(item.access_id);
      // A link opens the Card to read. Only a link that asks for a change (an
      // operation to grant, an account or claims to allow) opens the editor.
      if (accessCardFocusRequestsEdit(accessCardFocus)) {
        // W587: the requested operation is added only after beginEdit's read
        // seeded the draft; added before, the seed would drop it.
        const { resource, outerOperation } = accessCardFocus;
        // W918: a link never seeds a change to another person's personal MCP server; it opens the Card to edit
        // what this viewer may, with that connector read-only.
        const seedsForbiddenConnector = isConnectorResource(resource)
          && connectorsOwnerOnly(item.grantor_subject, platformUserId);
        void beginEdit(item).then((opened) => {
          if (opened && !seedsForbiddenConnector) {
            setEditResourceOperations((current) => withLinkedOperation(current, resource, outerOperation));
          }
        });
      }
    }
    if (accessCardFocus.accountId) {
      const account = accounts.find(
        (candidate) => candidate.account_id === accessCardFocus.accountId,
      );
      if (account?.provider_id) {
        setExpandedAccountProviders((current) => ({
          ...current,
          [account.provider_id]: true,
        }));
      }
    }
  }, [
    accessCardFocus,
    controlFocusReadKey,
    items,
    focusedCard,
    accounts,
    delegatedAccessLoading,
    beginEdit,
    platformUserId,
    linkedSwitch,
  ]);
  useEffect(() => {
    // The Card is not in this person's own list: ask for it through the
    // project the link names. The focus effect above resolves it from
    // focusedCard, or shows it unavailable when the board says no.
    const target = projectAgentCardFocus(accessCardFocus);
    if (!target || !accessCardFocus || delegatedAccessLoading) return;
    if (findAccessCardFocus([...items, ...(focusedCard ? [focusedCard] : [])], accessCardFocus)) return;
    const key = `${target.projectRef}|${target.accessId}`;
    if (projectAgentCardAttempt.current === key) return;
    projectAgentCardAttempt.current = key;
    projectAgentCardPending.current = true;
    setAccessCardFocusState('loading');
    void dispatch(loadProjectAgentCard(target)).unwrap()
      .catch(() => setAccessCardFocusState('unavailable'))
      .finally(() => { projectAgentCardPending.current = false; });
  }, [accessCardFocus, delegatedAccessLoading, dispatch, items, focusedCard]);
  // Per-account claim binding chosen while granting a PENDING request (consent card).
  const [pendingAccountScope, setPendingAccountScope] = useState<Record<string, Record<string, string[]>>>({});
  const [pendingExistingAccountScope, setPendingExistingAccountScope] = useState<Record<string, Record<string, string[]>>>({});
  const togglePendingAccount = makeToggleAccountClaim(setPendingAccountScope);
  const toggleCreateAccount = makeToggleAccountClaim(setCreateAccountScope);
  const pendingOperationReady = pendingGrant?.outerOperation
    ? pendingOuterApprovalReady(
      pendingOuterCapability,
      pendingOperationSelected,
      pendingCheckedClaims,
    )
      : pendingServiceApprovalReady(
      pendingServiceCapability,
      pendingOperationSelected,
      pendingCheckedClaims,
      pendingAccountScope,
    );
  // Seed the pending consent card's per-account picker ONCE (per client) from
  // the agent's existing grant, after the account list + grant registry load.
  // Without this, re-consent for a newly-demanded door claim (e.g. mail:send)
  // renders every prior per-account binding unchecked. The ref guard seeds the
  // stored state but never clobbers the user's in-progress ticks.
  const seededPendingFor = useRef<string | null>(null);
  useEffect(() => {
    if (!pendingGrant) {
      seededPendingFor.current = null;
      setPendingExistingAccountScope({});
      return;
    }
    if (seededPendingFor.current === pendingGrant.clientId) return;
    if (delegatedAccessLoading || delegatedAccountsLoading) return;
    if (pendingOperationRequested && !pendingServiceCapability) return;
    const existing = items.find(
      (record) => (record.client_id || '') === pendingGrant.clientId
        && !!record.account_scope && Object.keys(record.account_scope).length > 0,
    );
    seededPendingFor.current = pendingGrant.clientId;
    // Guided per-account ask: the denial names one exact account + claim. Open
    // that provider and select only that requested pair as the proposal. This
    // is not authority until the user presses Grant access; other matching
    // accounts remain visible and unselected.
    const existingScope = existing ? seedAccountScopeFromRecord(existing) : {};
    let proposedScope = existingScope;
    if (pendingGrant.accountId && pendingGrant.accountClaim) {
      const account = accounts.find((item) => (item.account_id || '') === pendingGrant.accountId);
      const provider = account?.provider_id || '';
      if (provider) {
        setExpandedAccountProviders((current) => ({ ...current, [provider]: true }));
      }
      proposedScope = proposeExactAccountClaim(
        existingScope,
        pendingServiceCapability,
        accounts,
        pendingGrant.accountId,
        pendingGrant.accountClaim,
      );
    }
    // Restore only what this agent was ALREADY granted before (re-consent) —
    // that is existing state, not a new pre-tick.
    setPendingExistingAccountScope(existingScope);
    setPendingAccountScope(proposedScope);
  }, [
    pendingGrant,
    items,
    accounts,
    delegatedAccessLoading,
    delegatedAccountsLoading,
    pendingOperationRequested,
    pendingServiceCapability,
    seedAccountScopeFromRecord,
  ]);
  const pendingInvocationChoiceRequested = pendingChoiceRequested(pendingGrant);
  // A policy is committed only through the focused transaction, which needs
  // the card, the operation, and the change id from the denial. A request that
  // asks for a choice but lacks one of them cannot be granted from here.
  const pendingFocused = pendingFocusedIdentity(pendingGrant);
  const pendingInvocationChoiceReady = Boolean(pendingInvocationChoiceRequested && pendingFocused);
  // The mode the grant submits: the user's choice (or the link's preset) when
  // the transaction can carry it; otherwise the grant carries no policy.
  const pendingSubmitMode: InvocationMode | undefined =
    pendingFocused && pendingInvocationMode ? pendingInvocationMode : undefined;
  const pendingGrantDisabled = busy || (pendingOperationRequested
    ? !pendingOperationReady
    : (
      !pendingCheckedClaims.length
      && !selectedResourceEntries.length
      && !Object.keys(pendingAccountScope).length
    ))
    || Boolean(pendingInvocationChoiceRequested && !pendingInvocationChoiceReady)
    || Boolean(pendingInvocationChoiceRequested && !pendingInvocationMode);

  // The per-account permission picker: a disclosure per provider showing
  // "<n>/<m> accounts" (or "no accounts yet" when unbound) so a large account
  // list stays legible; expanding shows EACH connected account with its own
  // approved claims as checkboxes — so "read+write on one account, read-only on
  // another" is picked here. Reused by the Edit blocks and the pending consent
  // card.
  const renderAccountScopePicker = (
    scope: Record<string, Record<string, string[]>>,
    onToggle: (provider: string, accountId: string, claim: string, checked: boolean) => void,
    who: string,
    options?: {
      title?: string;
      existingScope?: Record<string, Record<string, string[]>>;
      requestedClaims?: Record<string, string[]>;
      composition?: EffectiveCompositionView;
    },
  ) => {
    if (!providersWithAccounts.size) return null;
    const selectedAccounts = Object.values(scope).reduce(
      (total, providerScope) => total + Object.values(providerScope).filter((claims) => claims.length > 0).length,
      0,
    );
    const selectedPermissions = Object.values(scope).reduce(
      (total, providerScope) => total + Object.values(providerScope).reduce(
        (providerTotal, claims) => providerTotal + claims.length,
        0,
      ),
      0,
    );
    const effectiveAccountScope = options?.composition?.effective.account_scope || {};
    const effectiveAccounts = Object.values(effectiveAccountScope).reduce(
      (total, providerScope) => total + Object.values(providerScope).filter((claims) => claims.length > 0).length,
      0,
    );
    const effectivePermissions = Object.values(effectiveAccountScope).reduce(
      (total, providerScope) => total + Object.values(providerScope).reduce(
        (providerTotal, claims) => providerTotal + claims.length,
        0,
      ),
      0,
    );
    return (
      <details className="account-scope-section edit-section">
        <summary>
          <span className="edit-section__name">
            {options?.title || `Which accounts and permissions may ${who} use?`}
          </span>
          <InfoMark text={`Choose the connected accounts ${who} may use and the provider permissions available on each account.`} />
          <span className="edit-section__count">
            {options?.composition
              ? `${effectiveAccounts} effective accounts · ${effectivePermissions} effective permissions · ${selectedAccounts} accounts on Caller Card`
              : (selectedAccounts
                  ? `${selectedAccounts} account${selectedAccounts === 1 ? '' : 's'} · ${selectedPermissions} permissions`
                  : 'none selected')}
          </span>
        </summary>
        <div className="account-scope-section__body">
          {Array.from(providersWithAccounts.entries()).map(([provider, providerAccounts]) => {
            const providerScope = scope[provider] || {};
            const boundCount = Object.keys(providerScope).filter((id) => id !== '*').length;
            const total = providerAccounts.length;
            const open = Boolean(expandedAccountProviders[provider]);
            return (
              <details
                key={provider}
                open={open}
                onToggle={(event) => {
                  const providerOpen = event.currentTarget.open;
                  setExpandedAccountProviders((current) => ({
                    ...current, [provider]: providerOpen,
                  }));
                }}
              >
                <summary className="muted account-provider-summary">
                  {providers[provider]?.label || provider}
                  {' — '}
                  {providerAccountsSummary(boundCount, total)}
                  {open ? null : <span className="account-sub"> · + choose</span>}
                </summary>
                <div className="account-provider-body">
                  {providerAccounts.map((account) => {
                    const held = new Set(providerScope[account.account_id] || []);
                    const alreadyGranted = new Set(
                      options?.existingScope?.[provider]?.[account.account_id] || [],
                    );
                    const requestedClaims = new Set(options?.requestedClaims?.[provider] || []);
                    const supported = account.claims || [];
                    return (
                      <div className="account-provider-account" key={account.account_id}>
                        <div className="account-sub">
                          {account.email || account.display_name || account.workspace || account.account_id}
                        </div>
                        {supported.length ? (
                          <div className="resource-grants">
                            {supported.map((claim) => {
                              const callerSelected = held.has(claim);
                              const controlAccounts = options?.composition?.control.account_scope?.[provider]
                                || options?.composition?.control.account_scope?.['*']
                                || {};
                              const controlSelected = authorityValueSelected(
                                controlAccounts[account.account_id] || controlAccounts['*'], claim,
                              );
                              const diffState = options?.composition
                                ? compositionRowState(
                                    callerSelected,
                                    controlSelected,
                                    options.composition.mode,
                                  )
                                : 'absent';
                              const status = pendingSelectionStatus(
                                alreadyGranted.has(claim),
                                callerSelected,
                                requestedClaims.has(claim),
                              );
                              return (
                                <label
                                  className={[
                                    'grant-chip',
                                    diffState === 'added' ? 'authority-diff-added' : '',
                                    diffState === 'removed' ? 'authority-diff-removed' : '',
                                  ].filter(Boolean).join(' ')}
                                  key={claim}
                                  title={grantOptionByName.get(claim)?.label || undefined}
                                >
                                  <input
                                    type="checkbox"
                                    checked={callerSelected}
                                    onChange={(event) => onToggle(provider, account.account_id, claim, event.target.checked)}
                                  />
                                  <span>{claim}</span>
                                  <PendingStatus status={status} />
                                  {diffState === 'added' ? (
                                    <span className="badge badge-ok">added by {options?.composition?.controlLabel}</span>
                                  ) : null}
                                  {diffState === 'removed' ? (
                                    <span className="badge badge-error">removed by {options?.composition?.controlLabel}</span>
                                  ) : null}
                                </label>
                              );
                            })}
                          </div>
                        ) : (
                          <div className="account-sub">No approved permissions on this account yet.</div>
                        )}
                      </div>
                    );
                  })}
                </div>
              </details>
            );
          })}
          <div className="account-sub account-scope-section__note">
            {options?.existingScope
              ? 'Items marked Already granted are current card permissions. Other checked items are choices this grant will add.'
              : `Tick the permissions ${who} may use on each account. Nothing is granted until you tick it — a provider with no ticks gives ${who} no account access there.`}
          </div>
        </div>
      </details>
    );
  };

  // Same prerequisite handling as the create form: ticking an operation adds
  // its claims, and dropping a claim drops dependent operations. Adding a
  // claim never selects an operation.
  const toggleEditClaim = (resource: string, claim: string, checked: boolean) => {
    setEditPicks((current) => ({ ...current, [`${resource}:${claim}`]: checked }));
    const resourceOption = catalogRowFor(resources, resource, editRowFor);
    if (!resourceOption) return;
    const updatedGrants = editableClaimsFor(
      items.find((item) => item.access_id === editingAccessId)
        || (focusedCard?.access_id === editingAccessId ? focusedCard : undefined)
        || { access_id: '' },
      resource,
    ).filter((item) => (
      item === claim ? checked : editPicks[`${resource}:${item}`] === true
    ));
    if (resource !== APPLICATION_API_RESOURCE) {
      setEditResourceOperations((current) => {
        return {
          ...current,
          [resource]: retainOperationsWithSelectedClaims(
            current[resource] || [],
            resourceOption.operations || [],
            updatedGrants,
          ),
        };
      });
    }
    if (checked) return;
    setEditNamedServiceOperations((current) => {
      const existingNamespaces = current[resource];
      if (!existingNamespaces) return current;
      const removesSurfaceAccess = commonOperationGrants(resourceOption).includes(claim);
      const nextNamespaces: Record<string, string[]> = {};
      (resourceOption.named_services || []).forEach((namespace) => {
        const disallowed = new Set(
          operationRows(namespace)
            .filter((row) => removesSurfaceAccess || doorGrantsForOperation(
              resourceOption,
              namespace,
              row.operation,
              row.grants,
            ).includes(claim))
            .map((row) => row.operation),
        );
        const remaining = (existingNamespaces[namespace.namespace] || [])
          .filter((operation) => !disallowed.has(operation));
        if (remaining.length) nextNamespaces[namespace.namespace] = remaining;
      });
      return { ...current, [resource]: nextNamespaces };
    });
  };

  const toggleEditApplicationApiOperation = (
    operationRef: string,
    checked: boolean,
  ) => {
    if (!operationRef) return;
    if (!checked) {
      setEditApplicationRolePolicy((current) => (
        removeApplicationOperationRole(current, operationRef)
      ));
    }
    setEditResourceOperations((current) => {
      const selected = new Set(current[APPLICATION_API_RESOURCE] || []);
      if (checked) selected.add(operationRef);
      else selected.delete(operationRef);
      return {
        ...current,
        [APPLICATION_API_RESOURCE]: Array.from(selected),
      };
    });
  };

  const changeEditApplicationDefault = (role: string) => {
    setEditApplicationRolePolicy((current) => changeApplicationDefaultRole(current, role));
  };

  const toggleEditResourceOperation = (
    resource: string,
    operation: string,
    grants: string[],
    checked: boolean,
  ) => {
    if (checked) {
      setEditPicks((current) => ({
        ...current,
        ...Object.fromEntries(
          grants.map((grant) => [`${resource}:${grant}`, true]),
        ),
      }));
    }
    if (!checked) {
      // An unticked operation takes its pending choice with it.
      setEditInvocationModes((current) => {
        const next = { ...current };
        delete next[`${resource}:${operation}`];
        return next;
      });
    }
    setEditResourceOperations((current) => {
      const next = { ...current };
      const selected = new Set(current[resource] || []);
      if (checked) selected.add(operation);
      else selected.delete(operation);
      next[resource] = Array.from(selected);
      return next;
    });
  };

  const setEveryEditResourceOperation = (
    resource: string,
    resourceOption: DelegatedAccessResourceOption,
    checked: boolean,
  ) => {
    const operations = resourceOption.operations || [];
    setEditResourceOperations((current) => ({
      ...current,
      [resource]: checked ? operations.map((operation) => operation.name) : [],
    }));
    if (checked) {
      setEditPicks((current) => ({
        ...current,
        ...Object.fromEntries(operations.flatMap((operation) => (
          (operation.grants || []).map((grant) => [`${resource}:${grant}`, true])
        ))),
      }));
      return;
    }
    const operationNames = new Set(operations.map((operation) => operation.name));
    setEditInvocationModes((current) => Object.fromEntries(
      Object.entries(current).filter(([key]) => {
        const prefix = `${resource}:`;
        return !key.startsWith(prefix) || !operationNames.has(key.slice(prefix.length));
      }),
    ));
  };

  const toggleEditNamedServiceOperation = (
    resource: string,
    namespace: string,
    operation: string,
    grants: string[],
    checked: boolean,
  ) => {
    // Unticking a held choice the Control no longer allows is its explicit removal.
    {
      const editing = items.find((item) => item.access_id === editingAccessId)
        || (focusedCard?.access_id === editingAccessId ? focusedCard : undefined);
      const key = editing
        ? outsideOperationKey(linkedControlCard(editing)?.outside_control, resource, namespace, operation)
        : null;
      if (key) {
        setEditRemovedOutside((current) => {
          const next = new Set(current);
          if (checked) next.delete(key); else next.add(key);
          return next;
        });
      }
    }
    if (checked) {
      const resourceOption = catalogRowFor(resources, resource, editRowFor);
      const namespaceOption = resourceOption?.named_services?.find(
        (item) => item.namespace === namespace,
      );
      const required = resourceOption && namespaceOption
        ? doorGrantsForOperation(resourceOption, namespaceOption, operation, grants)
        : grants;
      setEditPicks((current) => ({
        ...current,
        ...Object.fromEntries(required.map((grant) => [`${resource}:${grant}`, true])),
      }));
      // The agent calls this operation through an MCP bridge tool; tick
      // it too when the draft lacks it and the Control allows it. Its Once or
      // Every time choice stays the owner's, as for any added permission.
      const editing = items.find((item) => item.access_id === editingAccessId)
        || (focusedCard?.access_id === editingAccessId ? focusedCard : undefined);
      const control = editing ? linkedControlCard(editing) : undefined;
      const controlAllowed = control?.state === 'active'
        ? (control.control_authority?.resource_operations || {})[resource] || []
        : undefined;
      const controlUnavailable = Boolean(control) && control?.state !== 'active';
      if (controlUnavailable) setBridgeControlUnavailable(true);
      const bridge = bridgeToAdd(operation, {
        offered: (resourceOption?.operations || []).map((item) => item.name),
        selected: editResourceOperations[resource] || [],
        controlAllowed,
        controlUnavailable,
      });
      if (bridge) {
        setEditResourceOperations((current) => withLinkedOperation(current, resource, bridge));
        setAddedBridges((current) => ({
          ...current,
          [`${resource}\n${bridge}`]: Array.from(new Set([...(current[`${resource}\n${bridge}`] || []), operation])),
        }));
      }
    }
    if (!checked) {
      // The bridge this operation was called through goes with the last
      // ticked operation that needs it.
      const offered = (catalogRowFor(resources, resource, editRowFor)?.operations || []).map((item) => item.name);
      const stillTicked = Object.entries(editNamedServiceOperations[resource] || {}).flatMap(
        ([name, operations]) => (operations || []).filter((item) => !(name === namespace && item === operation)));
      const bridge = bridgeToRemove(operation, { offered, selected: editResourceOperations[resource] || [], stillTicked });
      if (bridge) {
        setEditResourceOperations((current) => ({
          ...current, [resource]: (current[resource] || []).filter((item) => item !== bridge),
        }));
        setAddedBridges((current) => {
          const next = { ...current };
          delete next[`${resource}\n${bridge}`];
          return next;
        });
      }
    }
    setEditNamedServiceOperations((current) => {
      const namespaces = { ...(current[resource] || {}) };
      const existing = namespaces[namespace] || [];
      const updated = checked
        ? Array.from(new Set([...existing, operation]))
        : existing.filter((item) => item !== operation);
      if (updated.length) namespaces[namespace] = updated;
      else delete namespaces[namespace];
      // The resource key stays when empty: absent means no narrowing, present
      // and empty means nothing allowed.
      return { ...current, [resource]: namespaces };
    });
  };

  const clearEditState = () => {
    editBaseRevision.current = null;
    editBaseCatalog.current = null;
    setEditRefusedStale(false);
    setEditRemovedOutside(new Set());
    setEditingAccessId(null);
    setEditPicks({});
    setEditResourceOperations({});
    setAddedBridges({});
    setBridgeControlUnavailable(false);
    setEditApplicationRolePolicy({ defaultRole: '', operationRoles: {} });
    setEditOpenResources({});
    setEditOpenPermissions({});
    setEditOpenTools({});
    setEditInvocationModes({});
    setEditNamedServiceOperations({});
    setEditAccountScope({});
    setEditLabel('');
    setEditCompositionMode('and');
    setEditConversationTargets([]);
    setEditProjectAccounts(null);
    setEditAgentCapabilities({});
    setEditActionError('');
    setEditSaveNotice('');
    setEditAddedResources([]);
    setEditRemovedResources([]);
    setEditAcceptedOperations({});
  };

  const resetAgentToControlDefaults = async () => {
    const pending = confirmAgentReset;
    if (!pending) return;
    setConfirmAgentReset(null);
    setEditActionError('');
    try {
      const result = await dispatch(updateAgentCapabilitySelection({
        accessId: pending.accessId,
        resetToControlDefaults: true,
        expectedCardRevision: pending.cardRevision,
      })).unwrap();
      if (!result || result.ok === false) {
        setEditActionError(
          result?.message
          || (result?.status === 409
            ? 'This Agent Card changed while the reset was open. Review the current Card and try again.'
            : `Control defaults were not applied: ${result?.error || 'request refused'}`),
        );
        void dispatch(loadDelegatedAccess());
        return;
      }
      clearEditState();
      void dispatch(loadDelegatedAccess());
    } catch (error) {
      setEditActionError(`Control defaults were not applied: ${String(error || 'request refused')}`);
    }
  };

  const returnToDescriptor = async () => {
    const pending = confirmReturnToDescriptor;
    if (!pending) return;
    setConfirmReturnToDescriptor(null);
    setEditActionError('');
    try {
      const result = await dispatch(returnControlToDescriptor({
        accessId: pending.accessId,
        holderSubject: pending.holderSubject,
        expectedCardRevision: pending.cardRevision,
        expectedCatalogVersion: pending.catalogVersion,
      })).unwrap();
      if (!result || result.ok === false) {
        setEditActionError(
          result?.status === 409
            ? 'This Control changed while the dialog was open. Review the current Control and try again.'
            : `The Control was not returned to its descriptor: ${result?.error || 'request refused'}`,
        );
        void dispatch(loadDelegatedAccess());
        return;
      }
      clearEditState();
      void dispatch(loadDelegatedAccess());
    } catch (error) {
      setEditActionError(`The Control was not returned to its descriptor: ${String(error || 'request refused')}`);
    }
  };

  const renderReturnToDescriptorDialog = () => (
    <ConfirmDialog
      open={confirmReturnToDescriptor !== null}
      title={`Return ${confirmReturnToDescriptor?.label || 'this Control'} to its descriptor?`}
      body="Your explicit list stops applying. At the agent's next synchronization the Control is seeded from the current descriptor again, and later descriptor changes, additions included, reach it. Choices people kept on their Agent Cards apply again where the descriptor allows them."
      confirmLabel="Return to descriptor"
      onCancel={() => setConfirmReturnToDescriptor(null)}
      onConfirm={() => { void returnToDescriptor(); }}
    />
  );

  const renderRevokeUnselectedDialog = () => (
    <ConfirmDialog
      open={confirmRevokeUnselected !== null}
      title={`Revoke unticked permissions of ${confirmRevokeUnselected ? cardTitle(confirmRevokeUnselected) : 'this Agent Card'}?`}
      body={'Save keeps every permission already granted, so conversations that chose one keep it; only new '
        + 'conversations start from your selection. This saves your selection and also withdraws every permission '
        + 'you left unticked from this agent: every conversation, older ones included, loses it at once. '
        + 'To give one back later, tick it and grant it again.'}
      confirmLabel="Save and revoke"
      onCancel={() => setConfirmRevokeUnselected(null)}
      onConfirm={() => {
        const pending = confirmRevokeUnselected;
        setConfirmRevokeUnselected(null);
        if (pending) void saveEdit(pending, true);
      }}
    />
  );

  const renderAgentResetDialog = () => (
    <ConfirmDialog
      open={confirmAgentReset !== null}
      title={`Reset ${confirmAgentReset?.label || 'this Agent Card'}?`}
      body="The current Control Card defaults become the starting selection for new conversations. Connected accounts and custom MCP servers stay on this card. Existing conversations keep their saved choices within the live Control Card."
      confirmLabel="Use Control defaults"
      onCancel={() => setConfirmAgentReset(null)}
      onConfirm={() => { void resetAgentToControlDefaults(); }}
    />
  );

  // The catalog's claims (so one can be added) union the record's own (so a
  // claim the catalog dropped is still shown and removable).
  const editableClaimsFor = (item: DelegatedAccessRecord, resource: string): string[] => {
    const option = catalogRowFor(
      resources, resource, (key) => (item.catalog_row_by_resource || {})[key] || key,
    );
    return Array.from(new Set([
      ...((item.resource_grants || {})[resource] || []),
      ...(option ? grantsForResource(option) : []),
    ]));
  };

  /** Claims this card holds that the active catalog no longer offers, per the
   *  backend's comparison. */
  const withdrawnClaims = (item: DelegatedAccessRecord, resource: string): Set<string> => {
    const rows = item.catalog_drift?.removed?.claims || [];
    return new Set(
      rows.filter((row) => row.resource === resource && row.claim).map((row) => row.claim as string),
    );
  };

  /** The resources this edit submits: the card's own minus the ones marked
   *  for removal, plus the ones being added. */
  const editResourceKeys = (item: DelegatedAccessRecord): string[] =>
    editedResourceKeys(Object.keys(item.resource_grants || {}), editAddedResources, editRemovedResources);

  /** The switch for the project's accounts, as Save would leave it. Who cuts the Card down switches it off with that, as at
   *  the first approval, unless they set it themselves. */
  const editedProjectAccounts = (item: DelegatedAccessRecord): boolean => {
    if (editProjectAccounts !== null) return editProjectAccounts;
    const kept = new Set(editResourceKeys(item));
    return projectAccountsOn(item) === true && startsOn(seedEditResourceOperations(defaultsSeedRecord(item)),
      Object.fromEntries(Object.entries(editResourceOperations).filter(([resource]) => kept.has(resource))));
  };

  /** The operations the card already grants on a resource. An added resource
   *  grants none yet, whatever equal names other resources carry. */
  const editGrantedOperations = (item: DelegatedAccessRecord, resource: string): string[] =>
    resource in (item.resource_grants || {}) ? (item.resource_operations?.[resource] || []) : [];

  const editDirectClaims = (item: DelegatedAccessRecord, resource: string): string[] =>
    editableClaimsFor(item, resource).filter((claim) => editPicks[`${resource}:${claim}`] === true);

  const editDirectResourceHasAuthority = (item: DelegatedAccessRecord, resource: string): boolean =>
    resourceSelectionHasAuthority(
      editDirectClaims(item, resource),
      editResourceOperations[resource],
      editNamedServiceOperations[resource],
    );

  // An edit keeps every application-managed grant exactly as the Card holds it (W661 S5).
  const editManagedFor = (resource: string) => managedGrantsOf(catalogRowFor(resources, resource, editRowFor));
  const editKeptClaims = (item: DelegatedAccessRecord, resource: string): string[] => {
    // W667: a grant a hidden held operation needs stays exactly as the Card holds it.
    const hidden = hiddenHeldGrants(catalogRowFor(resources, resource, editRowFor),
      (item.resource_operations || {})[resource] || [], (item.resource_grants || {})[resource] || []);
    const claims = Array.from(new Set([...editKeptClaimsSelected(item, resource), ...hidden]));
    const managed = editManagedFor(resource);
    if (!managed.size) return claims;
    const held = ((item.resource_grants || {})[resource] || []).filter((grant: string) => managed.has(grant));
    return Array.from(new Set([...claims.filter((claim) => !managed.has(claim)), ...held]));
  };
  // W918: the Card may hold a connector this viewer's catalog cannot place (another owner's personal MCP server,
  // absent from the viewer's own catalog). The viewer cannot tell which route serves it, so every route the Card
  // holds stays exactly as held; dropping it would cut the owner's connector off its transport on an unrelated Save.
  const holdsUnplacedConnector = (item: DelegatedAccessRecord): boolean => editResourceKeys(item).some((resource) => (
    isConnectorResource(resource)
    && editDirectResourceHasAuthority(item, resource)
    && !editSelectionIndex.parentsByChild[(item.catalog_row_by_resource || {})[resource] || editRowFor(resource)]?.length
  ));
  const withHeldRoutes = (
    item: DelegatedAccessRecord, routed: Record<string, string[]>, kept: Record<string, string[]>,
  ): Record<string, string[]> => {
    if (!holdsUnplacedConnector(item)) return routed;
    const out = { ...routed };
    Object.entries(kept).forEach(([resource, claims]) => {
      const row = (item.catalog_row_by_resource || {})[resource] || editRowFor(resource);
      if (editSelectionIndex.childrenByParent[row]?.length && claims.length && !out[resource]) out[resource] = claims;
    });
    return out;
  };
  // A resource family's discovery container ("My MCP connectors") is shown, never submitted, on a hosted Agent
  // Card and on an application's descriptor Control: the exact connectors are the authority (delegated-cards.md,
  // "Two classes of authority"). Every other Card keeps its routes.
  const familyRoutesFor = (item: DelegatedAccessRecord): Set<string> => familyRouteResources({
    item,
    candidates: [
      ...Object.keys(item.resource_grants || {}),
      ...editAddedResources,
      ...(item.resource_offers || []).map((offer) => offer.resource),
    ],
    isSelectionRoute: (resource) => Boolean(catalogRowFor(
      resources, resource, (key) => (item.catalog_row_by_resource || {})[key] || editRowFor(key),
    )?.resource_selection),
  });
  const editSubmittedRoutes = (
    item: DelegatedAccessRecord, routed: Record<string, string[]>,
  ): Record<string, string[]> => withoutFamilyRoutes(
    routed, familyRoutesFor(item), (resource) => (item.catalog_row_by_resource || {})[resource] || editRowFor(resource),
  );
  const editKeptClaimsSelected = (item: DelegatedAccessRecord, resource: string): string[] => {
    if (resource === APPLICATION_API_RESOURCE) {
      return editApplicationRolePolicy.defaultRole
        ? [editApplicationRolePolicy.defaultRole]
        : [];
    }
    const row = (item.catalog_row_by_resource || {})[resource] || editRowFor(resource);
    const childRows = new Set(editSelectionIndex.childrenByParent[row] || []);
    if (!childRows.size) return editDirectClaims(item, resource);
    const hasSelectedChild = editResourceKeys(item).some((candidate) => {
      const candidateRow = (item.catalog_row_by_resource || {})[candidate] || editRowFor(candidate);
      return childRows.has(candidateRow) && editDirectResourceHasAuthority(item, candidate);
    });
    if (!hasSelectedChild) {
      return holdsUnplacedConnector(item) ? [...((item.resource_grants || {})[resource] || [])] : [];
    }
    const option = resources.find((candidate) => candidate.resource === row);
    return option ? grantsForResource(option) : [];
  };

  /** The caller authority represented by the unsaved controls. It is also the
   *  exact left-hand side of the linked Control Card preview. */
  const pendingCallerAuthority = (item: DelegatedAccessRecord): DelegatedControlCardAuthority => {
    const kept = Object.fromEntries(
      editResourceKeys(item)
        .filter((resource) => editResourceHasAuthority(item, resource))
        .map((resource) => [resource, editKeptClaims(item, resource)]),
    );
    const routed = editSubmittedRoutes(item, withHeldRoutes(item, materializeSelectionRouteGrants(
      resources,
      editSelectionIndex,
      kept,
      editRowFor,
      Object.keys(kept),
    ), kept));
    const named = Object.fromEntries(
      Object.entries(editNamedServiceOperations)
        .filter(([resource]) => resource in routed)
        .map(([resource, namespaces]) => [resource, namespaces]),
    );
    const applicationOperations = editResourceOperations[APPLICATION_API_RESOURCE] || [];
    const properties = withConversationTargets(applicationOperationPropertiesForSelection({
      properties: item.properties || {},
      policy: editApplicationRolePolicy,
      selectedOperations: applicationOperations,
      resourceSelected: APPLICATION_API_RESOURCE in routed,
      resourcePreviouslySelected: APPLICATION_API_RESOURCE in (item.resource_grants || {}),
    }), editConversationTargets);
    return {
      operations: [],
      resource_grants: routed,
      resource_operations: Object.fromEntries(
        Object.keys(routed).map((resource) => [resource, editResourceOperations[resource] || []]),
      ),
      named_service_operations: named,
      effective_named_service_operations: named,
      account_scope: cardTakesAccountBinding(item) ? editAccountScope : {},
      properties,
    };
  };

  /** Operations the editor added that still have no invocation choice. The
   *  save waits for them: granted through the card update they would run as
   *  "always" until a later policy call, which is not what the user picked. */
  const editMissingChoices = (item: DelegatedAccessRecord): Array<{ resource: string; operation: string }> =>
    item.source === 'control'
      ? []
      : editResourceKeys(item).flatMap((resource) => (
        resource === APPLICATION_API_RESOURCE
          ? []
          : splitEditedOperations(
            editGrantedOperations(item, resource),
            editResourceOperations[resource] || [],
            (operation) => editInvocationModes[`${resource}:${operation}`],
          ).missingChoice.map((operation) => ({ resource, operation }))
      ));

  const editResourceHasAuthority = (item: DelegatedAccessRecord, resource: string): boolean =>
    resourceSelectionHasAuthority(
      editKeptClaims(item, resource),
      editResourceOperations[resource],
      editNamedServiceOperations[resource],
    );

  /** Everything that blocks Save, with the reason for the button title. */
  const editSaveProblems = (item: DelegatedAccessRecord) => {
    const problems = saveProblems({
      resourceKeys: editResourceKeys(item),
      addedResources: editAddedResources,
      claimsFor: (resource) => editKeptClaims(item, resource),
      operationsFor: (resource) => editResourceOperations[resource] || [],
      namedOperationsFor: (resource) => editNamedServiceOperations[resource] || {},
      missingChoices: editMissingChoices(item),
      applicationRoleRequired: {
        resource: APPLICATION_API_RESOURCE,
        rolePrefix: PLATFORM_ROLE_PREFIX,
        allowedRoles: delegableApplicationRoles(
          grantOptions.map((option) => option.grant),
          catalogRowFor(
            resources,
            APPLICATION_API_RESOURCE,
            (resource) => (item.catalog_row_by_resource || {})[resource] || resource,
          )?.grants,
        ),
        operationRoles: editApplicationRolePolicy.operationRoles,
      },
      applicationOperationCatalog: {
        resource: APPLICATION_API_RESOURCE,
        status: applicationApiCatalog.status,
        knownOperations: knownApplicationOperations,
      },
    });
    return isAgentCapabilityCard(item)
      ? problems.filter((problem) => problem.code !== 'no_resources_left')
      : problems;
  };

  /** Forget every editor choice made for one resource (an addition undone). */
  const dropEditResourceState = (resource: string) => {
    const prefix = `${resource}:`;
    setEditPicks((current) => Object.fromEntries(Object.entries(current).filter(([key]) => !key.startsWith(prefix))));
    setEditInvocationModes((current) => Object.fromEntries(Object.entries(current).filter(([key]) => !key.startsWith(prefix))));
    setEditResourceOperations((current) => { const next = { ...current }; delete next[resource]; return next; });
    setEditNamedServiceOperations((current) => { const next = { ...current }; delete next[resource]; return next; });
    setEditAcceptedOperations((current) => { const next = { ...current }; delete next[resource]; return next; });
    setEditOpenResources((current) => { const next = { ...current }; delete next[resource]; return next; });
    setEditOpenPermissions((current) => { const next = { ...current }; delete next[resource]; return next; });
    setEditOpenTools((current) => { const next = { ...current }; delete next[resource]; return next; });
    if (resource === APPLICATION_API_RESOURCE) {
      setEditApplicationRolePolicy({ defaultRole: '', operationRoles: {} });
    }
  };

  // W872: the held operations whose mode this edit switched; sent with Save and listed before it.
  const editHeldModeChanges = (item: DelegatedAccessRecord) => {
    if (item.source === 'control') return [];
    const held: Record<string, string[]> = {};
    Object.entries(editResourceOperations).forEach(([resource, operations]) => {
      if (resource === APPLICATION_API_RESOURCE) return;
      const granted = new Set(editGrantedOperations(item, resource));
      held[resource] = (operations || []).filter((operation) => granted.has(operation));
    });
    return heldModeChanges(
      (resource, operation) => invocationPolicyFor(item, resource, operation), held, editInvocationModes,
    );
  };

  /** Why Save is closed on this Card: it is not this person's to change, or its policies are not read yet. */
  const saveBlockedReason = (item: DelegatedAccessRecord): string => (
    cardSaveBlockedReason(item, focusedViewer) || policiesUnread(item)
  );

  const saveEdit = async (item: DelegatedAccessRecord, revokeUnselected = false) => {
    // W587: a stale edit is refused here; no request leaves the browser.
    if (staleEdit(editBaseRevision.current, item.card_revision, editRefusedStale)) {
      setEditActionError(STALE_EDIT_MESSAGE);
      return;
    }
    const readOnlyReason = saveBlockedReason(item);
    if (readOnlyReason) {
      setEditActionError(readOnlyReason);
      return;
    }
    const initialProblems = editSaveProblems(item);
    if (initialProblems.length) {
      setEditActionError(initialProblems
        .map((problem) => saveProblemText(problem, (resource) => editResourceTitle(item, resource)))
        .join(' '));
      return;
    }
    setEditActionError('');
    setEditSaveNotice('');
    const kept: Record<string, string[]> = {};
    editResourceKeys(item)
      .filter((resource) => editResourceHasAuthority(item, resource))
      .forEach((resource) => {
        kept[resource] = editKeptClaims(item, resource);
      });
    // One save for every family: the card is the authority, keyed by access_id,
    // and the edit replaces the authority the operator reviewed. The credential
    // is untouched — a copied manual token, an agent's reusable bearer and an
    // OAuth client's handles all keep working, on their very next call.
    // The discovery container is never submitted where it is not authority (familyRoutesFor).
    const routedKept = editSubmittedRoutes(item, withHeldRoutes(item, materializeSelectionRouteGrants(
      resources,
      editSelectionIndex,
      kept,
      editRowFor,
      Object.keys(kept),
    ), kept));
    // The edited selection, minus resources fully unchecked above.
    const keptNamedServiceOperations = Object.fromEntries(
      Object.entries(editNamedServiceOperations)
        .filter(([resource]) => routedKept[resource]),
    );
    // Nothing offered anywhere means there is nothing to say about the inner
    // boundary; omitting preserves the card's own policy. Otherwise the save
    // is explicit — `"*"` when every offered box is ticked, the exact map
    // otherwise, {} when the operator cleared them all.
    const offered = offeredNamedServiceOperations(
      resources, Object.keys(routedKept), editRowFor,
    );
    // Operations the card already grants stay on the card update, their
    // policies untouched. Each ADDED operation goes through the focused grant
    // with the policy chosen beside it, so it is never authorized under a
    // default the user did not pick (see invocationChoice.ts).
    const splits = Object.fromEntries(
      Object.keys(routedKept).map((resource) => [
        resource,
        item.source === 'control' || resource === APPLICATION_API_RESOURCE
          ? {
              kept: editResourceOperations[resource] || [],
              focused: [],
              missingChoice: [],
            }
          : splitEditedOperations(
              editGrantedOperations(item, resource),
              editResourceOperations[resource] || [],
              (operation) => editInvocationModes[`${resource}:${operation}`],
            ),
      ]),
    );
    if (Object.values(splits).some((split) => split.missingChoice.length)) return;
    const focusedAdditions = Object.entries(splits).flatMap(([resource, split]) => (
      split.focused.map(({ operation, mode }) => ({ resource, operation, mode }))
    ));
    // W560: an operation the application decides for a person stays exactly as the Card holds it.
    // W755 (operator, 2026-10-11: "WHY ITS NOT A PART"; "the new card yes must be sent to save"): the Save
    // sends the WHOLE new Card once, the operations it adds included, with the policy chosen for each; the
    // server finds what changed against the stored revision. There is no separate per-operation grant.
    const invocationModes: Record<string, Record<string, InvocationMode>> = {};
    focusedAdditions.forEach(({ resource, operation, mode }) => {
      invocationModes[resource] = { ...(invocationModes[resource] || {}), [operation]: mode };
    });
    // W872 (operator, 2026-10-15: "only when i press save someting can be asked"): the mode the person switched on
    // an operation the Card keeps travels with this Save; the server writes it as the save's own policy effect.
    editHeldModeChanges(item).forEach(({ resource, operation, to }) => {
      invocationModes[resource] = { ...(invocationModes[resource] || {}), [operation]: to };
    });
    const savedResourceOperations = withManagedGrantsAsHeld(
      Object.fromEntries(Object.entries(splits).map(([resource, split]) => [
        resource, [...split.kept, ...split.focused.map(({ operation }) => operation)]])),
      item.resource_operations || {},
      (resource) => new Set((catalogRowFor(resources, resource, editRowFor)?.operations || [])
        .filter((operation) => operation.managed).map((operation) => operation.name)),
    );
    const propertiesFor = (policy: ApplicationOperationRolePolicy, targets: string[]) => withConversationTargets(
      applicationOperationPropertiesForSelection({
        properties: item.properties || {},
        policy,
        selectedOperations: splits[APPLICATION_API_RESOURCE]?.kept || [],
        resourceSelected: APPLICATION_API_RESOURCE in routedKept,
        resourcePreviouslySelected: APPLICATION_API_RESOURCE in (item.resource_grants || {}),
      }),
      targets,
    );
    const baseProperties = propertiesFor(editApplicationRolePolicy, editConversationTargets);
    const capabilityControl = item.control_card;
    const capabilityAuthority = isAgentCapabilityCard(item)
      ? cardAgentCapabilityAuthority(
          capabilityControl?.control_authority?.properties
          || capabilityControl?.properties,
        )
      : null;
    const descriptorAuthority = item.source === 'control'
      && isAgentDescriptorControl(item.properties)
      ? cardAgentCapabilityAuthority(item.properties)
      : null;
    const editedProperties = changedEditorCardProperties({
      selected: baseProperties,
      seeded: propertiesFor(
        seedApplicationOperationRolePolicy(item.properties, item.resource_grants),
        cardConversationTargets(item.properties),
      ),
      selectedCapabilities: editAgentCapabilities,
      seededCapabilities: agentCapabilitySelectionMap(
        descriptorAuthority
          ? cardAgentCapabilityDefaults(item.properties)
          : cardAgentCapabilitySelection(item.properties),
      ),
      capabilityAuthority,
      descriptorAuthority,
    });
    const descriptorTarget = descriptorAuthority
      ? cardAgentDescriptorTarget(item.properties)
      : null;
    if (descriptorAuthority && !descriptorTarget) {
      setEditActionError('Save was not applied: this Control Card has no exact application descriptor target.');
      return;
    }
    // A descriptor Control Card is the saved authority. Bundle props only
    // seed it; writing props here would split this Save into two outcomes.
    let updated;
    const projectPersonControl = projectPersonControlCoordinates(item);
    const projectAgentCard = projectAgentCardUpdateTarget(item);
    const projectControlCard = projectControlCardUpdateTarget(item);
    const baseArgs = {
      accessId: item.access_id,
      // An application's shared descriptor Control is saved for its holder.
      holderSubject: applicationHolder(item) || undefined,
      label: editLabel.trim() || item.label || 'Automation access',
      resourceGrants: routedKept,
      resourceOperations: savedResourceOperations,
      namedServiceOperations: Object.keys(offered).length
        ? (item.source === 'control'
            ? keptNamedServiceOperations
            : encodeNamedServiceSelection(keptNamedServiceOperations, offered))
        : undefined,
      // An application's descriptor Control takes no connected accounts; the Hub refuses them.
      accountScope: cardTakesAccountBinding(item) ? editAccountScope : {},
      expectedCatalogVersion: editBaseCatalog.current ?? catalogPinAtStart(item) ?? undefined,
      // Changed descriptors the grantor reviewed and accepts with this save;
      // every other changed selected operation stays as it was: suspended
      // on a remote MCP connector, in effect for review on a catalog row.
      acceptedOperations: editAcceptedOperations,
      compositionMode: item.source === 'control'
        ? (projectPersonControl ? 'and' : editCompositionMode)
        : undefined,
      // A permission-only Save carries the selection. Explicit property changes
      // still travel so the server can validate or name their refusal.
      properties: editedProperties,
      projectPersonControl: projectPersonControl || undefined,
      projectAgentCard: projectAgentCard || undefined,
      projectControlCard: projectControlCard || undefined,
      invocationModes,
      revokeUnselected: revokeUnselected || undefined,
      removedOutsideControl: removedOutsideControl(
        controlNarrowingRows(linkedControlCard(item)?.outside_control), editRemovedOutside),
    };
    // W755: one Save is one request and one project transaction. A refusal changes nothing and keeps the draft.
    // Operator, 2026-10-11 21:03Z: "the card version is comapred to server. if on server newer exist this is
    // right away discarded" — so Save pressed again after a lost answer meets the stale refusal and Reload.
    try {
      updated = await dispatch(updateDelegatedAccess({
        ...baseArgs,
        // What this editor was opened on. The server refuses the save when
        // either moved. W587: the revision is the one the edit STARTED from,
        // pinned at startEdit, so a background refresh never turns a draft
        // made against an older Card into an overwrite of a newer one.
        expectedCardRevision: editBaseRevision.current ?? item.card_revision,
      })).unwrap();
    } catch (error) {
      setEditActionError(isProjectHostRestarting(String(error || ''))
        ? `Save was not applied: ${PROJECT_RESTARTING_MESSAGE} Your draft is kept.`
        : `Save was not applied: ${String(error || 'request refused')}`);
      return;
    }
    if (!updated || updated.ok === false) {
      // Keep every draft choice in place. A conflict may refresh the record in
      // Redux, but the operator decides how to reconcile it with this draft.
      // W587: after a 409 the edit stays pinned and is refused until the
      // person reloads the Card; the read shows them the server version.
      if (isStaleEditRefusal(updated)) {
        // No automatic re-read (operator, 14:50); "Reload this Card" reads it.
        editBaseRevision.current = pinAfterRefusal(editBaseRevision.current);
        setEditRefusedStale(true);
        setEditActionError(updated?.error === DESCRIPTOR_CONTROL_CHANGED && updated?.message
          ? `Save was not applied: ${updated.message} Reload this Control; your draft is kept until then.`
          : STALE_EDIT_MESSAGE);
        return;
      }
      setEditActionError(isProjectHostRestarting(updated?.error)
        ? `Save was not applied: ${PROJECT_RESTARTING_MESSAGE} Your draft is kept.`
        : updated?.error === 'invocation_mode_required'
          ? 'Save was not applied: choose Once or Every time for each operation you added. Your draft is kept.'
          : String(updated?.error || '').includes('invocation_policy_earlier_change_undecided')
            ? undecidedPolicyMessage(editHeldModeChanges(item).map(({ operation }) => operation))
            : updated?.message || `Save was not applied: ${updated?.error || 'request refused'}`);
      return;
    }
    // The switch for the project's accounts stands beside the Card, so it is saved by a request of its own.
    const switched = projectAccountsOn(item) !== undefined
      && (editProjectAccounts !== null || editedProjectAccounts(item) !== projectAccountsOn(item));
    if (switched) {
      try {
        await chooseProjectAccounts(item.client_id || '', editedProjectAccounts(item));
      } catch {
        setEditActionError(`${isNothingToSave(updated) ? '' : 'The Card is saved. '}"Accounts of the project" is not changed. Try again.`);
        return;
      }
    }
    if (isNothingToSave(updated)) {
      // W755 (operator diagram, 2026-10-11): "identical ──► ok "nothing to save" (no new revision)". The editor
      // stays open on the same draft and the same revision.
      if (!switched) {
        setEditSaveNotice(NOTHING_TO_SAVE_MESSAGE);
        return;
      }
    }
    clearEditState();
    void dispatch(loadDelegatedAccess());
  };

  // The full delegable catalog (resource -> grant chips -> named-service
  // operation rows), bound to the shared selection state. Rendered in the
  // manual create flow AND in the pending agent card's "add more" section.
  // The search narrows the CARDS; selections live outside the filter, so a
  // grant checked earlier stays selected while the user searches on.
  const searching = Boolean(resourceQuery.trim());
  const visibleResources = orderedCreateResources.filter((item) => {
    if (!resourceMatchesQuery(item, resourceQuery, grantOptionByName)) return false;
    const parent = createSelectionIndex.parentsByChild[item.resource]?.[0];
    if (!parent || searching) return true;
    return Boolean(
      openResources[parent]
      || createAuthorityResources.includes(parent)
      || createAuthorityResources.includes(item.resource),
    );
  });
  // The identity the card in progress has already committed to, or '' while
  // nothing is selected and every door is still reachable.
  const committedIdentityScope = (() => {
    const scopes = new Set(
      createResources
        .filter((item) => createAuthorityResources.includes(item.resource))
        .map((item) => item.identity_scope || 'grantor'),
    );
    return scopes.size === 1 ? Array.from(scopes)[0] : '';
  })();
  const addCreateSecretResources = (selected: string[]) => {
    if (!secretSelectorOption) return;
    setCreateCatalogRows((current) => ({
      ...current,
      ...Object.fromEntries(selected.map((resource) => [resource, secretSelectorOption.resource])),
    }));
    setOpenResources((current) => ({
      ...current,
      ...Object.fromEntries(selected.map((resource) => [resource, true])),
    }));
  };
  const dropCreateSecretResource = (resource: string) => {
    setCreateCatalogRows((current) => {
      const next = { ...current };
      delete next[resource];
      return next;
    });
    setResourceGrants((current) => {
      const next = { ...current };
      delete next[resource];
      return next;
    });
    setResourceOperations((current) => {
      const next = { ...current };
      delete next[resource];
      return next;
    });
    setCreateInvocationModes((current) => Object.fromEntries(
      Object.entries(current).filter(([key]) => !key.startsWith(`${resource}:`)),
    ));
  };
  const renderResourceList = () => (
    <div className="resource-list">
      <input
        className="input"
        type="search"
        value={resourceQuery}
        onChange={(event) => setResourceQuery(event.target.value)}
        placeholder="Search resources and access (e.g. memories, read, slack)"
        aria-label="Search delegable resources and access"
      />
      {searching && !visibleResources.length ? (
        <p className="muted">Nothing delegable matches “{resourceQuery.trim()}”.</p>
      ) : null}
      {visibleResources.map((item) => {
        const grants = grantsForResource(item);
        const selectedPermissionCount = (resourceGrants[item.resource] || []).length;
        const selectedOuterCount = (resourceOperations[item.resource] || []).length;
        const selectedActionCount = Object.values(namedServiceOperations[item.resource] || {})
          .reduce((total, operations) => total + operations.length, 0);
        const availableActionCount = (item.named_services || [])
          .reduce((total, namespace) => total + operationRows(namespace).length, 0);
        const selectedCount = selectedPermissionCount + selectedOuterCount + selectedActionCount;
        const availableCount = grants.length + (item.operations || []).length + availableActionCount;
        const selectionParent = createSelectionIndex.parentsByChild[item.resource]?.[0] || '';
        const selectionChildren = createSelectionIndex.childrenByParent[item.resource] || [];
        const isSelectionRoute = selectionChildren.length > 0;
        const selectedChildren = selectionChildren.filter(
          (resource) => createAuthorityResources.includes(resource),
        ).length;
        const isOpen = openResources[item.resource]
          ?? (searching || selectedCount > 0);
        // One card issues ONE credential, so every door on it must run under
        // the same identity. The server refuses a mixture; offering it is what
        // makes that refusal a surprise.
        const scope = item.identity_scope || 'grantor';
        const scopeBlocked = Boolean(committedIdentityScope) && scope !== committedIdentityScope;
        const isSecretSelectorCatalog = item.selector_type === 'kdcube_secret'
          && item.resource === secretSelectorOption?.resource;
        const isGeneratedSecretSelector = item.resource in createCatalogRows
          && item.selector_type === 'kdcube_secret';
        if (isSecretSelectorCatalog) {
          return (
            <div className="resource-option resource-option-stack" key={item.resource}>
              <button
                type="button"
                className="resource-option__toggle"
                onClick={() => setOpenResources((current) => ({ ...current, [item.resource]: !isOpen }))}
                aria-expanded={isOpen}
              >
                <span aria-hidden="true" className="muted">{isOpen ? '▾' : '▸'}</span>
                <span>
                  <strong>{item.label || 'KDCube secret management'}</strong>
                  <span className="badge badge-admin">admin</span>
                </span>
              </button>
              {isOpen && item.selector_context ? (
                <SecretResourceSelector
                  context={item.selector_context}
                  existing={Object.keys(createCatalogRows).filter(
                    (resource) => resource.startsWith('urn:kdcube:management:secret:'),
                  )}
                  disabled={busy}
                  onAdd={addCreateSecretResources}
                />
              ) : null}
            </div>
          );
        }
        return (
          <div
            className={`resource-option resource-option-stack${selectionParent ? ' resource-option--selection-child' : ''}`}
            key={item.resource}
          >
            <button
              type="button"
              onClick={() => setOpenResources((current) => ({ ...current, [item.resource]: !isOpen }))}
              aria-expanded={isOpen}
              style={{
                display: 'flex', width: '100%', alignItems: 'baseline', gap: 8,
                background: 'none', border: 'none', padding: 0, cursor: 'pointer',
                textAlign: 'left', font: 'inherit', color: 'inherit',
              }}
            >
              <span aria-hidden="true" className="muted">{isOpen ? '▾' : '▸'}</span>
              <span style={{ flex: 1, minWidth: 0 }}>
                <strong>
                  {item.label || item.resource}
                  {item.admin_only ? <span className="badge badge-admin">admin</span> : null}
                </strong>
                {isOpen && !isSelectionRoute ? <small style={{ display: 'block' }}>{item.resource}</small> : null}
              </span>
              {isSelectionRoute
                ? (selectedChildren
                  ? <span className="badge badge-ok">{selectedChildren}/{selectionChildren.length} connectors</span>
                  : <span className="muted"><small>{selectionChildren.length} connectors</small></span>)
                : (selectedCount
                  ? <span className="badge badge-ok">{selectedCount}/{availableCount} selected</span>
                  : <span className="muted"><small>{availableCount} options</small></span>)}
            </button>
            {isOpen && !isSelectionRoute ? (
              <>
                {isGeneratedSecretSelector ? (
                  <button
                    type="button"
                    className="btn btn-ghost resource-section-head__remove"
                    onClick={() => dropCreateSecretResource(item.resource)}
                  >
                    Remove authority
                  </button>
                ) : null}
                {scopeBlocked ? (
                  <p className="resource-boundaries-empty">
                    This endpoint runs under <code>{scope}</code>, while the resources
                    selected on this card run under <code>{committedIdentityScope}</code>.
                    It cannot be added to this card.
                  </p>
                ) : null}
                {item.resource !== APPLICATION_API_RESOURCE ? (
                <details className="edit-section">
                  <summary>
                    <span className="edit-section__name">Service permissions</span>
                    <InfoMark text={HELP_PERMISSIONS} />
                    <span className="edit-section__count">{selectedPermissionCount} of {grants.length} selected</span>
                  </summary>
                  <div className="edit-section__body claim-groups claim-groups--edit">
                    {groupClaimsByService(grants).map((group) => (
                      <div className="claim-group" key={`${item.resource}:${group.service}`}>
                        <span className="claim-group__service" title={group.service}>
                          {readableIdentifier(group.service)}
                        </span>
                        <span className="claim-group__verbs">
                          {group.claims.map(({ token: grant, verb }) => {
                            const option = grantOptionByName.get(grant);
                            const requestedByConnection = oauthRequestedGrants.has(`${item.resource}:${grant}`);
                            return (
                              <label
                                className={`grant-chip${scopeBlocked ? ' grant-chip-blocked' : ''}`}
                                key={`${item.resource}:${grant}`}
                                title={scopeBlocked
                                  ? `Runs under ${scope}; this card is already committed to ${committedIdentityScope}`
                                  : `${grant}${option?.label ? `: ${option.label}` : ''}`}
                              >
                                <input
                                  type="checkbox"
                                  disabled={scopeBlocked || createManagedFor(item.resource).has(grant)}
                                  checked={(resourceGrants[item.resource] || []).includes(grant)
                                    && !createManagedFor(item.resource).has(grant)}
                                  onChange={(event) => toggleResourceGrant(item.resource, grant, event.target.checked)}
                                />
                                <span>{verb || grant}</span>
                                {createManagedFor(item.resource).has(grant)
                                  ? <small className="grant-chip-managed">{MANAGED_GRANT_NOTE}</small> : null}
                                {requestedByConnection ? <small>requested</small> : null}
                              </label>
                            );
                          })}
                        </span>
                      </div>
                    ))}
                  </div>
                </details>
                ) : null}
                {item.resource === APPLICATION_API_RESOURCE ? (
                  <ApplicationApiCatalog
                    model={applicationApiCatalog}
                    selectedOperations={resourceOperations[APPLICATION_API_RESOURCE] || []}
                    availableRoles={createApplicationRoles}
                    policy={applicationRolePolicy}
                    disabled={scopeBlocked}
                    onOperationChange={toggleApplicationApiOperation}
                    onDefaultRoleChange={changeApplicationDefault}
                    onOperationRoleChange={(operationRef, role) => {
                      setApplicationRolePolicy((current) => (
                        changeApplicationOperationRole(current, operationRef, role)
                      ));
                    }}
                  />
                ) : null}
                {item.operations?.length ? (
                  <details className="edit-section">
                    <summary>
                      <span className="edit-section__name">Tools</span>
                      <InfoMark text={HELP_TOOLS} />
                      <span className="edit-section__count">
                        {(resourceOperations[item.resource] || []).length} of {item.operations.length} selected
                      </span>
                      <span className="edit-section__quick" aria-label="Select tools">
                        <button
                          type="button"
                          disabled={scopeBlocked || (resourceOperations[item.resource] || []).length >= item.operations.length}
                          onClick={(event) => {
                            event.preventDefault();
                            event.stopPropagation();
                            setEveryResourceOperation(item, true);
                          }}
                        >
                          All
                        </button>
                        <button
                          type="button"
                          disabled={scopeBlocked || !(resourceOperations[item.resource] || []).length}
                          onClick={(event) => {
                            event.preventDefault();
                            event.stopPropagation();
                            setEveryResourceOperation(item, false);
                          }}
                        >
                          None
                        </button>
                      </span>
                    </summary>
                    <div className="edit-section__body resource-grants resource-operations">
                      {renderOperationGroups(visibleOperations(item.operations), (operation) => operation.group, item.operation_groups, (operation) => {
                        const selected = (resourceOperations[item.resource] || []).includes(operation.name);
                        return (
                          <div
                            className={selected ? 'outer-operation-editor outer-operation-editor--policy' : 'outer-operation-editor'}
                            key={`${item.resource}:operation:${operation.name}`}
                          >
                            <span className="tool-choice">
                              <label
                                className={`grant-chip${scopeBlocked ? ' grant-chip-blocked' : ''}`}
                                title={operation.name}
                              >
                                <input
                                  type="checkbox"
                                  disabled={scopeBlocked || operation.managed === true}
                                  checked={selected && operation.managed !== true}
                                  onChange={(event) => toggleResourceOperation(
                                    item,
                                    operation.name,
                                    operation.grants || [],
                                    event.target.checked,
                                  )}
                                />
                                <span className="operation-name">
                                  <span>{operation.label || operation.name}</span>
                                  {operation.managed ? <small className="grant-chip-managed">{MANAGED_OPERATION_NOTE}</small> : null}
                                  {operation.label && operation.label !== operation.name ? (
                                    <code className="operation-id">{operation.name}</code>
                                  ) : null}
                                </span>
                              </label>
                              <InfoMark text={operationHelpText({
                                operation: operation.name,
                                description: operation.description,
                                requiredGrants: operation.grants,
                                selectedGrants: resourceGrants[item.resource] || [],
                              })} />
                            </span>
                            {selected ? (
                              <OperationInvocationChoice
                                operation={operation.name}
                                mode={createInvocationModes[`${item.resource}:${operation.name}`] || null}
                                busy={busy}
                                onceDisabled={isBroadSecretResource(item.resource)}
                                onChoose={(mode) => setCreateInvocationModes((current) => ({
                                  ...current,
                                  [`${item.resource}:${operation.name}`]: mode,
                                }))}
                              />
                            ) : null}
                          </div>
                        );
                      })}
                    </div>
                  </details>
                ) : null}
                <DelegatedResourceCatalog
                  resource={item}
                  selectedGrants={resourceGrants[item.resource] || []}
                  selectedOperations={namedServiceOperations[item.resource] || {}}
                  onOperationChange={(namespace, operation, operationGrants, checked) => (
                    toggleNamedServiceOperation(
                      item.resource,
                      namespace,
                      operation,
                      operationGrants,
                      checked,
                    )
                  )}
                  providers={providers}
                  accounts={accounts}
                />
              </>
            ) : null}
          </div>
        );
      })}
    </div>
  );

  // The landing view must explain itself: WHO asks (the agent, in words),
  // WHAT exactly (each claim with its grant-vocabulary label), ON WHAT (the
  // resource's configured label), and what granting means. Raw identifiers
  // demote to small code hints.
  const pendingAgent = pendingGrant ? parseAgentClientId(pendingGrant.clientId) : null;
  const pendingResourceLabel = pendingGrant
    ? (pendingCatalogResource(pendingGrant.resource, resources)?.label || '')
    : '';
  const pendingAccountLabel = pendingGrant?.accountId
    ? (accountLabelById.get(pendingGrant.accountId) || pendingGrant.accountId)
    : '';
  const pendingReviewTargets = [
    ...(pendingOperationRequested ? [{
      id: 'operation' as const,
      label: 'Service operation',
      ref: pendingOperationReviewRef,
    }] : []),
    ...(pendingRequestedClaims.length ? [{
      id: 'service' as const,
      label: 'KDCube permissions',
      ref: pendingServiceGrantReviewRef,
    }] : []),
    ...(pendingServiceCapability?.accountRequirements.length ? [{
      id: 'account' as const,
      label: 'Connected account',
      ref: pendingAccountReviewRef,
    }] : []),
  ];
  const focusPendingReviewTarget = (target: 'operation' | 'service' | 'account') => {
    setPendingReviewTarget(target);
    pendingReviewTargets.find((item) => item.id === target)?.ref.current?.scrollIntoView({
      behavior: 'smooth',
      block: 'nearest',
    });
  };
  const focusNextPendingReviewTarget = () => {
    if (!pendingReviewTargets.length) return;
    const current = pendingReviewTargets.findIndex((item) => item.id === pendingReviewTarget);
    const next = pendingReviewTargets[(current + 1 + pendingReviewTargets.length) % pendingReviewTargets.length];
    focusPendingReviewTarget(next.id);
  };
  const pendingReviewIndex = Math.max(
    0,
    pendingReviewTargets.findIndex((item) => item.id === pendingReviewTarget),
  );
  // W1018 A: the agent's consent on its own Card. The Card is resolved from the
  // viewer's own Cards by the agent's client_id; the link's fields are proposals.
  const agentCardResolution = agentCardConsent && agentCardConsentOpen
    ? resolveAgentCard(items, agentCardConsent, delegatedAccessLoading || delegatedAccountsLoading)
    : null;
  const agentCardConsentPane = agentCardConsent && agentCardResolution ? (
    agentCardResolution.state === 'resolved' ? (
      <AgentCardConsentReview
        // One review per Card: an Approve reloads the Card (new revision) without resetting the review.
        key={agentCardResolution.card.access_id}
        request={agentCardConsent}
        card={agentCardResolution.card}
        resources={resources}
        accounts={accounts}
        providerLabel={(provider) => providers[provider]?.label || provider}
        accountLabel={(accountId) => accountLabelById.get(accountId) || accountId}
        resourceLabel={(resource) => pendingCatalogResource(resource, resources)?.label || resource}
        controlLabel={(() => {
          const card = agentCardResolution.card;
          const binding = (card.control_card || card.project_control)?.binding;
          return binding ? controlIssuerLabel(binding, issuerViewer) : 'Control Card';
        })()}
        onApproved={() => { void dispatch(loadDelegatedAccess()); }}
        onDismiss={() => setAgentCardConsentOpen(false)}
      />
    ) : agentCardResolution.state === 'refused' ? (
      <section className="card card-attention" data-testid="agent-card-consent-refused">
        <div className="error" role="alert">
          {agentCardResolutionMessage(agentCardResolution.reason, agentCardConsent.clientId)}
        </div>
      </section>
    ) : (
      <section className="card"><p className="muted">Loading the agent&apos;s Card…</p></section>
    )
  ) : null;
  const pendingGrantPane = pendingGrant ? (
    <section className="card card-attention">
      <div className="card-head">
        <div className="form-title">An agent is asking for your permission</div>
      </div>
      <p style={{ marginTop: 0 }}>
        {pendingAgent ? (
          <>The agent <strong>{pendingAgent.agent}</strong>
          {pendingAgent.app ? <> of the app <strong>{pendingAgent.app}</strong></> : null}</>
        ) : (
          <>The connected client <strong>{pendingGrant.clientId}</strong></>
        )} wants to
        act on your behalf on <strong>{pendingResourceLabel || 'this resource'}</strong>.{pendingGrant.claims.length ? ' It is asking for:' : ''}
      </p>
      {pendingGrant.requestBound ? (
        <div className="notice" style={{ marginTop: 0, marginBottom: 12 }}>
          This approval applies to the exact request shown here
          {pendingGrant.approvalContext?.application_id ? (
            <> for application <code>{pendingGrant.approvalContext.application_id}</code></>
          ) : null}. Changing the request requires another approval.
        </div>
      ) : null}
      {pendingReviewTargets.length ? (
        <nav className="request-review-nav" aria-label="Requested access review">
          <div className="request-review-nav-head">
            <div className="account-title">Requested changes</div>
            <span className="request-review-progress" aria-live="polite">
              {pendingReviewIndex + 1} of {pendingReviewTargets.length}
            </span>
            {pendingReviewTargets.length > 1 ? (
              <button type="button" className="btn btn-ghost" onClick={focusNextPendingReviewTarget}>
                Next
              </button>
            ) : null}
          </div>
          <div className="request-review-links">
            {pendingReviewTargets.map((target, index) => (
              <button
                type="button"
                className="inline-more"
                aria-current={pendingReviewTarget === target.id ? 'step' : undefined}
                onClick={() => focusPendingReviewTarget(target.id)}
                key={target.id}
              >
                {index + 1}. {target.label}
              </button>
            ))}
          </div>
        </nav>
      ) : null}
      {pendingOperationRequested ? (
        <div
          className={`request-review-section${pendingReviewTarget === 'operation' ? ' request-review-section-active' : ''}`}
          ref={pendingOperationReviewRef}
          style={{ marginBottom: 12 }}
        >
          <div className="account-title" style={{ marginBottom: 6 }}>
            Service operation
          </div>
          {pendingGrant.outerOperation && pendingOuterCapability ? (
            <>
              <label
                className={`namespace-operation${pendingOperationSelected ? ' namespace-operation-included' : ''}`}
              >
                <input
                  type="checkbox"
                  checked={pendingOperationSelected}
                  onChange={(event) => setPendingOperationSelected(event.target.checked)}
                />
                <span>
                  <span className="operation-name">
                    <strong>{pendingOuterCapability.operation.label || pendingOuterCapability.operation.name}</strong>
                    {pendingOuterCapability.operation.label !== pendingOuterCapability.operation.name ? (
                      <code className="operation-id">{pendingOuterCapability.operation.name}</code>
                    ) : null}
                  </span>
                  {pendingOuterCapability.operation.description ? (
                    <small>{pendingOuterCapability.operation.description}</small>
                  ) : null}
                  <small>
                    <PendingStatus status={pendingPoliciesUnread ? null : pendingSelectionStatus(
                      pendingOperationAlreadyGranted,
                      pendingOperationSelected,
                      true,
                      pendingOnceUsed,
                    )} />
                  </small>
                </span>
              </label>
              {pendingInvocationChoiceRequested || pendingInvocationMode ? (
                // The policy is decided HERE, under the operation it governs,
                // and submitted with its grant. It never renders beside another
                // operation of the card, whose policies stay as they are.
                <div className="pending-operation-policy">
                  <OperationInvocationChoice
                    operation={pendingOuterCapability.operation.name}
                    mode={pendingInvocationMode}
                    busy={busy || !pendingOperationSelected}
                    onChoose={setPendingInvocationMode}
                  />
                  {pendingSiblingPolicyRows.length ? (
                    <small className="operation-policy__siblings">
                      Other operations on this card keep their own policy: {pendingSiblingPolicyRows.join(', ')}.
                    </small>
                  ) : null}
                </div>
              ) : null}
            </>
          ) : pendingGrant.namespace && pendingGrant.operation && pendingServiceCapability ? (
            <label
              className={`namespace-operation${pendingOperationSelected ? ' namespace-operation-included' : ''}`}
            >
              <input
                type="checkbox"
                checked={pendingOperationSelected && !pendingOperationOutsideControl}
                disabled={pendingOperationOutsideControl}
                onChange={(event) => setPendingOperationSelected(event.target.checked)}
              />
              <span>
                <span className="operation-name">
                  <strong>{pendingServiceCapability.operation.label}</strong>
                  {pendingOperationOutsideControl ? (
                    <span className="badge badge-error" style={{ marginLeft: 8 }}>not in this agent&apos;s Control</span>
                  ) : null}
                  {pendingServiceCapability.operation.label !== pendingGrant.operation ? (
                    <code className="operation-id">{pendingGrant.operation}</code>
                  ) : null}
                </span>
                {pendingServiceCapability.operation.description ? (
                  <small>{pendingServiceCapability.operation.description}</small>
                ) : null}
                <small>
                  <code>{pendingGrant.namespace}</code>{' · '}<code>{pendingGrant.operation}</code>
                </small>
                <small>
                  <PendingStatus status={pendingSelectionStatus(
                    pendingOperationAlreadyGranted,
                    pendingOperationSelected,
                    true,
                  )} />
                </small>
              </span>
            </label>
          ) : (
            <div className="notice" style={{ marginTop: 0 }}>
              Loading this capability from the active service catalog: {' '}
              {pendingGrant.outerOperation ? (
                <code>{pendingGrant.outerOperation}</code>
              ) : (
                <><code>{pendingGrant.namespace}</code>{' · '}<code>{pendingGrant.operation}</code></>
              )}
            </div>
          )}
        </div>
      ) : null}
      {pendingGrant.accountClaim ? (
        <div className="notice" style={{ marginTop: 0, marginBottom: 12 }}>
          <div style={{ fontWeight: 600, marginBottom: 6 }}>Why you are here</div>
          <div style={{ marginBottom: 8 }}>
            This agent tried to use <code>{pendingGrant.accountClaim}</code> on{' '}
            <strong>{pendingAccountLabel || 'your connected account'}</strong> and was stopped —
            nothing was done. Your account allows it, but this agent has not been granted it.
            You decide here what it may use.
          </div>
          <ol style={{ margin: 0, paddingLeft: 18 }}>
            <li>
              Below, under the opened provider, find{' '}
              <strong>{pendingAccountLabel || 'the account you want to allow'}</strong> —
              or any other account you prefer.
            </li>
            <li>Tick <code>{pendingGrant.accountClaim}</code> on that account. Tick only what you want to allow.</li>
            <li>Press <strong>Grant access</strong>.</li>
            <li>Go back and retry the request — it will use exactly what you granted.</li>
          </ol>
        </div>
      ) : null}
      {pendingRequestedClaims.length ? (
        <div
          className={`request-review-section${pendingReviewTarget === 'service' ? ' request-review-section-active' : ''}`}
          ref={pendingServiceGrantReviewRef}
        >
          <div className="account-title" style={{ marginBottom: 6 }}>
            KDCube service permissions
          </div>
          <ul className="accounts">
            {pendingRequestedClaims.map((claim) => {
              const option = grantOptionByName.get(claim);
              const selected = pendingClaimPicks[claim] !== false;
              const alreadyGranted = pendingExistingDoorGrants.has(claim);
              return (
                <li className="account" key={claim}>
                  <label style={{ display: 'flex', gap: 10, alignItems: 'baseline', cursor: 'pointer' }}>
                    <input
                      type="checkbox"
                      checked={selected}
                      onChange={(event) => setPendingServiceClaimSelected(claim, event.target.checked)}
                    />
                    <div>
                      <div className="account-title"><code>{claim}</code></div>
                      {option?.label ? <div className="account-sub">{option.label}</div> : null}
                      {option?.description ? <div className="account-sub">{option.description}</div> : null}
                      <PendingStatus status={pendingSelectionStatus(alreadyGranted, selected, true, pendingOnceUsed)} />
                    </div>
                  </label>
                </li>
              );
            })}
          </ul>
        </div>
      ) : null}
      {pendingServiceCapability?.accountRequirements.length ? (
        <div
          className={`request-review-section${pendingReviewTarget === 'account' ? ' request-review-section-active' : ''}`}
          ref={pendingAccountReviewRef}
        >
          <div className="account-sub" style={{ marginBottom: 6 }}>
            Connected-account requirements for this capability:{' '}
            {pendingServiceCapability.accountRequirements.map((requirement, index) => (
              <Fragment key={`${requirement.providerId}:${requirement.claims.join(':')}`}>
                {index ? '; ' : ''}
                <strong>{providers[requirement.providerId]?.label || requirement.providerId}</strong>{' '}
                <ChipRow entries={requirement.claims} />
              </Fragment>
            ))}
          </div>
          {renderAccountScopePicker(
            pendingAccountScope,
            togglePendingAccount,
            'this agent',
            {
              title: 'Connected-account permissions',
              existingScope: pendingExistingAccountScope,
              requestedClaims: pendingRequestedAccountClaims,
            },
          )}
        </div>
      ) : null}
      <p className="muted">
        Granting lets exactly this agent do exactly this for you — nothing else.
        The grant appears under Granted access below, where you can revoke it at
        any time; revocation is immediate.
      </p>
      <div className="account-sub" style={{ marginBottom: 12 }}>
        <code>{pendingGrant.clientId}</code>{' → '}<code>{pendingGrant.resource}</code>
      </div>
      {resources.length ? (
        <details style={{ marginBottom: 12 }}>
          <summary className="muted" style={{ cursor: 'pointer' }}>
            Give this agent more access (optional) — pick from anything delegable here
          </summary>
          <div style={{ marginTop: 8 }}>
            {renderResourceList()}
          </div>
        </details>
      ) : null}
      <div className="row pending-actions">
        {pendingInvocationChoiceRequested && pendingGrant.outerOperation ? (
          // One action, named after the operation and the mode chosen beside
          // it above. Two anonymous "Allow once / Allow always" buttons down
          // here read as detached from the operation they decide.
          <button
            className="btn"
            type="button"
            disabled={pendingGrantDisabled}
            title={pendingInvocationMode
              ? `Grant ${pendingGrant.outerOperation} and commit its ${pendingInvocationMode} policy`
              : `Choose once or always for ${pendingGrant.outerOperation} above`}
            onClick={() => grantPending(pendingSubmitMode)}
          >
            {pendingInvocationMode
              ? `Allow ${pendingGrant.outerOperation} ${pendingInvocationMode}`
              : `Choose once or always for ${pendingGrant.outerOperation}`}
          </button>
        ) : (
          <button
            className="btn"
            type="button"
            disabled={pendingGrantDisabled}
            onClick={() => grantPending(pendingSubmitMode)}
          >
            Grant access
          </button>
        )}
        <button
          className="btn"
          type="button"
          disabled={busy}
          onClick={() => {
            setPendingGrant(null);
            setPendingAccountScope({});
            setPendingExistingAccountScope({});
          }}
        >
          Not now
        </button>
      </div>
    </section>
  ) : null;

  // One CARD PER AGENT: every record of the same agent client (a per-resource
  // grant) lists inside it as an individually revocable permission row — so
  // "what can lg-react do for me" reads in one place, and dropping one
  // permission never touches the others. Non-agent grants keep the flat rows.
  const agentGroups = new Map<string, DelegatedAccessRecord[]>();
  const allOtherItems: DelegatedAccessRecord[] = [];
  items.forEach((item) => {
    if (item.source === 'agent' && item.client_id) {
      const group = agentGroups.get(item.client_id) || [];
      group.push(item);
      agentGroups.set(item.client_id, group);
    } else {
      allOtherItems.push(item);
    }
  });
  // A user accumulates grants (every reconnect mints a client), so the list is
  // filterable by name/app/client id/door, kind, state, and two date windows,
  // shows the most RECENT first by default, and is capped — older ones stay one
  // click away instead of scrolling forever. The rules are in grantFilter.ts.
  const resourceLabelFor = (resource: string): string =>
    resources.find((r) => r.resource === resource)?.label || '';
  const grantFilterContext: GrantFilterContext = {
    now: Math.floor(Date.now() / 1000),
    doorAlias,
    doorLabel: resourceLabelFor,
    parseAgent: parseAgentClientId,
  };
  const availableClientMetadataKeys = clientMetadataKeys(items);
  const grantNarrowed = !isUnfiltered(grantFilter);
  const matchedOtherItems = allOtherItems
    .filter((item) => recordMatches(item, grantFilter, grantFilterContext))
    .sort((a, b) => compareRecords(grantFilter.sort, a, b));
  const otherItems = matchedOtherItems.slice(0, grantLimit);
  const hiddenGrantCount = matchedOtherItems.length - otherItems.length;
  // Agent cards obey the same filter + page size, so one control governs the
  // whole tab no matter which kind of caller accumulated.
  const allAgentEntries = Array.from(agentGroups.entries());
  const matchedAgentEntries = allAgentEntries
    .filter(([clientId, records]) => agentGroupMatches(clientId, records, grantFilter, grantFilterContext))
    .sort((a, b) => compareAgentGroups(grantFilter.sort, a, b, grantFilterContext));
  const agentEntries = matchedAgentEntries.slice(0, grantLimit);
  const hiddenAgentCount = matchedAgentEntries.length - agentEntries.length;
  const totalGrantCount = allAgentEntries.length + allOtherItems.length;
  const matchedGrantCount = matchedAgentEntries.length + matchedOtherItems.length;
  // The REAL consent is the claim token — that is what renders in the rows
  // (as chips; the vocabulary label rides along as the chip's tooltip).

  const resourceOfferLabel = (item: DelegatedAccessRecord, resource: string): string =>
    (item.resource_offers || []).find((offer) => offer.resource === resource)?.label || '';
  const editResourceTitle = (item: DelegatedAccessRecord, resource: string): string => (
    resource === '*'
      ? 'all resources'
      : (secretResourceLabel(resource)
        || resourceLabelFor(resource)
        || resourceOfferLabel(item, resource)
        || doorAlias(resource)
        || resource)
  );

  /** One resource of the card in edit mode: its claims, outer operations with
   *  their invocation control or choice, named services, and the review of
   *  what changed on THIS resource's descriptor. A resource being added renders
   *  the same section so the grantor grants it with the same care. */
  const renderEditResourceSection = (
    item: DelegatedAccessRecord,
    resource: string,
    isNew: boolean,
    selectionParent = '',
    composition?: EffectiveCompositionView,
    resourceFamilyRoot = false,
    controlBound?: EffectiveCompositionView,
  ) => {
    const resourceOption = catalogRowFor(
      resources, resource, (key) => (item.catalog_row_by_resource || {})[key] || key,
    );
    // W739: a person's Card SHOWS the named-service operations it does not decide, disabled as "Set by the
    // application". Display only: Save and its offered set keep reading the narrowed `resourceOption`.
    const shownCatalogRow = resourceOption && (editingPersonControl || editingPersonMy)
      ? catalogRowFor(catalogResources, resource, (key) => (item.catalog_row_by_resource || {})[key] || key)
      : undefined;
    const shownNamedServices = shownCatalogRow
      ? (editingPersonControl ? namedServicesShownOnPersonCard : namedServicesShownOnPersonMyCard)(shownCatalogRow).named_services
      : undefined;
    const shownResourceOption = resourceOption && shownNamedServices
      ? { ...resourceOption, named_services: shownNamedServices } : resourceOption;
    const heldManagedNamedOperations = isWildcardNamedServices(item.named_service_operations)
      && !Object.keys(item.effective_named_service_operations || {}).length
      ? '*' as const : (cardNamedServiceOperations(item)[resource] || {});
    const editedGrants = editKeptClaims(item, resource);
    const editableClaims = editableClaimsFor(item, resource);
    const isSelectionRoute = resourceFamilyRoot || Boolean(
      resourceOption?.resource
      && editSelectionIndex.childrenByParent[resourceOption.resource]?.length,
    );
    const selectedSelectionChild = isSelectionRoute && editResourceKeys(item).some((candidate) => {
      const candidateRow = (item.catalog_row_by_resource || {})[candidate] || editRowFor(candidate);
      return editSelectionIndex.childrenByParent[resourceOption?.resource || '']?.includes(candidateRow)
        && editDirectClaims(item, candidate).length > 0;
    });
    const linkedControl = linkedControlCard(item);
    const controlLabel = composition?.controlLabel
      || (linkedControl?.binding ? controlIssuerLabel(linkedControl.binding, issuerViewer) : 'Control Card');
    const controlCapsCaller = item.source !== 'control'
      && linkedControl?.state === 'active'
      && linkedControl.composition_mode !== 'or'
      && Boolean(linkedControl.control_authority);
    const callerHasResource = !editRemovedResources.includes(resource)
      && (resource in (item.resource_grants || {}) || editAddedResources.includes(resource));
    const controlHasResource = composition
      ? externalMcpSwitchDecides(resource, linkedControl?.external_mcp_family)
        ?? authorityResourceKeys(composition.control).includes(resource)
      : false;
    const resourceDiffState = composition
      ? compositionRowState(callerHasResource, controlHasResource, composition.mode)
      : 'absent';
    const ensureCallerResource = () => {
      if (resource in (item.resource_grants || {}) || editAddedResources.includes(resource)) return;
      setEditAddedResources((current) => (
        current.includes(resource) ? current : [...current, resource]
      ));
    };
    return (
      <details
        key={resource}
        className={[
          'resource-edit-section',
          isNew ? 'resource-edit-section--new' : '',
          selectionParent ? 'resource-edit-section--selection-child' : '',
          resourceDiffState === 'added' ? 'authority-diff-added' : '',
          resourceDiffState === 'removed' ? 'authority-diff-removed' : '',
        ].filter(Boolean).join(' ')}
        data-resource={resource}
        open={editOpenResources[resource] ?? (isNew || resourceFamilyRoot)}
        onToggle={(event) => {
          if (event.target !== event.currentTarget) return;
          const open = event.currentTarget.open;
          setEditOpenResources((current) => ({ ...current, [resource]: open }));
        }}
      >
        <ResourceSectionHead
          title={editResourceTitle(item, resource)}
          isNew={isNew}
          compositionState={resourceDiffState === 'added' || resourceDiffState === 'removed'
            ? resourceDiffState
            : undefined}
          controlLabel={controlLabel}
          onRemove={resourceFamilyRoot || selectedSelectionChild || (resourceDiffState === 'added' && !callerHasResource) ? undefined : () => {
            if (isNew) {
              setEditAddedResources((current) => current.filter((entry) => entry !== resource));
              dropEditResourceState(resource);
            } else {
              setEditRemovedResources((current) => (current.includes(resource) ? current : [...current, resource]));
            }
          }}
        />
        {/* W918: a viewer who is not the Card's owner keeps or removes a personal MCP server, never changes it.
            The one owner-only line is drawn once for the list, below (renderEditResources). */}
        <fieldset
          className="resource-edit-section__body"
          disabled={isConnectorResource(resource) && connectorsOwnerOnly(item.grantor_subject, platformUserId)}
        >
          {resourceFamilyRoot && isDescriptorControlCard(item) ? (
            <p className="muted resource-family-switch-note" role="note">
              The users' own MCP servers. This Control lists none of them: each user chooses theirs on their Agent
              Card. Resource families in the administrator preset sets the default for new Agent Cards; the descriptor's
              resource-family ceiling is what bounds them.
            </p>
          ) : null}
          {resource !== '*' && !isSelectionRoute ? (
            <div className="edit-section__head resource-address-head">
              <span className="edit-section__name">
                {selectionParent
                  ? 'MCP server'
                  : (resourceOption?.resource_selection ? 'Connector route' : 'Service')}
              </span>
              <InfoMark text={HELP_RESOURCE} />
              <DoorRef value={resource} />
            </div>
          ) : null}
          {/* One row per service area, its verbs as the checkboxes. The full
              token stays in the tooltip and in the data-claim attribute. */}
          {resource !== APPLICATION_API_RESOURCE && editableClaims.length && !isSelectionRoute ? <details
            className="edit-section"
            data-section="permissions"
            open={editOpenPermissions[resource] ?? isNew}
            onToggle={(event) => {
              if (event.target !== event.currentTarget) return;
              const open = event.currentTarget.open;
              setEditOpenPermissions((current) => ({ ...current, [resource]: open }));
            }}
          >
            <summary>
              <span className="edit-section__name">Service permissions</span>
              <InfoMark text={HELP_PERMISSIONS} />
              <span className="edit-section__count">
                {composition ? (
                  `${(composition.effective.resource_grants?.[resource] || []).length} effective · ${editableClaims.filter((claim) => editPicks[`${resource}:${claim}`] === true).length} on Caller Card · ${editableClaims.length} available`
                ) : (
                  `${editableClaims.filter((claim) => editPicks[`${resource}:${claim}`] === true).length} of ${editableClaims.length} selected`
                )}
              </span>
            </summary>
            <div className="edit-section__body claim-groups claim-groups--edit">
              {groupClaimsByService(editableClaims).map((group) => (
                <div className="claim-group" key={`${resource}:${group.service}`}>
                  <span className="claim-group__service" title={group.service}>
                    {readableIdentifier(group.service)}
                  </span>
                  <span className="claim-group__verbs">
                    {group.claims.map(({ token: claim, verb }) => {
                      const stale = withdrawnClaims(item, resource).has(claim);
                      const callerSelected = editPicks[`${resource}:${claim}`] === true;
                      const diffState = composition
                        ? compositionRowState(
                            callerSelected,
                            externalMcpSwitchDecides(resource, linkedControl?.external_mcp_family)
                              ?? authorityValueSelected(composition.control.resource_grants?.[resource], claim),
                            composition.mode,
                          )
                        : 'absent';
                      return (
                        <label
                          className={[
                            'grant-chip',
                            stale ? 'grant-chip-stale' : '',
                            diffState === 'added' ? 'authority-diff-added' : '',
                            diffState === 'removed' ? 'authority-diff-removed' : '',
                          ].filter(Boolean).join(' ')}
                          key={`${resource}:${claim}`}
                          data-claim={claim}
                          title={
                            stale
                              ? 'No longer offered by the service catalog: already ineffective, removed when you save'
                              : `${claim}${grantOptionByName.get(claim)?.label ? `: ${grantOptionByName.get(claim)?.label}` : ''}`
                          }
                        >
                          <input
                            type="checkbox"
                            checked={editManagedFor(resource).has(claim)
                              ? ((item.resource_grants || {})[resource] || []).includes(claim)
                              : callerSelected}
                            disabled={stale || editManagedFor(resource).has(claim)}
                            onChange={(event) => {
                              if (event.target.checked) ensureCallerResource();
                              toggleEditClaim(resource, claim, event.target.checked);
                            }}
                          />
                          <span>{verb || claim}</span>
                          {editManagedFor(resource).has(claim)
                            ? <small className="grant-chip-managed">{MANAGED_GRANT_NOTE}</small> : null}
                          {stale ? <span className="badge badge-warn">withdrawn</span> : null}
                          {diffState === 'added' ? <span className="badge badge-ok">added by {controlLabel}</span> : null}
                          {diffState === 'removed' ? <span className="badge badge-error">removed by {controlLabel}</span> : null}
                        </label>
                      );
                    })}
                  </span>
                </div>
              ))}
            </div>
          </details> : null}
          {resource === APPLICATION_API_RESOURCE ? (
            <ApplicationApiCatalog
              model={applicationApiCatalog}
              selectedOperations={editResourceOperations[APPLICATION_API_RESOURCE] || []}
              availableRoles={delegableApplicationRoles(
                grantOptions.map((option) => option.grant),
                resourceOption?.grants,
              )}
              policy={editApplicationRolePolicy}
              effectiveSelection={composition ? (() => {
                const effectivePolicy = applicationOperationRolePolicy(
                  composition.effective.properties,
                  composition.effective.resource_grants,
                );
                return effectivePolicy ? {
                  operations: composition.effective.resource_operations?.[APPLICATION_API_RESOURCE] || [],
                  policy: effectivePolicy,
                  controlLabel,
                  mode: composition.mode,
                } : undefined;
              })() : undefined}
              disabled={busy}
              onOperationChange={(operationRef, checked) => {
                if (checked) ensureCallerResource();
                toggleEditApplicationApiOperation(operationRef, checked);
              }}
              onDefaultRoleChange={(role) => {
                if (role) ensureCallerResource();
                changeEditApplicationDefault(role);
              }}
              onOperationRoleChange={(operationRef, role) => {
                setEditApplicationRolePolicy((current) => (
                  changeApplicationOperationRole(current, operationRef, role)
                ));
              }}
            />
          ) : null}
        {resourceOption?.operations?.length && !isSelectionRoute ? (
          <details
            className="edit-section"
            data-section="tools"
            open={editOpenTools[resource] ?? isNew}
            onToggle={(event) => {
              const open = event.currentTarget.open;
              setEditOpenTools((current) => ({ ...current, [resource]: open }));
            }}
          >
            <summary>
              <span className="edit-section__name">Tools</span>
              <InfoMark text={HELP_TOOLS} />
              <span className="edit-section__count">
                {composition ? (
                  `${(composition.effective.resource_operations?.[resource] || []).length} effective · ${(editResourceOperations[resource] || []).length} on Caller Card · ${resourceOption.operations.length} available`
                ) : (
                  `${(editResourceOperations[resource] || []).length} of ${resourceOption.operations.length} selected`
                )}
              </span>
              <span className="edit-section__quick" aria-label="Select tools">
                <button
                  type="button"
                  disabled={busy || (editResourceOperations[resource] || []).length >= resourceOption.operations.length}
                  onClick={(event) => {
                    event.preventDefault();
                    event.stopPropagation();
                    ensureCallerResource();
                    setEveryEditResourceOperation(resource, resourceOption, true);
                  }}
                >
                  All
                </button>
                <button
                  type="button"
                  disabled={busy || !(editResourceOperations[resource] || []).length}
                  onClick={(event) => {
                    event.preventDefault();
                    event.stopPropagation();
                    setEveryEditResourceOperation(resource, resourceOption, false);
                  }}
                >
                  None
                </button>
              </span>
            </summary>
            <div className="edit-section__body resource-grants resource-operations">
              {(() => {
                // W775: on a person's Card the agent-only operations fold away; everything else renders as before.
                const { regular, agentOnly } = splitAgentOnly(visibleOperations(resourceOption.operations));
                const renderOperation = (operation: (typeof regular)[number]) => {
                const selected = (editResourceOperations[resource] || []).includes(operation.name);
                const alreadyGranted = editGrantedOperations(item, resource).includes(operation.name);
                const policy = invocationPolicyFor(item, resource, operation.name);
                const controlSelected = composition
                  ? controlKeepsCallerOperation(composition.control, resource, operation.name,
                    linkedControl?.external_mcp_family)
                  : false;
                const diffState: CompositionRowState = composition
                  ? compositionRowState(selected, controlSelected, composition.mode)
                  : 'absent';
                // W775: an agent-only operation on a person's Card is not the person's to allow; no Control warning.
                const excludedByControl = operation.agent_only !== true
                  && controlCapsCaller
                  && !controlKeepsCallerOperation(
                    linkedControl?.control_authority || {}, resource, operation.name,
                    linkedControl?.external_mcp_family,
                  );
                return (
                  <div
                    className={[
                      'outer-operation-editor',
                      selected ? 'outer-operation-editor--policy' : '',
                      excludedByControl ? 'outer-operation-editor--control-capped' : '',
                      diffState === 'added' ? 'authority-diff-added' : '',
                      diffState === 'removed' ? 'authority-diff-removed' : '',
                    ].filter(Boolean).join(' ')}
                    key={`${resource}:operation:${operation.name}`}
                  >
                    <span className="tool-choice">
                      <label
                        className="grant-chip"
                        title={excludedByControl
                          ? `${operation.name} is outside ${controlLabel}`
                          : operation.name}
                      >
                        <input
                          type="checkbox"
                          checked={operation.managed
                            // W748: an operation no person Card decides shows whether it is in effect for the
                            // person (declared membership operations); otherwise what the Card holds.
                            ? (operation.person_undecided && operation.in_effect !== undefined
                              ? operation.in_effect
                              : ((item.resource_operations || {})[resource] || []).includes(operation.name))
                            : selected}
                          disabled={operation.managed === true}
                          onChange={(event) => {
                            if (event.target.checked) ensureCallerResource();
                            toggleEditResourceOperation(
                              resource,
                              operation.name,
                              operation.grants || [],
                              event.target.checked,
                            );
                          }}
                        />
                        <span className="operation-name">
                          <span>{operation.label || operation.name}</span>
                          {operation.managed ? <small className="grant-chip-managed">{MANAGED_OPERATION_NOTE}</small> : null}
                          {operation.label && operation.label !== operation.name ? (
                            <code className="operation-id">{operation.name}</code>
                          ) : null}
                          {diffState === 'added' ? <span className="badge badge-ok">added by {controlLabel}</span> : null}
                          {diffState === 'removed' ? <span className="badge badge-error">removed by {controlLabel}</span> : null}
                          {!composition && excludedByControl ? <span className="badge badge-warn">inactive</span> : null}
                        </span>
                      </label>
                      <InfoMark text={operationHelpText({
                        operation: operation.name,
                        description: operation.description,
                        requiredGrants: operation.grants,
                        selectedGrants: editedGrants,
                      })} />
                    </span>
                    {item.source === 'control' ? null : selected && alreadyGranted ? (
                      <InvocationPolicyControl
                        operation={operation.name}
                        policy={policy}
                        draftMode={editInvocationModes[`${resource}:${operation.name}`]}
                        busy={busy || Boolean(policiesUnread(item))}
                        onceDisabled={isBroadSecretResource(resource)}
                        // W872 (operator, 2026-10-15): a click changes only the draft; Save sends it.
                        onSet={(mode) => setEditInvocationModes((current) => ({
                          ...current, [`${resource}:${operation.name}`]: mode,
                        }))}
                      />
                    ) : selected ? (
                      // Not granted yet: the choice travels with the grant (saveEdit) so
                      // the operation is never authorized under a default the user did
                      // not pick.
                      <OperationInvocationChoice
                        operation={operation.name}
                        mode={editInvocationModes[`${resource}:${operation.name}`] || null}
                        busy={busy}
                        onceDisabled={isBroadSecretResource(resource)}
                        onChoose={(mode) => setEditInvocationModes((current) => ({
                          ...current, [`${resource}:${operation.name}`]: mode,
                        }))}
                      />
                    ) : null}
                    {diffState === 'added' ? (
                      <small className="control-cap-note authority-diff-note">
                        Effective through {controlLabel}. This checkbox edits the Caller Card; remove the tool from {controlLabel} to remove effective access.
                      </small>
                    ) : diffState === 'removed' || excludedByControl ? (
                      <small className="control-cap-note">
                        {selected
                          ? `Saved on the Caller Card, but inactive until ${controlLabel} also allows it.`
                          : `${controlLabel} must also allow this tool before it can become active.`}
                      </small>
                    ) : null}
                  </div>
                );
                };
                return (
                  <>
                    {renderOperationGroups(regular, (operation) => operation.group, resourceOption.operation_groups, renderOperation)}
                    {agentOnly.length ? (
                      <details className="agent-only-operations">
                        <summary>Agent-only tools (not for people)</summary>
                        <div className="agent-only-operations__body">{agentOnly.map(renderOperation)}</div>
                      </details>
                    ) : null}
                  </>
                );
              })()}
            </div>
          </details>
        ) : null}
        {/* Every family: the card type decides how the credential is managed,
            not whether its grantor may change authority. */}
          {resourceOption && !isSelectionRoute ? (
          <DelegatedResourceCatalog
            resource={shownResourceOption || resourceOption}
            heldManagedOperations={heldManagedNamedOperations}
            openActions={descriptorOpenActions(item)}
            selectedGrants={editedGrants}
            selectedOperations={editNamedServiceOperations[resource] || {}}
            onOperationChange={(namespace, operation, operationGrants, checked) => {
              if (checked) ensureCallerResource();
              toggleEditNamedServiceOperation(
                resource, namespace, operation, operationGrants, checked,
              );
            }}
            providers={providers}
            accounts={accounts}
            controlBound={controlBound ? {
              mode: controlBound.mode,
              controlOperations: (
                controlBound.control.effective_named_service_operations?.[resource]
                || (controlBound.control.named_service_operations !== '*'
                  ? controlBound.control.named_service_operations?.[resource]
                  : undefined)
                || {}
              ),
            } : undefined}
            composition={composition ? {
              mode: composition.mode,
              controlLabel,
              controlOperations: (
                composition.control.effective_named_service_operations?.[resource]
                || (composition.control.named_service_operations !== '*'
                  ? composition.control.named_service_operations?.[resource]
                  : undefined)
                || {}
              ),
            } : undefined}
          />
          ) : null}
          {!isNew ? (
          <ResourceDriftReview
            resource={resource}
            state={item.catalog_drift?.resources?.[resource]}
            notOffered={projectPersonControlCoordinates(item)
              ? notOfferedOnPersonCard(
                catalogRowFor(catalogResources, resource, (key) => (item.catalog_row_by_resource || {})[key] || key),
              )
              : undefined}
            accepted={editAcceptedOperations[resource] || []}
            operationOptions={resourceOption?.operations || []}
            grantOptions={grantOptions}
            selectedOperations={editResourceOperations[resource] || []}
            selectedClaims={editedGrants}
            invocationModeFor={(operation) => editInvocationModes[`${resource}:${operation}`] || null}
            busy={busy}
            onceDisabled={isBroadSecretResource(resource)}
            onToggleAccept={(operation, on) => setEditAcceptedOperations(
              (current) => toggleAccepted(current, resource, operation, on),
            )}
            onToggleOperation={(operation, grants, on) => toggleEditResourceOperation(
              resource, operation, grants, on,
            )}
            onToggleClaim={(claim, on) => toggleEditClaim(resource, claim, on)}
            onChooseInvocation={(operation, mode) => setEditInvocationModes((current) => ({
              ...current,
              [`${resource}:${operation}`]: mode,
            }))}
          />
          ) : null}
        </fieldset>
      </details>
    );
  };

  /** Every resource section of a card in edit mode, the stubs of the ones
   *  being removed, the sections of the ones being added, the picker of what
   *  else may join, and the reasons Save is not yet possible. */
  const renderEditResourceSections = (
    item: DelegatedAccessRecord,
    composition?: EffectiveCompositionView,
    controlBound?: EffectiveCompositionView,
  ) => {
    const problems = editSaveProblems(item);
    const secretOffer = (item.resource_offers || []).find(
      (offer) => offer.resource === secretSelectorOption?.resource,
    );
    const ordinaryOffers = (item.resource_offers || []).filter(
      (offer) => offer.resource !== secretSelectorOption?.resource,
    );
    const resourceFamilyRoots = familyRoutesFor(item);
    const rawResourceKeys = Array.from(new Set([
      ...Object.keys(item.resource_grants || {}),
      ...editAddedResources,
      ...(composition?.mode === 'or' ? authorityResourceKeys(composition.control) : []),
      ...(item.resource_family_roots || []),
    ]));
    const activeResourceKeys = rawResourceKeys.filter(
      (resource) => !editRemovedResources.includes(resource),
    );
    const catalogRow = (resource: string) => editRowFor(resource);
    const activeParentFor = (resource: string): string => {
      const parentRows = editSelectionIndex.parentsByChild[catalogRow(resource)] || [];
      return activeResourceKeys.find(
        (candidate) => parentRows.includes(catalogRow(candidate)),
      ) || '';
    };
    const roots = rawResourceKeys.filter((resource) => !activeParentFor(resource));
    const childrenFor = (parent: string): string[] => {
      const childRows = new Set(editSelectionIndex.childrenByParent[catalogRow(parent)] || []);
      return rawResourceKeys.filter((resource) => childRows.has(catalogRow(resource)));
    };
    const offersFor = (parent: string) => {
      const childRows = new Set(editSelectionIndex.childrenByParent[catalogRow(parent)] || []);
      return ordinaryOffers.filter((offer) => childRows.has(catalogRow(offer.resource)));
    };
    const childOfferResources = new Set(
      Object.values(editSelectionIndex.childrenByParent).flat(),
    );
    const topLevelOffers = ordinaryOffers.filter(
      (offer) => !childOfferResources.has(catalogRow(offer.resource))
        && !resourceFamilyRoots.has(offer.resource),
    );
    // W918: only the Card's owner adds a personal MCP server; others may keep or remove one.
    const ownerOnlyConnectors = connectorsOwnerOnly(item.grantor_subject, platformUserId);
    // W918 (operator: "once under the list because these custom services are a \"family of services\" that can
    // be only edited by the owner because they are namely per owner"): one line for the personal MCP servers,
    // under the family that lists them. Another owner's server is often not in this viewer's catalog and then
    // shows as a top-level row; the line is then drawn once at the end of the list instead, never per row.
    const familyHoldsConnector = roots.some((root) => childrenFor(root).some(isConnectorResource));
    const ownerOnlyLine = (
      <p className="resource-connectors-owner-only" role="note">{CONNECTORS_OWNER_ONLY_NOTE}</p>
    );
    const renderResourceState = (resource: string, parent = '') => (
      editRemovedResources.includes(resource) ? (
        <RemovedResourceStub
          key={resource}
          title={editResourceTitle(item, resource)}
          remainingEffect={composition?.mode === 'or'
            && authorityResourceKeys(composition.control).includes(resource)
            ? `${composition.controlLabel} still contributes this resource to effective access.`
            : undefined}
          onUndo={() => setEditRemovedResources((current) => current.filter((entry) => entry !== resource))}
        />
      ) : renderEditResourceSection(
        item,
        resource,
        editAddedResources.includes(resource),
        parent,
        composition,
        resourceFamilyRoots.has(resource),
        controlBound,
      )
    );
    return (
      <>
        {roots.map((resource) => {
          const children = childrenFor(resource);
          const childOffers = offersFor(resource);
          const isSelectionFamily = Boolean(
            editSelectionIndex.childrenByParent[catalogRow(resource)]?.length,
          );
          const familyOpen = editOpenResources[resource]
            ?? (editAddedResources.includes(resource) || resourceFamilyRoots.has(resource));
          return (
            <section
              className={isSelectionFamily ? 'resource-selection-family' : 'resource-family'}
              key={`resource-family:${resource}`}
            >
              {renderResourceState(resource)}
              {!editRemovedResources.includes(resource)
                && familyOpen
                && (children.length || childOffers.length) ? (
                <div className="resource-selection-children">
                  <div className="resource-selection-children__head">
                    <strong>Your configured MCP servers</strong>
                    <InfoMark text={`${editResourceTitle(item, resource)} is the route to these servers. Each chosen server keeps its own exact permissions and tools on this card.`} />
                  </div>
                  {children.map((child) => renderResourceState(child, resource))}
                  <ResourceOfferPicker
                    offers={ownerOnlyConnectors
                      ? childOffers.filter((offer) => !isConnectorResource(offer.resource)) : childOffers}
                    added={Array.from(new Set([
                      ...editAddedResources,
                      ...(composition?.mode === 'or' ? authorityResourceKeys(composition.control) : []),
                    ]))}
                    title="Add an MCP server"
                    help="MCP servers you configured in Connection Hub. Add one to choose its exact tools for this card."
                    onAdd={(child) => setEditAddedResources((current) => (
                      current.includes(child) ? current : [...current, child]
                    ))}
                  />
                </div>
              ) : null}
              {ownerOnlyConnectors && children.some(isConnectorResource) ? ownerOnlyLine : null}
            </section>
          );
        })}
        {ownerOnlyConnectors && !familyHoldsConnector && roots.some(isConnectorResource) ? ownerOnlyLine : null}
        <ResourceOfferPicker
          offers={ownerOnlyConnectors
            ? topLevelOffers.filter((offer) => !isConnectorResource(offer.resource)) : topLevelOffers}
          added={Array.from(new Set([
            ...editAddedResources,
            ...(composition?.mode === 'or' ? authorityResourceKeys(composition.control) : []),
          ]))}
          onAdd={(resource) => setEditAddedResources((current) => (
            current.includes(resource) ? current : [...current, resource]
          ))}
        />
        {secretOffer?.compatible && secretSelectorOption?.selector_context ? (
          <div className="resource-offer-picker">
            <div className="account-title">Add secret authority to this card</div>
            <SecretResourceSelector
              context={secretSelectorOption.selector_context}
              existing={[
                ...Object.keys(item.resource_grants || {}),
                ...editAddedResources,
              ]}
              disabled={busy}
              onAdd={(selected) => {
                setEditAddedResources((current) => Array.from(new Set([
                  ...current,
                  ...selected,
                ])));
                setEditCatalogRows((current) => ({
                  ...current,
                  ...Object.fromEntries(
                    selected.map((resource) => [resource, secretSelectorOption.resource]),
                  ),
                }));
              }}
            />
          </div>
        ) : null}
        {problems.length ? (
          <ul className="edit-save-problems">
            {problems.map((problem) => (
              <li key={`${problem.code}:${problem.resource || ''}`}>
                {saveProblemText(problem, (resource) => editResourceTitle(item, resource))}
              </li>
            ))}
          </ul>
        ) : null}
      </>
    );
  };

  // ── The workbench and the compact rows ─────────────────────────────────
  // W1150: leaving the card the panel was opened on ends that request everywhere: the view, the address the summon
  // wrote, and the host's copy of the request, so a later opening or remount shows every card.
  const leaveFocusedCard = () => {
    setViewAccessId(null);
    try {
      const url = new URL(window.location.href);
      FOCUS_PARAM_KEYS.forEach((key) => url.searchParams.delete(key));
      window.history.replaceState({}, '', url.toString());
    } catch {
      // An embedded frame may not allow history changes; the host's copy is dropped below either way.
    }
    onFocusDone?.();
  };
  const viewRecord = viewAccessId
    ? freshestCard(items, focusedCard, viewAccessId) || null
    : null;
  const editingRecord = editingAccessId
    ? freshestCard(items, focusedCard, editingAccessId) || null
    : null;
  // W587: "Reload this Card" replaces the draft with the server version and
  // keeps the editor open on it, with a new pin. Nothing from the old draft
  // is merged; the person redoes their changes on the current Card.
  const reloadEdit = async (item: DelegatedAccessRecord) => {
    const current = await readCurrentCard(item);
    if (!current) {
      setEditActionError(isProjectHostRestarting(lastReadError.current)
        ? `${PROJECT_RESTARTING_MESSAGE} Your draft is unchanged and still cannot be saved; press Reload this Card again.`
        : 'This Card could not be read from Connection Hub. Your draft is unchanged and still cannot be saved; try Reload again.');
      return;
    }
    setEditActionError('');
    startEdit(current);
  };
  const isEditableRecord = (item: DelegatedAccessRecord): boolean =>
    item.source === 'agent'
    || (item.source === 'oauth' && Boolean(item.client_id))
    || item.source === 'manual'
    || item.source === 'control';
  // One title rule for every view: an agent card is named by its agent and
  // app, the others by their label. The door is a field, never the name.
  const cardTitle = (item: DelegatedAccessRecord): string => {
    // W360: a person's Control Card is named by the person, never by account id.
    const personControl = projectPersonControlCoordinates(item);
    if (personControl?.kind === 'person') {
      return personControlCardTitle(item.label, personControl.targetSubject, issuerViewer);
    }
    // W1150 part 2: a project's access card by the project's name, an agent's card by its alias and runtime.
    const faceTitle = cardFaceTitle(item);
    if (faceTitle) return faceTitle;
    if (item.source === 'agent' && item.client_id) {
      const who = parseAgentClientId(item.client_id);
      const agentLabel = who ? `${who.agent} · ${who.app}` : item.client_id;
      return correlatedCardLabel({ ...item, label: agentLabel });
    }
    return correlatedCardLabel({ ...item, label: readableCardLabel(item.label) });
  };
  // W1150 part 2: one plain kind word on the face, the board's own names; the reach words go into Details.
  const cardBadge = (item: DelegatedAccessRecord) => (
    <>
      <span className={`badge ${callerBadgeClass(item)}`} title={callerLabel(item)}>{cardKindWord(item)}</span>
      {expiryBadge(item)}
    </>
  );
  const cardDoors = (item: DelegatedAccessRecord): string => Array.from(new Set(
    Object.keys(item.resource_grants || {}).map((r) => (r === '*' ? 'all resources' : (resourceLabelFor(r) || doorAlias(r) || r))),
  )).join(', ');
  const cardAccessCount = (item: DelegatedAccessRecord): number =>
    new Set(Object.values(item.resource_grants || {}).flat()).size;
  // Switching cards while editing discards the edit in progress: ask first.
  const switchEdit = (item: DelegatedAccessRecord) => {
    if (item.access_id === editingAccessId) return;
    if (!editDirty) { void beginEdit(item); return; }
    setPendingLeave({ kind: 'switch', item });
  };
  const openLinkedControlCard = async (
    item: DelegatedAccessRecord,
    binding: DelegatedControlCardBinding,
  ) => {
    // W424: read the linked Card through whoever holds it (the project, for a
    // person's project Control Card), and open only the Card the binding names.
    const target = linkedControlOpenTarget(item, binding);
    if (!target) return;
    setEditActionError('');
    setOpenReadError('');
    // The read replaces (or, refused, clears) the focused slot as soon as it lands, so the Card open now
    // is kept to put back, and the link waits for a verified switch.
    const before = { card: focusedCard, viewer: focusedViewer };
    setLinkedSwitch({ from: item.access_id, verified: false });
    let answer: { access?: DelegatedAccessRecord | null } | { error: unknown };
    try {
      answer = { access: (await dispatch(loadControlCard(target)).unwrap()).access };
    } catch (error) {
      answer = { error };
    }
    const outcome = linkedControlOpenOutcome(item.access_id, target, answer);
    setLinkedSwitch(outcome.linkedSwitch);
    if (outcome.restore) dispatch(restoreFocusedCard(before));
    // Shown in the granted pane, which is there with or without an open editor.
    setOpenReadError(outcome.message);
    if (outcome.open) switchEdit(outcome.open);
  };
  const renderLeaveDialog = () => (
    <ConfirmDialog
      open={pendingLeave !== null}
      title="Leave this card?"
      body="Changes you made here are not saved. Leave anyway and discard them?"
      confirmLabel="Discard and leave"
      tone="danger"
      onCancel={() => setPendingLeave(null)}
      onConfirm={() => {
        const action = pendingLeave;
        setPendingLeave(null);
        if (!action) return;
        if (action.kind === 'switch') void beginEdit(action.item);
        else clearEditState();
      }}
    />
  );
  // One line on what the card holds, for the editor head.
  const cardSummary = (item: DelegatedAccessRecord): string => {
    const claims = Array.from(new Set(Object.values(item.resource_grants || {}).flat()));
    const services = new Set(claims.map((claim) => claim.split(':')[0]));
    const tools = outerOperationRows(item).length;
    const actionServices = namedServiceRows(item).length;
    const accountIds = Object.values(item.account_scope || {}).flatMap((accounts) => Object.keys(accounts || {}));
    const capabilityBase = cardAgentCapabilitySelection(item.properties);
    const descriptorCapability = cardAgentCapabilityAuthority(item.properties);
    const lifecycle = agentCapabilityCardLifecycle(
      item,
      nowSeconds,
      formatDate(item.expires_at) || '',
    );
    const parts = [
      claims.length || (!capabilityBase && !descriptorCapability)
        ? `${claims.length} permission${claims.length === 1 ? '' : 's'} on ${services.size} service${services.size === 1 ? '' : 's'}`
        : '',
      capabilityBase
        ? `Agent Card base: ${capabilityBase.selectedCount
            ? `${capabilityBase.selectedCount} selected entr${capabilityBase.selectedCount === 1 ? 'y' : 'ies'}`
            : 'empty'}`
        : '',
      descriptorCapability
        ? `Descriptor ceiling: ${descriptorCapability.selectedCount} entr${descriptorCapability.selectedCount === 1 ? 'y' : 'ies'}`
        : '',
      lifecycle?.summary || '',
      tools ? `${tools} tool${tools === 1 ? '' : 's'}` : '',
      actionServices ? `actions on ${actionServices} service${actionServices === 1 ? '' : 's'}` : '',
      accountIds.length ? `${accountIds.length} account${accountIds.length === 1 ? '' : 's'}` : '',
    ].filter(Boolean);
    return parts.join(' · ');
  };
  const renderAgentCapabilityBase = (selection: AgentCapabilitySelection | null) => {
    if (!selection) return null;
    return (
      <Field label="Agent capability base" wide>
        <span className="acct-block">
          <small>Starting selection for new conversations.</small>
          {selection.groups.length ? selection.groups.map((group) => (
            <span className="acct-block" key={group.category}>
              <span className="acct-provider">{group.label}</span>
              <FoldedChipRow entries={group.values} expanded="groups" />
            </span>
          )) : (
            <small>New conversations start with an empty capability base.</small>
          )}
        </span>
      </Field>
    );
  };
  const renderPoliciesUnread = (item: DelegatedAccessRecord) => (
    <small role="status">
      {policiesUnread(item)}
      {policyReads[item.access_id] === 'failed' ? (
        <>{' '}<button type="button" className="inline-more" onClick={() => dispatch(retryPolicyReads())}>Try again</button></>
      ) : null}
    </small>
  );
  const linkedControlCard = (item: DelegatedAccessRecord) => (
    item.control_card || item.project_control
  );
  const authorityReading = (item: DelegatedAccessRecord): 'caller' | 'effective' => (
    authorityViewByAccessId[item.access_id]
    || (linkedControlCard(item)?.state === 'active' ? 'effective' : 'caller')
  );
  const displayedAuthority = (item: DelegatedAccessRecord): DelegatedAccessRecord => {
    const control = linkedControlCard(item);
    const editing = editingAccessId === item.access_id;
    const caller: DelegatedControlCardAuthority = editing
      ? pendingCallerAuthority(item)
      : item;
    if (
      authorityReading(item) !== 'effective'
      || control?.state !== 'active'
    ) return { ...item, ...caller };
    const effective = editing
      ? (control.control_authority
          ? composeControlCardAuthority(
              caller,
              control.control_authority,
              control.composition_mode === 'or' ? 'or' : 'and',
            )
          : null)
      : control.authority;
    if (!effective) return { ...item, ...caller };
    const selectedOuter = effective.resource_operations || {};
    const selectedNamed = new Set(
      Object.values(effective.effective_named_service_operations || {})
        .flatMap((namespaces) => Object.values(namespaces || {}).flat()),
    );
    return {
      ...item,
      ...effective,
      operations: effective.operations || [],
      resource_operations: selectedOuter,
      resource_grants: effective.resource_grants || {},
      named_service_operations: effective.named_service_operations || {},
      effective_named_service_operations: effective.effective_named_service_operations || {},
      account_scope: effective.account_scope || {},
      invocation_policies: (item.invocation_policies || []).filter((policy) => {
        if (policy.authority.surface === 'outer') {
          return (selectedOuter[policy.authority.resource] || [])
            .includes(policy.authority.operation);
        }
        if (policy.authority.surface === 'named_service') {
          return selectedNamed.has(policy.authority.operation);
        }
        return true;
      }),
    };
  };
  const renderCardComposition = (
    item: DelegatedAccessRecord,
    { editing = false }: { editing?: boolean } = {},
  ) => {
    const control = linkedControlCard(item);
    if (!control || control.state === 'not_controlled') return null;
    const binding = control.binding;
    if (!binding) return null;
    // W424: a My Card's project Control Card is named as such, never by the
    // account id its stored label may carry.
    const label = linkedControlOpenTarget(item, binding)?.targetSubject
      ? 'Control Card'
      : controlIssuerLabel(binding, issuerViewer);
    const reading = authorityReading(item);
    const controlActive = control.state === 'active' && Boolean(control.authority);
    const effectiveReady = controlActive && (!editing || Boolean(control.control_authority));
    const showingEffective = reading === 'effective' && effectiveReady;
    const mode = control.composition_mode === 'or' ? 'OR' : 'AND';
    return (
      <div
        className={`control-card-composition${controlActive ? '' : ' control-card-composition--closed'}`}
        data-state={control.state}
      >
        <div className="control-card-composition__head">
          <span>
            <strong>{controlActive
              ? `Card composed with ${label} (${mode})`
              : `${label}${/Control Card$/.test(label) ? '' : ' Control Card'} unavailable`}</strong>
            <small>{controlActive
              ? ' The linked card applies at every guarded operation.'
              : ' Operations governed by this link are closed.'}</small>
          </span>
          {binding.control_id && control.viewer_may_open !== false ? (
            <button
              type="button"
              className="btn btn-ghost control-card-composition__open"
              disabled={busy}
              onClick={() => void openLinkedControlCard(item, binding)}
            >
              Open {label}
            </button>
          ) : null}
        </div>
        <div className="authority-reading" role="group" aria-label="Card authority view">
          <button
            type="button"
            aria-pressed={!showingEffective}
            className={!showingEffective ? 'authority-reading__active' : ''}
            onClick={() => setAuthorityViewByAccessId((current) => ({
              ...current,
              [item.access_id]: 'caller',
            }))}
          >
            Caller Card
          </button>
          <button
            type="button"
            aria-pressed={showingEffective}
            className={showingEffective ? 'authority-reading__active' : ''}
            disabled={!effectiveReady}
            onClick={() => setAuthorityViewByAccessId((current) => ({
              ...current,
              [item.access_id]: 'effective',
            }))}
          >
            Effective Card
          </button>
          <small>{showingEffective
            ? (editing
                ? (mode === 'OR'
                    ? `Preview of this pending caller edit combined with ${label}.`
                    : `Preview of access shared by this pending caller edit and ${label}.`)
                : (mode === 'OR'
                    ? `Authority combined from the caller Card and ${label}.`
                    : `Authority shared by the caller Card and ${label}.`))
            : (editing && controlActive && !effectiveReady
                ? callerEditNote(editDirty, `Refresh this card to load ${label} and preview the composed Effective Card.`)
                : (editing
                    ? callerEditNote(editDirty, `${label} remains linked.`)
                    : 'Authority granted directly to this caller Card.'))}</small>
        </div>
        {!controlActive && control.reason ? <small>Reason: {readableIdentifier(control.reason)}</small> : null}
        {controlActive && control.resolution ? (
          <details className="control-card-composition__evidence">
            <summary>Authority evidence</summary>
            <dl>
              <dt>Caller Card</dt>
              <dd>
                revision {control.resolution.participant_card_revision || item.card_revision || 0}
                {' · catalog '}
                <code>{control.resolution.participant_catalog_version || item.catalog_version || 'not recorded'}</code>
              </dd>
              <dt>Control Card</dt>
              <dd>
                revision {control.resolution.control_card_revision || 0}
                {' · catalog '}
                <code>{control.resolution.control_catalog_version || 'not recorded'}</code>
              </dd>
              <dt>Current catalog</dt>
              <dd>
                catalog <code>{item.catalog_drift?.current_version || 'unavailable'}</code>
              </dd>
            </dl>
          </details>
        ) : null}
      </div>
    );
  };
  const renderCompactRow = (
    item: DelegatedAccessRecord,
    opts: { active?: boolean; inGroup?: boolean; onSelect?: () => void; actions?: React.ReactNode } = {},
  ) => {
    const selectable = Boolean(opts.onSelect);
    const capabilityBase = cardAgentCapabilitySelection(item.properties);
    const descriptorCapability = cardAgentCapabilityAuthority(item.properties);
    const lifecycle = agentCapabilityCardLifecycle(
      item,
      nowSeconds,
      formatDate(item.expires_at) || '',
    );
    const meta = (item.source === 'control'
      ? [
          descriptorCapability
            ? `Descriptor ceiling: ${descriptorCapability.selectedCount} entries`
            : cardDoors(item) || 'no resources',
          descriptorCapability ? '' : `${cardAccessCount(item)} access`,
          'no credential',
        ].filter(Boolean)
      : [
          cardDoors(item) || (credentialReach(item) === 'multi_resource' ? 'no resources' : 'no service'),
          capabilityBase
            ? `Agent Card base: ${capabilityBase.selectedCount} selected`
            : '',
          `${cardAccessCount(item)} access`,
          lifecycle?.summary || `expires ${formatDate(item.expires_at) || 'unknown'}`,
        ].filter(Boolean)).join(' · ');
    return (
      <div
        key={item.access_id}
        className={[
          'rail-row',
          opts.active ? 'rail-row--active' : '',
          selectable ? 'rail-row--selectable' : '',
        ].filter(Boolean).join(' ')}
        role={selectable ? 'button' : undefined}
        tabIndex={selectable ? 0 : undefined}
        aria-current={opts.active ? 'true' : undefined}
        onClick={opts.onSelect}
        onKeyDown={selectable ? (event) => {
          if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); opts.onSelect?.(); }
        } : undefined}
      >
        <div className="rail-row__main">
          <div className="rail-row__title">{cardTitle(item)} {cardBadge(item)}</div>
          <div className="rail-row__meta">{meta}</div>
        </div>
        {opts.actions ? (
          <div className="rail-row__actions" onClick={(event) => event.stopPropagation()}>{opts.actions}</div>
        ) : null}
      </div>
    );
  };
  const renderRailGroupBy = () => (
    <div className="rail-groupby">
      <span>Group by</span>
      <select
        value={railGroupBy}
        aria-label="Group cards by"
        onChange={(event) => setRailGroupBy(event.target.value as CardGroupBy)}
      >
        {CARD_GROUP_OPTIONS.map((option) => (
          <option key={option.id} value={option.id}>{option.label}</option>
        ))}
      </select>
    </div>
  );
  // The rail's groups: by kind (agents first, each agent its own group, then
  // apps and automations), or by a trait the reader picked.
  const renderRailGroups = (opts: {
    activeId?: string;
    selectFor?: (item: DelegatedAccessRecord) => (() => void) | undefined;
    actionsFor?: (item: DelegatedAccessRecord) => React.ReactNode;
  }) => {
    const rowOpts = (item: DelegatedAccessRecord, inGroup: boolean) => ({
      inGroup,
      active: opts.activeId ? item.access_id === opts.activeId : undefined,
      onSelect: opts.selectFor?.(item),
      actions: opts.actionsFor?.(item),
    });
    const all = [...matchedAgentEntries.flatMap(([, records]) => records), ...matchedOtherItems];
    const groups = groupCards(all, railGroupBy, { stateOf: cardState, doorLabel: cardDoors });
    return (
      <>
        {groups.map((group) => (
          <div className="rail-group" key={group.key}>
            <div className="rail-group__head">
              <strong>{group.label}</strong>
              <span className="account-sub">{group.records.length}</span>
            </div>
            {group.records.map((item) => renderCompactRow(item, rowOpts(item, false)))}
          </div>
        ))}
      </>
    );
  };
  // Every matched card as compact rows, no page cap (rows are cheap).
  const renderCompactList = () => (
    <div className="compact-list">
      {renderRailGroups({
        actionsFor: (item) => (
          <>
            {item.source === 'agent' || isEditableRecord(item) ? editButton(item, true) : null}
            {renderRenewControl(item)}
            {renderRevokeControl(item)}
          </>
        ),
      })}
    </div>
  );

  const renderConversationTargetPicker = () => (
    Object.entries(editPicks).some(([key, selected]) => selected && key.endsWith(':conversations:read'))
      || editConversationTargets.length > 0
      ? <ConversationTargetPicker
          catalog={applicationApiCatalog}
          selected={editConversationTargets}
          onChange={setEditConversationTargets}
        />
      : null
  );
  const renderProjectAccounts = (item: DelegatedAccessRecord) => (projectAccountsOn(item) !== undefined
    ? <ProjectAccountsSwitch on={editedProjectAccounts(item)} onChange={setEditProjectAccounts} /> : null);
  // The workbench: the rail on the left lists every matched card and marks the
  // one being edited; the editor on the right is that card alone, with its
  // Save and Cancel pinned at the viewport bottom while it is in view.
  const renderWorkbench = (record: DelegatedAccessRecord) => {
    const residentCapabilityCard = isAgentCapabilityCard(record);
    const residentCapabilityRevision = typeof record.card_revision === 'number'
      ? record.card_revision
      : null;
    const descriptorCapabilityControl = record.source === 'control'
      && isAgentDescriptorControl(record.properties);
    const projectPersonControl = projectPersonControlCoordinates(record);
    const linkedControl = linkedControlCard(record);
    const linkedCapabilityProperties = linkedControl?.control_authority?.properties
      || linkedControl?.properties;
    const residentCapabilityAuthority = residentCapabilityCard
      ? cardAgentCapabilityAuthority(linkedCapabilityProperties)
      : null;
    const residentCapabilityMetadata = residentCapabilityCard
      ? cardAgentCapabilityMetadata(linkedCapabilityProperties)
      : {};
    const descriptorCapabilityAuthority = descriptorCapabilityControl
      ? cardAgentCapabilityAuthority(record.properties)
      : null;
    const descriptorCapabilityDefaults = descriptorCapabilityControl
      ? cardAgentCapabilityDefaults(record.properties)
      : null;
    const descriptorCapabilityMetadata = descriptorCapabilityControl
      ? cardAgentCapabilityMetadata(record.properties)
      : {};
    const roleLabel = callerNoun(record);
    const problems = editSaveProblems(record);
    const showingEffective = authorityReading(record) === 'effective'
      && linkedControlCard(record)?.state === 'active'
      && Boolean(linkedControlCard(record)?.control_authority);
    const problemText = problems
      .map((problem) => saveProblemText(problem, (resource) => editResourceTitle(record, resource)))
      .join(' ');
    const controlLabel = linkedControl?.binding
      ? controlIssuerLabel(linkedControl.binding, issuerViewer)
      : 'Control Card';
    // W775: on a person's Card (its project Control Card or its own My Card, never an agent's) an agent-only
    // operation is folded away and never counted as an inactive selection.
    const personsCard = Boolean(projectPersonControl) || Boolean(!residentCapabilityCard
      && record.control_card?.binding && linkedControlOpenTarget(record, record.control_card.binding)?.targetSubject);
    const controlCappedTools = (linkedControl?.state === 'active'
      && linkedControl.composition_mode !== 'or'
      && linkedControl.control_authority
      ? outerOperationsExcludedByControl(
          pendingCallerAuthority(record), linkedControl.control_authority,
          linkedControl.external_mcp_family,
        )
      : []).filter(({ resource, operation }) => !(personsCard && agentOnlyOnPersonCard(
      catalogRowFor(catalogResources, resource, (key) => (record.catalog_row_by_resource || {})[key] || key),
      operation,
    )));
    const compositionMode: ControlCompositionMode = linkedControl?.composition_mode === 'or'
      ? 'or'
      : 'and';
    const callerDraft = pendingCallerAuthority(record);
    // The Control bounds what the Card may hold in either view;
    // only the diff markers follow the Effective Card view.
    const controlBound: EffectiveCompositionView | undefined = linkedControl?.control_authority
      ? {
          mode: compositionMode,
          control: linkedControl.control_authority,
          effective: linkedControl.control_authority,
          controlLabel,
        }
      : undefined;
    const effectiveComposition: EffectiveCompositionView | undefined = showingEffective
      && linkedControl?.control_authority
      ? {
          mode: compositionMode,
          control: linkedControl.control_authority,
          effective: composeControlCardAuthority(
            callerDraft, linkedControl.control_authority, compositionMode,
          ),
          controlLabel,
        }
      : undefined;
    const effectiveSummary = effectiveComposition ? [
      `${authorityOuterOperationCount(effectiveComposition.effective)} effective tools`,
      `${authorityNamedOperationCount(effectiveComposition.effective)} effective service actions`,
      `${authorityAccountCount(effectiveComposition.effective)} effective accounts`,
    ].join(' · ') : '';
    const snapshot = record.source === 'control' ? controlSnapshotMetadata(record) : {};
    const snapshotState = typeof snapshot.state === 'string' ? snapshot.state : '';
    const snapshotBasis = typeof snapshot.basis_catalog_version === 'string'
      ? snapshot.basis_catalog_version
      : record.catalog_version || '';
    const snapshotReview = Array.isArray(snapshot.review_required)
      ? snapshot.review_required.filter((value): value is string => typeof value === 'string')
      : [];
    return (
      <div className="card-workbench" ref={workbenchRef}>
        <aside className="card-rail" aria-label="Access cards">
          {record.source === 'control'
            ? renderCompactRow(record, { active: true })
            : renderRailGroups({
                activeId: record.access_id,
                selectFor: (item) => (
                  item.source === 'agent' || isEditableRecord(item) ? () => switchEdit(item) : undefined
                ),
              })}
          {renderLeaveDialog()}
        </aside>
        <section className="card-editor" aria-label={`Editing ${cardTitle(record)}`}>
          <div className="card-editor__head">
            <div>
              <div className="account-title">{cardTitle(record)} {cardBadge(record)}</div>
              <div className="card-editor__summary">{cardSummary(record)}</div>
              <CardDetails
                facts={cardDetailFacts(record)}
                ids={[
                  record.source === 'manual' || record.source === 'control'
                    ? { value: record.access_id, kind: 'access' as const }
                    : { value: record.client_id || '', kind: 'client' as const },
                  ...(isAgentCapabilityCard(record) ? [{ value: record.access_id, kind: 'card' as const }] : []),
                ]}
                doors={[]}
              />
            </div>
            <button
              className="btn btn-ghost"
              type="button"
              disabled={busy}
              onClick={() => {
                setViewAccessId(null);
                if (editDirty) setPendingLeave({ kind: 'leave' });
                else clearEditState();
              }}
            >
              All cards
            </button>
          </div>
          {expiryHint(record)}
          {renderCardComposition(record, { editing: true })}
          {residentCapabilityCard && !residentCapabilityAuthority ? (
            <div className="error" role="alert">
              The linked administrator Control Card is unavailable. Reload the Card before editing its capability base.
            </div>
          ) : null}
          {accessCardFocus?.accessId === record.access_id
            && (accessCardFocus.accountClaim || accessCardFocus.claims.length) ? (
            <div className="notice" style={{ marginTop: 10, marginBottom: 10 }}>
              <strong>Access update required</strong>
              {accessCardFocus.accountClaim ? (
                <div>
                  Allow <code>{accessCardFocus.accountClaim}</code>
                  {accessCardFocus.accountId ? <> on <code>{accessCardFocus.accountId}</code></> : null},
                  then save and retry the operation.
                </div>
              ) : accessCardFocus.claims.length ? (
                <div>
                  Review <code>{accessCardFocus.claims.join(', ')}</code>, save, and retry the operation.
                </div>
              ) : null}
            </div>
          ) : null}
          {record.source === 'control' && !descriptorCapabilityControl ? (
            <div
              className={`notice ${snapshotState === 'exact' ? '' : 'warning'}`.trim()}
              role="status"
            >
              <strong>{snapshotState === 'exact'
                ? 'Exact catalog snapshot'
                : snapshotState === 'review_required'
                  ? 'Historical snapshot needs review'
                  : 'Legacy Control Card is closed'}</strong>
              <span>
                {' '}Basis <code>{snapshotBasis || 'not recorded'}</code>.
                {' '}Current catalog <code>{record.catalog_drift?.current_version || 'unavailable'}</code>.
                {' '}Newly advertised entries remain unselected until this Card is saved.
              </span>
              {snapshotReview.length ? (
                <CountFold
                  entries={snapshotReview.map(readableIdentifier)}
                  noun="unresolved selection"
                />
              ) : null}
            </div>
          ) : null}
          <CatalogDriftNotice drift={cardCatalogDrift(record)} />
          <DescriptorPublicationBanner publication={record.descriptor_publication} />
          <ControlNarrowingNotice
            outside={linkedControlCard(record)?.outside_control}
            refusal={record.agent_sync_refusal || linkedControlCard(record)?.agent_sync_refusal}
            removed={editingAccessId === record.access_id ? editRemovedOutside : undefined}
            onToggleRemove={editingAccessId === record.access_id ? toggleRemovedOutside : undefined}
          />
          <GrantedBeyondDefaultsNotice record={record} />
          {bridgeControlUnavailable ? (
            <div className="notice" role="status" data-testid="bridge-control-unavailable">
              This agent&apos;s Control cannot be read right now, so no bridge tool was added for the operations you ticked.
              Reload the Card once its Control is available.
            </div>
          ) : null}
          {Object.keys(addedBridges).length ? (
            <div className="notice added-bridges-notice" role="status" data-testid="added-bridges-notice">
              <strong>Bridge tools added for the operations you ticked</strong>
              <ul style={{ margin: '4px 0 0', paddingLeft: 18 }}>
                {Object.entries(addedBridges).map(([key, operations]) => {
                  const bridge = key.split('\n')[1];
                  return (
                    <li key={key}>
                      <code>{bridge}</code> is needed for {operations.map((operation) => <code key={operation} style={{ marginRight: 4 }}>{operation}</code>)}.
                      {' '}Choose Once or Every time for it before saving.
                    </li>
                  );
                })}
              </ul>
            </div>
          ) : null}
          {/* W681: the My Card's GitHub link stays in view while the Card is edited; Edit never hides it. */}
          {isMyCard(record)
            ? <MyCardGithubSection projectRef={myCardProjectRef(record)} openParams={openParams} />
            : null}
          {record.source === 'control' ? (
            <div className="card-fields control-card-fields">
              <Field label={projectPersonControl?.kind === 'person' ? 'For' : 'Issued by'}>
                <span className="control-card-issuer">
                  <b title={isPersonIssuer(record) ? record.issuer_ref : undefined}>
                    {projectPersonControl?.kind === 'person'
                      ? personControlCardHolder(record.issuer_label, projectPersonControl.targetSubject, issuerViewer)
                      : record.issuer_label || (record.issuer_ref ? controlIssuerLabel(record, issuerViewer) : 'Connected application')}
                  </b>
                  {/* A person is named, never shown by raw id. */}
                  {record.issuer_ref && !isPersonIssuer(record) ? (
                    <span className="control-card-issuer__ref">
                      <code className="claim-chip" title={record.issuer_ref}>{record.issuer_ref}</code>
                      <CopyButton value={record.issuer_ref} label="Copy issuer reference" />
                    </span>
                  ) : null}
                </span>
              </Field>
              <Field label="Combines with linked cards" wide>
                {descriptorCapabilityControl || projectPersonControl ? (
                  <div className="authority-reading" aria-label="Control Card composition">
                    <span className="authority-reading__active">AND</span>
                    <small>{projectPersonControl
                      ? projectPersonControl.kind === 'invitation'
                        ? 'This project Card defines the invited person\'s starting authority.'
                        : 'The project Card limits the target person\'s linked authority.'
                      : 'The administrator preset limits every linked Agent Card.'}</small>
                  </div>
                ) : (
                  <div className="authority-reading" role="group" aria-label="Control Card composition">
                    <button
                      type="button"
                      aria-pressed={editCompositionMode === 'and'}
                      className={editCompositionMode === 'and' ? 'authority-reading__active' : ''}
                      onClick={() => setEditCompositionMode('and')}
                    >
                      AND
                    </button>
                    <button
                      type="button"
                      aria-pressed={editCompositionMode === 'or'}
                      className={editCompositionMode === 'or' ? 'authority-reading__active' : ''}
                      onClick={() => setEditCompositionMode('or')}
                    >
                      OR
                    </button>
                    <small>{editCompositionMode === 'and'
                      ? 'A linked caller may use only access selected on both cards.'
                      : 'A linked caller may use access selected on either card.'}</small>
                  </div>
                )}
              </Field>
              {descriptorCapabilityControl && (
                record.provenance?.agent_descriptor_card_edited === true
                // A Control the first build of this button left without descriptor
                // evidence: every sync refuses until it is returned again.
                || !Object.values(record.resource_acceptance || {}).some((item) => item?.kind === 'kdcube_agent_descriptor')
              ) ? (
                <Field label="Explicit list" wide>
                  <div className="control-return-to-descriptor">
                    <small>
                      An administrator saved this Control, so descriptor changes only narrow it and
                      actions added later do not reach it.
                    </small>
                    <button
                      className="btn btn-ghost"
                      type="button"
                      disabled={busy || typeof record.card_revision !== 'number'}
                      onClick={() => setConfirmReturnToDescriptor({
                        accessId: record.access_id,
                        holderSubject: applicationHolder(record) || undefined,
                        cardRevision: record.card_revision as number,
                        catalogVersion: record.catalog_version || '',
                        label: cardTitle(record),
                      })}
                    >
                      Return to descriptor
                    </button>
                  </div>
                </Field>
              ) : null}
            </div>
          ) : null}
          {record.source !== 'agent' && !descriptorCapabilityControl ? (
            <label className="rename-row">
              <span className="card-field-label">Name</span>
              <input
                type="text"
                value={editLabel}
                placeholder={record.label || 'Name this connection'}
                onChange={(event) => setEditLabel(event.target.value)}
              />
            </label>
          ) : null}
          {renderConversationTargetPicker()}
          {renderProjectAccounts(record)}
          {!showingEffective && controlCappedTools.length ? (
            <div className="notice warning control-cap-warning" role="status">
              <strong>
                {controlCappedTools.length === 1 ? '1 tool you selected is' : `${controlCappedTools.length} tools you selected are`} switched off for this agent
              </strong>
              <span>
                {' '}{controlLabel} sets what this agent may use, and it doesn't allow {controlCappedTools.length === 1 ? 'this tool' : 'these tools'} now, so the agent can't use {controlCappedTools.length === 1 ? 'it' : 'them'}.
                {' '}Save keeps your selection, and {controlCappedTools.length === 1 ? 'it works' : 'they work'} again once {controlLabel} allows {controlCappedTools.length === 1 ? 'it' : 'them'}.
                {' '}You don't need to do anything; unselect {controlCappedTools.length === 1 ? 'it' : 'them'} if you no longer want {controlCappedTools.length === 1 ? 'it' : 'them'}.
              </span>
              <CountFold
                entries={controlCappedTools.map(({ resource, operation }) => (
                  `${doorAlias(resource) || resource}: ${operation}`
                ))}
                noun="inactive tool"
              />
            </div>
          ) : null}
          {effectiveComposition ? (
            <div className="effective-composition-guide" role="status">
              <strong>{effectiveSummary}</strong>
              <small>
                This is the Caller Card editor with {controlLabel} applied as a row diff.
                {' '}The controls edit the Caller Card; control-owned access changes on {controlLabel}.
              </small>
            </div>
          ) : null}
          {(record.source === 'agent'
            || record.source === 'control'
            || Object.keys(record.resource_grants || {}).length)
            ? renderEditResourceSections(record, effectiveComposition, controlBound)
            : null}
          {cardTakesAccountBinding(record) ? renderAccountScopePicker(
              editAccountScope,
              toggleEditAccount,
              roleLabel,
              {
                existingScope: seedAccountScopeFromRecord(record),
                composition: effectiveComposition,
              },
            ) : (
              <p className="muted descriptor-control-accounts" role="note">{DESCRIPTOR_CONTROL_ACCOUNTS_NOTE}</p>
            )}
          {residentCapabilityCard && residentCapabilityAuthority ? (
            <AgentCapabilityPolicyView
              title="KDCube agent defaults"
              authority={residentCapabilityAuthority}
              selection={agentCapabilitySelectionFromMap(
                residentCapabilityAuthority.resource,
                editAgentCapabilities,
              )}
              metadata={residentCapabilityMetadata}
              editable
              onChange={setEditAgentCapabilities}
              categories={KDCUBE_AGENT_CARD_CATEGORIES}
              singleChoiceCategories={['models', 'instruction_profiles']}
            />
          ) : null}
          {descriptorCapabilityControl && descriptorCapabilityAuthority ? (
            <>
              <AgentCapabilityPolicyView
                title="KDCube administrator preset"
                authority={descriptorCapabilityAuthority}
                selection={agentCapabilitySelectionFromMap(
                  descriptorCapabilityAuthority.resource,
                  editAgentCapabilities,
                ) || descriptorCapabilityDefaults}
                metadata={descriptorCapabilityMetadata}
                categories={KDCUBE_AGENT_CARD_CATEGORIES}
                editable
                onChange={setEditAgentCapabilities}
                singleChoiceCategories={['models', 'instruction_profiles']}
              />
              <div className="notice" role="status">
                The application and agent descriptor initialize this preset. Platform administrators may edit its defaults within the descriptor ceiling. Resource families here set the default for new Agent Cards only: switching one off does not take it from a Card that already holds it. The descriptor's resource-family ceiling is what bounds a user's own MCP servers and accounts.
              </div>
            </>
          ) : null}
          <div className="form-actions form-actions--sticky">
            {staleEdit(editBaseRevision.current, record.card_revision, editRefusedStale) ? (
              <div className="notice" role="status">
                {(record.card_revision ?? 0) > (editBaseRevision.current ?? 0)
                  ? `This Card was saved elsewhere: it is now revision ${record.card_revision}, and this edit started from revision ${editBaseRevision.current}. `
                  : ''}
                {STALE_EDIT_MESSAGE}{' '}
                <button className="btn btn-ghost" type="button" disabled={busy} onClick={() => { void reloadEdit(record); }}>
                  Reload this Card
                </button>
              </div>
            ) : null}
            {editHeldModeChanges(record).length ? (
              // W872: a switched mode is a pending change like a tick; Save sends it, Cancel drops it.
              <div className="notice pending-mode-changes" role="status">
                Changes when you press Save:{' '}
                {editHeldModeChanges(record).map(({ operation, from, to }) => (
                  `${operation}: ${from === 'once' ? 'Once' : 'Every time'} → ${to === 'once' ? 'Once' : 'Every time'}`
                )).join('; ')}
              </div>
            ) : null}
            {policiesUnread(record) ? <div className="notice">{renderPoliciesUnread(record)}</div> : null}
            {editSaveNotice && !editActionError ? (
              <div className="notice" role="status">{editSaveNotice}</div>
            ) : null}
            {editActionError || delegatedAccessError || problemText ? (
              <div className="error form-actions__error" role="alert">
                {editActionError || delegatedAccessError || problemText}
              </div>
            ) : null}
            {residentCapabilityCard ? (
              <button
                className="btn btn-ghost"
                type="button"
                disabled={busy || !residentCapabilityAuthority || residentCapabilityRevision === null}
                onClick={() => {
                  if (residentCapabilityRevision === null) return;
                  setConfirmAgentReset({
                    accessId: record.access_id,
                    cardRevision: residentCapabilityRevision,
                    label: cardTitle(record),
                  });
                }}
              >
                Reset to Control defaults
              </button>
            ) : null}
            <button
              className="btn"
              type="button"
              disabled={busy
                || problems.length > 0
                || staleEdit(editBaseRevision.current, record.card_revision, editRefusedStale)
                || Boolean(saveBlockedReason(record))
                || (residentCapabilityCard && !residentCapabilityAuthority)
                || (descriptorCapabilityControl && !descriptorCapabilityAuthority)}
              title={saveBlockedReason(record) || problemText || undefined}
              onClick={() => saveEdit(record)}
            >
              Save
            </button>
            {residentCapabilityCard ? (
              <button
                className="btn btn-danger"
                type="button"
                disabled={busy
                  || problems.length > 0
                  || staleEdit(editBaseRevision.current, record.card_revision, editRefusedStale)
                  || Boolean(saveBlockedReason(record))
                  || !residentCapabilityAuthority}
                title="Save, and withdraw every unticked permission from all of this agent's conversations"
                onClick={() => setConfirmRevokeUnselected(record)}
              >
                Save and revoke unticked
              </button>
            ) : null}
            <button className="btn btn-ghost" type="button" disabled={busy} onClick={clearEditState}>
              Cancel
            </button>
            {descriptorCapabilityControl ? null : renderRevokeControl(record)}
          </div>
        </section>
      </div>
    );
  };

  // One hosted agent's card in the detailed list.
  const renderDetailedAgentCard = (item: DelegatedAccessRecord) => {
                        const editing = editingAccessId === item.access_id;
                        const authority = displayedAuthority(item);
                        const capabilityBase = cardAgentCapabilitySelection(authority.properties);
                        const lifecycle = agentCapabilityCardLifecycle(
                          item,
                          nowSeconds,
                          formatDate(item.expires_at) || '',
                        );
                        return (
                          <li className="account" key={item.access_id}>
                            <div>
                              <div className="account-title">
                                {cardTitle(item)}
                                {cardBadge(item)}
                              </div>
                              {expiryHint(item)}
                              {renderCardComposition(item, { editing })}
                              <div className="card-fields card-identity-fields">
                                <CardRuntimeIdentityFields item={item} {...cardOwnerView(item.grantor_subject, platformUserId)} />
                              </div>
                              <CardDetails
                                facts={cardDetailFacts(item)}
                                ids={[
                                  { value: item.client_id || '', kind: 'client' },
                                  ...(lifecycle ? [{ value: item.access_id, kind: 'card' as const }] : []),
                                ]}
                                doors={Object.keys(authority.resource_grants || {})}
                              />
                              {/* Edit mode keeps the per-claim checkboxes; the
                                  read-only view uses the same labelled rows as
                                  every other credential card. */}
                              {editing ? renderEditResourceSections(item) : (
                                <div className="card-fields">
                                  {/* Resource and Access stay paired, so the claims
                                      belonging to each resource remain explicit. */}
                                  {Object.entries(authority.resource_grants || {}).map(([resource, grants]) => (
                                    <Fragment key={resource}>
                                      <Field label="Resource">
                                        <span className="door-line">
                                          <b>{resource === '*' ? 'all resources' : (resourceLabelFor(resource) || doorAlias(resource) || resource)}</b>
                                        </span>
                                      </Field>
                                      <Field label="Access">
                                        <FoldedChipRow entries={grants} expanded="groups" title={(claim) => grantOptionByName.get(claim)?.label || undefined} />
                                      </Field>
                                    </Fragment>
                                  ))}
                                  {renderAgentCapabilityBase(capabilityBase)}
                                  {outerOperationRows(authority).length ? (
                                    <Field label="Operations">
                                      <CountFold entries={outerOperationRows(authority)} noun="operation" />
                                    </Field>
                                  ) : capabilityBase ? null : (
                                    <Field label="Operations">
                                      <small>None selected on these resources.</small>
                                    </Field>
                                  )}
                                  {policiesUnread(item) ? (
                            <Field label="Invocation">{renderPoliciesUnread(item)}</Field>
                          ) : invocationPolicyRows(authority).length ? (
                                    <Field label="Invocation">
                                      <FoldedChipRow entries={invocationPolicyRows(authority)} />
                                    </Field>
                                  ) : null}
                                  {namedServiceRows(authority).length ? (
                                    <Field label="Services">
                                      <CountFold entries={namedServiceRows(authority)} noun="service" />
                                      {isWildcardNamedServices(authority.named_service_operations) ? (
                                        <small>
                                          Every operation these services offered when this card was
                                          last saved. Operations added since are not included.
                                        </small>
                                      ) : null}
                                    </Field>
                                  ) : cardOffersNamedServices(authority, resources) ? (
                                    // The door offers named services and none were
                                    // selected: an empty selection reaches nothing,
                                    // so this may not read as "not narrowed".
                                    <Field label="Services">
                                      <small>
                                        None selected - this card may use no named-service operation
                                        through this resource.
                                      </small>
                                    </Field>
                                  ) : null}
                                  {Object.keys(authority.account_scope || {}).length ? (
                                    <Field label="Accounts">
                                      {Object.entries(authority.account_scope || {}).map(([provider, accountsMap]) => (
                                        <span className="acct-block" key={provider}>
                                          <span className="acct-provider">{providers[provider]?.label || provider}</span>
                                          {Object.entries(accountsMap || {}).map(([accountId, claims]) => (
                                            <span className="acct-line" key={accountId}>
                                              <span className="acct-name" title={accountId}>
                                                {accountId === '*'
                                                  ? 'any account'
                                                  : (accountLabelById.get(accountId)
                                                      || <>account no longer connected <span className="acct-stale">(binding kept)</span></>)}
                                              </span>
                                              <FoldedChipRow entries={(claims || []).includes('*') ? ['all'] : (claims || [])} expanded="groups" />
                                            </span>
                                          ))}
                                        </span>
                                      ))}
                                    </Field>
                                  ) : null}
                                </div>
                              )}
                              {editing ? renderAccountScopePicker(
                                editAccountScope,
                                toggleEditAccount,
                                'this agent',
                                { existingScope: seedAccountScopeFromRecord(item) },
                              ) : null}
                              <div className="card-fields">
                                <Field label={lifecycle ? 'Lifecycle' : 'Granted'}>
                                  {lifecycle ? lifecycle.summary : (
                                    <>
                                      {formatDate(item.created_at) || 'unknown'}
                                      {' · expires '}{formatDate(item.expires_at) || 'unknown'}
                                    </>
                                  )}
                                </Field>
                              </div>
                            </div>
                            <div className="account-actions">
                              {editing ? (
                                <>
                                  <button
      className="btn"
      type="button"
      disabled={busy || editSaveProblems(item).length > 0 || Boolean(saveBlockedReason(item))}
      title={saveBlockedReason(item) || editSaveProblems(item)
        .map((problem) => saveProblemText(problem, (resource) => editResourceTitle(item, resource)))
        .join(' ') || undefined}
      onClick={() => saveEdit(item)}
    >
                                    Save
                                  </button>
                                  <button className="btn" type="button" disabled={busy} onClick={clearEditState}>
                                    Cancel
                                  </button>
                                  {renderRevokeControl(item)}
                                </>
                              ) : (
                                <>
                                  <span className="action-row">
                                    {editButton(item)}
                                    <span className="action-slot" aria-hidden="true" />
                                  </span>
                                  {renderRenewControl(item)}
                                  {renderRevokeControl(item)}
                                </>
                              )}
                            </div>
                          </li>
                        );
  };
  // One external client's or issued token's card in the detailed list.
  const renderDetailedOtherCard = (item: DelegatedAccessRecord) => {
                // Every caller here is editable in place: the card is the authority
                // the guard resolves live, so ticking/unticking claims narrows or
                // extends what the caller may do on the credential it already holds —
                // an OAuth-delivered client on its connected bearer, or an issued
                // token held by a script. Saving changes authority, not credential
                // material.
                const editable = (item.source === 'oauth' && Boolean(item.client_id))
                  || item.source === 'manual';
                const editing = editable && editingAccessId === item.access_id;
                const authority = displayedAuthority(item);
                // Only a single-resource OAuth app has a governing client door.
                const clientDoor = clientDoorFor(item);
                const door = clientDoor ? (doorAlias(clientDoor) || '') : '';
                return (
                  <li className="account" key={item.access_id}>
                    <div>
                      <div className="account-title">
                        {cardTitle(item)}
                        {door && !(item.label || '').includes(door)
                          ? <span className="door-suffix">· {door}</span>
                          : null}
                        {cardBadge(item)}
                      </div>
                      {expiryHint(item)}
                      {renderCardComposition(item, { editing })}
                      <div className="card-fields card-identity-fields">
                        <CardRuntimeIdentityFields item={item} {...cardOwnerView(item.grantor_subject, platformUserId)} />
                      </div>
                      <CardDetails
                        facts={cardDetailFacts(item)}
                        ids={[item.source === 'manual'
                          ? { value: item.access_id, kind: 'access' }
                          : { value: item.client_id && item.client_id !== item.label ? item.client_id : '', kind: 'client' }]}
                        doors={Object.keys(authority.resource_grants || {})}
                      />
                      {accessCardFocus?.accessId === item.access_id
                        && (accessCardFocus.accountClaim || accessCardFocus.claims.length) ? (
                        <div className="notice" style={{ marginTop: 10, marginBottom: 10 }}>
                          <strong>Access update required</strong>
                          {accessCardFocus.accountClaim ? (
                            <div>
                              Allow <code>{accessCardFocus.accountClaim}</code>
                              {accessCardFocus.accountId ? <> on <code>{accessCardFocus.accountId}</code></> : null},
                              then save and retry the operation.
                            </div>
                          ) : accessCardFocus.claims.length ? (
                            <div>
                              Review <code>{accessCardFocus.claims.join(', ')}</code>, save, and retry the operation.
                            </div>
                          ) : null}
                        </div>
                      ) : null}
                      <CatalogDriftNotice drift={cardCatalogDrift(item)} />
                      <ControlNarrowingNotice
                        outside={linkedControlCard(item)?.outside_control}
                        refusal={item.agent_sync_refusal}
                      />
                      {isMyCard(item)
                        ? <MyCardGithubSection projectRef={myCardProjectRef(item)} openParams={openParams} />
                        : null}
                      {editing ? (
                        <label className="rename-row">
                          <span className="card-field-label">Name</span>
                          <input
                            type="text"
                            value={editLabel}
                            placeholder={item.label || 'Name this connection'}
                            onChange={(event) => setEditLabel(event.target.value)}
                          />
                        </label>
                      ) : null}
                      {editing ? renderConversationTargetPicker() : null}
                      {editing ? renderProjectAccounts(item) : null}
                      {item.resource_grants && Object.keys(item.resource_grants).length ? (
                        editing ? renderEditResourceSections(item) : null
                      ) : null}
                      {/* Read-only view: labelled rows, values as chips. A grant can
                          carry a long resource URL and dozens of operations, so the
                          card shows structure at a glance and folds the long lists. */}
                      {!editing ? (
                        <div className="card-fields">
                          {Object.keys(authority.resource_grants || {}).length ? (
                            <>
                              <Field label={credentialReach(authority) === 'multi_resource' ? 'Resources' : 'Service'}>
                                {orderedDoors(authority, clientDoor).map((resource, index) => (
                                  <span
                                    className={`door-line${clientDoor ? (resource === clientDoor ? ' door-line--entry' : ' door-line--through') : ''}`}
                                    key={resource}
                                  >
                                    {clientDoor && index === 1 ? (
                                      <span className="door-line__through-label">available through it</span>
                                    ) : null}
                                    <b>{resource === '*' ? 'all resources' : (resourceLabelFor(resource) || doorAlias(resource) || resource)}</b>
                                    {clientDoor && resource === clientDoor
                                      ? <span className="badge badge-door" title="The service endpoint this client connected to">entry service</span>
                                      : null}
                                  </span>
                                ))}
                              </Field>
                              <Field label="Access">
                                <FoldedChipRow
                                  entries={Array.from(new Set(Object.values(authority.resource_grants || {}).flat()))}
                                  expanded="groups"
                                  title={(claim) => grantOptionByName.get(claim)?.label || undefined}
                                />
                              </Field>
                            </>
                          ) : null}
                          <Field label="Operations">
                            {outerOperationRows(authority).length ? (
                              <CountFold entries={outerOperationRows(authority)} noun="operation" />
                            ) : (
                              <small>None selected on these resources.</small>
                            )}
                          </Field>
                          {policiesUnread(item) ? (
                            <Field label="Invocation">{renderPoliciesUnread(item)}</Field>
                          ) : invocationPolicyRows(authority).length ? (
                            <Field label="Invocation">
                              <FoldedChipRow entries={invocationPolicyRows(authority)} />
                            </Field>
                          ) : null}
                          {(() => {
                            const services = namedServiceRows(authority);
                            if (services.length) {
                              return <Field label="Services"><CountFold entries={services} noun="service" /></Field>;
                            }
                            if (!cardOffersNamedServices(authority, resources)) return null;
                            return (
                              <Field label="Services">
                                <small>
                                  None selected — this card may use no named-service operation
                                  through this resource.
                                </small>
                              </Field>
                            );
                          })()}
                          {Object.keys(authority.account_scope || {}).length ? (
                            <Field label="Accounts">
                              {Object.entries(authority.account_scope || {}).map(([provider, accountsMap]) => (
                                <span className="acct-block" key={provider}>
                                  <span className="acct-provider">{providers[provider]?.label || provider}</span>
                                  {Object.entries(accountsMap || {}).map(([accountId, claims]) => (
                                    <span className="acct-line" key={accountId}>
                                      <span className="acct-name" title={accountId}>
                                        {accountId === '*'
                                          ? 'any account'
                                          : (accountLabelById.get(accountId)
                                              || <>account no longer connected <span className="acct-stale">(binding kept)</span></>)}
                                      </span>
                                      <FoldedChipRow entries={(claims || []).includes('*') ? ['all'] : (claims || [])} expanded="groups" />
                                    </span>
                                  ))}
                                </span>
                              ))}
                            </Field>
                          ) : null}
                          <Field label={item.source === 'oauth' ? 'Approved' : 'Created'}>
                            {formatDate(item.created_at) || 'unknown'}
                            {' · expires '}{formatDate(item.expires_at) || 'unknown'}
                            {item.last_four ? (
                              // The credential's last characters: a fingerprint that
                              // identifies WHICH saved token this card is, without
                              // ever redisplaying it. Rendered as a value, not prose.
                              <> · token ends with <code className="claim-chip">{item.last_four}</code></>
                            ) : null}
                            {/* Every reconnect mints a client, so two cards of one
                                program can sit here looking identical. This stamp is
                                the only field that tells them apart: the token
                                endpoint moves it at consent and on each refresh, so
                                the abandoned one stops at its consent date. Stated as
                                the fact, never as a verdict about the client — an
                                idle client with a valid token reads the same. */}
                            {item.source === 'oauth' && item.last_issued_at ? (
                              item.last_issued_at === item.created_at
                                // A renewal is written on the Card once a day, so the first day says nothing yet.
                                ? (Date.now() / 1000 - item.last_issued_at > 24 * 3600 ? <> · not renewed since consent</> : null)
                                : <> · credentials last issued {formatDate(item.last_issued_at)}</>
                            ) : null}
                          </Field>
                        </div>
                      ) : null}
                      {!editing ? <ClientMetadataDetails metadata={item.client_metadata} /> : null}
                      {editing && cardTakesAccountBinding(item)
                        ? renderAccountScopePicker(
                            editAccountScope,
                            toggleEditAccount,
                            callerNoun(item),
                            { existingScope: seedAccountScopeFromRecord(item) },
                          )
                        : null}
                    </div>
                    <div className="account-actions">
                      {editing ? (
                        <>
                          <button
      className="btn"
      type="button"
      disabled={busy || editSaveProblems(item).length > 0 || Boolean(saveBlockedReason(item))}
      title={saveBlockedReason(item) || editSaveProblems(item)
        .map((problem) => saveProblemText(problem, (resource) => editResourceTitle(item, resource)))
        .join(' ') || undefined}
      onClick={() => saveEdit(item)}
    >
                            Save
                          </button>
                          <button className="btn" type="button" disabled={busy} onClick={clearEditState}>
                            Cancel
                          </button>
                          {renderRevokeControl(item)}
                        </>
                      ) : (
                        <>
                          {/* A linked Card opens to read, with every action its
                              kind has (see cardActions.ts). */}
                          {detailedCardOffersEdit(item, viewAccessId) ? (
                            <span className="action-row">
                              {editButton(item)}
                              <span className="action-slot" aria-hidden="true" />
                            </span>
                          ) : null}
                          {renderRenewControl(item)}
                          {renderRevokeControl(item)}
                        </>
                      )}
                    </div>
                  </li>
                );
  };
  const grantedPane = (
    <section className="card">
      {renderRenewDialog()}
      {renderAgentResetDialog()}
      {renderRevokeUnselectedDialog()}
      {renderReturnToDescriptorDialog()}

      {accessCardFocus && accessCardFocusState === 'loading' ? (
        <div className="notice" role="status">Opening the requested Card...</div>
      ) : null}
      {openReadError ? <div className="error" role="alert">{openReadError}</div> : null}
      {accessCardFocus && accessCardFocusState === 'unavailable' ? (
        <div className="error" role="alert">
          <strong>
            {focusTimedOut ? 'Card unavailable.'
              : isProjectHostRestarting(delegatedAccessError) ? 'The project is restarting.'
              : isRequestLimitRefusal(delegatedAccessError) ? 'Too many requests.' : 'Card unavailable.'}
          </strong>{' '}
          {focusTimedOut ? CONTROL_OPEN_TIMEOUT_MESSAGE : unavailableAccessCardMessage(accessCardFocus, delegatedAccessError)}
          {(focusTimedOut || isProjectHostRestarting(delegatedAccessError)) && controlFocus ? (
            <>
              {' '}
              <button type="button" className="btn btn-ghost" onClick={() => setFocusRetry((n) => n + 1)}>Try again</button>
            </>
          ) : null}
        </div>
      ) : null}
      {focusedCard && accessCardFocusState === 'resolved' && cardPermissionUnknown(focusedCard, focusedViewer) ? (
        <div className="notice" role="status">{cardPermissionUnknown(focusedCard, focusedViewer)}</div>
      ) : null}
      {focusedCard && accessCardFocusState === 'resolved' && cardReadOnlyReason(focusedCard, focusedViewer) ? (
        // Said up front: this viewer reads this Card and cannot change it.
        <div className="notice project-person-control-readonly" role="status">
          {cardReadOnlyReason(focusedCard, focusedViewer)}
        </div>
      ) : null}

      {editingRecord ? renderWorkbench(editingRecord) : null}
      {!editingRecord && viewRecord ? (
        // W304 finding 21: the linked Card on its own, read only; its Edit
        // button opens the editor, and Save or Cancel come back here.
        <div className="detailed-group card-link-view" aria-label="Linked card">
          {/* W1150 (the operator, 5 Dec: "it remembers something and there's no any way to get to the list of entities
              on this screen"): the way back to every card comes first, and leaving drops the request the panel was
              opened with, so the next opening shows the list. */}
          <div className="rail-group__head card-link-view__head">
            <button className="btn btn-ghost card-link-back" type="button" disabled={busy} onClick={leaveFocusedCard}
              aria-label={`Back to all cards (${items.length})`}>
              ‹ All cards
            </button>
          </div>
          <ul className="accounts">
            {viewRecord.source === 'agent'
              ? renderDetailedAgentCard(viewRecord)
              : renderDetailedOtherCard(viewRecord)}
          </ul>
        </div>
      ) : null}
      {!editingRecord && !viewRecord && compactList ? renderCompactList() : null}
      {/* The detailed list. While a card is being edited the workbench above
          replaces it, so the inline edit branches below no longer render. */}
      {!editingRecord && !viewRecord && !compactList ? (
        <div>
          {groupCards(
            [...agentEntries.flatMap(([, records]) => records), ...otherItems],
            railGroupBy,
            { stateOf: cardState, doorLabel: cardDoors },
          ).map((group) => (
            <div className="detailed-group" key={group.key}>
              <div className="rail-group__head">
                <strong>{group.label}</strong>
                <span className="account-sub">{group.records.length}</span>
              </div>
              <ul className="accounts">
                {group.records.map((item) => (
                  item.source === 'agent'
                    ? renderDetailedAgentCard(item)
                    : renderDetailedOtherCard(item)
                ))}
              </ul>
            </div>
          ))}
        </div>
      ) : null}

      {!editingRecord && !viewRecord && !compactList && hiddenGrantCount + hiddenAgentCount > 0 ? (
        <button
          type="button"
          className="inline-more"
          onClick={() => setGrantLimit((n) => n + GRANT_PAGE_SIZE)}
        >
          Show more ({hiddenGrantCount + hiddenAgentCount} older)
        </button>
      ) : null}
      {grantNarrowed && items.length > 0 && !matchedGrantCount ? (
        <p className="muted">
          No card matches the current filter.{' '}
          <button
            type="button"
            className="inline-more"
            onClick={() => updateGrantFilter({ ...DEFAULT_GRANT_FILTER })}
          >
            Clear filter
          </button>
        </p>
      ) : null}

      {/* W3046: only a list that was read may say that nothing is granted. */}
      {!items.length && accessCards === 'loaded' ? (
        <p className="muted">
          Nothing granted yet. Access appears here when an agent asks and you
          approve, when you create an automation token, or when you approve an
          external client's OAuth connect.
        </p>
      ) : null}
      {!items.length && accessCards === 'loading' ? (
        <p className="muted" role="status">Reading your access cards…</p>
      ) : null}
      {!items.length && accessCards === 'failed' ? (
        <p className="muted" role="status">
          Your access cards could not be read.{' '}
          <button type="button" className="inline-more" onClick={() => void dispatch(loadDelegatedAccess())}>
            Try again
          </button>
        </p>
      ) : null}
    </section>
  );

  // The minted token is a one-time secret and must be visible REGARDLESS of the
  // create form's open/closed state — folding the form on submit must never hide
  // it. So it renders at the top level (below), not inside `createPane`.
  const issuedResources = issuedAccess
    ? new Set([
        ...Object.keys(issuedAccess.resource_grants || {}),
        ...Object.keys(issuedAccess.resource_operations || {}),
      ])
    : new Set<string>();
  const issuedRemoteMcpEndpoint = Array.from(issuedResources).some(
    (resource) => resource.startsWith('urn:connection-hub:remote-mcp:'),
  )
    ? publicMcpUrl('remote_mcp_proxy')
    : '';
  const issuedTokenPanel = issuedToken ? (
    <section className="card">
      <div className="issued-token">
        <div className="issued-token-head">
          <div>
            <div className="form-title">New automation credential</div>
            <p className="muted">Copy this token now. It will not be shown again.</p>
          </div>
          <button className="btn btn-ghost" type="button" onClick={() => dispatch(clearIssuedDelegatedAccess())}>
            Dismiss
          </button>
        </div>
        {issuedAccess ? (
          <div className="account-sub">
            {issuedAccess.label || issuedAccess.access_id} · expires {formatDate(issuedAccess.expires_at)}
          </div>
        ) : null}
        {issuedRemoteMcpEndpoint ? (
          <div className="card-fields issued-connection-fields">
            <Field label="Streamable HTTP endpoint">
              <DoorRef value={issuedRemoteMcpEndpoint} />
            </Field>
            <Field label="Header"><code>Authorization</code></Field>
          </div>
        ) : null}
        <textarea className="token-output" readOnly value={issuedHeader || `Bearer ${issuedToken}`} />
      </div>
    </section>
  ) : null;

  // Project Board's walk (6 Dec 2026, "very clear, no technical skill"): a machine joining the board as the person's
  // own (the machine profile) is one sentence and one button; the Card it saves is exactly the composer's, which stays
  // under Details for whoever wants to see or narrow it.
  // claude-e-main's review: decided from what the draft asks for and what is about to be saved (never the client's own
  // metadata claim); a changed selection falls back to the full composer.
  const machineJoin = oauthDraft ? machineJoinName(oauthDraft, resourceGrants, resourceOperations) : null;
  // An agent the person started is one question too, while its rights are the requested ones; taking single actions away
  // keeps the page, and its list tells what is left. A changed computer's request keeps the whole editor.
  const agent = oauthDraft && machineJoin === null && !sameSet(oauthDraft.oauth.requested_scopes || [], [MACHINE_PROFILE_SCOPE])
    ? agentJoin(oauthDraft, { grants: resourceGrants, services: namedServiceOperations, accounts: createAccountScope }) : null;
  const agentService = agent ? createResources.find((option) => option.resource === agent.resource) : undefined;
  // A save can add rights by itself: a service reached through another one brings that one's rights along.
  const agentPage = agent && (accessCards !== 'loaded'
    || (agentService && sameSet(Object.keys(effectiveResourceGrants), [agent.resource]))) ? agent : null;
  const projectAccountsChoice = offersProjectAccounts ? (
    <ProjectAccountsSwitch on={newProjectAccounts()} disabled={oauthDecisionBusy} onChange={setCreateProjectAccounts} />
  ) : null;
  // A disabled Approve says what it waits for: the decision in flight, the access-cards list, or the application list
  // it is checked against.
  const approveWaitLine = composeApproveWaitLine({
    deciding: oauthDecisionBusy,
    decisionSeconds,
    accessCards,
    applicationList: createApplicationCatalogUnavailable
      ? (applicationApiCatalog.status === 'error' ? 'failed' : 'loading')
      : 'ready',
    waitSeconds: approveWaitSeconds,
  });
  const approveWaitNote = approveWaitLine ? (
    <p className="muted" role="status" aria-live="polite" data-testid="approve-wait">
      {approveWaitLine}
      {accessCards === 'failed' && !oauthDecisionBusy ? (
        <>
          {' '}
          <button type="button" className="btn btn-ghost" onClick={() => void dispatch(loadDelegatedAccess())}>Try again</button>
        </>
      ) : null}
    </p>
  ) : null;
  const catalogChangedNote = oauthDraft && oauthCatalogChanged ? (
    <p className="note note-warning" role="status" aria-live="polite" data-testid="consent-catalog-changed">
      {CONSENT_CATALOG_CHANGED_NOTICE}
    </p>
  ) : null;
  // On the two short pages these stand with the buttons: whoever presses Approve sees at once what came of it.
  const answerNotes = (
    <>
      {catalogChangedNote}
      {oauthDraftError ? <p className="error" role="alert">{oauthDraftError}</p> : null}
      {approveWaitNote}
    </>
  );
  const deviceNotice = oauthDraft?.device_authorization
    ? <DeviceLoginNotice code={oauthDraft.device_authorization.user_code} /> : null;
  const createPane = (
    <section className={`card${oauthDraft ? ' oauth-card-editor' : ''}`}>
      <form id="oauth-card-form" className="form form-flush" onSubmit={submit}>
        {/* On top: the buttons stay in view below a list that can be long, so a notice beside them could go unseen. */}
        {machineJoin === null && !agentPage ? deviceNotice : null}
        {oauthDraft ? <OAuthCardRequest draft={oauthDraft} /> : null}
        <label className="form-field">
          <span className="form-label">Card name</span>
        <input
          className="input"
          value={label}
          onChange={(event) => setLabel(event.target.value)}
          placeholder="display label"
        />
        </label>
        {resources.length ? (
          <div className="resource-scope">
            <div className="form-title">Services and permissions</div>
            <p className="muted">
              {oauthDraft
                ? oauthDraft.selection_source === 'existing_card'
                  ? 'The current Card is selected below. Change it only where this connection should differ.'
                  : 'The requested authority is selected below. Narrow it before approval where needed.'
                : 'Select the grants inside every surface where this credential can be used.'}
            </p>
            {renderResourceList()}
          </div>
        ) : null}
        {renderAccountScopePicker(
          createAccountScope,
          toggleCreateAccount,
          oauthDraft ? 'this connection' : 'this credential',
        )}
        {agentPage ? null : projectAccountsChoice}
        {!oauthDraft ? (
          <label className="form-field">
            <span className="form-label">Credential lifetime</span>
            <select className="input" value={ttlSeconds} onChange={(event) => setTtlSeconds(Number(event.target.value))}>
              {ttlOptions.map((item) => (
                <option key={item.value} value={item.value}>{item.label}</option>
              ))}
            </select>
          </label>
        ) : null}
        {accessCards !== 'loaded' && machineJoin === null && !agentPage ? approveWaitNote : null}
        {accessCards === 'loaded' && !resources.length ? (
          <p className="muted">No delegable resources are configured.</p>
        ) : null}
        {accessCards === 'loaded' && resources.length && !canSubmit ? (
          <p className="muted">
            {createApplicationRoleMissing
              ? 'Choose the role this Card uses for selected application APIs.'
              : createApplicationRoleUnavailable
                ? 'The selected application role is no longer available. Choose a current role.'
              : createApplicationStaleOverrides.length
                ? `Remove the role override for unselected application operation ${createApplicationStaleOverrides.join(', ')}.`
              : createApplicationCatalogUnavailable
                ? 'Application APIs cannot be verified against the current catalog. Wait for the catalog before saving.'
              : createUnavailableApplicationOperations.length
                ? `Remove application operation ${createUnavailableApplicationOperations.join(', ')} because it is no longer in the current catalog.`
              : selectedResourceEntries.length
              ? `Choose Once or Always for ${createMissingInvocationChoices.map((item) => item.operation).join(', ')}.`
              : 'Select at least one resource grant.'}
          </p>
        ) : null}
        {catalogChangedNote}
        <div className="form-actions form-actions--sticky">
          {/* Beside the buttons, which stay in view: at the end of a long form nobody sees why nothing was saved. */}
          {oauthDraftError ? <p className="error form-actions__error" role="alert">{oauthDraftError}</p> : null}
          <button className="btn" type="submit" disabled={busy || oauthDecisionBusy || !canSubmit}>
            {oauthDraft ? 'Save card and connect' : 'Create automation access'}
          </button>
          <button
            className="btn btn-ghost"
            type="button"
            disabled={oauthDecisionBusy}
            onClick={oauthDraft ? cancelOAuthConsent : () => setCreateOpen(false)}
          >
            {oauthDraft?.device_authorization ? 'Deny' : 'Cancel'}
          </button>
        </div>
      </form>
    </section>
  );

  // The creation surface is summoned, not resident: its trigger sits in the
  // tab's action row and the pane exists only while it is open, so the list
  // spans the full width the rest of the time.
  if (oauthDraftId && oauthDraftLoading) {
    return (
      <section className="card">
        <p className="muted" role="status" aria-live="polite">{consentDraftWaitLine(oauthDraftSeconds)}</p>
      </section>
    );
  }
  if (oauthDraftId && !oauthDraft) {
    return (
      <section className="card">
        <div className="form-title">Connection card unavailable</div>
        <p className="error" role="alert">{oauthDraftError || 'Restart authorization from the client.'}</p>
        <div className="form-actions">
          <button className="btn" type="button" onClick={() => setOAuthDraftAttempt((n) => n + 1)}>Try again</button>
        </div>
      </section>
    );
  }
  if (oauthDraft && machineJoin !== null) {
    return (
      <section className="card oauth-machine-join">
        <p className="oauth-machine-join__sentence">{machineJoin} wants to join the board as your machine.</p>
        {deviceNotice}
        {oauthDraft.grantor.label ? <p className="oauth-machine-join__owner">Owner: {oauthDraft.grantor.label}</p> : null}
        <div className="form-actions form-actions--sticky" ref={answers.row}>
          {answerNotes}
          <button className="btn" type="submit" form="oauth-card-form" disabled={busy || oauthDecisionBusy || !canSubmit}>Approve</button>
          {/* The device asked; not approving it is a refusal the device hears at once (the decision endpoint's deny). */}
          <button className="btn btn-ghost" type="button" disabled={oauthDecisionBusy} onClick={cancelOAuthConsent}>Deny</button>
        </div>
        <details className="oauth-machine-join__details">
          <summary>Details</summary>
          {createPane}
        </details>
      </section>
    );
  }
  if (oauthDraft && agentPage) {
    const service = accessCards === 'loaded' ? agentService : undefined;
    const may = service ? agentMay(effectiveResourceGrants[agentPage.resource] || [], operationsToSave()[agentPage.resource] || [],
      service, (grant) => grantOptionByName.get(grant)) : [];
    return (
      <section className="card oauth-machine-join oauth-agent-join">
        <p className="oauth-machine-join__sentence">
          {agentPage.name} wants to work for you{service?.label ? <> in {service.label}</> : null}.
        </p>
        {deviceNotice}
        <dl className="oauth-card-request__facts">
          {agentPage.machine ? <><dt>Machine</dt><dd>{agentPage.machine}</dd></> : null}
          <RuntimeIdentityFields
            clientMetadata={oauthDraft.client.client_metadata}
            owner={oauthDraft.grantor.label || oauthDraft.grantor.subject}
            ownerTitle={oauthDraft.grantor.subject}
            layout="facts"
          />
        </dl>
        {may.length ? (
          <div className="oauth-agent-join__may" data-testid="agent-may">
            <div className="form-title">What it may do</div>
            <ul>
              {may.map((row) => (
                <li key={row.key}>
                  <details>
                    <summary>{row.label} <span className="muted">{row.actions.length}</span></summary>
                    <p className="muted">{row.actions.join(' \u00b7 ')}</p>
                  </details>
                </li>
              ))}
            </ul>
          </div>
        ) : null}
        {projectAccountsChoice}
        {may.length ? <span ref={answers.end} aria-hidden="true" /> : null}
        <div className="form-actions form-actions--sticky" ref={answers.row}>
          {answerNotes}
          {may.length && !answers.reached ? <p className="oauth-agent-join__more" data-testid="agent-may-more">{agentMayMore(may)}</p> : null}
          <button className="btn" type="submit" form="oauth-card-form" disabled={busy || oauthDecisionBusy || !canSubmit}>Approve</button>
          <button className="btn btn-ghost" type="button" disabled={oauthDecisionBusy} onClick={cancelOAuthConsent}>Deny</button>
        </div>
        <details className="oauth-machine-join__details">
          <summary>Change what it may do</summary>
          {createPane}
        </details>
      </section>
    );
  }
  if (oauthDraft) {
    return (
      <PaneGroup panes={[{
        id: 'oauth-card',
        title: 'Connection card',
        content: createPane,
        lead: true,
      }]} />
    );
  }
  // How often each operation may run is read for the Cards on screen only: the open one, or the detailed list's.
  const shownAccessIds = new Set([
    ...pendingExistingRecords.map((record) => record.access_id),
    ...(editingRecord || viewRecord
      ? [editingRecord, viewRecord].flatMap((record) => (record ? [record.access_id] : []))
      : compactList ? [] : [...agentEntries.flatMap(([, records]) => records), ...otherItems]
        .map((record) => record.access_id)),
  ]);
  const policyIdsDue = policiesToRead(items, shownAccessIds, policyReads).join(',');
  useEffect(() => {
    if (policyIdsDue) void dispatch(readInvocationPolicies(policyIdsDue.split(',')));
  }, [dispatch, policyIdsDue]);

  return (
    <>
      {issuedTokenPanel}
      {/* The action row carries the filter too: it is the one row every state
          of the tab shares, so the search never sits between two groups of
          cards. The settings drop below it across the full tab width. */}
      {items.length > 0 || !createOpen ? (
        <div className="tab-actions grant-filter-row">
          {items.length > 0 ? (
            <GrantFilterControls
              filter={grantFilter}
              onChange={updateGrantFilter}
              matched={matchedGrantCount}
              total={totalGrantCount}
              settingsOpen={grantSettingsOpen}
              onToggleSettings={() => setGrantSettingsOpen((v) => !v)}
              onOpenInfo={() => setGrantInfoOpen(true)}
            />
          ) : null}
          {items.length > 0 ? renderRailGroupBy() : null}
          {items.length > 0 ? (
            <button
              className="btn btn-ghost"
              type="button"
              aria-pressed={compactList}
              title={compactList ? 'Show every card in full' : 'Show every card as one row'}
              onClick={() => setCompactList((v) => !v)}
            >
              {compactList ? 'Detailed view' : 'Compact view'}
            </button>
          ) : null}
          {!createOpen ? (
            <button className="btn" type="button" onClick={() => setCreateOpen(true)}>
              Create automation access
            </button>
          ) : null}
        </div>
      ) : null}
      {items.length > 0 && grantSettingsOpen ? (
        <GrantFilterSettings
          filter={grantFilter}
          onChange={updateGrantFilter}
          metadataKeys={availableClientMetadataKeys}
        />
      ) : null}
      {grantInfoOpen ? <GrantFilterInfo onClose={() => setGrantInfoOpen(false)} /> : null}
      <PaneGroup
        panes={[
          ...(agentCardConsentPane ? [{
            id: 'agent-card-consent',
            title: `Agent Card consent — ${agentCardConsent?.accountClaim || agentCardConsent?.operation || agentCardConsent?.claims.join(', ') || ''}`,
            content: agentCardConsentPane,
            lead: true,
          }] : []),
          ...(pendingGrantPane ? [{
            id: 'pending-grant',
            // The claims ride the pane title so the ask reads from the bar alone.
            title: `Agent access request — ${pendingGrant?.claims.join(', ') || ''}`,
            content: pendingGrantPane,
            // The request is THE pending action: it leads the tab — full-row,
            // generous height, claims and Grant never below the fold — while
            // Granted access stays visible beneath.
            lead: true,
          }] : []),
          // A summoned creation surface is the active task: it leads the tab
          // (full row, at the top) while it is open; the list follows.
          ...(createOpen ? [{
            id: 'create', title: 'Create automation access', content: createPane, lead: true,
          }] : []),
          { id: 'granted', title: 'Granted access', content: grantedPane },
        ]}
      />
    </>
  );
}


/** Project Board's machine profile scope (the board's descriptor, work:profile:machine). Its operations are the board's
 *  to define; the Hub resolves them into the draft's own selection, so the widget never keeps a copy of them (a copy
 *  went stale when the board's profile grew, and every real join then showed the full composer). */
export const MACHINE_PROFILE_SCOPE = 'work:profile:machine';
const MACHINE_GRANTS = ['work:relay'];

const sameSet = (left: readonly string[], right: readonly string[]) => {
  const a = [...new Set(left)].sort();
  const b = [...new Set(right)].sort();
  return a.length === b.length && a.every((value, index) => value === b[index]);
};

/** "<label> (<host>)" when this draft is a machine joining as its person's own, or null for anything else. Decided from
 *  the draft the Hub built and the selection about to be saved: it requests exactly the machine profile's scope; the
 *  Hub's own selection for it is one resource holding exactly work:relay and the profile's operations; and the
 *  selection about to be saved is exactly that one, unchanged (a narrowed or widened one gets the full composer). The
 *  client's metadata only names it (its label, and its host so a forwarded link shows a host the person can tell isn't
 *  theirs). */
export function machineJoinName(
  draft: OAuthConsentDraft,
  grants: Record<string, string[]>,
  operations: Record<string, string[]>,
): string | null {
  if (!sameSet(draft.oauth.requested_scopes || [], [MACHINE_PROFILE_SCOPE])) return null;
  const proposedGrants = draft.selection?.resource_grants || {};
  const proposed = Object.keys(proposedGrants).filter((resource) => (proposedGrants[resource] || []).length > 0);
  if (proposed.length !== 1) return null;
  const [resource] = proposed;
  if (!sameSet(proposedGrants[resource] || [], MACHINE_GRANTS)) return null;
  const proposedOperations = draft.selection?.resource_operations?.[resource] || [];
  if (!proposedOperations.length) return null;
  const resources = Object.keys(grants).filter((name) => (grants[name] || []).length > 0);
  if (resources.length !== 1 || resources[0] !== resource) return null;
  if (!sameSet(grants[resource] || [], MACHINE_GRANTS)) return null;
  if (!sameSet(operations[resource] || [], proposedOperations)) return null;
  const metadata = (draft.client.client_metadata || {}) as Record<string, unknown>;
  const label = String(metadata.kdcube_machine_label || '').trim().slice(0, 80) || 'This machine';
  const host = String(metadata.kdcube_machine_id || '').trim().slice(0, 64);
  return host && host !== label ? `${label} (${host})` : label;
}
