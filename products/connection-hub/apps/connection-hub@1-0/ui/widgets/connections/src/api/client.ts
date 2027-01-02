// Operation client for the Connections widget. GET for reads (catalog/status),
// POST (with the { data } envelope) for actions; responses are unwrapped on the
// alias key. An optional host bridge lets the scene host route calls when the
// widget runs embedded.

import { collectShown } from '../features/anonymize/anonymizeState';
import { errorDetail } from './errorDetail';
import { askAgainOnce, changeOnce, MISSING_PROBE_TIMEOUT_MS, readThroughDrops } from './lostRead';
import { settings } from './settings';

export type ConnectionsCallOperation = <T>(
  method: 'GET' | 'POST',
  operation: string,
  payload?: Record<string, unknown>,
  options?: { headers?: Record<string, string> },
) => Promise<T>;

let hostCallOperation: ConnectionsCallOperation | null = null;

export function setConnectionsCallOperation(callOperation: ConnectionsCallOperation): () => void {
  hostCallOperation = callOperation;
  return () => {
    if (hostCallOperation === callOperation) hostCallOperation = null;
  };
}

/** The absolute URL of an operation on this deployment — the same endpoint the
 *  widget calls, so a surface can show an operator the exact request to script. */
export function operationUrl(operation: string): string {
  return apiUrl('operations', operation);
}

/** Public app operation URL used as a provider callback or client endpoint. */
export function publicOperationUrl(operation: string): string {
  return apiUrl('public', operation);
}

/** Streamable HTTP endpoint for one MCP surface declared by this app. */
export function publicMcpUrl(alias: string): string {
  return apiUrl('public', `mcp/${encodeURIComponent(alias)}`);
}

/** The platform's existing role-filtered app catalog. Connection Hub reads it
 *  to show the APIs behind the wildcard service grant; it does not maintain a
 *  second surface inventory. */
export function getBundlesCatalog(): Promise<unknown> {
  return readThroughDrops(readBundlesCatalog);
}

async function readBundlesCatalog(): Promise<unknown> {
  const target = new URL(`${settings.getBaseUrl()}/api/integrations/bundles`, window.location.origin);
  target.searchParams.set('tenant', settings.getTenant());
  target.searchParams.set('project', settings.getProject());
  const response = await fetch(target.toString(), {
    method: 'GET',
    credentials: 'include',
    cache: 'no-store',
    headers: settings.authHeaders({ Accept: 'application/json' }),
  });
  const body = await response.text();
  let parsed: unknown = {};
  try {
    parsed = body ? JSON.parse(body) : {};
    collectShown(parsed);
  } catch {
    parsed = { raw: body };
  }
  if (!response.ok) {
    const detail = parsed && typeof parsed === 'object' && 'detail' in parsed
      ? String((parsed as Record<string, unknown>).detail)
      : body || response.statusText;
    throw new OperationError(detail || `Application APIs could not be loaded: ${response.status}`, '', response.status);
  }
  return parsed;
}

function apiUrl(route: 'operations' | 'public', operation: string): string {
  const tenant = encodeURIComponent(settings.getTenant());
  const project = encodeURIComponent(settings.getProject());
  const bundleId = encodeURIComponent(settings.getBundleId());
  return `${settings.getBaseUrl()}/api/integrations/bundles/${tenant}/${project}/${bundleId}/${route}/${operation}`;
}

function operationCsrfUrl(operation: string): string {
  return `${apiUrl('operations', operation)}/csrf`;
}

async function operationCsrfToken(operation: string, headers: Headers): Promise<string> {
  const response = await fetch(operationCsrfUrl(operation), {
    method: 'GET',
    credentials: 'include',
    cache: 'no-store',
    headers,
  });
  const text = await response.text();
  let parsed: Record<string, unknown> = {};
  try {
    parsed = text ? JSON.parse(text) as Record<string, unknown> : {};
  } catch {
    parsed = {};
  }
  if (!response.ok) {
    // The first request of a guarded action: a person without the right is refused here, before the action itself.
    throw new OperationError(errorDetail(parsed, text || response.statusText) || `CSRF preparation failed: ${response.status}`,
      errorCode(parsed), response.status, Boolean(errorDetail(parsed, '')));
  }
  if (!parsed.csrf_required) return '';
  const token = String(parsed.csrf_token || '').trim();
  if (!token) throw new Error('Operation CSRF token was not returned.');
  return token;
}

/** A refused call: the server's sentence as the message, and its error code and HTTP status, so a caller can act on
 *  one refusal (a changed catalog, a conflict) without matching words. */
export class OperationError extends Error {
  readonly code: string;
  readonly status: number;
  /** Whether the message is a sentence of the server, not its raw body. */
  readonly worded: boolean;

  constructor(message: string, code: string, status: number, worded = false) {
    super(message);
    this.name = 'OperationError';
    this.code = code;
    this.status = status;
    this.worded = worded;
  }
}

