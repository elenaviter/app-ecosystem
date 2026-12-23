// Mounted check: the real DelegatedAccessPanel and store, opened on the request of a device login. ?kind=machine is a
// computer joining as its person's own (the short page), ?kind=agent any other device login (the full composer), and
// ?kind=browser the same composer for a client that returns to its own address instead (no device code).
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
const resources = () => [{
  resource: R, label: catalog.label, grants: ['work:relay'],
  operations: [{ name: 'machine.register', grants: ['work:relay'] }],
}]
const draft = () => ({
  ok: true, draft_id: 'draft-1', catalog_version: catalog.version, card_revision: 0,
  grantor: { subject: 'person-1', label: 'Test person' },
  client: { client_id: 'dcr-client', client_name: 'Test client',
    client_metadata: kind === 'machine' ? { kdcube_machine_label: 'Lab Mac', kdcube_machine_id: 'lab-mac-01' } : {} }, trusted: false,
  entry_door: { resource: R, label: catalog.label, requested_grants: ['work:relay'], operations: [] },
  oauth: { redirect_uri: 'https://client.example/cb', redirect_host: 'client.example', requested_scopes: [kind === 'machine' ? 'work:profile:machine' : 'work:relay'] },
  ...(kind === 'browser' ? {} : { device_authorization: { user_code: 'ABCD-EFGH' } }),
  account_requirements: { providers: [], choices: [], unresolved_claims: [], has_gap: false },
  catalog_scope: { mode: 'entry', resources: [R] },
  selection_source: 'request',
  selection: {
    label: 'Test client', resource_grants: { [R]: ['work:relay'] },
    resource_operations: { [R]: ['machine.register'] },
    invocation_policies: { [R]: { 'machine.register': 'always' } },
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
