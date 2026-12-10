// W1347 fixture: a panel shaped like the operator's screenshots (people, GitHub access, repositories, a typed field),
// rendered by React, with window hooks to re-render, toggle Anonymize and feed values the way the app meets them.
import React, { useState } from 'react'
import { createRoot } from 'react-dom/client'
import { collectShown, setAnonymize, startAnonymize } from '../../src/features/anonymize/anonymizeState'

type Panel = { email: string; login: string; repo: string; note: string; typed: string; unrelated?: number }
declare global { interface Window { __rerender: (next: Partial<Panel>) => void; __anonymize: (on: boolean) => void; __collect: (value: unknown) => void; __typed: () => string } }

let typedValue = ''
function App() {
  const [panel, setPanel] = useState<Panel>({ email: 'ana.dev@corp.example', login: 'octo-dev', repo: 'octo-org/applications',
    note: 'Ask ana.dev@corp.example; the key kdcube.display.anonymize stays.', typed: 'ana.dev@corp.example' })
  window.__rerender = (next) => setPanel((current) => ({ ...current, ...next }))
  typedValue = panel.typed
  return <section>
    <p className="who" title={`Signed in as ${panel.email}`}>{panel.email}</p>
    <p className="gh">GitHub access: <strong>{panel.login}</strong> on <a href={`https://github.com/${panel.repo}`}>{panel.repo}</a></p>
    <p className="note">{panel.note}</p>
    <input className="typed" aria-label="Commit email" value={panel.typed} onChange={(event) => setPanel((current) => ({ ...current, typed: event.target.value }))} />
  </section>
}
window.__anonymize = setAnonymize
window.__collect = collectShown
window.__typed = () => typedValue
startAnonymize(document.body)
collectShown({ access: { login: 'octo-dev', repository: 'octo-org/applications' } })
createRoot(document.getElementById('root')!).render(<App />)
