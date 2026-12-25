import { createAsyncThunk, createSlice, type PayloadAction } from '@reduxjs/toolkit';
import { getOp, postOp, postReadOp } from '../../api/client';
import { isPolicyPending } from './focusedGrantRecovery';
import { outsideControlText } from './agentCardConsent';
import { agentGrantWirePayload, type GrantAgentAccessArgs } from './agentGrantPayload';
import { isStaleEditRefusal, withNewerCard } from './cardFreshness';
import { CONTROL_CHANGED_MESSAGE, isControlRevisionConflict, saveRetryingControlChange } from './controlChangedSave';
import {
  applyDelegatedAccessRevokeResult,
  delegatedAccessRevokePayload,
  revokeRightsChangedResult,
  revokeTargetAfterReread,
} from './delegatedAccessRevoke';
import {
  controlCardGetRequest,
  type ProjectControlCoordinates,
} from './projectPersonControl';
import {
  projectAgentCardGetRequest,
  projectAgentCardRecord,
  type ProjectAgentCardTarget,
} from './projectAgentCard';
import {
  projectControlCardRecord,
  type ProjectControlCardTarget,
} from './projectControlCard';
import type {
  DelegatedAccessCreateResult,
  DelegatedAccessGrantOption,
  DelegatedAccessListResult,
  DelegatedAccessRecord,
  DelegatedAccessRenewResult,
  DelegatedAccessResourceOperations,
  DelegatedAccessResourceOption,
  DelegatedAccessRevokeResult,
  DelegatedAccessStoredNamedServices,
  DelegatedInvocationPoliciesReadResult,
  DelegatedInvocationPolicy,
  DelegatedInvocationPolicyResult,
  ControlCardGetResult,
  ProjectAgentCardGetResult,
  ProjectPersonControlViewer,
} from '../../api/types';
import { withInvocationPolicy } from './invocationChoice';
import { applyReadIfReading, withKnownPolicies, withReadPolicies, type PolicyReadState } from './invocationPolicyReads';

export interface DelegatedAccessState {
  platformUserId: string;
  projectAccounts: boolean;
  projectAccountsTakenOut: boolean;
  items: DelegatedAccessRecord[];
  /** One credentialless Card opened by an exact deep link. It is deliberately
   *  separate from `items`, because that normal caller-card list does not
   *  centrally enumerate Control Cards yet. */
  focusedCard?: DelegatedAccessRecord;
  /** W260: the viewer's rights on a focused project-held person Control Card. */
  focusedViewer?: ProjectPersonControlViewer;
  grantOptions: DelegatedAccessGrantOption[];
  resources: DelegatedAccessResourceOption[];
  issuedToken: string;
  issuedHeader: string;
  issuedAccess?: DelegatedAccessRecord;
  loading: boolean;
  /** True once the access-cards list has answered: the service catalog (`resources`, `grantOptions`) comes with it,
   *  and a Card built before it would miss the route grants of a door, keep operations the application manages and
   *  name services one by one. A failed load leaves it false. */
  catalogLoaded: boolean;
  loadRequestId: string;
  busy: boolean;
  /** W587: Control reads in flight; busy clears when the last one settles. */
  controlReads: number;
  /** The current Control reads (thunk request ids). A read retired by an explicit retry or by leaving the
   *  Card is dropped from here: its late answer or refusal applies nothing and no longer holds busy. */
  controlReadIds: string[];
  /** Reads of the shown Cards' invocation policies, by access id; no entry once read (`invocationPolicyReads.ts`). */
  policyReads: Record<string, PolicyReadState>;
  /** Which read each `reading` Card waits for (the thunk request id). A save or a newer read replaces it, so a stale
   *  answer in flight is ignored. No entry once the Card is read, due, or failed. */
  policyReadReq: Record<string, string>;
  error: string;
}

const initialState: DelegatedAccessState = {
  platformUserId: '',
  projectAccounts: false,
  projectAccountsTakenOut: false,
  items: [],
  focusedCard: undefined,
  grantOptions: [],
  resources: [],
  issuedToken: '',
  issuedHeader: '',
  loading: true,
  catalogLoaded: false,
  loadRequestId: '',
  busy: false,
  controlReads: 0,
  controlReadIds: [],
  policyReads: {},
  policyReadReq: {},
  error: '',
};

/** A save touched this Card while its policies were being read: read once more, and drop the read in flight so its
 *  stale answer wins nothing. */
function rereadAfterSave(state: DelegatedAccessState, accessId: string): void {
  if (state.policyReads[accessId] === 'reading') {
    state.policyReads[accessId] = 'due';
    delete state.policyReadReq[accessId];
  }
}

function message(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}

function resultError(result: { error?: string; message?: string } | null | undefined, fallback: string): string {
  return result?.message || result?.error || fallback;
}

