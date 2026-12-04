import type { DelegatedOutsideControl } from '../../api/types';

export interface ControlNarrowingRow {
  resource: string;
  namespace?: string;
  claim?: string;
  operation?: string;
}

/** Flatten the server's outside-Control block into rows the drift list
 *  renders: named-service operations, tools, then permissions. */
export function controlNarrowingRows(outside?: DelegatedOutsideControl): ControlNarrowingRow[] {
  const rows: ControlNarrowingRow[] = [];
  Object.entries(outside?.named_service_operations || {}).forEach(([resource, namespaces]) => {
    Object.entries(namespaces || {}).forEach(([namespace, operations]) => {
      (operations || []).forEach((operation) => rows.push({ resource, namespace, operation }));
    });
  });
  Object.entries(outside?.outer_operations || {}).forEach(([resource, operations]) => {
    (operations || []).forEach((operation) => rows.push({ resource, operation }));
  });
  Object.entries(outside?.claims || {}).forEach(([resource, claims]) => {
    (claims || []).forEach((claim) => rows.push({ resource, claim }));
  });
  return rows;
}

/** Who narrowed it, in the owner's words. */
export function controlNarrowingSource(outside?: DelegatedOutsideControl): string {
  return outside?.by === 'administrator'
    ? "The administrator's list on this agent's Control"
    : "This agent's descriptor";
}

/** The removal list a Save sends for the outside-Control named-service rows the owner removed. */
export function removedOutsideControl(rows: ControlNarrowingRow[], removed: ReadonlySet<string>): Record<string, Record<string, string[]>> {
  const out: Record<string, Record<string, string[]>> = {};
  rows.forEach((row) => {
    if (!row.namespace || !row.operation || !removed.has(outsideRowKey(row))) return;
    const namespaces = out[row.resource] || (out[row.resource] = {});
    (namespaces[row.namespace] || (namespaces[row.namespace] = [])).push(row.operation);
  });
  return out;
}

/** Only a held named-service operation outside the Control can be removed this way. */
export function outsideRowRemovable(row: ControlNarrowingRow): boolean {
  return Boolean(row.namespace && row.operation);
}

export function outsideRowKey(row: ControlNarrowingRow): string {
  return `${row.resource}\n${row.namespace || ''}\n${row.operation || ''}`;
}

/** The key of an outside-Control named-service row, when this exact operation is one. */
export function outsideOperationKey(
  outside: DelegatedOutsideControl | undefined, resource: string, namespace: string, operation: string,
): string | null {
  const held = outside?.named_service_operations?.[resource]?.[namespace] || [];
  return held.includes(operation) ? outsideRowKey({ resource, namespace, operation }) : null;
}

/** The row an outside-Control key names. */
export function outsideRowOfKey(key: string): { resource: string; namespace: string; operation: string } {
  const [resource, namespace, operation] = key.split('\n');
  return { resource, namespace, operation };
}
