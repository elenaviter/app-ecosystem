// The real External MCP panel and store, with a server that asks before a client secret is sent.
import { createRoot } from 'react-dom/client'
import { Provider } from 'react-redux'
import { setConnectionsCallOperation } from '../../src/api/client'
import { store } from '../../src/app/store'
import '../../src/styles.css'
import { RemoteMcpPanel } from '../../src/features/remoteMcp/RemoteMcpPanel'
import { loadRemoteMcpConnectors } from '../../src/features/remoteMcp/remoteMcpSlice'

const starts: Record<string, unknown>[] = []
const w = window as unknown as Record<string, unknown>
w.__starts = starts
w.__hosts = ['auth.example.test']
const connector = {
  connector_id: 'mcp_1', label: 'Records', endpoint: 'https://mcp.example.test/mcp', transport: 'streamable-http',
  resource: 'r', revision: 7, state: 'active', credential_mode: 'oauth', credential_present: true, tools: [],
}
setConnectionsCallOperation(async (_method, operation, data) => {
  // ?new= and ?known= : what the server says of a new app, and of the one this account was made with
  const says = (name: string) => { const address = new URLSearchParams(window.location.search).get(name); return address ? { oauth_callback_url: address } : {} }
  if (operation === 'remote_mcp_connectors_list') return { ok: true, ...says('new'), items: [{ ...connector, ...says('known') }] } as never
  if (operation === 'remote_mcp_connector_start_oauth') {
    const sent = data as { oauth_client?: { confirmed_secret_hosts?: string[] } }
    starts.push(JSON.parse(JSON.stringify(sent)))
    const hosts = w.__hosts as string[]
    if (JSON.stringify(sent.oauth_client?.confirmed_secret_hosts) !== JSON.stringify(hosts)) {
      return {
        ok: false, error: 'oauth_client_secret_host_unconfirmed', status: 400,
        message: 'The client secret would be sent elsewhere.', details: { secret_hosts: hosts },
      } as never
    }
    return { ok: true, authorize_url: `${window.location.origin}/tests/fixtures/none.html` } as never
  }
  return { ok: true, items: [] } as never
})

store.dispatch(loadRemoteMcpConnectors())
createRoot(document.getElementById('root')!).render(
  <Provider store={store}>
    <RemoteMcpPanel />
  </Provider>,
)
