// W755 mounted check: the real DelegatedAccessPanel and store; the Hub is a recording bridge. One caller Card
// (a manual token) holds `read` and `write`; the catalog offers read, write and delete. ?answer= picks the Save answer:
// ok (default), refused, unchanged, mode_required (invocation_mode_required), stale (a revision conflict),
// catalog (the catalog version is not the newest),
// lost (the first answer never arrives; the Hub had written r5, so Save pressed again is refused as stale).
// ?project=on|off: the Card of an agent in a project, with the switch for the project's accounts.
// ?card=agent&family=1: the hosted Agent Card also holds one of the owner's MCP connectors, listed under the
// "My MCP connectors" discovery container that the Hub names as a family root (never Card authority).
import { createRoot } from 'react-dom/client'
import { Provider } from 'react-redux'

import { setConnectionsCallOperation } from '../../src/api/client'
import { noInvocationPolicies } from './invocation-policies'
import { store } from '../../src/app/store'
import { DelegatedAccessPanel } from '../../src/features/delegatedAccess/DelegatedAccessPanel'
import { loadDelegatedAccess } from '../../src/features/delegatedAccess/delegatedAccessSlice'
import '../../src/styles.css'

const params = new URLSearchParams(window.location.search)
const answer = params.get('answer') || 'ok'
const hosted = params.get('card') === 'agent'
const family = hosted && params.get('family') === '1'
const RES = 'https://svc.example.test/mcp'
const ROUTE = '*/api/integrations/bundles/*/*/connection-hub@1-0/public/mcp/remote_mcp_proxy*'
const CONNECTOR = 'urn:connection-hub:remote-mcp:mcp_0123456789abcdef01234567'
const target = 'urn:kdcube:app:tenant-a:project-a:assistant%401-0:worker'
const selection = { schema: 'connection_hub.agent_capability_policy.v1', resource: target,
  capabilities: { tools: ['tool.z%2Fread', 'tool.a%20write'], empty: [] } }
const controlAuthority = {
  resource_grants: { [RES]: ['svc:read'] },
  resource_operations: { [RES]: ['read', 'write', 'delete'] },
  named_service_operations: {}, account_scope: {},
  properties: {
    'kdcube.agent_capability_authority': selection,
    'connection_hub.control_snapshot': { schema: 'connection_hub.control_snapshot.v1',
      mode: 'exact', state: 'exact', basis_catalog_version: 'cat-1' },
  },
}
const card = {
  access_id: 'card-1', source: 'manual', card_kind: 'automation', state: 'active', label: 'Build token',
  client_id: 'manual:card-1', grantor_subject: 'person-1', delegate_subject: 'person-1', card_revision: 4,
  catalog_version: 'cat-1', created_at: 1_760_000_000, expires_at: 1_960_000_000,
  resource_grants: { [RES]: ['svc:read'] }, resource_operations: { [RES]: ['read', 'write'] }, account_scope: {},
  properties: {}, composition_mode: '',
  ...(params.has('project') ? { project_accounts_on: params.get('project') === 'on' } : {}),
  ...(params.has('none-now') ? { project_accounts_none_now: true } : {}),
  ...(hosted ? {
    source: 'agent', card_kind: 'agent', client_id: 'kdcube-agent:assistant@1-0:worker',
    properties: { 'kdcube.agent_capability_selection': selection }, composition_mode: 'and',
    control_card: { state: 'active', composition_mode: 'and',
      authority: { ...controlAuthority, resource_operations: { [RES]: ['read', 'write'] } },
      control_authority: controlAuthority,
      binding: { control_id: 'descriptor-control-1', issuer_kind: 'kdcube_agent_descriptor',
        issuer_ref: target, control_revision: 2 } },
  } : {}),
  ...(family ? {
    resource_grants: { [RES]: ['svc:read'], [CONNECTOR]: ['external_mcp:use'] },
    resource_operations: { [RES]: ['read', 'write'], [CONNECTOR]: ['records.search'] },
    resource_family_roots: [ROUTE],
  } : {}),
}
const catalog = {
  resource: RES, label: 'Service', grants: ['svc:read'],
  operations: ['read', 'write', 'delete'].map((name) => ({ name, grants: ['svc:read'] })),
}
const familyRows = family ? [
  { resource: ROUTE, label: 'My MCP connectors', grants: ['external_mcp:use'], resource_selection: true,
    selectable_resources: [CONNECTOR] },
  { resource: CONNECTOR, label: 'External MCP: Records', kind: 'remote_mcp', grants: ['external_mcp:use'],
    operations: [{ name: 'records.search', grants: ['external_mcp:use'] }] },
] : []
const calls: Array<{ operation: string, data: Record<string, unknown> }> = []
;(window as unknown as Record<string, unknown>).__calls = calls

