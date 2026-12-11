// A hosted agent's Card holds two selections: its grants (what any of its
// conversations may use) and its defaults (what a new conversation starts
// from). The owner's plain Save changes the defaults and keeps the grants, so
// the editor must show the defaults, or a reopened editor ticks a permission
// the owner already turned off and the next plain Save quietly turns it back on.
//
// The user's own connectors are the exception (delegated-cards.md, "Two
// classes of authority"): the defaults never narrow them. A new conversation
// gets every connector the Card grants while its resource family is on, and a
// plain Save keeps a connector granted whether it is ticked or not. So the
// editor seeds connector rows from the Card's grants. Seeding them from the
// defaults showed a granted connector unticked, and "Save and revoke unticked"
// would then drop it (W240).

import { isConnectorResource } from './connectorOwnership.ts';

export const AGENT_CAPABILITY_DEFAULT_STANDARD_PROPERTY = 'kdcube.agent_capability_default_standard';

type ResourceMap = Record<string, string[]>;
type NamedMap = Record<string, Record<string, string[]>>;

interface DefaultsCarrier {
  properties?: Record<string, unknown>;
  resource_grants?: ResourceMap;
  resource_operations?: ResourceMap;
  named_service_operations?: NamedMap | string | null;
  effective_named_service_operations?: NamedMap;
}

interface StoredDefaults {
  resource_grants?: ResourceMap;
  resource_operations?: ResourceMap;
  named_service_operations?: NamedMap | string | null;
}

function storedDefaults(item: DefaultsCarrier): StoredDefaults | null {
  const raw = item.properties?.[AGENT_CAPABILITY_DEFAULT_STANDARD_PROPERTY];
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
  return raw as StoredDefaults;
}

/** The defaults' rows for application capability, with the user's connectors as the Card grants them. */
function withGrantedConnectors(seeded: ResourceMap | undefined, granted: ResourceMap | undefined): ResourceMap | undefined {
  if (!seeded) return seeded;
  const out: ResourceMap = {};
  Object.entries(seeded).forEach(([resource, values]) => {
    if (!isConnectorResource(resource)) out[resource] = values;
  });
  Object.entries(granted || {}).forEach(([resource, values]) => {
    if (isConnectorResource(resource)) out[resource] = values;
  });
  return out;
}

/** The Card as its editor should seed: its defaults in place of its grants, when it keeps them apart;
 *  the user's own connectors always as granted. */
export function defaultsSeedRecord<T extends DefaultsCarrier>(item: T): T {
  const defaults = storedDefaults(item);
  if (!defaults) return item;
  return {
    ...item,
    resource_grants: withGrantedConnectors(defaults.resource_grants, item.resource_grants) ?? item.resource_grants,
    resource_operations: withGrantedConnectors(defaults.resource_operations, item.resource_operations)
      ?? item.resource_operations,
    named_service_operations: defaults.named_service_operations ?? item.named_service_operations,
    // The editor reads the expansion before the stored selection, and the
    // server expands the grants. An exact map of defaults is its own
    // expansion; without this the reopened editor ticks again the service
    // action the owner unticked.
    effective_named_service_operations: exactNamedMap(defaults.named_service_operations)
      ?? item.effective_named_service_operations,
  };
}

/** The defaults' named-service selection when it names its operations exactly; null for a wildcard or none. */
function exactNamedMap(selection: NamedMap | string | null | undefined): NamedMap | null {
  if (!selection || typeof selection !== 'object' || Array.isArray(selection)) return null;
  return selection;
}

export interface GrantedBeyondDefaults {
  resource: string;
  namespace: string;
  operation: string;
}

/** Operations granted to existing conversations that new conversations do not start with. */
export function grantedBeyondDefaults(item: DefaultsCarrier): GrantedBeyondDefaults[] {
  const defaults = storedDefaults(item);
  const granted = item.named_service_operations;
  if (!defaults || !granted || typeof granted !== 'object') return [];
  const seeded = defaults.named_service_operations;
  const seededMap: NamedMap = seeded && typeof seeded === 'object' ? seeded : {};
  const out: GrantedBeyondDefaults[] = [];
  Object.entries(granted).forEach(([resource, namespaces]) => {
    Object.entries(namespaces || {}).forEach(([namespace, operations]) => {
      const kept = new Set(seededMap[resource]?.[namespace] || []);
      (operations || []).forEach((operation) => {
        if (!kept.has(operation)) out.push({ resource, namespace, operation });
      });
    });
  });
  return out;
}
