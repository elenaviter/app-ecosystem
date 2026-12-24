import { isLinkedControlCard, type LinkedControlOpenTarget } from './projectPersonControl.ts';

export interface AccessCardFocus {
  accessId: string;
  manualOnly: boolean;
  controlOnly: boolean;
  projectRef?: string;
  /** W319 slice 2: the owner shared this agent with the person; no project needed. */
  shared?: boolean;
  targetSubject?: string;
  /** The person's name, as the board shows it, for a Card opened for them. */
  targetLabel?: string;
  invitationRef?: string;
  resource?: string;
  claims: string[];
  outerOperation?: string;
  accountId?: string;
  accountClaim?: string;
}

export function accessCardFocusFromParams(get: (key: string) => string): AccessCardFocus | null {
  const manualAccessId = get('manual_access_id').trim();
  const controlCardId = get('control_card_id').trim();
  const accessId = manualAccessId || controlCardId || get('access_id').trim();
  if (!accessId) return null;
  const resource = get('resource').trim();
  const claims = get('claims').split(',').map((item) => item.trim()).filter(Boolean);
  const accountId = get('account_id').trim();
  const accountClaim = get('account_claim').trim();
  const outerOperation = get('outer_operation').trim();
  const projectRef = get('project_ref').trim();
  const shared = ['1', 'true'].includes(get('shared').trim().toLowerCase());
  const targetSubject = get('target_subject').trim();
  const targetLabel = get('target_label').trim();
  const invitationRef = get('invitation_ref').trim();
  return {
    accessId,
    manualOnly: Boolean(manualAccessId),
    controlOnly: Boolean(controlCardId),
    projectRef: projectRef || undefined,
    shared: shared || undefined,
    targetSubject: targetSubject || undefined,
    targetLabel: targetLabel || undefined,
    invitationRef: invitationRef || undefined,
    resource: resource || undefined,
    claims,
    outerOperation: outerOperation || undefined,
    accountId: accountId || undefined,
    accountClaim: accountClaim || undefined,
  };
}

/** W1150: every address key a Card focus reads; leaving the focused card removes them all. */
export const FOCUS_PARAM_KEYS = [
  'manual_access_id', 'control_card_id', 'access_id', 'resource', 'claims', 'account_id', 'account_claim',
  'outer_operation', 'project_ref', 'shared', 'target_subject', 'target_label', 'invitation_ref',
] as const;

export function accessCardFocusRequest(openParams?: Record<string, string>): AccessCardFocus | null {
  if (openParams) {
    const fromProps = accessCardFocusFromParams((key) => String(openParams[key] ?? ''));
    if (fromProps) return fromProps;
  }
  try {
    const params = new URLSearchParams(window.location.search);
    return accessCardFocusFromParams((key) => params.get(key) ?? '');
  } catch {
    return null;
  }
}

/**
 * Whether a link asks for a change to the Card, so it opens the editor (W304
 * finding 21): an operation to grant on a resource, an account to allow, or
 * claims to review. Any other link opens the Card to read.
 */
export function accessCardFocusRequestsEdit(focus: AccessCardFocus): boolean {
  return Boolean(
    (focus.resource && focus.outerOperation)
      || focus.accountClaim
      || focus.claims.length > 0,
  );
}

export function matchesAccessCardFocus(
  candidate: { access_id: string; source?: string },
  focus: AccessCardFocus,
): boolean {
  return candidate.access_id === focus.accessId
    && (!focus.manualOnly || candidate.source === 'manual')
    && (!focus.controlOnly || candidate.source === 'control');
}

export function findAccessCardFocus<T extends { access_id: string; source?: string }>(
  candidates: readonly T[],
  focus: AccessCardFocus,
): T | undefined {
  return candidates.find((candidate) => matchesAccessCardFocus(candidate, focus));
}

/** A switch from a Card to its linked Control Card: `verified` once the read
 *  answered with exactly the Card the binding names. */
export interface LinkedControlSwitch {
  from: string;
  verified: boolean;
}

/** What a link's focus shows when its Card is no longer among the loaded
 *  Cards. A Card opened through a project (W319) lives only in the one
 *  focused slot, so opening its linked Control Card replaces it there. Once
 *  that switch is verified, it is the person moving on from the Card the link
 *  opened, not the Card becoming invisible: the focus stays resolved
 *  (operator, 2026-10-21: "i should be able to see. i also perfectly should be
 *  able to click on the project card linked"). While the switch is unverified
 *  the focus is still loading, never resolved on a Card that is not there. */
export function unmatchedAccessCardFocusState({
  loading,
  linkedSwitch,
  accessId,
}: {
  loading: boolean;
  linkedSwitch: LinkedControlSwitch | null;
  accessId: string;
}): 'loading' | 'resolved' | 'unavailable' {
  const switching = linkedSwitch?.from === accessId;
  if (loading || (switching && !linkedSwitch?.verified)) return 'loading';
  return switching ? 'resolved' : 'unavailable';
}

/** The outcome of reading a Card's linked Control Card. Only a read that
 *  answered with the Card the binding names switches to it. A refusal, or an
 *  answer naming another Card, opens nothing: the Card that was open before
 *  the read is put back (the read already replaced or cleared the focused
 *  slot) and the existing refusal text is shown. */