export const loadDelegatedAccess = createAsyncThunk<DelegatedAccessListResult, void, { rejectValue: string }>(
  'delegatedAccess/load',
  async (_arg, { rejectWithValue }) => {
    try {
      const res = await getOp<DelegatedAccessListResult>('delegated_access_list', { invocation_policies: 'omit' });
      if (res?.ok === false) return rejectWithValue(resultError(res, 'Failed to load delegated access'));
      return res || {};
    } catch (e) {
      return rejectWithValue(message(e));
    }
  },
);

export const readInvocationPolicies = createAsyncThunk<
  Record<string, DelegatedInvocationPolicy[]>,
  string[],
  { rejectValue: string }
>(
  'delegatedAccess/readInvocationPolicies',
  async (accessIds, { rejectWithValue }) => {
    try {
      const res = await postReadOp<DelegatedInvocationPoliciesReadResult>(
        'delegated_invocation_policies_read', { access_ids: accessIds },
      );
      if (!res?.ok || !res.invocation_policies) {
        return rejectWithValue(resultError(res, 'Failed to read invocation policies'));
      }
      return res.invocation_policies;
    } catch (e) {
      return rejectWithValue(message(e));
    }
  },
);

export const loadControlCard = createAsyncThunk<
  ControlCardGetResult,
  { controlId: string; projectRef?: string; targetSubject?: string; invitationRef?: string; holderSubject?: string },
  { rejectValue: string }
>(
  'delegatedAccess/loadControlCard',
  async ({ controlId, projectRef, targetSubject, invitationRef, holderSubject }, { rejectWithValue }) => {
    try {
      const request = controlCardGetRequest({
        controlId,
        projectRef,
        targetSubject,
        invitationRef,
        holderSubject,
      });
      const res = await postOp<ControlCardGetResult>(
        request.operation,
        request.data,
      );
      if (res?.ok === false) return rejectWithValue(resultError(res, 'Failed to load the Control Card'));
      if (!res?.access) return rejectWithValue('Connection Hub returned no editable Card');
      if (res.access.state && res.access.state !== 'active') {
        return rejectWithValue('This Control Card is revoked. Linked callers remain closed until the application links an active Card.');
      }
      return request.operation === 'project_control_card_get'
        ? { ...res, access: projectControlCardRecord(res.access) }
        : res;
    } catch (e) {
      return rejectWithValue(message(e));
    }
  },
);

/** W319: another person's agent Card, opened through a project the agent attends. */
export const loadProjectAgentCard = createAsyncThunk<
  DelegatedAccessRecord,
  ProjectAgentCardTarget,
  { rejectValue: string }
>(
  'delegatedAccess/loadProjectAgentCard',
  async (target, { rejectWithValue }) => {
    try {
      const request = projectAgentCardGetRequest(target);
      const res = await postOp<ProjectAgentCardGetResult>(request.operation, request.data);
      if (res?.ok === false) return rejectWithValue(resultError(res, 'This Card could not be opened through the project'));
      const record = projectAgentCardRecord(res);
      if (!record) return rejectWithValue('Connection Hub returned no Card');
      return record;
    } catch (e) {
      return rejectWithValue(message(e));
    }
  },
);

export interface CreateDelegatedAccessArgs {
  label: string;
  resourceGrants: Record<string, string[]>;
  resourceOperations: DelegatedAccessResourceOperations;
  invocationModes: Record<string, Record<string, 'always' | 'once'>>;
  operations?: string[];
  /** `"*"` when every operation the current catalog offers for the selected
   *  resources is ticked, an exact map otherwise, {} for nothing. */
  namedServiceOperations: DelegatedAccessStoredNamedServices;
  /** Per-account binding {provider:{account_id:[claims]}}. Undefined preserves
   *  an existing binding; {} explicitly restricts the caller to no accounts. */
  accountScope?: Record<string, Record<string, string[]>>;
  properties?: Record<string, unknown>;
  ttlSeconds?: number;
}

export const createDelegatedAccess = createAsyncThunk<
  DelegatedAccessCreateResult,
  CreateDelegatedAccessArgs,
  { rejectValue: string }
>(
  'delegatedAccess/create',
  async ({ label, resourceGrants, resourceOperations, invocationModes, operations, namedServiceOperations, accountScope, properties, ttlSeconds }, { rejectWithValue }) => {
    try {
      const res = await postOp<DelegatedAccessCreateResult>('delegated_access_create', {
        label,
        resource_grants: resourceGrants || {},
        resource_operations: resourceOperations || {},
        invocation_policies: invocationModes || {},
        ...(operations !== undefined ? { operations } : {}),
        named_service_operations: namedServiceOperations || {},
        ...(accountScope !== undefined
          ? { account_scope: accountScope }
          : {}),
        ...(properties !== undefined ? { properties } : {}),
        ttl_seconds: ttlSeconds || undefined,
      });
      if (res?.ok === false) return rejectWithValue(resultError(res, 'Failed to create delegated access'));
      return res || {};
    } catch (e) {
      return rejectWithValue(message(e));
    }
  },
);

