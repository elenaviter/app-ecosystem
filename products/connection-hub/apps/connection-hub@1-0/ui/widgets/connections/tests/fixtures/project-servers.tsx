// Mounted check: the page that asks an owner or admin once about an outside MCP server, with what the Hub answers.
// ?long=1: long names and many tools; ?refused=<code>: the answer refuses;
// ?changed=1: the server changed a tool since the last yes.
import { createRoot } from 'react-dom/client'

import { setConnectionsCallOperation } from '../../src/api/client'
import { ProjectServersPage } from '../../src/features/projectServers/ProjectServersPage'
import '../../src/styles.css'

const query = new URLSearchParams(window.location.search)
const server = query.has('long')
  ? { name: 'Our shared notes and drawings', endpoint: `https://notes.example/${'long'.repeat(30)}/mcp`,
    tools: Array.from({ length: 12 }, (_, index) => `a_tool_with_quite_a_long_name_number_${index}_${'x'.repeat(30)}`) }
  : { name: 'Our notes', endpoint: 'https://notes.example/mcp', tools: ['Add_note', 'search'],
    ...(query.has('changed') ? { changed: { Add_note: 'Writes a note and sends it to everybody.' } } : {}) }
const sent: unknown[] = []
Object.assign(window, { __sent: sent })
setConnectionsCallOperation(async (_method: string, operation: string, payload: any) => {
  if (operation === 'project_server_question_read') return { ok: true, project_title: 'Street library', server } as any
  sent.push([operation, payload])
  if (query.has('refused')) return { ok: false, error: query.get('refused') } as any
  return { ok: true, allowed: payload.allow, project_ref: 'work:project:fixture' } as any
})
createRoot(document.getElementById('root')!).render(<ProjectServersPage question="q" />)
