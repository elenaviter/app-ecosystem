import type {
  DelegatedAccessNamedServiceOperations,
  DelegatedControlCardAuthority,
} from '../../api/types';
import {
  APPLICATION_API_RESOURCE,
  applicationOperationPolicyDeclared,
  applicationOperationPolicyEnabled,
  applicationOperationRolePolicy,
  composeApplicationOperationRolePolicies,
  withApplicationOperationPolicy,
} from './applicationOperationRoles.ts';
import { CONNECTOR_RESOURCE_PREFIX } from './connectorOwnership.ts';
import { controlAllowsNamedOperation } from './objectActionCeiling.ts';

export type ControlCompositionMode = 'and' | 'or';
export type CompositionRowState = 'normal' | 'added' | 'removed' | 'absent';

const CONTROL_SNAPSHOT_PROPERTY = 'connection_hub.control_snapshot';
const CONTROL_SNAPSHOT_SCHEMA = 'connection_hub.control_snapshot.v1';

function object(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? value as Record<string, unknown>
    : {};
}

export function controlSnapshotMetadata(
  authority: DelegatedControlCardAuthority,
): Record<string, unknown> {
  return object(object(authority.properties)[CONTROL_SNAPSHOT_PROPERTY]);
}

/** The same exact-at-rest gate the runtime applies before composition. */
export function controlSnapshotIsExact(
  authority: DelegatedControlCardAuthority,
): boolean {
  const metadata = controlSnapshotMetadata(authority);
  if (metadata.schema !== CONTROL_SNAPSHOT_SCHEMA || metadata.mode !== 'exact') return false;
  if (metadata.state !== 'exact' && metadata.state !== 'review_required') return false;
  if (typeof metadata.basis_catalog_version !== 'string' || !metadata.basis_catalog_version.trim()) return false;
  if (Object.values(authority.resource_grants || {}).some((items) => items.includes('*'))) return false;
  if (Object.values(authority.resource_operations || {}).some((items) => items.includes('*'))) return false;
  if (!authority.named_service_operations || authority.named_service_operations === '*') return false;
  if (Object.values(authority.named_service_operations).some((namespaces) => (
    Object.values(namespaces).some((items) => items.includes('*'))
  ))) return false;
  if (Object.entries(authority.account_scope || {}).some(([provider, accounts]) => (
    provider === '*' || Object.entries(accounts).some(([accountId, claims]) => (
      accountId === '*' || !claims.length || claims.includes('*')
    ))
  ))) return false;
  if (APPLICATION_API_RESOURCE in (authority.resource_grants || {})) {
    if (!applicationOperationPolicyEnabled(authority.properties)) return false;
  }
  return true;
}

function values(items: string[] | undefined): string[] {
  return Array.from(new Set((items || []).filter(Boolean))).sort();
}

function intersectValues(left: string[] | undefined, right: string[] | undefined): string[] {
  const a = values(left);
  const b = values(right);
  if (a.includes('*')) return b;
  if (b.includes('*')) return a;
  const held = new Set(b);
  return a.filter((item) => held.has(item));
}

function unionValues(left: string[] | undefined, right: string[] | undefined): string[] {
  const merged = values([...(left || []), ...(right || [])]);
  return merged.includes('*') ? ['*'] : merged;
}

function namedSelections(
  authority: DelegatedControlCardAuthority,
): DelegatedAccessNamedServiceOperations {
  if (authority.effective_named_service_operations) {
    return authority.effective_named_service_operations;
  }
  const stored = authority.named_service_operations;
  return stored && stored !== '*' ? stored : {};
}

/** Every resource that carries any qualified authority.
 *
 * A resource may intentionally have no direct service claims while still
 * carrying claimless tools. Treating resource_grants as the resource index
 * makes that valid authority disappear from the Effective Card view. */
export function authorityResourceKeys(
  authority: DelegatedControlCardAuthority,
): string[] {
  return Array.from(new Set([
    ...Object.keys(authority.resource_grants || {}),
    ...Object.keys(authority.resource_operations || {}),
    ...Object.keys(namedSelections(authority)),
  ])).sort();
}

export function authorityOuterOperationCount(
  authority: DelegatedControlCardAuthority,
): number {
  if (authority.resource_operations) {
    return Object.values(authority.resource_operations)
      .reduce((total, operations) => total + values(operations).length, 0);
  }
  return values(authority.operations).length;
}

export function authorityNamedOperationCount(
  authority: DelegatedControlCardAuthority,
): number {
  return Object.values(namedSelections(authority)).reduce(
    (total, namespaces) => total + Object.values(namespaces || {})
      .reduce((namespaceTotal, operations) => namespaceTotal + values(operations).length, 0),
    0,
  );
}

export function authorityAccountCount(
  authority: DelegatedControlCardAuthority,
): number {
  return Object.values(authority.account_scope || {})
    .reduce((total, accounts) => total + Object.keys(accounts || {}).length, 0);
}