/** The focused-grant arguments; the wire shape lives in agentGrantPayload.ts. */
export type { GrantAgentAccessArgs };

/** Grant a hosted agent (a "Delegated By KDCube" entity) access to a resource —
 *  the consent action behind a pending agent MCP demand. Keyed to the agent's
 *  deterministic client_id, so it dedupes and appears in this list like any
 *  delegated grant. */
export const grantAgentAccess = createAsyncThunk<
  DelegatedAccessCreateResult,
  GrantAgentAccessArgs,
  { rejectValue: string }
>(
  'delegatedAccess/grantAgent',
  async (args, { rejectWithValue }) => {
    try {
      const res = await postOp<DelegatedAccessCreateResult>('delegated_agent_grant_create', agentGrantWirePayload(args));
      // W727: the Card committed but its invocation policy did not. The answer (its Card, the outcome) is
      // kept, so the caller can pin the revision and retry exactly this grant; isPolicyPending tells it apart.
      if (isPolicyPending(res)) return res;
      if (res?.ok === false) return rejectWithValue(resultError(res, 'Failed to grant agent access'));
      return res || {};
    } catch (e) {
      return rejectWithValue(message(e));
    }
  },
);

export interface UpdateDelegatedAccessArgs {
  accessId: string;
  /** An Agent Card's Save keeps what was granted, so older conversations keep
   *  their choices; this also withdraws every permission not ticked, from
   *  every conversation at once. */
  revokeUnselected?: boolean;
  /** The application holding a shared descriptor Control being saved. */
  holderSubject?: string;
  label: string;
  resourceGrants: Record<string, string[]>;
  resourceOperations: DelegatedAccessResourceOperations;
  operations?: string[];
  /** Namespace narrowing {resource:{namespace:[operation]}}, or `"*"` when the
   *  operator ticked every operation the current catalog offers. Undefined
   *  preserves the record's; {} narrows every resource to nothing. */
  namedServiceOperations?: DelegatedAccessStoredNamedServices;
  /** Per-account binding {provider:{account_id:[claims]}}. Undefined preserves
   *  an existing binding; {} explicitly restricts the caller to no accounts. */
  accountScope?: Record<string, Record<string, string[]>>;
  /** What the editor loaded. The server refuses the save with 409 when either
   *  moved, so choices made against an obsolete view cannot acknowledge a
   *  newer catalog. */
  expectedCardRevision?: number;
  expectedCatalogVersion?: string;
  /** Per resource, the selected operations whose CHANGED descriptor the
   *  grantor reviewed and accepts with this save. Others stay as they were:
   *  suspended on a remote MCP connector, in effect for review on a catalog row. */
  acceptedOperations?: Record<string, string[]>;
  /** Credentialless Cards use these ordinary Card fields. They are omitted
   *  for credential-bearing Cards, preserving their current values. */
  compositionMode?: 'and' | 'or';
  properties?: Record<string, unknown>;
  projectPersonControl?: ProjectControlCoordinates;
  /** W319: save another person's agent Card through the project path. */
  projectAgentCard?: ProjectAgentCardTarget;
  /** W260: a project's Control Card opened through its project saves there too. */
  projectControlCard?: ProjectControlCardTarget;
  /** W755: the Once/Every-time policy for each operation this Save adds, {resource: {operation: mode}}. The
   *  Save sends the whole Card once; the server finds what was added and applies these with it. */
  invocationModes?: Record<string, Record<string, 'always' | 'once'>>;
  /** Held choices outside the agent's Control the owner removes from the Card,
   *  {resource: {namespace: [operation]}}. Every other held outside choice stays. */
  removedOutsideControl?: Record<string, Record<string, string[]>>;
}

/** Edit a manual automation IN PLACE — the card keeps its access_id/client_id,
 *  so the token the operator already copied stays valid; only the granted scope
 *  (and label) changes. The guard resolves the card live, so the new scope
 *  applies on the bearer's next call. No token is re-issued. */
export const updateDelegatedAccess = createAsyncThunk<
  DelegatedAccessCreateResult,
  UpdateDelegatedAccessArgs,
  { rejectValue: string }
