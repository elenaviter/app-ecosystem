// The switch "Accounts of the project" of an agent: may it use the accounts that owners and admins of its project let the
// team use? Its owner alone sets it. It stands beside the Card, never on it, so no change of the Card can lose it.
import type { DelegatedAccessRecord } from '../../api/types';

/** Whether it is on, as the server decides it for each call. Only the Card of an agent that works in a project says it, and
 *  only to its owner; undefined: this Card has no such switch. */
export function projectAccountsOn(item: Pick<DelegatedAccessRecord, 'project_accounts_on'> | undefined): boolean | undefined {
  return item?.project_accounts_on;
}

/** At the first approval: a Card its owner cut down to single acts starts with the switch off. */
export function startsOn(requested: Record<string, string[]>, chosen: Record<string, string[]>): boolean {
  return Object.entries(requested).every(([resource, names]) => (
    names.every((name) => (chosen[resource] || []).includes(name))));
}
