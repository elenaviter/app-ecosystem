// The final result a consent card shows, one per outcome a person must tell apart: approved, refused, expired, already
// answered, meant for another account, or failed. The server's refusals carry a code and a reason
// (oauth_consent_draft_unavailable with reason missing or not_found, oauth_device_decision_unavailable with reason
// already_decided or an expired state); a bare code is never what a person reads.

export type ConsentOutcomeKind =
  | 'approved' | 'denied' | 'expired' | 'already_answered' | 'other_account' | 'card_changed' | 'failed';

export interface ConsentOutcome {
  kind: ConsentOutcomeKind;
  title: string;
  text: string;
  /** Whether Try again can help (it cannot bring back an expired or answered request). */
  canRetry: boolean;
}

export const APPROVED_OUTCOME: ConsentOutcome = {
  kind: 'approved',
  title: 'Approved',
  text: 'Finishing on the machine',
  canRetry: false,
};

export const DENIED_OUTCOME: ConsentOutcome = {
  kind: 'denied',
  title: 'Refused',
  text: 'The machine is being told',
  canRetry: false,
};

const EXPIRED: ConsentOutcome = {
  kind: 'expired',
  title: 'This request has expired',
  text: 'An approval code lasts a few minutes. Start the join again on the machine; it shows a new code.',
  canRetry: false,
};

const ALREADY_ANSWERED: ConsentOutcome = {
  kind: 'already_answered',
  title: 'This request was already answered',
  text: 'It was approved or refused earlier, here or on another device. The machine shows the result.',
  canRetry: false,
};

const OTHER_ACCOUNT: ConsentOutcome = {
  kind: 'other_account',
  title: 'This request is for another account',
  text: 'Sign in as the account that started the join, or start the join again from this account.',
  canRetry: false,
};

// The server ends the device request on these refusals: it denies the device and consumes the draft before it
// answers 409, so trying again here cannot work; only a new join on the machine can.
const REQUEST_ENDED_CODES = new Set(['device_card_mismatch', 'device_card_revision_conflict', 'card_continuity_required']);

/** Whether the request is over: no Approve or Refuse is offered once this outcome is shown. */
export function consentRequestEnded(outcome: ConsentOutcome | null): boolean {
  return Boolean(outcome && !outcome.canRetry);
}

function bodyOf(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== 'object') return {};
  const carried = (value as { body?: unknown }).body;
  if (carried && typeof carried === 'object') return carried as Record<string, unknown>;
  return value instanceof Error ? {} : (value as Record<string, unknown>);
}

function textOf(value: unknown, body: Record<string, unknown>): string {
  for (const key of ['error_description', 'message', 'detail']) {
    const found = body[key];
    if (typeof found === 'string' && found.trim()) return found.trim();
  }
  if (value instanceof Error && value.message.trim()) return value.message.trim();
  return typeof body.error === 'string' ? body.error : '';
}

/** The outcome of a refused or failed read or decision: a thrown error (with the status and body the API client
 *  carries) or a body the server answered with ok false. */
export function consentFailureOutcome(value: unknown): ConsentOutcome {
  const body = bodyOf(value);
  const code = typeof body.error === 'string' ? body.error : '';
  const reason = typeof body.reason === 'string' ? body.reason : '';
  const status = Number((value as { status?: unknown } | null)?.status ?? body.status ?? 0);
  if (code === 'oauth_consent_draft_unavailable') {
    return reason === 'missing' || reason === 'not_found' || status === 410 ? EXPIRED : OTHER_ACCOUNT;
  }
  if (code === 'oauth_device_decision_unavailable') {
    return reason === 'already_decided' || status === 409 ? ALREADY_ANSWERED : EXPIRED;
  }
  if (code === 'expired_token' || status === 410) return EXPIRED;
  const said = textOf(value, body);
  if (REQUEST_ENDED_CODES.has(code)) {
    return {
      kind: 'card_changed',
      title: 'This request can no longer be approved',
      text: `${said ? `${said.replace(/[.\s]+$/, '')}. ` : ''}Start the join again on the machine; it shows a new code.`,
      canRetry: false,
    };
  }
  return {
    kind: 'failed',
    title: 'Approval did not go through',
    text: `${said ? `${said}. ` : ''}Try again; if it keeps failing, start the join again on the machine.`.replace('.. ', '. '),
    canRetry: true,
  };
}

/** The line a machine already joined to this account shows: approving keeps it on its existing card. */
export function alreadyYoursLine(selectionSource: string | undefined): string {
  return selectionSource === 'existing_card'
    ? 'This machine is already yours. Approving keeps it connected on its existing card.'
    : '';
}