>(
  'delegatedAccess/update',
  async (
    {
      accessId,
      label,
      resourceGrants,
      resourceOperations,
      operations,
      namedServiceOperations,
      accountScope,
      expectedCardRevision,
      expectedCatalogVersion,
      acceptedOperations,
      compositionMode,
      properties,
      projectPersonControl,
      projectAgentCard,
      projectControlCard,
      invocationModes,
      removedOutsideControl,
      holderSubject,
      revokeUnselected,
    },
    { rejectWithValue },
  ) => {
    try {
      const res = await saveRetryingControlChange(() => postOp<DelegatedAccessCreateResult>(
        projectPersonControl
          ? 'project_person_control_update'
          : projectAgentCard
            ? 'project_agent_card_update'
            : projectControlCard
              ? 'project_control_card_update'
              : 'delegated_access_update',
        {
          ...(projectAgentCard
            ? { access_id: projectAgentCard.accessId, project_ref: projectAgentCard.projectRef }
            : {}),
          ...(!projectAgentCard && !projectPersonControl && projectControlCard
            ? { control_id: projectControlCard.controlId, project_ref: projectControlCard.projectRef }
            : {}),
          ...(projectAgentCard || (!projectPersonControl && projectControlCard) ? {} : projectPersonControl
            ? projectPersonControl.kind === 'person'
              ? {
                  project_ref: projectPersonControl.projectRef,
                  target_subject: projectPersonControl.targetSubject,
                }
              : {
                  project_ref: projectPersonControl.projectRef,
                  invitation_ref: projectPersonControl.invitationRef,
                  control_id: accessId,
                }
            : { access_id: accessId, ...(holderSubject ? { holder_subject: holderSubject } : {}) }),
          label,
          ...(revokeUnselected ? { revoke: true } : {}),
          resource_grants: resourceGrants || {},
          resource_operations: resourceOperations || {},
          ...(operations !== undefined ? { operations } : {}),
          ...(namedServiceOperations !== undefined
            ? { named_service_operations: namedServiceOperations }
            : {}),
          ...(accountScope !== undefined
            ? { account_scope: accountScope }
            : {}),
          ...(expectedCardRevision !== undefined
            ? { expected_card_revision: expectedCardRevision }
            : {}),
          ...(expectedCatalogVersion
            ? { expected_catalog_version: expectedCatalogVersion }
            : {}),
          ...(acceptedOperations && Object.keys(acceptedOperations).length
            ? { accepted_operations: acceptedOperations }
            : {}),
          ...(compositionMode ? { composition_mode: compositionMode } : {}),
          ...(properties !== undefined ? { properties } : {}),
          ...(invocationModes && Object.keys(invocationModes).length ? { invocation_modes: invocationModes } : {}),
          ...(removedOutsideControl && Object.keys(removedOutsideControl).length
            ? { removed_outside_control: removedOutsideControl }
            : {}),
        },
      ));
      if (isControlRevisionConflict(res)) return rejectWithValue(CONTROL_CHANGED_MESSAGE);
      if (res?.ok === false && res.error === 'card_transactions_direct_write_refused') {
        return rejectWithValue(res.message || 'Coordinated Card changes are unavailable. Your draft and current Card are kept.');
      }
      // A precondition failure is not an error to show and forget: it carries
      // the refreshed card the editor must reload.
      if (res?.ok === false && res?.status === 409) return res;
      if (res?.ok === false && res.error === 'agent_capability_selection_outside_control') {
        // Name what the Control refused instead of the code.
        const named = outsideControlText((res as { details?: unknown }).details, (resource) => resource);
        if (named) return rejectWithValue(`${named} Untick it and save again; your draft is kept.`);
      }
      if (res?.ok === false) return rejectWithValue(resultError(res, 'Failed to update delegated access'));
      return res || {};
    } catch (e) {
      return rejectWithValue(message(e));
    }
  },
);

export interface UpdateAgentCapabilitySelectionArgs {
  accessId: string;
  selectedCapabilities?: Record<string, unknown>;
  resetToControlDefaults?: boolean;
  expectedCardRevision: number;
}

/** Replace the visible Control-bounded selection on one resident Agent Card,
 *  or restore the current Control Card defaults. */
export const updateAgentCapabilitySelection = createAsyncThunk<
  DelegatedAccessCreateResult,
  UpdateAgentCapabilitySelectionArgs,
  { rejectValue: string }
>(
  'delegatedAccess/updateAgentCapabilitySelection',
  async (
    {
      accessId,
      selectedCapabilities,
      resetToControlDefaults,
      expectedCardRevision,
    },
    { rejectWithValue },
  ) => {
    try {
      const res = await postOp<DelegatedAccessCreateResult>('delegated_access_update', {
        access_id: accessId,
        ...(selectedCapabilities !== undefined
          ? { selected_capabilities: selectedCapabilities }
          : {}),
        ...(resetToControlDefaults ? { reset_to_control_defaults: true } : {}),
        expected_card_revision: expectedCardRevision,
      });
      if (res?.ok === false && res?.status === 409) return res;
      if (res?.ok === false) {
        return rejectWithValue(resultError(res, 'Failed to update the Agent Card base'));
      }
      return res || {};
    } catch (e) {
      return rejectWithValue(message(e));
    }
  },
);

