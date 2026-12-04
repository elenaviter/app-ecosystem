// A hosted agent's Card holds two selections: its grants (what any of its
// conversations may use) and its defaults (what a new conversation starts
// from). The owner's plain Save changes the defaults and keeps the grants, so
// the editor must show the defaults, or a reopened editor ticks a permission
// the owner already turned off and the next plain Save quietly turns it back on.

export const AGENT_CAPABILITY_DEFAULT_STANDARD_PROPERTY = 'kdcube.agent_capability_default_standard';

type ResourceMap = Record<string, string[]>;
type NamedMap = Record<string, Record<string, string[]>>;

interface DefaultsCarrier {
  properties?: Record<string, unknown>;
  resource_grants?: ResourceMap;
  resource_operations?: ResourceMap;
  named_service_operations?: NamedMap | string | null;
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

/** The Card as its editor should seed: its defaults in place of its grants, when it keeps them apart. */
export function defaultsSeedRecord<T extends DefaultsCarrier>(item: T): T {
  const defaults = storedDefaults(item);
  if (!defaults) return item;
  return {
    ...item,
    resource_grants: defaults.resource_grants ?? item.resource_grants,
    resource_operations: defaults.resource_operations ?? item.resource_operations,
    named_service_operations: defaults.named_service_operations ?? item.named_service_operations,
  };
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