export function authorityHasAccess(
  authority: DelegatedControlCardAuthority,
): boolean {
  const directClaims = Object.values(authority.resource_grants || {})
    .some((claims) => values(claims).length > 0);
  return directClaims
    || authorityOuterOperationCount(authority) > 0
    || authorityNamedOperationCount(authority) > 0
    || authorityAccountCount(authority) > 0;
}

/** Whether one qualified outer operation survives a Control Card ceiling. */
export function authorityAllowsOuterOperation(
  authority: DelegatedControlCardAuthority,
  resource: string,
  operation: string,
): boolean {
  const selected = values(authority.resource_operations?.[resource]);
  return controlSnapshotIsExact(authority) && selected.includes(operation);
}

/** How one Caller/Control selection is represented in the Effective Card. */
/** Under an AND Control an operation the Control does not hold
 *  can never take effect, and the Card save refuses it, so the editor shows it
 *  without offering it. Under OR (or with no Control) every row stays offered. */
export function operationOutsideControl(
  composition: { mode: ControlCompositionMode; controlOperations: Record<string, string[]> } | undefined,
  namespace: string,
  operation: string,
): boolean {
  if (!composition || composition.mode !== 'and') return false;
  return !controlAllowsNamedOperation(composition.controlOperations[namespace] || [], operation);
}

export function compositionRowState(
  callerSelected: boolean,
  controlSelected: boolean,
  mode: ControlCompositionMode,
): CompositionRowState {
  if (mode === 'and') {
    if (!callerSelected) return 'absent';
    return controlSelected ? 'normal' : 'removed';
  }
  if (controlSelected && !callerSelected) return 'added';
  return callerSelected ? 'normal' : 'absent';
}

/** Whether a linked Control Card leaves one of the caller's own tools in force.
 *
 *  On a project chain the caller's own MCP connectors are decided by the
 *  project's External MCP switch, which the server reports as
 *  `externalMcpFamily` ("on" admits, "off" drops), never by the Control's
 *  list: a project cannot know which servers its members connect (W918).
 *  Every other resource is kept only when the Control selects it. */
export function controlKeepsCallerOperation(
  control: DelegatedControlCardAuthority,
  resource: string,
  operation: string,
  externalMcpFamily?: string,
): boolean {
  return externalMcpSwitchDecides(resource, externalMcpFamily)
    ?? authorityAllowsOuterOperation(control, resource, operation);
}

/** The project switch's verdict for one of the caller's own connectors, or
 *  null when the switch does not decide this resource (not a connector, or
 *  not a project chain) and the Control's own selection applies. */
export function externalMcpSwitchDecides(
  resource: string,
  externalMcpFamily?: string,
): boolean | null {
  if (!resource.startsWith(CONNECTOR_RESOURCE_PREFIX)) return null;
  if (externalMcpFamily === 'on') return true;
  if (externalMcpFamily === 'off') return false;
  return null;
}

/** Selected Caller Card tools that an AND-linked Control Card keeps inactive. */
export function outerOperationsExcludedByControl(
  caller: DelegatedControlCardAuthority,
  control: DelegatedControlCardAuthority,
  externalMcpFamily?: string,
): Array<{ resource: string; operation: string }> {
  return Object.entries(caller.resource_operations || {}).flatMap(([resource, operations]) => (
    values(operations)
      .filter((operation) => !controlKeepsCallerOperation(control, resource, operation, externalMcpFamily))
      .map((operation) => ({ resource, operation }))
  ));
}

function composeNamedServices(
  caller: DelegatedControlCardAuthority,
  control: DelegatedControlCardAuthority,
  resources: string[],
  mode: ControlCompositionMode,
): DelegatedAccessNamedServiceOperations {
  const callerSelection = namedSelections(caller);
  const controlSelection = namedSelections(control);
  const composed: DelegatedAccessNamedServiceOperations = {};
  resources.forEach((resource) => {
    const callerNamespaces = callerSelection[resource] || {};
    const controlNamespaces = controlSelection[resource] || {};
    const namespaces = mode === 'or'
      ? new Set([...Object.keys(callerNamespaces), ...Object.keys(controlNamespaces)])
      : new Set(Object.keys(callerNamespaces).filter((namespace) => namespace in controlNamespaces));
    namespaces.forEach((namespace) => {
      const operations = mode === 'or'
        ? unionValues(callerNamespaces[namespace], controlNamespaces[namespace])
        : intersectValues(callerNamespaces[namespace], controlNamespaces[namespace]);
      if (operations.length) {
        composed[resource] ||= {};
        composed[resource][namespace] = operations;
      }
    });
  });
  return composed;
}

