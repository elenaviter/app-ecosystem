// Mounted check: the real DelegatedAccessPanel and store, opened on a consent card, with a server that refuses
// Approve as the platform does when the service catalog moved after the page was shown: 409 consent_catalog_changed,
// and the request stays open. The test moves the catalog with window.__moveCatalog(); the consent request and the
// access-cards list then answer with the new version and a renamed resource, so the page can show the current choices.
import { createRoot } from 'react-dom/client'
import { Provider } from 'react-redux'

import { setConnectionsCallOperation } from '../../src/api/client'
import { noInvocationPolicies } from './invocation-policies'
import { store } from '../../src/app/store'
import { DelegatedAccessPanel } from '../../src/features/delegatedAccess/DelegatedAccessPanel'
import { loadDelegatedAccess } from '../../src/features/delegatedAccess/delegatedAccessSlice'
import '../../src/styles.css'

const R = 'https://board.example/mcp/problem_board'
// ?managed=1: the request also asks for operations only the application itself may give, among many others.
const managed = new URLSearchParams(window.location.search).has('managed')
// ?agent=1: somebody's first agent, on a server where some project may use accounts.
const agent = new URLSearchParams(window.location.search).has('agent')
const MANY = Array.from({ length: 60 }, (_, n) => `project.read_${n}`)
const extra = managed ? [...MANY, 'project.people.invite', 'project.import'] : agent ? ['project.read', 'project.write'] : []
const catalog = { version: 'cat-1', label: 'Problem Board' }
const resources = () => [{
  resource: R, label: catalog.label, grants: ['work:relay'],
  operations: [{ name: 'machine.register', grants: ['work:relay'] },
    ...extra.map((name) => ({ name, grants: ['work:relay'], ...(agent || MANY.includes(name) ? {} : { managed: true }) }))],
}]
const draft = () => ({
  ok: true, draft_id: 'draft-1', catalog_version: catalog.version, card_revision: 0,
  grantor: { subject: 'person-1', label: 'Test person' },
  client: { client_id: 'dcr-client', client_name: 'Test client' }, trusted: false,
  entry_door: { resource: R, label: catalog.label, requested_grants: ['work:relay'], operations: [] },
  oauth: { redirect_uri: 'https://client.example/cb', redirect_host: 'client.example', requested_scopes: ['work:relay', ...(agent ? ['work:read'] : [])] },
  ...(agent ? { device_authorization: { user_code: 'ABCD-EFGH' } } : {}),
  account_requirements: { providers: [], choices: [], unresolved_claims: [], has_gap: false },
  catalog_scope: { mode: 'entry', resources: [R] },
  selection_source: 'request',
  selection: {
    label: 'Test client', resource_grants: { [R]: ['work:relay'] },
    resource_operations: { [R]: ['machine.register', ...extra] },
    invocation_policies: { [R]: Object.fromEntries(['machine.register', ...extra].map((name) => [name, 'always'])) },
    named_service_operations: {}, account_scope: {}, catalog_row_by_resource: {},
  },
})

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), {
  status, headers: { 'Content-Type': 'application/json' },
})
const decisions: Array<Record<string, unknown>> = []
const chosen: unknown[] = []
const w = window as unknown as Record<string, unknown>
w.__decisions = decisions
w.__chosen = chosen
w.__reads = { draft: 0, list: 0 }
const reads = w.__reads as { draft: number; list: number }
w.__moveCatalog = () => {
  catalog.version = 'cat-2'
  catalog.label = 'Problem Board, current'
}
const realFetch = window.fetch.bind(window)
window.fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
  const url = String(input instanceof Request ? input.url : input)
  if (url.includes('oauth/authorize/consent/draft')) {
    reads.draft += 1
    return json(draft())
  }
  if (url.includes('oauth/authorize/consent/decision')) {
    const sent = JSON.parse(String(init?.body || '{}')).data as Record<string, unknown>
    decisions.push(sent)
    if (sent.expected_catalog_version !== catalog.version) {
      return json({
        error: 'consent_catalog_changed',
        error_description: 'What can be allowed changed after this page was shown. Reload the page to see the current choices.',
        expected_catalog_version: sent.expected_catalog_version,
        active_catalog_version: catalog.version,
      }, 409)
    }
    // the platform's rule: one mode for each selected operation, and no other; ?refuse=1 answers as it does otherwise
    const keys = (value: unknown) => JSON.stringify(Object.entries(value as Record<string, unknown>)
      .map(([resource, ops]) => [resource, (Array.isArray(ops) ? ops : Object.keys(ops as object)).slice().sort()]))
    if (keys(sent.resource_operations) !== keys(sent.invocation_policies) || w.__refuse) {
      return json({
        error: 'oauth_consent_invocation_policy_invalid',
        error_description: 'Every selected operation requires Once or Always.',
      }, 400)
    }
    return json({ ok: true, redirect_url: '#approved' })
  }
  return realFetch(input, init)
}

setConnectionsCallOperation(async (_method, operation, data) => {
  if (operation === 'delegated_invocation_policies_read') return noInvocationPolicies(data)
  if (operation === 'delegated_access_list') {
    reads.list += 1
    return { ok: true, platform_user_id: 'person-1', items: [], grant_options: [{ grant: 'work:relay' }], resources: resources(),
      ...(agent ? { project_accounts: true, project_accounts_taken_out: false } : {}) } as never
  }
  if (operation === 'project_account_switch_choose') chosen.push([decisions.length, data])
  return { ok: true } as never
})

store.dispatch(loadDelegatedAccess())
createRoot(document.getElementById('root')!).render(
  <Provider store={store}>
    <DelegatedAccessPanel openParams={{ oauth_consent: 'draft-1' }} />
  </Provider>,
)