function errorCode(parsed: unknown): string {
  if (!parsed || typeof parsed !== 'object') return '';
  const code = (parsed as Record<string, unknown>).error;
  return typeof code === 'string' ? code.trim() : '';
}

function unwrap<T>(operation: string, parsed: unknown): T {
  if (parsed && typeof parsed === 'object' && operation in parsed) {
    return (parsed as Record<string, unknown>)[operation] as T;
  }
  return parsed as T;
}

async function request<T>(
  method: 'GET' | 'POST',
  operation: string,
  payload: Record<string, unknown> = {},
  route: 'operations' | 'public' = 'operations',
  query: Record<string, string> = {},
): Promise<T> {
  const headers = settings.authHeaders({ Accept: 'application/json' });
  const init: RequestInit = { method, credentials: 'include', headers };
  const bridgeHeaders: Record<string, string> = {};
  if (method === 'POST') {
    headers.set('Content-Type', 'application/json');
    if (route === 'operations') {
      const csrfToken = await askAgainOnce(() => operationCsrfToken(operation, headers));
      if (csrfToken) {
        headers.set('X-KDCube-CSRF-Token', csrfToken);
        bridgeHeaders['X-KDCube-CSRF-Token'] = csrfToken;
      }
    }
    init.body = JSON.stringify({ data: payload });
  }
  if (hostCallOperation && route === 'operations') {
    const answer = await hostCallOperation<T>(method, operation, { ...query, ...payload }, { headers: bridgeHeaders });
    collectShown(answer);
    return answer;
  }
  const target = new URL(apiUrl(route, operation), window.location.origin);
  Object.entries(query).forEach(([key, value]) => target.searchParams.set(key, value));
  const response = await fetch(target.toString(), init);
  const text = await response.text();
  let parsed: unknown = {};
  try {
    parsed = text ? JSON.parse(text) : {};
    collectShown(parsed);
  } catch {
    parsed = { raw: text };
  }
  if (!response.ok) {
    throw new OperationError(
      errorDetail(parsed, text || response.statusText) || `${operation} failed: ${response.status}`,
      errorCode(parsed),
      response.status,
      Boolean(errorDetail(parsed, '')),
    );
  }
  return unwrap<T>(operation, parsed);
}

export function getOp<T>(operation: string, query: Record<string, string> = {}): Promise<T> {
  return readThroughDrops(() => request<T>('GET', operation, {}, 'operations', query));
}

export function postOp<T>(operation: string, payload: Record<string, unknown> = {}): Promise<T> {
  return changeOnce(() => request<T>('POST', operation, payload));
}

/** A read that needs a payload, so it goes as a POST: it changes nothing and may be asked again. */
export function postReadOp<T>(operation: string, payload: Record<string, unknown> = {}): Promise<T> {
  return readThroughDrops(() => request<T>('POST', operation, payload));
}

export function postPublicOp<T>(operation: string, payload: Record<string, unknown> = {}): Promise<T> {
  return changeOnce(() => request<T>('POST', operation, payload, 'public'));
}

export function getPublicOp<T>(operation: string, query: Record<string, string> = {}): Promise<T> {
  return readThroughDrops(() => request<T>('GET', operation, {}, 'public', query));
}

/** W599: one small request that tells whether a list that could not be read can be read again. While a list is missing
 *  the page sends this instead of re-reading all six lists, so an outage costs one small request on a growing pause,
 *  not twenty-four every thirty seconds. It reads one of the missing lists itself — one attempt, no retry — exactly as
 *  the page's own read asks it (`query` carries the same parameters, e.g. `invocation_policies: 'omit'`), so it is the
 *  light read the list uses and asks the right server in both cases: the Hub's own app (which answers 502, 503 or 504
 *  while it restarts), not the platform behind it (which keeps answering a reload of the app). The time limit sits far
 *  above a slow but working read (finding 3), so a list that answers late still counts as read. A real HTTP answer —
 *  even a refusal — means the list can be read again; a lost request or a gateway page (502, 503, 504) means away. */
export async function probeOperationReachable(
  operation: string,
  query: Record<string, string> = {},
  timeoutMs: number = MISSING_PROBE_TIMEOUT_MS,
): Promise<boolean> {
  const controller = new AbortController();
  const timeout = window.setTimeout(() => controller.abort(), timeoutMs);
  try {
    const target = new URL(apiUrl('operations', operation), window.location.origin);
    Object.entries(query).forEach(([key, value]) => target.searchParams.set(key, value));
    const response = await fetch(target.toString(), {
      method: 'GET',
      credentials: 'include',
      cache: 'no-store',
      headers: settings.authHeaders({ Accept: 'application/json' }),
      signal: controller.signal,
    });
    return ![502, 503, 504].includes(response.status);
  } catch {
    return false;
  } finally {
    window.clearTimeout(timeout);
  }
}