function composeAccountScope(
  callerScope: Record<string, Record<string, string[]>>,
  controlScope: Record<string, Record<string, string[]>>,
  mode: ControlCompositionMode,
): Record<string, Record<string, string[]>> {
  if (mode === 'or') {
    const result = structuredClone(callerScope);
    Object.entries(controlScope).forEach(([provider, accounts]) => {
      const target = result[provider] ||= {};
      Object.entries(accounts || {}).forEach(([accountId, claims]) => {
        target[accountId] = unionValues(target[accountId], claims);
      });
    });
    return result;
  }

  const result: Record<string, Record<string, string[]>> = {};
  Object.entries(callerScope).forEach(([provider, callerAccounts]) => {
    const controlAccounts = controlScope[provider] || controlScope['*'];
    if (!controlAccounts) return;
    Object.entries(callerAccounts || {}).forEach(([accountId, callerClaims]) => {
      const candidates = accountId === '*' && !controlAccounts['*']
        ? Object.entries(controlAccounts)
        : [[accountId, controlAccounts[accountId] || controlAccounts['*']]] as Array<[
            string,
            string[] | undefined,
          ]>;
      candidates.forEach(([effectiveAccount, controlClaims]) => {
        if (!controlClaims) return;
        const claims = intersectValues(callerClaims, controlClaims);
        if (claims.length) {
          result[provider] ||= {};
          result[provider][effectiveAccount] = claims;
        }
      });
    });
  });
  return result;
}

/** Compose an unsaved caller draft with the linked Control Card authority.
 *
 * The list response also carries the effective authority for the saved caller,
 * but that value is lossy: if the caller draft adds something the Control Card
 * already allows, the saved intersection cannot prove it. Preview therefore
 * requires the raw credentialless Control Card authority.
 */
export function composeControlCardAuthority(
  caller: DelegatedControlCardAuthority,
  control: DelegatedControlCardAuthority,
  mode: ControlCompositionMode,
): DelegatedControlCardAuthority {
  if (!controlSnapshotIsExact(control)) {
    return {
      operations: [],
      resource_grants: {},
      resource_operations: {},
      named_service_operations: {},
      effective_named_service_operations: {},
      account_scope: {},
    };
  }
  const callerGrants = caller.resource_grants || {};
  const controlGrants = control.resource_grants || {};
  const resources = mode === 'or'
    ? Array.from(new Set([...Object.keys(callerGrants), ...Object.keys(controlGrants)])).sort()
    : Object.keys(callerGrants).filter((resource) => resource in controlGrants).sort();
  const resourceGrants = Object.fromEntries(resources.map((resource) => [
    resource,
    mode === 'or'
      ? unionValues(callerGrants[resource], controlGrants[resource])
      : intersectValues(callerGrants[resource], controlGrants[resource]),
  ]));
  const callerOperations = caller.resource_operations || {};
  const controlOperations = control.resource_operations || {};
  const resourceOperations = Object.fromEntries(resources.map((resource) => [
    resource,
    mode === 'or'
      ? unionValues(callerOperations[resource], controlOperations[resource])
      : intersectValues(callerOperations[resource], controlOperations[resource]),
  ]));
  let properties: Record<string, unknown> | undefined;
  if (resources.includes(APPLICATION_API_RESOURCE)) {
    const callerHasResource = APPLICATION_API_RESOURCE in callerGrants;
    const controlHasResource = APPLICATION_API_RESOURCE in controlGrants;
    const callerPolicy = callerHasResource
      ? applicationOperationRolePolicy(caller.properties, caller.resource_grants)
      : null;
    const controlPolicy = controlHasResource
      ? applicationOperationRolePolicy(control.properties, control.resource_grants)
      : null;
    let composed = callerPolicy && controlPolicy
      ? composeApplicationOperationRolePolicies(
          callerPolicy,
          controlPolicy,
          callerOperations[APPLICATION_API_RESOURCE] || [],
          controlOperations[APPLICATION_API_RESOURCE] || [],
          mode,
        )
      : null;
    if (mode === 'or' && callerPolicy && !controlHasResource) {
      composed = {
        operations: values(callerOperations[APPLICATION_API_RESOURCE]),
        policy: callerPolicy,
      };
    } else if (mode === 'or' && controlPolicy && !callerHasResource) {
      composed = {
        operations: values(controlOperations[APPLICATION_API_RESOURCE]),
        policy: controlPolicy,
      };
    }
    const declared = applicationOperationPolicyDeclared(caller.properties)
      || applicationOperationPolicyDeclared(control.properties);
    if (!composed && declared) {
      return {
        operations: [],
        resource_grants: {},
        resource_operations: {},
        named_service_operations: {},
        effective_named_service_operations: {},
        account_scope: {},
      };
    }
    if (composed) {
      resourceGrants[APPLICATION_API_RESOURCE] = [composed.policy.defaultRole];
      resourceOperations[APPLICATION_API_RESOURCE] = composed.operations;
      properties = withApplicationOperationPolicy({}, composed.policy, composed.operations);
    }
  }
  const named = composeNamedServices(caller, control, resources, mode);

  return {
    operations: [],
    resource_grants: resourceGrants,
    resource_operations: resourceOperations,
    named_service_operations: named,
    effective_named_service_operations: named,
    account_scope: composeAccountScope(
      caller.account_scope || {},
      control.account_scope || {},
      mode,
    ),
    ...(properties ? { properties } : {}),
  };
}
