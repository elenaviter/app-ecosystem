// Mounted check: the real DelegatedAccessPanel and store, opened on the request of a device login. ?kind=machine is a
// computer joining as its person's own (the short page), ?kind=agent any other device login (the full composer),
// ?kind=worker and ?kind=coordinator an agent its person started (the short page with what it may do), and ?kind=browser the same composer for a client that returns to its own address instead (no device code).
import { createRoot } from 'react-dom/client'
import { Provider } from 'react-redux'

import { setConnectionsCallOperation } from '../../src/api/client'
import { store } from '../../src/app/store'
import { DelegatedAccessPanel } from '../../src/features/delegatedAccess/DelegatedAccessPanel'
import { loadDelegatedAccess } from '../../src/features/delegatedAccess/delegatedAccessSlice'
import '../../src/styles.css'

const R = 'https://board.example/mcp/problem_board'
const kind = new URLSearchParams(window.location.search).get('kind') || 'machine'
const catalog = { version: 'cat-1', label: 'Problem Board' }
// An agent's request with the application's groups; a test may put the board's own rows in __boardRow for a picture.
interface Row { grants: string[]; operations: Array<{ name: string; label?: string; group?: string; grants: string[]; managed?: boolean }>
  operation_groups?: Array<{ group: string; label: string; order: number }> }
const isAgent = kind === 'worker' || kind === 'coordinator'
const board = (window as unknown as { __boardRow?: Row }).__boardRow || {
  grants: ['work:relay', 'work:coordinate'],
  operation_groups: [{ group: 'work', label: 'Work', order: 20 }, { group: 'plan', label: 'Plan', order: 30 }, { group: 'project', label: 'Project', order: 70 }],
  operations: [
    { name: 'plan.item.create', label: 'Create an item', group: 'plan', grants: ['work:relay'] },
    { name: 'plan.item.update', label: 'Change an item', group: 'plan', grants: ['work:relay'] },
    { name: 'work.accept', label: 'Take work', group: 'work', grants: ['work:relay'] },
    { name: 'project.import', label: 'Import a project', group: 'project', grants: ['work:relay'], managed: true },
    { name: 'project.set_goal', label: 'Set the goal', group: 'project', grants: ['work:coordinate'] },
  ],
}
const asked = isAgent ? board.operations.filter((row) => row.grants.includes('work:relay')).map((row) => row.name) : ['machine.register']
const resources = () => [isAgent ? { resource: R, label: catalog.label, ...board } : {
  resource: R, label: catalog.label, grants: ['work:relay'],
  operations: [{ name: 'machine.register', grants: ['work:relay'] }],
}]
const draft = () => ({
  ok: true, draft_id: 'draft-1', catalog_version: catalog.version, card_revision: 0,
  grantor: { subject: 'person-1', label: 'Test person' },
  client: { client_id: 'dcr-client', client_name: 'Test client',
    client_metadata: isAgent ? { kdcube_machine_label: 'Lab Mac', kdcube_machine_id: 'lab-mac-01', kdcube_worker_alias: 'claude-first',
      kdcube_agent_provider: 'claude-code', kdcube_agent_account: { account_id: 'a-1', email: 'person@example.com' } }
      : kind === 'machine' ? { kdcube_machine_label: 'Lab Mac', kdcube_machine_id: 'lab-mac-01' } : {} }, trusted: false,
  entry_door: { resource: R, label: catalog.label, requested_grants: ['work:relay'], operations: [] },
  oauth: { redirect_uri: 'https://client.example/cb', redirect_host: 'client.example', requested_scopes: [{ machine: 'work:profile:machine', worker: 'work:profile:worker', coordinator: 'work:profile:first-coordinator' }[kind] || 'work:relay'] },
  ...(kind === 'browser' ? {} : { device_authorization: { user_code: 'ABCD-EFGH' } }),
  account_requirements: { providers: [], choices: [], unresolved_claims: [], has_gap: false },
  catalog_scope: { mode: 'entry', resources: [R] },
  selection_source: 'request',
  selection: {
    label: 'Test client', resource_grants: { [R]: ['work:relay'] },
    resource_operations: { [R]: asked },
    invocation_policies: { [R]: Object.fromEntries(asked.map((name) => [name, 'always'])) },
    named_service_operations: {}, account_scope: {}, catalog_row_by_resource: {},
  },
})

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), {
  status, headers: { 'Content-Type': 'application/json' },
})
const decisions: Array<Record<string, unknown>> = []
const w = window as unknown as Record<string, unknown>
w.__decisions = decisions
const realFetch = window.fetch.bind(window)
window.fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
  const url = String(input instanceof Request ? input.url : input)
  if (url.includes('oauth/authorize/consent/draft')) {
    return json(draft())
  }
  if (url.includes('oauth/authorize/consent/decision')) {
    const sent = JSON.parse(String(init?.body || '{}')).data as Record<string, unknown>
    decisions.push(sent)
    return json({ ok: true, redirect_url: '#decided' })
  }
  return realFetch(input, init)
}

setConnectionsCallOperation(async (_method, operation) => {
  if (operation === 'delegated_access_list') {
    return { ok: true, platform_user_id: 'person-1', items: [], grant_options: [{ grant: 'work:relay' }], resources: resources() } as never
  }
  return { ok: true } as never
})

store.dispatch(loadDelegatedAccess())
createRoot(document.getElementById('root')!).render(
  <Provider store={store}>
    <DelegatedAccessPanel openParams={{ oauth_consent: 'draft-1' }} />
  </Provider>,
)
