// The switch "Accounts and outside servers of the project" of an agent: may it use those that owners and admins of its
// project let the team use? Its owner alone sets it. It stands beside the Card, never on it, so no change of the Card can lose it.
import type { DelegatedAccessRecord } from '../../api/types';

/** Whether it is on, as the server decides it for each call. Only the Card of an agent that works in a project says it, and
 *  only to its owner; undefined: this Card has no such switch. */
export function projectAccountsOn(item: Pick<DelegatedAccessRecord, 'project_accounts_on'> | undefined): boolean | undefined {
  return item?.project_accounts_on;
}

/** At an approval: what the owner said before starts it with the switch off, a no to this agent or to all theirs somewhere. */
export function saidNoBefore(
  items: Pick<DelegatedAccessRecord, 'client_id' | 'project_accounts_on' | 'project_accounts_no'>[], clientId: string, takenOut: boolean,
): boolean {
  const same = items.filter((item) => item.client_id === clientId);
  if (same.some((item) => item.project_accounts_no || projectAccountsOn(item) === false)) return true;
  return takenOut && !same.some((item) => projectAccountsOn(item));
}

/** At the first approval: a Card its owner cut down to single acts starts with the switch off. */
export function startsOn(requested: Record<string, string[]>, chosen: Record<string, string[]>): boolean {
  return Object.entries(requested).every(([resource, names]) => (
    names.every((name) => (chosen[resource] || []).includes(name))));
}