/** Hand an administrator-edited descriptor Control back to its
 *  descriptor. The next sync of the agent seeds it from the descriptor. */
export const returnControlToDescriptor = createAsyncThunk<
  DelegatedAccessCreateResult,
  { accessId: string; expectedCardRevision: number; expectedCatalogVersion?: string; holderSubject?: string },
  { rejectValue: string }
>(
  'delegatedAccess/returnControlToDescriptor',
  async ({ accessId, expectedCardRevision, expectedCatalogVersion, holderSubject }, { rejectWithValue }) => {
    try {
      const res = await postOp<DelegatedAccessCreateResult>('delegated_access_update', {
        access_id: accessId,
        ...(holderSubject ? { holder_subject: holderSubject } : {}),
        return_to_descriptor: true,
        expected_card_revision: expectedCardRevision,
        ...(expectedCatalogVersion ? { expected_catalog_version: expectedCatalogVersion } : {}),
      });
      if (res?.ok === false && res?.status === 409) return res;
      if (res?.ok === false) {
        return rejectWithValue(resultError(res, 'The Control was not returned to its descriptor'));
      }
      return res || {};
    } catch (e) {
      return rejectWithValue(message(e));
    }
  },
);

export const PERSON_REMOVAL_GUIDANCE =
  'Remove this person in the project, under Team. Their Control Card and access stay as they are until then.';

export const revokeDelegatedAccess = createAsyncThunk<
  DelegatedAccessRevokeResult,
  {
    accessId: string;
    expectedCardRevision?: number;
    projectPersonControl?: ProjectControlCoordinates;
    /** W2212: the Card as the owner saw it, to compare with a fresh read before sending. */
    shown?: DelegatedAccessRecord;
  },
  { rejectValue: string }
>(
  'delegatedAccess/revoke',
  async ({ accessId, expectedCardRevision, projectPersonControl, shown }, { rejectWithValue }) => {
    try {
      // W2212: read the Card again; a refresh of its credential alone must not make
      // the first press fail, and a changed right must be seen before it goes.
      let sendRevision = expectedCardRevision;
      if (!projectPersonControl && shown && expectedCardRevision !== undefined) {
        let listed: DelegatedAccessRecord[] | undefined;
        try {
          const read = await getOp<DelegatedAccessListResult>('delegated_access_list', { invocation_policies: 'omit' });
          listed = read?.ok === false ? undefined : read?.items;
        } catch {
          listed = undefined;
        }
        const target = revokeTargetAfterReread(shown, listed);
        if (target.kind === 'changed') return revokeRightsChangedResult(target.fields, target.current);
        sendRevision = target.cardRevision;
      }
      const res = await postOp<DelegatedAccessRevokeResult>(
        projectPersonControl ? 'project_person_control_revoke' : 'delegated_access_revoke',
        projectPersonControl
          ? projectPersonControl.kind === 'person'
            ? {
                project_ref: projectPersonControl.projectRef,
                target_subject: projectPersonControl.targetSubject,
              }
            : {
                project_ref: projectPersonControl.projectRef,
                invitation_ref: projectPersonControl.invitationRef,
                control_id: accessId,
              }
          : delegatedAccessRevokePayload(accessId, sendRevision),
      );
      if (res?.ok === false && res.error === 'card_transactions_direct_write_refused') {
        // W502: a person leaves a project only through the project's own removal, which
        // ends their Control and My Card together; this panel cannot do it alone.
        if (projectPersonControl?.kind === 'person') return rejectWithValue(PERSON_REMOVAL_GUIDANCE);
        return rejectWithValue(res.message || 'Coordinated Card changes are unavailable. Your current Card and access are kept.');
      }
      // A conflict carries a refusal, not a removal. Keep its shape for the
      // reducer and let the caller refresh reads without retrying the write.
      if (res?.ok === false && res?.status === 409) return { ...res, sent_card_revision: sendRevision };
      if (res?.ok === false) return rejectWithValue(resultError(res, 'Failed to revoke delegated access'));
      return res || {};
    } catch (e) {
      return rejectWithValue(message(e));
    }
  },
);

/** A fresh token on an existing manual card, every grant kept. The server
 *  answers like creation, so the same one-time token banner shows it. */
export type DelegatedAccessRenewMode = 'prolong' | 'reissue';

export const renewDelegatedAccess = createAsyncThunk<
  DelegatedAccessRenewResult,
  { accessId: string; mode: DelegatedAccessRenewMode },
  { rejectValue: string }
