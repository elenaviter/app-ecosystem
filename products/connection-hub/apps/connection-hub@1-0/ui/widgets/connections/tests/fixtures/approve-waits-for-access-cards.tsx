// Mounted check: the real DelegatedAccessPanel and store, opened on a consent card. The consent request answers
// at once; the access-cards list, which carries the service catalog, answers only when the test calls
// window.__answerList('ok' | 'fail'). The catalog marks one requested operation as managed by the application, so a
// Card built with the catalog leaves it out and one built without it does not.
import { createRoot } from 'react-dom/client'
import { Provider } from 'react-redux'

import { setConnectionsCallOperation } from '../../src/api/client'
import { noInvocationPolicies } from './invocation-policies'
import { store } from '../../src/app/store'
import { DelegatedAccessPanel } from '../../src/features/delegatedAccess/DelegatedAccessPanel'
import { loadDelegatedAccess } from '../../src/features/delegatedAccess/delegatedAccessSlice'
import '../../src/styles.css'

const R = 'https://board.example/mcp/problem_board'
const resources = [{
  resource: R, label: 'Problem Board', grants: ['work:relay'],
  operations: [
    { name: 'machine.register', grants: ['work:relay'] },
    { name: 'project.github.use', grants: ['work:relay'], managed: true },
  ],
}]
const draft = {
  ok: true, draft_id: 'draft-1', catalog_version: 'cat-1', card_revision: 0,
  grantor: { subject: 'person-1', label: 'Test person' },
  client: { client_id: 'dcr-client', client_name: 'Test client' }, trusted: false,
  entry_door: { resource: R, label: 'Problem Board', requested_grants: ['work:relay'], operations: [] },
  oauth: { redirect_uri: 'https://client.example/cb', redirect_host: 'client.example', requested_scopes: ['work:relay'] },
  account_requirements: { providers: [], choices: [], unresolved_claims: [], has_gap: false },
  catalog_scope: { mode: 'entry', resources: [R] },
  selection_source: 'request',
  selection: {
    label: 'Test client', resource_grants: { [R]: ['work:relay'] },
    resource_operations: { [R]: ['machine.register', 'project.github.use'] },
    invocation_policies: { [R]: { 'machine.register': 'always', 'project.github.use': 'always' } },
    named_service_operations: {}, account_scope: {}, catalog_row_by_resource: {},
  },
}

const decisions: unknown[] = []
const w = window as unknown as Record<string, unknown>
w.__decisions = decisions
const realFetch = window.fetch.bind(window)
window.fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
  const url = String(input instanceof Request ? input.url : input)
  if (url.includes('oauth/authorize/consent/draft')) {
    return new Response(JSON.stringify(draft), { status: 200, headers: { 'Content-Type': 'application/json' } })
  }
  if (url.includes('oauth/authorize/consent/decision')) {
    decisions.push(JSON.parse(String(init?.body || '{}')).data)
    return new Response(JSON.stringify({ ok: true, redirect_url: '#approved' }), {
      status: 200, headers: { 'Content-Type': 'application/json' },
    })
  }
  return realFetch(input, init)
}

let answerList: (mode: 'ok' | 'fail') => void = () => {}
w.__answerList = (mode: 'ok' | 'fail') => answerList(mode)
setConnectionsCallOperation(async (_method, operation, data) => {
  if (operation === 'delegated_invocation_policies_read') return noInvocationPolicies(data)
  if (operation === 'delegated_access_list') {
    const mode = await new Promise<'ok' | 'fail'>((resolve) => { answerList = resolve })
    if (mode === 'fail') throw new Error('delegated_access_list failed: 503')
    return { ok: true, platform_user_id: 'person-1', items: [], grant_options: [{ grant: 'work:relay' }], resources } as never
  }
  return { ok: true } as never
})

store.dispatch(loadDelegatedAccess())
createRoot(document.getElementById('root')!).render(
  <Provider store={store}>
    <DelegatedAccessPanel openParams={{ oauth_consent: 'draft-1' }} />
  </Provider>,
)
