// A person with 40 Cards: the real panel and store, the Hub a recording bridge. The list carries no invocation policies,
// as the server answers it for `invocation_policies=omit`; each Card's `write` is allowed once.
// ?open=card-30 opens that Card. Policy reads wait for
// window.__answerPolicies(true | false); later ones are answered at once.
import { createRoot } from 'react-dom/client'
import { Provider } from 'react-redux'

import { setConnectionsCallOperation } from '../../src/api/client'
import { store } from '../../src/app/store'
import { DelegatedAccessPanel } from '../../src/features/delegatedAccess/DelegatedAccessPanel'
import { loadDelegatedAccess } from '../../src/features/delegatedAccess/delegatedAccessSlice'
import '../../src/styles.css'

const open = new URLSearchParams(window.location.search).get('open') || ''
const RES = 'https://svc.example.test/mcp'
const cards = Array.from({ length: 40 }, (_, index) => ({
  access_id: `card-${index}`, source: 'manual', card_kind: 'automation', state: 'active', label: `Token ${index}`,
  client_id: `manual:card-${index}`, grantor_subject: 'person-1', delegate_subject: 'person-1', card_revision: 4,
  catalog_version: 'cat-1', created_at: 1_760_000_000 + index, expires_at: 1_960_000_000,
  resource_grants: { [RES]: ['svc:read'] }, resource_operations: { [RES]: ['read', 'write'] }, account_scope: {},
  properties: {}, composition_mode: '',
}))
const policy = (accessId: string) => ({
  policy_id: `policy-${accessId}`, mode: 'once', revision: 1, state: 'available', remaining: 1,
  authority: { access_id: accessId, resource: RES, surface: 'outer', operation: 'write' },
})

const w = window as unknown as Record<string, unknown>
const calls: Array<{ method: string, operation: string, data: Record<string, unknown> }> = []
w.__calls = calls
w.__reload = () => store.dispatch(loadDelegatedAccess())
let answer: (ok: boolean) => void = () => {}
let held: Promise<boolean> | null = new Promise<boolean>((resolve) => { answer = resolve })
w.__answerPolicies = (ok: boolean) => { answer(ok); held = null }

setConnectionsCallOperation(async (method, operation, data) => {
  calls.push({ method, operation, data: JSON.parse(JSON.stringify(data || {})) })
  if (operation === 'delegated_access_list') {
    return { ok: true, platform_user_id: 'person-1', items: cards, grant_options: [{ grant: 'svc:read' }],
      resources: [{ resource: RES, label: 'Service', grants: ['svc:read'],
        operations: ['read', 'write'].map((name) => ({ name, grants: ['svc:read'] })) }] } as never
  }
  if (operation === 'delegated_invocation_policies_read') {
    if (held && !(await held)) return { ok: false, status: 503, error: 'unavailable' } as never
    const ids = (data?.access_ids || []) as string[]
    return { ok: true, invocation_policies: Object.fromEntries(ids.map((id) => [id, [policy(id)]])) } as never
  }
  return { ok: true } as never
})

store.dispatch(loadDelegatedAccess())
createRoot(document.getElementById('root')!).render(
  <Provider store={store}>
    <DelegatedAccessPanel openParams={open ? { access_id: open } : undefined} />
  </Provider>,
)
