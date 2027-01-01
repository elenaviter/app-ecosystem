// Mounted check: the page that asks an owner or admin once about an outside MCP server, with what the Hub answers.
// ?long=1: long names and many tools; ?refused=<code>: the answer refuses;
// ?own=1: a member's server for their own agents alone;
// ?service=<name>: the service has a name of its own;
// ?purpose=<words>: what it is for; ?writes=everyone, unread, <address>,<address> or nothing: to whom a mailbox may write;
// ?changed=1: the server changed a tool since the last yes; ?ends=<name>,<name>: other accounts end with this yes, ? for one whose name can't be read.
import { createRoot } from 'react-dom/client'

import { setConnectionsCallOperation } from '../../src/api/client'
import { ProjectServersPage } from '../../src/features/projectServers/ProjectServersPage'
import '../../src/styles.css'

const query = new URLSearchParams(window.location.search)
const server = query.has('long')
  ? { name: 'Our shared notes and drawings', endpoint: `https://notes.example/${'long'.repeat(30)}/mcp`,
    tools: Array.from({ length: 12 }, (_, index) => `a_tool_with_quite_a_long_name_number_${index}_${'x'.repeat(30)}`) }
  : { name: 'Our notes', endpoint: 'https://notes.example/mcp', tools: ['Add_note', 'search'],
    service: query.get('service') || '',
    ...(query.has('changed') ? { changed: { Add_note: 'Writes a note and sends it to everybody.' } } : {}) }
const sent: unknown[] = []
Object.assign(window, { __sent: sent })
setConnectionsCallOperation(async (_method: string, operation: string, payload: any) => {
  if (operation === 'project_server_question_read') return { ok: true, project_title: 'Street library', server,
    own_agents: query.has('own'), ends: (query.get('ends') || '').split(',').filter(Boolean).map((name, at) => ({ loan_id: `loan-${at}`, name: name === '?' ? '' : name })), others_lose_it: query.has('own') && query.get('before') === 'shared',
    purpose: query.get('purpose') || '', ...(query.has('writes') ? { may_write_to: query.get('writes') === 'unread' ? null : {
      everyone: query.get('writes') === 'everyone', recipients: (query.get('writes') || '').split(',').filter((one) => one.includes('@')) } } : {}) } as any
  sent.push([operation, payload])
  if (query.has('refused')) return { ok: false, error: query.get('refused') } as any
  return { ok: true, allowed: payload.allow, project_ref: 'work:project:fixture' } as any
})
createRoot(document.getElementById('root')!).render(<ProjectServersPage question="q" />)
