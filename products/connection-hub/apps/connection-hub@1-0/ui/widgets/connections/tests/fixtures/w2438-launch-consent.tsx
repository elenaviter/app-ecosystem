// Mounted check (W2438): the real launch consent form, with a saved consent and two agents holding its places.
import { createRoot } from 'react-dom/client'

import { setConnectionsCallOperation } from '../../src/api/client'
import { AgentLaunchConsentPage } from '../../src/features/delegatedAccess/AgentLaunchConsentPage'
import '../../src/styles.css'

const scope = {
  machines: ['studio'], actions: ['run', 'approve', 'link'], capacity: 3, expires_at: null,
  accounts: [{ runtime: 'claude-code', account: 'ana@example.com' }, { runtime: 'codex', account: 'ben@example.com' }],
}
const sent: unknown[] = []
Object.assign(window, { __sent: sent })
setConnectionsCallOperation(async (_method: string, _operation: string, payload: any) => {
  sent.push(payload)
  return {
    ok: true, eligible: true, consent: { revision: 1, version: 'v1', scope: payload.scope || scope },
    machines: [{ host_id: 'studio', label: 'Studio Mac' }, { host_id: 'mini', label: 'Mini' }],
    in_use: [{ alias: 'ana', state: 'running' }, { alias: 'ben', state: 'running' }],
  } as any
})
createRoot(document.getElementById('root')!).render(
  <AgentLaunchConsentPage projectRef="work:project:fixture" projectName="Fixture" onClose={() => undefined} />,
)
