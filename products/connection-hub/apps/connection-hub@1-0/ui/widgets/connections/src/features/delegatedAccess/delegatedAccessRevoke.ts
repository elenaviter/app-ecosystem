import type { DelegatedAccessRecord, DelegatedAccessRevokeResult } from '../../api/types';

/** Freeze the target the owner saw; never replace it after a refusal. Legacy
 *  records without a revision keep the ordinary owner-only wire contract. The
 *  server refuses that contract for issuer-managed Cards. */
export function delegatedAccessRevokePayload(accessId: string, cardRevision?: number) {
  return {
    access_id: accessId,
    ...(cardRevision !== undefined ? {
      expected_access_id: accessId,
      expected_card_revision: cardRevision,
    } : {}),
  };
}

/** W2212: what a Revoke is about. A refresh of the Card's credential raises its
 *  revision and changes only its expiry, its last issue time and its lineage;
 *  none of those changes what the owner chose to withdraw. So before Revoke the
 *  page reads the Card again and sends the fresh revision when these fields are
 *  unchanged, and shows the change and asks again when one did. The server goes
 *  on refusing a revision that is not the current one. */
export const REVOKE_RIGHTS_FIELDS = [
  'operations',
  'resource_operations',
  'resource_grants',
  'named_service_operations',
  'account_scope',
  'identity_scope',
  'entry_resource',
  'credential_reach',
  'composition_mode',
] as const;
export const REVOKE_HOLDER_FIELDS = ['delegate_subject', 'client_id', 'grantor_subject'] as const;
export const REVOKE_STATE_FIELDS = ['state'] as const;

/** One value for comparison: object keys in order, lists of plain values in
 *  order, so the same rights written in another order compare equal. */
function canonical(value: unknown): unknown {
  if (Array.isArray(value)) {
    const items = value.map(canonical);
    return items.every((item) => item === null || typeof item !== 'object')
      ? [...items].sort((a, b) => String(a).localeCompare(String(b)))
      : items;
  }
  if (value && typeof value === 'object') {
    return Object.fromEntries(Object.keys(value as Record<string, unknown>).sort()
      .map((key) => [key, canonical((value as Record<string, unknown>)[key])]));
  }
  return value;
}

/** The rights, the holder and the state of a Card, the fields above only. */
export function revokeAuthorityView(record: DelegatedAccessRecord): Record<string, unknown> {
  const fields = [...REVOKE_RIGHTS_FIELDS, ...REVOKE_HOLDER_FIELDS, ...REVOKE_STATE_FIELDS];
  const source = record as unknown as Record<string, unknown>;
  return Object.fromEntries(fields.map((field) => [field, canonical(source[field] ?? null)]));
}

/** The fields among rights, holder and state that differ; empty when none. */
export function revokeAuthorityChanges(shown: DelegatedAccessRecord, current: DelegatedAccessRecord): string[] {
  const a = revokeAuthorityView(shown);
  const b = revokeAuthorityView(current);
  return Object.keys(a).filter((field) => JSON.stringify(a[field]) !== JSON.stringify(b[field]));
}

export type RevokeTarget =
  | { kind: 'send'; cardRevision?: number }
  | { kind: 'changed'; fields: string[]; current: DelegatedAccessRecord };

/** Which revision a Revoke sends, from the Card the owner saw and the Card read
 *  again just before. Never by revision alone. When the read failed (`undefined`)
 *  or does not list the Card (an exact-card workbench need not be in the owner's
 *  list), the shown revision is sent and the server decides. */
export function revokeTargetAfterReread(
  shown: DelegatedAccessRecord,
  listed: DelegatedAccessRecord[] | undefined,
): RevokeTarget {
  if (!listed) return { kind: 'send', cardRevision: shown.card_revision };
  const current = listed.find((item) => item.access_id === shown.access_id);
  if (!current) return { kind: 'send', cardRevision: shown.card_revision };
  const fields = revokeAuthorityChanges(shown, current);
  if (fields.length) return { kind: 'changed', fields, current };
  return { kind: 'send', cardRevision: current.card_revision ?? shown.card_revision };
}

/** The page's own refusal when the re-read found a changed right: nothing was sent. */
export const REVOKE_RIGHTS_CHANGED = 'delegated_card_rights_changed';

export function revokeRightsChangedResult(fields: string[], current: DelegatedAccessRecord): DelegatedAccessRevokeResult {
  return {
    current,
    ok: false,
    status: 409,
    error: REVOKE_RIGHTS_CHANGED,
    message: `This Card's ${fields.join(', ')} changed since you looked. Look at it again and press Revoke again; nothing was revoked.`,
  };
}

export function isRevokeRevisionConflict(result: DelegatedAccessRevokeResult | undefined): boolean {
  return result?.ok === false
    && result.status === 409
    && result.error === 'delegated_card_revision_conflict';
}

/** Both refusals that leave the Card as it is and ask the owner to look again:
 *  the server's revision refusal (a refresh between the re-read and the send)
 *  and the page's own, when a right changed. */
export function isRevokeLookAgain(result: DelegatedAccessRevokeResult | undefined): boolean {
  return isRevokeRevisionConflict(result)
    || (result?.ok === false && result.status === 409 && result.error === REVOKE_RIGHTS_CHANGED);
}

interface RevokeState {
  busy: boolean;
  error: string;
  items: DelegatedAccessRecord[];
  focusedCard?: DelegatedAccessRecord;
  issuedAccess?: DelegatedAccessRecord;
  issuedToken: string;
  issuedHeader: string;
}

/** A refused revoke is not a successful removal. Preserve every local Card
 *  and credential banner until the read refresh supplies the current state. */
export function applyDelegatedAccessRevokeResult(
  state: RevokeState,
  result: DelegatedAccessRevokeResult,
  accessId: string,
  expectedCardRevision?: number,
): void {
  state.busy = false;
  if (result.ok === false) {
    state.error = isRevokeRevisionConflict(result)
      ? `This Card changed since revision ${result.sent_card_revision ?? expectedCardRevision ?? 'unknown'}. Reloading its current state. Review the current revision and confirm again; no revocation was retried.`
      : result.message || result.error || 'Failed to revoke delegated access';
    if (!isRevokeLookAgain(result)) return;
    // Both look-again refusals: show the Card as it is now, for the next press.
    if (result.current) {
      const current = result.current;
      state.items = state.items.map((item) => (item.access_id === accessId ? current : item));
      if (state.focusedCard?.access_id === accessId) state.focusedCard = current;
    }
    return;
  }
  state.items = state.items.filter((item) => item.access_id !== accessId);
  if (state.focusedCard?.access_id === accessId) state.focusedCard = undefined;
  if (state.issuedAccess?.access_id === accessId) {
    state.issuedToken = '';
    state.issuedHeader = '';
    state.issuedAccess = undefined;
  }
}
