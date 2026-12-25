// Mounted check: the page that asks an owner or admin once, with what the Hub answers.
// ?several=1: two accounts; ?refused=<code>: the answer refuses.
import { createRoot } from 'react-dom/client'

import { setConnectionsCallOperation } from '../../src/api/client'
import { ProjectAccountsPage } from '../../src/features/projectAccounts/ProjectAccountsPage'
import '../../src/styles.css'

const query = new URLSearchParams(window.location.search)
const accounts = [
  { provider_id: 'google', name: 'team@library.example', rights: ['docs:read', 'docs:write', 'mail:draft'] },
  ...(query.has('several') ? [{ provider_id: 'google', name: 'choir@library.example', rights: ['docs:read'] }] : []),
]
const sent: unknown[] = []
Object.assign(window, { __sent: sent })
setConnectionsCallOperation(async (_method: string, operation: string, payload: any) => {
  if (operation === 'project_account_question_read') {
    return { ok: true, project_title: 'Street library', accounts } as any
  }
  sent.push(payload)
  if (query.has('refused')) return { ok: false, error: query.get('refused') } as any
  return { ok: true, allowed: payload.allow, project_ref: 'work:project:fixture' } as any
})
createRoot(document.getElementById('root')!).render(<ProjectAccountsPage question="q" />)
