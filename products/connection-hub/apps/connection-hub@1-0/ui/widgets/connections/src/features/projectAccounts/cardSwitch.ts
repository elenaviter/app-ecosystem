// The switch "Accounts of the project" on an agent's Card: may this agent use the accounts that owners and admins of its
// project let the team use? Its owner alone sets it.
import type { DelegatedAccessRecord } from '../../api/types';

export const PROJECT_ACCOUNTS_PROPERTY = 'project_accounts';

/** On unless it was switched off: the same rule as the server's, for an agent's Card. */
export function projectAccountsOn(properties: Record<string, unknown> | undefined): boolean {
  const value = properties?.[PROJECT_ACCOUNTS_PROPERTY];
  return value === undefined || value === 'on';
}

/** The properties with the switch as chosen; unchanged when the choice is what already stands. */
export function withProjectAccounts(
  properties: Record<string, unknown>, stored: Record<string, unknown> | undefined, on: boolean,
): Record<string, unknown> {
  return on === projectAccountsOn(stored) ? properties : { ...properties, [PROJECT_ACCOUNTS_PROPERTY]: on ? 'on' : 'off' };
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
