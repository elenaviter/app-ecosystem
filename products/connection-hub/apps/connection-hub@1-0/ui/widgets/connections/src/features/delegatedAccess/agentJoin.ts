// A person approves an agent they started as one question: who asks, for which application, what it may do, Approve or
// Deny. The whole editor stays below, under Change what it may do. The page never saves a right its list does not name:
// the list tells the selection as it is now, and as soon as a right differs from the request the editor is the page.
import type { DelegatedAccessGrantOption, DelegatedAccessResourceOption } from '../../api/types';
import type { OAuthConsentDraft } from './oauthConsent';
import { groupOperations } from './operationGroupsModel.ts';

export interface AgentJoin { name: string; machine: string; resource: string }

/** What would be saved now, beside the operations, which the list tells one by one. */
export interface AgentSelection {
  grants: Record<string, string[]>;
  services: Record<string, unknown>;
  accounts: Record<string, unknown>;
}

const held = (rights: Record<string, string[]>) => Object.keys(rights).filter((resource) => (rights[resource] || []).length > 0).sort();
const same = (left: readonly string[], right: readonly string[]) => {
  const a = [...new Set(left)].sort();
  const b = [...new Set(right)].sort();
  return a.length === b.length && a.every((value, index) => value === b[index]);
};
/** Whether a nested choice holds anything: a name, or a list or map with something in it. */
const holds = (value: unknown): boolean => Array.isArray(value) ? value.length > 0
  : value && typeof value === 'object' ? Object.values(value).some(holds) : Boolean(value);

/** Who asks, when this is a sign-in from a machine with nothing more to decide than yes or no; null for anything else,
 *  which gets the whole editor. Decided from the form of the request alone, for every application: a device login, one
 *  scope, one service with its operations, no account to choose, no Card yet, and the rights still as requested. The
 *  client's own words only name the agent. */
export function agentJoin(draft: OAuthConsentDraft, now: AgentSelection): AgentJoin | null {
  if (!draft.device_authorization || draft.selection_source !== 'request') return null;
  if (new Set(draft.oauth.requested_scopes || []).size !== 1) return null;
  const requested = draft.selection?.resource_grants || {};
  const services = held(requested);
  // The key is the service as the catalog declares it, not the address the client called.
  if (services.length !== 1 || !(draft.selection.resource_operations?.[services[0]] || []).length) return null;
  const accounts = draft.account_requirements;
  if (accounts?.has_gap || accounts?.providers?.length || accounts?.choices?.length) return null;
  // The server lists here every asked scope no account stands for: the request's own one, always. Anything else is new.
  if (accounts?.unresolved_claims?.some((claim) => !(draft.oauth.requested_scopes || []).includes(claim))) return null;
  if ([draft.selection.named_service_operations, draft.selection.account_scope, draft.selection.properties].some(holds)) return null;
  if (!same(held(now.grants), services) || !same(now.grants[services[0]], requested[services[0]])) return null;
  if (holds(now.services) || holds(now.accounts)) return null;
  const metadata = (draft.client.client_metadata || {}) as Record<string, unknown>;
  const text = (value: unknown) => String(value || '').trim().slice(0, 80);
  const label = text(metadata.kdcube_machine_label);
  const host = text(metadata.kdcube_machine_id);
  return {
    name: text(metadata.kdcube_worker_alias) || text(draft.client.client_name) || 'An agent',
    machine: label && host && label !== host ? `${label} (${host})` : label || host,
    resource: services[0],
  };
}

export interface AgentMay { key: string; label: string; actions: string[] }

/** What Approve would save for the one service, in the application's own groups and names; a right that none of the
 *  listed operations needs is named by itself. `operations` and `rights` are the ones that would be sent. */
export function agentMay(
  rights: readonly string[],
  operations: readonly string[],
  option: DelegatedAccessResourceOption | undefined,
  grantOption: (grant: string) => DelegatedAccessGrantOption | undefined,
): AgentMay[] {
  const offered = new Map((option?.operations || []).map((operation) => [operation.name, operation]));
  const rows = [...new Set(operations)].map((name) => ({ label: offered.get(name)?.label || name, group: offered.get(name)?.group }));
  const groups = groupOperations(rows, (row) => row.group, option?.operation_groups)
    || (rows.length ? [{ key: '', label: 'Actions', items: rows }] : []);
  const explained = new Set(operations.flatMap((name) => offered.get(name)?.grants || []));
  const alone = [...new Set(rights)].filter((grant) => !explained.has(grant));
  return [
    ...groups.map((group) => ({ key: `group:${group.key}`, label: group.label, actions: group.items.map((row) => row.label) })),
    ...(alone.length ? [{ key: 'rights', label: 'Further rights', actions: alone.map((grant) => grantOption(grant)?.label || grant) }] : []),
  ];
}