export function linkedControlOpenOutcome<T extends { access_id: string }>(
  from: string,
  target: LinkedControlOpenTarget,
  answer: { access?: T | null } | { error: unknown },
): { open: T | null; restore: boolean; message: string; linkedSwitch: LinkedControlSwitch | null } {
  if ('error' in answer) {
    const { error } = answer;
    return {
      open: null,
      restore: true,
      message: error instanceof Error ? error.message : String(error || 'Failed to load the Control Card'),
      linkedSwitch: null,
    };
  }
  if (!answer.access || !isLinkedControlCard(answer.access, target)) {
    return {
      open: null,
      restore: true,
      message: 'The linked Control Card could not be matched to this Card. Nothing was opened.',
      linkedSwitch: null,
    };
  }
  return { open: answer.access, restore: false, message: '', linkedSwitch: { from, verified: true } };
}

const MY_CARD_PREFIX = 'person-my-card-';

/** The platform's request limit, in the words its gateway refuses with:
 *  "Burst limit exceeded (161/160)", "Hourly limit exceeded (601/600)". */
export function isRequestLimitRefusal(reason = ''): boolean {
  return /\b(burst|hourly) limit exceeded\b/i.test(reason);
}

/** W587 follow-up C, the operator (2026-10-06 15:58): "It's clear that uh,
 *  something was restarted." Connection Hub answers project_host_restarting
 *  while the board reloads (an older package names the resolver's
 *  project_membership_provider_not_ready instead). Not a refusal, not a yes. */
export const PROJECT_RESTARTING_MESSAGE = 'The project is restarting; try again in a few seconds.';

export function isProjectHostRestarting(reason = ''): boolean {
  return /\b(project_host_restarting|project_membership_provider_not_ready)\b/.test(reason);
}

/** Why a requested Card did not open, with Connection Hub's own reason when it
 *  gave one (W260: "Open my Control Card" showed only "does not exist"). */
export function unavailableAccessCardMessage(focus: AccessCardFocus, reason = ''): string {
  // W435: a refusal by the request limit says nothing about the Card, either
  // way. It said "does not exist or is not visible" and sent people looking
  // for a missing Card that opened a minute later; it must not say the Card
  // is fine either, because nothing was loaded.
  if (isRequestLimitRefusal(reason)) {
    const hourly = /hourly/i.test(reason);
    return `Card ${focus.accessId} was not loaded: the platform refused the request because this account `
      + `reached its request limit ${hourly ? 'for the hour' : 'for one minute'} (${reason.trim().replace(/\.$/, '')}). `
      + `${hourly ? 'Wait and try again later.' : 'Wait about a minute and try again.'}`;
  }
  if (isProjectHostRestarting(reason)) return `Card ${focus.accessId} was not loaded. ${PROJECT_RESTARTING_MESSAGE}`;
  const base = `Card ${focus.accessId} does not exist or is not visible to this account.`;
  const why = reason.trim() ? ` Connection Hub answered: ${reason.trim().replace(/\.$/, '')}.` : '';
  // A person's own Card (My Card) is not a Control Card: a link that asks for
  // it as one can never open it.
  const hint = focus.controlOnly && focus.accessId.startsWith(MY_CARD_PREFIX)
    ? ' This is a person\'s own Card (My Card), not a Control Card; it opens with access_id, not control_card_id.'
    : '';
  return `${base}${why}${hint}`;
}

/** The notice on a project-held person Control Card this viewer only reads (W260). */
export function projectPersonControlNotice(
  viewer: { can_edit?: boolean | null } | undefined,
): string {
  return viewer?.can_edit
    ? ''
    : 'A project admin decides this Control Card. You can read it here; your own Card (My Card) is what you change.';
}

/** W587: the newest copy of one Card the panel holds. The owner list is read
 *  once when the panel opens and the focused Card on demand, so either can be
 *  older than the other (another admin may have saved in between). The higher
 *  card_revision wins; on a tie the focused read, which is the later one. */
export function freshestCard<T extends { access_id: string; card_revision?: number }>(
  items: readonly T[],
  focused: T | null | undefined,
  accessId: string | null | undefined,
): T | undefined {
  if (!accessId) return undefined;
  const listed = items.find((item) => item.access_id === accessId);
  const read = focused?.access_id === accessId ? focused : undefined;
  if (!listed) return read;
  if (!read) return listed;
  return (listed.card_revision ?? 0) > (read.card_revision ?? 0) ? listed : read;
}

/** W587: one string per Control focus, so a read answers exactly the focus it was asked for. */
export function controlFocusKey(focus: {
  accessId: string; projectRef?: string; targetSubject?: string; invitationRef?: string;
}): string {
  return [focus.accessId, focus.projectRef || '', focus.targetSubject || '', focus.invitationRef || ''].join('\n');
}

/** W587, the operator's rule (2026-10-06 13:43): "if the version on the server
 *  changed since the fetched one ... then the browser changes cannot be saved
 *  and the user must refresh the opened card". An edit is stale once the Card
 *  it started from (``pinned``) is behind the server, or the server refused a
 *  save with 409; only reloading the Card into the editor clears it. */
export function staleEdit(pinned: number | null, current: number | undefined, refused: boolean): boolean {
  return refused || (pinned !== null && (current ?? 0) > pinned);
}
