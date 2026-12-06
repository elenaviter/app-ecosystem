import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'

// Project Board's walk (6 Dec 2026): approving a machine joining as its person's own is one sentence and one button
// ("very clear, no technical skill"); the composer stays under Details and the same form is what Approve saves.
// claude-e-main's review: the short page only for a draft that requests exactly the machine profile, decided from the
// draft and the selection, never the client's metadata claim; and it names the host too.
const panel = readFileSync(new URL('../src/features/delegatedAccess/DelegatedAccessPanel.tsx', import.meta.url), 'utf8')
const source = panel.slice(panel.indexOf('export const MACHINE_PROFILE_SCOPE'))

// The function, run as plain JavaScript (types stripped), so the decision itself is tested, not only its text.
const js = source
  .replace(/export /g, '')
  .replace(/: OAuthConsentDraft/g, '').replace(/: Record<string, string\[\]>/g, '').replace(/: string \| null/g, '')
  .replace(/: readonly string\[\]/g, '').replace(/ as Record<string, unknown>/g, '')
const { machineJoinName, MACHINE_PROFILE_OPERATIONS } = new Function(`${js}; return { machineJoinName, MACHINE_PROFILE_OPERATIONS }`)()

const R = 'https://board/mcp/problem_board'
const draft = (scopes, metadata = { kdcube_authorization_profile: 'machine', kdcube_machine_label: 'Lab Mac', kdcube_machine_id: 'lab-mac-01' }) =>
  ({ oauth: { requested_scopes: scopes }, client: { client_metadata: metadata } })

test('exactly the machine profile: one sentence naming the machine and its host', () => {
  assert.equal(machineJoinName(draft(['work:profile:machine']), { [R]: ['work:relay'] }, { [R]: MACHINE_PROFILE_OPERATIONS }),
    'Lab Mac (lab-mac-01)')
  assert.match(panel, /\{machineJoin\} wants to join the board as your machine\./)
  assert.match(panel, /<button className="btn" type="submit" form="oauth-card-form" disabled=\{busy \|\| oauthDecisionBusy \|\| !canSubmit\}>Approve<\/button>/)
  assert.match(panel, /<details className="oauth-machine-join__details">\s*<summary>Details<\/summary>\s*\{createPane\}/)
})

test('a draft that claims machine but asks for more gets the full composer', () => {
  const ops = { [R]: MACHINE_PROFILE_OPERATIONS }
  assert.equal(machineJoinName(draft(['work:profile:machine']), { [R]: ['work:relay', 'work:coordinate'] }, ops), null)
  assert.equal(machineJoinName(draft(['work:profile:machine']), { [R]: ['work:relay'] }, { [R]: [...MACHINE_PROFILE_OPERATIONS, 'plan.item.update'] }), null)
  assert.equal(machineJoinName(draft(['work:profile:worker']), { [R]: ['work:relay'] }, ops), null)
  assert.equal(machineJoinName(draft(['work:profile:machine', 'work:profile:worker']), { [R]: ['work:relay'] }, ops), null)
  assert.equal(machineJoinName(draft(['work:profile:machine']), { [R]: ['work:relay'], other: ['x'] }, ops), null)
  // the metadata never decides: a non-machine claim with the machine profile's exact request still names the machine
  assert.equal(machineJoinName(draft(['work:profile:machine'], {}), { [R]: ['work:relay'] }, ops), 'This machine')
})


test('with Details open there is still one pair of actions (claude-dev\'s shots)', () => {
  const css = readFileSync(new URL('../src/styles.css', import.meta.url), 'utf8')
  assert.match(css, /\.oauth-machine-join__details \.form-actions \{ display: none; \}/)
})
