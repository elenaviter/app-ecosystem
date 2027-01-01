// Mounted check: the real DelegatedAccessPanel and store, opened on the request of a device login. ?kind=machine is a
// computer joining as its person's own (its short page), ?kind=worker an agent its person started (the short page with
// what it may do), ?kind=agent the same with an account to choose (the whole editor), ?kind=many a worker that asks for
// much, ?kind=through one whose service is reached through another service, and ?kind=browser the whole editor for a
// client that returns to its own address (no device code).
// The request has the form a server gave a real agent's sign-in: the service's key is the pattern its catalog declares,
// the entry is empty, a client of several services gets the whole catalog, and the asked scope, for which no account
// stands, is listed as unresolved.
import { createRoot } from 'react-dom/client'
import { Provider } from 'react-redux'

import { setConnectionsCallOperation } from '../../src/api/client'
import { noInvocationPolicies } from './invocation-policies'
import { store } from '../../src/app/store'
import { DelegatedAccessPanel } from '../../src/features/delegatedAccess/DelegatedAccessPanel'
import { loadDelegatedAccess } from '../../src/features/delegatedAccess/delegatedAccessSlice'
import '../../src/styles.css'

const R = '*/api/apps/*/library/public/mcp/library*'
const MAIL = '*/api/apps/*/mail/public/mcp/mail*'
const kind = new URLSearchParams(window.location.search).get('kind') || 'machine'
interface Row { resource: string; label: string; grants: string[]; managed_grants?: string[]; selectable_resources?: string[]
  operations: Array<{ name: string; label?: string; group?: string; grants: string[]; managed?: boolean }>
  operation_groups?: Array<{ group: string; label: string; order: number }> }
// A test may put an application's own request here, as its server answered it.
const given = (window as unknown as { __request?: { draft: Record<string, unknown>; resources: Row[] } }).__request
const isAgent = ['worker', 'many', 'agent', 'through'].includes(kind)
const groups = [{ group: 'loans', label: 'Loans', order: 10 }, { group: 'shelves', label: 'Shelves', order: 20 }, { group: 'house', label: 'The house', order: 30 }]
const library: Row = {
  resource: R, label: 'Library', grants: ['library:use', 'library:run', 'library:alone', 'library:own'], managed_grants: ['library:own'], operation_groups: groups,
  operations: [
    { name: 'shelf.add', label: 'Add a book', group: 'shelves', grants: ['library:use'] },
    { name: 'shelf.move', label: 'Move a book', group: 'shelves', grants: ['library:use'] },
    { name: 'loan.give', label: 'Lend a book', group: 'loans', grants: ['library:use'] },
    { name: 'house.close', label: 'Close the house', group: 'house', grants: ['library:own'], managed: true },
    { name: 'house.open', label: 'Open the house', group: 'house', grants: ['library:run'] },
    ...(kind === 'many' ? Array.from({ length: 90 }, (_, at) => ({ name: `task.${at}`, label: `Do task ${at + 1} of the library`, group: groups[at % 3].group, grants: ['library:use'] })) : []),
  ],
}
const resources = (): Row[] => given?.resources || (isAgent
  ? [library, ...(kind === 'through' ? [{ resource: '*/api/apps/*/door/public/mcp/door*', label: 'Door', grants: ['door:use', 'door:admin'], operations: [], selectable_resources: [R] }] : []), { resource: MAIL, label: 'Mail', grants: ['mail:send_as_you'], operations: [] }]
  : [{ resource: R, label: 'Library', grants: ['work:relay'], operations: [{ name: 'machine.register', grants: ['work:relay'] }] }])
const rights = isAgent ? ['library:use'] : ['work:relay']
const asked = isAgent ? library.operations.filter((row) => row.grants[0] === 'library:use' || row.managed).map((row) => row.name) : ['machine.register']
const metadata = isAgent ? { kdcube_credential_use: 'multi_resource', kdcube_machine_label: 'Lab Mac', kdcube_machine_id: 'lab-mac-01', kdcube_worker_alias: 'claude-first',
  kdcube_agent_provider: 'claude-code', kdcube_agent_account: { account_id: 'a-1', email: 'person@example.com' } }
  : kind === 'machine' ? { kdcube_machine_label: 'Lab Mac', kdcube_machine_id: 'lab-mac-01' } : {}
const scopes = [kind === 'machine' ? 'work:profile:machine' : isAgent ? 'library:profile:helper' : 'work:relay']
const draft = () => given?.draft || ({
  ok: true, draft_id: 'draft-1', catalog_version: 'cat-1', card_revision: 0,
  grantor: { subject: 'person-1', label: 'Test person' },
  client: { client_id: 'dcr-client', client_name: 'Test client', client_metadata: metadata }, trusted: false,
  entry_door: { resource: isAgent ? '' : R, label: isAgent ? '' : 'Library', requested_grants: scopes, operations: [] },
  oauth: { redirect_uri: 'https://client.example/cb', redirect_host: 'client.example', requested_scopes: scopes },
  ...(kind === 'browser' ? {} : { device_authorization: { user_code: 'ABCD-EFGH' } }),
  account_requirements: { providers: [], unresolved_claims: scopes, has_gap: false,
    choices: kind === 'agent' ? [{ label: 'Whose mail', options: [] }] : [] },
  catalog_scope: isAgent ? { mode: 'full', resources: [] } : { mode: 'entry', resources: [R] },
  selection_source: 'request',
  selection: {
    label: 'Test client', resource_grants: { [R]: rights },
    resource_operations: { [R]: asked },
    invocation_policies: { [R]: Object.fromEntries(asked.map((name) => [name, 'always'])) },
    properties: {}, named_service_operations: {}, account_scope: {}, catalog_row_by_resource: { [R]: R },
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
    // the server is away for a moment, as while it is reloaded
    if (w.__away) return new Response('<html>Bad gateway</html>', { status: 502, headers: { 'Content-Type': 'text/html' } })
    decisions.push(sent)
    // the decision counts, and its answer is lost once on the way
    if (w.__loseAnswer) { w.__loseAnswer = false; throw new TypeError('Failed to fetch') }
    return json({ ok: true, redirect_url: '#decided' })
  }
  return realFetch(input, init)
}

setConnectionsCallOperation(async (_method, operation, data) => {
  if (operation === 'delegated_invocation_policies_read') return noInvocationPolicies(data)
  if (operation === 'delegated_access_list') {
    return { ok: true, platform_user_id: 'person-1', items: [], grant_options: given ? given.resources.flatMap((row) => row.grants.map((grant) => ({ grant })))
      : ['work:relay', 'library:use', 'library:run', 'library:own'].map((grant) => ({ grant })).concat([
        { grant: 'library:alone', label: 'Hold the keys' }, { grant: 'mail:send_as_you', label: 'Send mail as you' }] as never), resources: resources(),
      // ?projects=1: a server where some project may share accounts and servers
      ...(new URLSearchParams(window.location.search).has('projects') ? { project_accounts: true, project_accounts_taken_out: false } : {}) } as never
  }
  return { ok: true } as never
})

store.dispatch(loadDelegatedAccess())
createRoot(document.getElementById('root')!).render(
  <Provider store={store}>
    <DelegatedAccessPanel openParams={{ oauth_consent: 'draft-1' }} />
  </Provider>,
)