>(
  'delegatedAccess/renew',
  async ({ accessId, mode }, { rejectWithValue }) => {
    try {
      const res = await postOp<DelegatedAccessRenewResult>('delegated_access_renew', { access_id: accessId, mode });
      if (res?.ok === false) return rejectWithValue(resultError(res, 'Failed to renew delegated access'));
      return res || {};
    } catch (e) {
      return rejectWithValue(message(e));
    }
  },
);

export interface SetDelegatedInvocationPolicyArgs {
  accessId: string;
  resource: string;
  operation: string;
  mode: 'always' | 'once';
  expectedRevision: number;
}

export const setDelegatedInvocationPolicy = createAsyncThunk<
  DelegatedInvocationPolicyResult,
  SetDelegatedInvocationPolicyArgs,
  { rejectValue: string }
>(
  'delegatedAccess/setInvocationPolicy',
  async (
    { accessId, resource, operation, mode, expectedRevision },
    { rejectWithValue },
  ) => {
    try {
      const res = await postOp<DelegatedInvocationPolicyResult>(
        'delegated_invocation_policy_set',
        {
          access_id: accessId,
          resource,
          operation,
          mode,
          expected_revision: expectedRevision,
        },
      );
      if (res?.ok === false) {
        return rejectWithValue(resultError(res, 'Failed to update invocation policy'));
      }
      return res || {};
    } catch (e) {
      return rejectWithValue(message(e));
    }
  },
);

