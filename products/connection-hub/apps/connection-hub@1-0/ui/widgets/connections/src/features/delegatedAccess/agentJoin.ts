// W1468: a person approves an agent they started as one question: who asks, what it may do, Approve or Deny. The whole
// editor stays below, under Change what it may do, and the list above it always tells the selection that would be saved.
import type { DelegatedAccessResourceOption } from '../../api/types';
import type { OAuthConsentDraft } from './oauthConsent';
import { groupOperations } from './operationGroupsModel.ts';

/** The application's profiles for an agent of a person (its descriptor names them); each is asked for alone. */
const WORKER_SCOPE = 'work:profile:worker';
const FIRST_COORDINATOR_SCOPE = 'work:profile:first-coordinator';

export interface AgentJoin { name: string; machine: string; coordinator: boolean }

/** Who asks, when this draft is an agent signing in from a machine with one of the two profiles and nothing else to
 *  decide; null for anything else, which gets the whole editor. Decided from the request and the Hub's own selection for
 *  it; the client's metadata only names the agent. */
export function agentJoin(draft: OAuthConsentDraft): AgentJoin | null {
  const scopes = [...new Set(draft.oauth.requested_scopes || [])];
  if (scopes.length !== 1 || ![WORKER_SCOPE, FIRST_COORDINATOR_SCOPE].includes(scopes[0])) return null;
  if (!draft.device_authorization || draft.selection_source !== 'request') return null;
  const grants = draft.selection?.resource_grants || {};
  const proposed = Object.keys(grants).filter((resource) => (grants[resource] || []).length > 0);
  if (proposed.length !== 1 || proposed[0] !== draft.entry_door.resource) return null;
  if (!(draft.selection.resource_operations?.[proposed[0]] || []).length) return null;
  const accounts = draft.account_requirements;
  if (accounts?.has_gap || accounts?.providers?.length || accounts?.choices?.length || accounts?.unresolved_claims?.length) return null;
  const metadata = (draft.client.client_metadata || {}) as Record<string, unknown>;
  const text = (key: string) => String(metadata[key] || '').trim().slice(0, 80);
  const label = text('kdcube_machine_label');
  const host = text('kdcube_machine_id');
  return {
    name: text('kdcube_worker_alias') || 'An agent',
    machine: label && host && label !== host ? `${label} (${host})` : label || host,
    coordinator: scopes[0] === FIRST_COORDINATOR_SCOPE,
  };
}

export interface AgentMay { key: string; label: string; actions: string[] }

/** What the selection about to be saved lets the agent do, in the application's own groups and names. A second service
 *  the person added is told by its own name, so nothing that would be saved is missing here. */
export function agentMay(
  grants: Record<string, string[]>,
  operations: Record<string, string[]>,
  options: readonly DelegatedAccessResourceOption[],
  entry: string,
  services: Record<string, Record<string, string[]>> = {},
): AgentMay[] {
  return Object.keys(grants).filter((resource) => (grants[resource] || []).length > 0).flatMap((resource) => {
    const option = options.find((item) => item.resource === resource);
    const service = option?.label || resource;
    const chosen = new Set(operations[resource] || []);
    const offered = option?.operations || [];
    const named = new Set(offered.map((operation) => operation.name));
    // An operation the application manages is never on a new Card, so it isn't told either.
    const known = offered.filter((operation) => chosen.has(operation.name) && !operation.managed);
    const rows = [...known.map((operation) => ({ label: operation.label || operation.name, group: operation.group })),
      ...[...chosen].filter((name) => !named.has(name)).map((name) => ({ label: name, group: undefined }))];
    const groups = groupOperations(rows, (row) => row.group, option?.operation_groups);
    const own = resource === entry;
    const further = Object.entries(services[resource] || {}).filter(([, names]) => names.length > 0)
      .map(([name, names]) => ({ key: `${resource}/${name}`, label: `${service}: ${name}`, actions: names }));
    if (!groups) return [{ key: resource, label: service, actions: rows.map((row) => row.label) }, ...further];
    return [...groups.map((group) => ({
      key: `${resource}:${group.key}`, label: own ? group.label : `${service}: ${group.label}`,
      actions: group.items.map((row) => row.label),
    })), ...further];
  });
}
