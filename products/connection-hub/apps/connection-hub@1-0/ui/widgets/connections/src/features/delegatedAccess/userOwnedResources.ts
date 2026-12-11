/**
 * Two classes of authority on a Card editor (Connection Hub delegated-cards.md,
 * "Two classes of authority").
 *
 * Application capability (services, tools, models, skills) is bounded by the
 * linked Control. User-owned resources (an exact custom MCP connector
 * `urn:connection-hub:remote-mcp:<id>`, connected provider accounts) are
 * granted only by the user's own Card and bounded by the descriptor's resource
 * families; a Control never contributes one. Two editor rules follow, pure here
 * so a test can pin them:
 *
 * - A resource family's discovery container (a selection route, such as
 *   "My MCP connectors") only lists the owner's exact connectors. On a hosted
 *   Agent Card and on an application's descriptor Control it is shown, never
 *   submitted as authority.
 * - An application's descriptor Control takes no connected accounts.
 */

import type { DelegatedAccessRecord } from '../../api/types';
import { isAgentDescriptorControl } from './agentCapabilitySelection.ts';

/** An application's own descriptor (native) Control Card. */
export function isDescriptorControlCard(item: Pick<DelegatedAccessRecord, 'source' | 'properties'>): boolean {
  return item.source === 'control' && isAgentDescriptorControl(item.properties);
}

/** The discovery containers this editor shows but never submits.
 *
 *  A hosted Agent Card receives them from the Hub as `resource_family_roots`.
 *  On a descriptor Control, every selection route the editor could show
 *  (`candidates`: the Control's own resources and its offers) is one: the
 *  family is bounded by the descriptor's resource-family ceiling (the
 *  administrator preset's "Resource families" only sets the default for new
 *  Agent Cards), not by a grant on the route. Every other Card keeps its routes as authority
 *  (an OAuth client enters through one). */
export function familyRouteResources(input: {
  item: Pick<DelegatedAccessRecord, 'source' | 'properties' | 'resource_family_roots'>;
  candidates?: Iterable<string>;
  isSelectionRoute?: (resource: string) => boolean;
}): Set<string> {
  const routes = new Set((input.item.resource_family_roots || []).filter(Boolean));
  if (isDescriptorControlCard(input.item) && input.isSelectionRoute) {
    for (const resource of input.candidates || []) {
      if (resource && input.isSelectionRoute(resource)) routes.add(resource);
    }
  }
  return routes;
}

/** A Card selection without its discovery containers: what Save submits. */
export function withoutFamilyRoutes<T>(
  selection: Record<string, T>,
  routes: Set<string>,
  rowFor: (resource: string) => string = (resource) => resource,
): Record<string, T> {
  if (!routes.size) return selection;
  return Object.fromEntries(
    Object.entries(selection).filter(([resource]) => !routes.has(resource) && !routes.has(rowFor(resource))),
  );
}

/** Whether this Card's editor offers connected-account bindings. */
export function cardTakesAccountBinding(item: Pick<DelegatedAccessRecord, 'source' | 'properties'>): boolean {
  return !isDescriptorControlCard(item);
}

/** What the descriptor Control editor says where other Cards bind accounts. */
export const DESCRIPTOR_CONTROL_ACCOUNTS_NOTE =
  'An application\'s Control takes no connected accounts. Each user binds their own accounts on their Agent Card; '
  + 'the user\'s own MCP servers are bounded by the descriptor\'s resource-family ceiling, and Resource families in the '
  + 'administrator preset sets their default for new Agent Cards.';
