// How often each operation may run is one stored record per operation, thousands for a person with many Cards. So the
// list of Cards comes without them, and the page reads them for the Cards it shows.
import type { DelegatedInvocationPolicy } from '../../api/types';

/** One call names at most this many Cards; the server refuses more. */
export const POLICY_READ_LIMIT = 50;

export type PolicyReadState = 'due' | 'reading' | 'failed';

type CardWithPolicies = { access_id: string; invocation_policies?: DelegatedInvocationPolicy[] };

/** A list just read replaces the Cards. The policies the page already knows stay on them, so an open Card does not
 *  lose its rows for a moment, and are due to be read again. */
export function withKnownPolicies<T extends CardWithPolicies>(
  known: T[],
  listed: T[],
): { items: T[]; reads: Record<string, PolicyReadState> } {
  const before = new Map(known.map((item) => [item.access_id, item.invocation_policies]));
  const reads: Record<string, PolicyReadState> = {};
  const items = listed.map((item) => {
    const policies = item.invocation_policies ? undefined : before.get(item.access_id);
    if (!policies) return item;
    reads[item.access_id] = 'due';
    return { ...item, invocation_policies: policies };
  });
  return { items, reads };
}

/** The shown Cards whose policies have to be read now: never read, or due again. A read in flight is not repeated, and
 *  a failed one waits for the person. */
export function policiesToRead(
  items: CardWithPolicies[],
  shown: ReadonlySet<string>,
  reads: Record<string, PolicyReadState>,
): string[] {
  return items
    .filter((item) => shown.has(item.access_id))
    .filter((item) => (reads[item.access_id] ? reads[item.access_id] === 'due' : !item.invocation_policies))
    .map((item) => item.access_id)
    .slice(0, POLICY_READ_LIMIT);
}

/** What was read, on its Card. A policy the page has newer (saved while the read was on its way) stays. */
export function withReadPolicies<T extends CardWithPolicies>(
  item: T,
  read: Record<string, DelegatedInvocationPolicy[]>,
): T {
  const policies = read[item.access_id];
  if (!policies) return item;
  const known = new Map((item.invocation_policies || []).map((policy) => [policy.policy_id, policy]));
  const merged = policies.map((policy) => {
    const mine = known.get(policy.policy_id);
    return mine && mine.revision > policy.revision ? mine : policy;
  });
  return { ...item, invocation_policies: merged };
}

/** A read already under way must not overwrite a Card saved or re-listed since the read began. Each `reading` Card
 *  remembers the exact read it waits for (its thunk request id); an answer is taken only when it is that read's.
 *  A save marks the Card `due` and forgets the request id, so the stale answer in flight applies nothing and a fresh
 *  read is started. Without this a first "only once", saved while the read was on its way, would be dropped by the
 *  merge above and the page would show "every time" until the next reload. */
export function applyReadIfReading<T extends CardWithPolicies>(
  item: T,
  read: Record<string, DelegatedInvocationPolicy[]>,
  awaitedRequestId: string | undefined,
  answerRequestId: string,
): T {
  return awaitedRequestId === answerRequestId ? withReadPolicies(item, read) : item;
}

/** Why this Card cannot be saved yet, or nothing. Until its policies are read, the page would show an operation
 *  allowed once as allowed every time. The listed Card decides: a Card the list does not hold came by a read of its
 *  own, whose answer is all there is. */
export function policiesUnreadReason(
  accessId: string,
  items: CardWithPolicies[],
  reads: Record<string, PolicyReadState>,
): string {
  const listed = items.find((item) => item.access_id === accessId);
  if (!listed || listed.invocation_policies) return '';
  return reads[accessId] === 'failed'
    ? 'How often each operation may run could not be read. Press Try again.'
    : 'Reading how often each operation may run.';
}