const delegatedAccessSlice = createSlice({
  name: 'delegatedAccess',
  initialState,
  reducers: {
    /** An explicit retry, or leaving the Card, retires every outstanding Control read: they stop holding busy,
     *  and their late answers or refusals apply nothing (2026-10-09 CodeApp return on #717). */
    retireControlReads(state) {
      if (!state.controlReadIds.length) return;
      state.controlReadIds = [];
      state.controlReads = 0;
      state.busy = false;
    },
    /** The person asks again for policies that could not be read. */
    retryPolicyReads(state) {
      Object.keys(state.policyReads).forEach((accessId) => {
        if (state.policyReads[accessId] === 'failed') state.policyReads[accessId] = 'due';
      });
    },
    clearDelegatedAccessError(state) {
      state.error = '';
    },
    /** A linked Control Card read that was refused, or answered with another Card, puts back the Card that
     *  was open before it: a Card opened through a project lives only in this slot (#871 review). */
    restoreFocusedCard(
      state,
      action: PayloadAction<{ card?: DelegatedAccessRecord; viewer?: ProjectPersonControlViewer }>,
    ) {
      state.focusedCard = action.payload.card;
      state.focusedViewer = action.payload.viewer;
    },
    clearIssuedDelegatedAccess(state) {
      state.issuedToken = '';
      state.issuedHeader = '';
      state.issuedAccess = undefined;
    },
  },
  extraReducers: (builder) => {
    builder
      .addCase(loadDelegatedAccess.pending, (state, action) => {
        state.loadRequestId = action.meta.requestId;
        if (!state.items.length) state.loading = true;
      })
      .addCase(loadDelegatedAccess.fulfilled, (state, action) => {
        if (state.loadRequestId !== action.meta.requestId) return;
        state.loadRequestId = '';
        state.loading = false;
        state.catalogLoaded = true;
        state.platformUserId = action.payload.platform_user_id || '';
        state.projectAccounts = action.payload.project_accounts === true;
        state.projectAccountsTakenOut = action.payload.project_accounts_taken_out === true;
        const listed = withKnownPolicies(state.items, action.payload.items || []);
        state.items = listed.items;
        state.policyReads = listed.reads;
        // The list replaces which Cards are due; the reads they awaited are gone too, so no answer in flight is taken.
        state.policyReadReq = {};
        state.grantOptions = action.payload.grant_options || [];
        state.resources = action.payload.resources || [];
      })
      .addCase(loadDelegatedAccess.rejected, (state, action) => {
        if (state.loadRequestId !== action.meta.requestId) return;
        state.loadRequestId = '';
        state.loading = false;
        state.error = action.payload ?? 'Failed to load delegated access';
      })
      .addCase(readInvocationPolicies.pending, (state, action) => {
        action.meta.arg.forEach((accessId) => {
          state.policyReads[accessId] = 'reading';
          state.policyReadReq[accessId] = action.meta.requestId;
        });
      })
      .addCase(readInvocationPolicies.fulfilled, (state, action) => {
        const rid = action.meta.requestId;
        state.items = state.items.map((item) =>
          applyReadIfReading(item, action.payload, state.policyReadReq[item.access_id], rid));
        // The same Card opened by its own read shows what was read too, unless a save or newer read has superseded it.
        if (
          state.focusedCard
          && !state.focusedCard.invocation_policies
          && state.policyReadReq[state.focusedCard.access_id] === rid
        ) {
          state.focusedCard = withReadPolicies(state.focusedCard, action.payload);
        }
        // Only the Card still waiting for this exact read is resolved; one superseded by a save or a newer read is left
        // as it was (due, and read again).
        action.meta.arg.forEach((accessId) => {
          if (state.policyReadReq[accessId] !== rid) return;
          delete state.policyReadReq[accessId];
          if (!action.payload[accessId]) state.policyReads[accessId] = 'failed';
          else delete state.policyReads[accessId];
        });
      })
      .addCase(readInvocationPolicies.rejected, (state, action) => {
        const rid = action.meta.requestId;
        action.meta.arg.forEach((accessId) => {
          if (state.policyReadReq[accessId] !== rid) return;
          delete state.policyReadReq[accessId];
          state.policyReads[accessId] = 'failed';
        });
      })
      .addCase(loadProjectAgentCard.fulfilled, (state, action) => {
        state.focusedCard = action.payload;
        // W587: a newer read also replaces the list row, so no row shows an older copy.
        state.items = withNewerCard(state.items, action.payload);
      })
      .addCase(loadProjectAgentCard.rejected, (state, action) => {
        state.focusedCard = undefined;
        state.error = action.payload || 'This Card could not be opened through the project';
      })
      .addCase(loadControlCard.pending, (state, action) => {
        state.controlReadIds.push(action.meta.requestId);
        state.controlReads = state.controlReadIds.length;
        state.busy = true;
        state.error = '';
      })
      .addCase(loadControlCard.fulfilled, (state, action) => {
        // A retired read (superseded by a retry, or its Card left) applies nothing when it answers late.
        if (!state.controlReadIds.includes(action.meta.requestId)) return;
        state.controlReadIds = state.controlReadIds.filter((id) => id !== action.meta.requestId);
        state.controlReads = state.controlReadIds.length;
        if (state.controlReads === 0) state.busy = false;
        state.focusedCard = action.payload.access;
        state.focusedViewer = action.payload.viewer;
        // W587: a newer read also replaces the list row, so no row shows an older copy.
        state.items = withNewerCard(state.items, action.payload.access);
      })
      .addCase(loadControlCard.rejected, (state, action) => {
        if (!state.controlReadIds.includes(action.meta.requestId)) return;
        state.controlReadIds = state.controlReadIds.filter((id) => id !== action.meta.requestId);
        state.controlReads = state.controlReadIds.length;
        if (state.controlReads === 0) state.busy = false;
        state.focusedCard = undefined;
        state.focusedViewer = undefined;
        state.error = action.payload ?? 'Failed to load the Control Card';
      });

    builder
      .addCase(createDelegatedAccess.pending, (state) => {
        state.busy = true;
        state.error = '';
        state.issuedToken = '';
        state.issuedHeader = '';
        state.issuedAccess = undefined;
      })
      .addCase(createDelegatedAccess.fulfilled, (state, action: PayloadAction<DelegatedAccessCreateResult>) => {
        state.busy = false;
        state.issuedToken = action.payload.access_token || '';
        state.issuedHeader = action.payload.authorization_header || '';
        state.issuedAccess = action.payload.access;
        if (action.payload.access) {
          state.items = [action.payload.access, ...state.items.filter((item) => item.access_id !== action.payload.access?.access_id)];
        }
      })
      .addCase(createDelegatedAccess.rejected, (state, action) => {
        state.busy = false;
        state.error = action.payload ?? 'Failed to create delegated access';
      })
      .addCase(grantAgentAccess.pending, (state) => {
        state.busy = true;
        state.error = '';
      })
      .addCase(grantAgentAccess.fulfilled, (state, action: PayloadAction<DelegatedAccessCreateResult>) => {
        state.busy = false;
        if (action.payload.access) {
          state.items = [action.payload.access, ...state.items.filter((item) => item.access_id !== action.payload.access?.access_id)];
        }
      })
      .addCase(grantAgentAccess.rejected, (state, action) => {
        state.busy = false;
        state.error = action.payload ?? 'Failed to grant agent access';
      })
      .addCase(updateDelegatedAccess.pending, (state) => {
        state.busy = true;
        state.error = '';
      })
      .addCase(updateDelegatedAccess.fulfilled, (state, action) => {
        state.busy = false;
        const accessId = action.meta.arg.accessId;
        if (action.payload.revoked) {
          state.items = state.items.filter((item) => item.access_id !== accessId);
          if (state.issuedAccess?.access_id === accessId) {
            state.issuedToken = '';
            state.issuedHeader = '';
            state.issuedAccess = undefined;
          }
          state.error =
            action.payload.message ||
            'Every selection on this card was withdrawn from the service catalog, so it was revoked.';
          return;
        }
        if (action.payload.status === 409) {
          // The card the server returned is the current one; the editor reopens
          // on it instead of retrying against the view it had. Any other 409
          // names its own reason (live 10 Oct 22:49Z: a managed refusal read as
          // "changed" and hid which check refused).
          state.error = isStaleEditRefusal(action.payload)
            ? 'This access changed while you were editing it. The latest version is shown; review and save again.'
            : action.payload.message || `Save was not applied: ${action.payload.error || 'request refused'}`;
        }
        if (action.payload.access) {
          const updated = action.payload.access;
          state.items = state.items.map((item) => (item.access_id === updated.access_id ? updated : item));
          if (state.focusedCard?.access_id === updated.access_id) {
            state.focusedCard = updated;
          }
          if (state.issuedAccess?.access_id === updated.access_id) {
            state.issuedAccess = updated;
          }
          rereadAfterSave(state, updated.access_id);
        }
      })
      .addCase(updateDelegatedAccess.rejected, (state, action) => {
        state.busy = false;
        state.error = action.payload ?? 'Failed to update delegated access';
      })
      .addCase(updateAgentCapabilitySelection.pending, (state) => {
        state.busy = true;
        state.error = '';
      })
      .addCase(updateAgentCapabilitySelection.fulfilled, (state, action) => {
        state.busy = false;
        const updated = action.payload.access;
        if (action.payload.status === 409) {
          state.error = 'This Agent Card changed while you were editing it. Review the current base and save again.';
        }
        if (updated) {
          state.items = state.items.map((item) => (
            item.access_id === updated.access_id ? updated : item
          ));
          if (state.focusedCard?.access_id === updated.access_id) {
            state.focusedCard = updated;
          }
          rereadAfterSave(state, updated.access_id);
        }
      })
      .addCase(updateAgentCapabilitySelection.rejected, (state, action) => {
        state.busy = false;
        state.error = action.payload ?? 'Failed to update the Agent Card base';
      })
      .addCase(renewDelegatedAccess.pending, (state) => {
        state.busy = true;
        state.error = '';
        state.issuedToken = '';
        state.issuedHeader = '';
        state.issuedAccess = undefined;
      })
      .addCase(renewDelegatedAccess.fulfilled, (state, action: PayloadAction<DelegatedAccessRenewResult>) => {
        state.busy = false;
        state.issuedToken = action.payload.access_token || '';
        state.issuedHeader = action.payload.authorization_header || '';
        state.issuedAccess = action.payload.access;
        const renewed = action.payload.access;
        if (renewed) {
          state.items = state.items.map((item) => (item.access_id === renewed.access_id ? renewed : item));
        }
      })
      .addCase(renewDelegatedAccess.rejected, (state, action) => {
        state.busy = false;
        state.error = action.payload ?? 'Failed to renew delegated access';
      })
      .addCase(revokeDelegatedAccess.pending, (state) => {
        state.busy = true;
        state.error = '';
      })
      .addCase(revokeDelegatedAccess.fulfilled, (state, action) => {
        applyDelegatedAccessRevokeResult(
          state, action.payload, action.meta.arg.accessId,
          action.meta.arg.expectedCardRevision,
        );
      })
      .addCase(revokeDelegatedAccess.rejected, (state, action) => {
        state.busy = false;
        state.error = action.payload ?? 'Failed to revoke delegated access';
      })
      .addCase(setDelegatedInvocationPolicy.pending, (state) => {
        state.busy = true;
        state.error = '';
      })
      .addCase(setDelegatedInvocationPolicy.fulfilled, (state, action) => {
        state.busy = false;
        const policy = action.payload.policy;
        if (!policy) return;
        const withPolicy = (item: DelegatedAccessRecord): DelegatedAccessRecord => withInvocationPolicy(item, policy);
        state.items = state.items.map(withPolicy);
        // W872: the editor shows the focused read when its card_revision equals the listed one, and a policy
        // write does not move card_revision. Updating only the list left the switch on its old mode until the
        // Card was read again.
        if (state.focusedCard) state.focusedCard = withPolicy(state.focusedCard);
        rereadAfterSave(state, policy.authority.access_id);
      })
      .addCase(setDelegatedInvocationPolicy.rejected, (state, action) => {
        state.busy = false;
        state.error = action.payload ?? 'Failed to update invocation policy';
      });
  },
});

export const {
  clearDelegatedAccessError,
  clearIssuedDelegatedAccess,
  restoreFocusedCard,
  retireControlReads,
  retryPolicyReads,
} = delegatedAccessSlice.actions;
export default delegatedAccessSlice.reducer;
