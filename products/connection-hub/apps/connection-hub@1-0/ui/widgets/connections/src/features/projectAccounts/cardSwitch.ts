// The switch "Accounts of the project" of an agent: may it use the accounts that owners and admins of its project let the
// team use? Its owner alone sets it. It stands beside the Card, never on it, so no change of the Card can lose it.
import type { DelegatedAccessRecord } from '../../api/types';

/** On unless its owner switched it off: the same rule as the server's, for an agent's Card. */
export function projectAccountsOn(item: Pick<DelegatedAccessRecord, 'project_accounts_on'> | undefined): boolean {
  return item?.project_accounts_on !== false;
}

/** Only on the Card of an agent that works in a project, and only for its owner. */
export function hasProjectAccounts(
  item: Pick<DelegatedAccessRecord, 'source' | 'control_card' | 'grantor_subject'>, viewer: string | undefined,
): boolean {
  return item.source !== 'control' && item.control_card?.binding?.issuer_kind === 'application'
    && Boolean(viewer) && item.grantor_subject === viewer;
}

/** At the first approval: a Card its owner cut down to single acts starts with the switch off. */
export function startsOn(requested: Record<string, string[]>, chosen: Record<string, string[]>): boolean {
  return Object.entries(requested).every(([resource, names]) => (
    names.every((name) => (chosen[resource] || []).includes(name))));
}