setConnectionsCallOperation(async (_method, operation, data) => {
  if (operation === 'delegated_invocation_policies_read') return noInvocationPolicies(data)
  calls.push({ operation, data: JSON.parse(JSON.stringify(data || {})) })
  if (operation === 'delegated_access_list') {
    return { ok: true, platform_user_id: 'person-1', items: [card],
      grant_options: [{ grant: 'svc:read' }, ...(family ? [{ grant: 'external_mcp:use' }] : [])],
      resources: [catalog, ...familyRows] } as never
  }
  if (hosted && operation === 'control_card_get' && data?.control_id === 'descriptor-control-1') {
    return { ok: true, access: { ...controlAuthority,
      access_id: 'descriptor-control-1', source: 'control', card_kind: 'control', state: 'active',
      label: 'Hosted agent Control', grantor_subject: 'person-1', card_revision: 2,
      catalog_version: 'cat-1', credentialless: true,
    }, resources: [catalog] } as never
  }
  if (operation === 'delegated_access_update') {
    const saves = calls.filter((call) => call.operation === 'delegated_access_update').length
    // The real backend's property check remains strict. This recording bridge
    // lets the mounted browser prove the permission-only request omits a
    // reconstructed map; backend transaction qualification is a separate gate.
    if (hosted && data?.properties !== undefined
        && JSON.stringify(data.properties) !== JSON.stringify(card.properties)) {
      return { ok: false, status: 409, error: 'managed_card_edit_fields_unsupported',
        message: 'managed_card_edit_fields_unsupported' } as never
    }
    if (answer === 'refused') return { ok: false, status: 409, error: 'card_plan_selection_invalid', message: 'Refused by the project: card_plan_selection_invalid.' } as never
    if (answer === 'unchanged') return { ok: true, unchanged: true, card_revision: 4, access: card } as never
    if (answer === 'mode_required') return { ok: false, status: 409, error: 'invocation_mode_required', operations: [{ resource: RES, operation: 'write' }] } as never
    if (answer === 'catalog') return { ok: false, status: 409, error: 'consent_catalog_changed', message: 'catalog moved' } as never
    if (answer === 'stale') return { ok: false, status: 409, error: 'delegated_card_revision_conflict', message: 'stale' } as never
    if (answer === 'lost' && saves === 1) throw new Error('Failed to fetch')
    if (answer === 'lost') return { ok: false, status: 409, error: 'delegated_card_revision_conflict', message: 'stale' } as never
    const saved = { ...card, card_revision: 5, ...(hosted ? {
      resource_grants: data?.resource_grants ?? card.resource_grants,
      resource_operations: data?.resource_operations ?? card.resource_operations,
      account_scope: data?.account_scope ?? card.account_scope,
    } : {}) }
    ;(window as unknown as Record<string, unknown>).__saved = saved
    return { ok: true, card_revision: 5, access: saved } as never
  }
  return { ok: true } as never
})

store.dispatch(loadDelegatedAccess())
createRoot(document.getElementById('root')!).render(
  <Provider store={store}>
    <DelegatedAccessPanel openParams={{ access_id: 'card-1' }} />
  </Provider>,
)
