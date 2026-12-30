import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'

// the project host's walk: approving a machine joining as its person's own is one sentence and one button
// ("very clear, no technical skill"); the composer stays under Details and the same form is what Approve saves.
// The short page only for a draft that requests exactly the machine profile, decided from the
// draft and the selection, never the client's metadata claim; and it names the host too.
// Seen live (a walk of the board's Add a machine): the full composer showed for every real join, because
// the widget kept its own copy of the board's machine operations and the board's profile had grown. The profile is the
// board's: the widget now compares the selection with the Hub's own selection for that profile, never a copy.
const panel = readFileSync(new URL('../src/features/delegatedAccess/DelegatedAccessPanel.tsx', import.meta.url), 'utf8')
const source = panel.slice(panel.indexOf('export const MACHINE_PROFILE_SCOPE'), panel.indexOf('\n}\n', panel.indexOf('export function machineJoinName')) + 2)

// The function, run as plain JavaScript (types stripped), so the decision itself is tested, not only its text.
const js = source
  .replace(/export /g, '')
  .replace(/: OAuthConsentDraft/g, '').replace(/: Record<string, string\[\]>/g, '').replace(/: string \| null/g, '')
  .replace(/: readonly string\[\]/g, '').replace(/ as Record<string, unknown>/g, '')
const { machineJoinName } = new Function(`${js}; return { machineJoinName }`)()

const R = 'https://board/mcp/problem_board'
// The board's machine profile as its descriptor holds it today (9 operations); the widget must not know this list.
const PROFILE = ['machine.register', 'machine.attachments.list', 'machine.attach.request', 'machine.agent.report',
  'machine.agent.terminal.screen', 'project.core.serving.register', 'project.core.view.fail', 'project.core.view.publish',
  'project.github.use']
const draft = (scopes, { metadata = { kdcube_authorization_profile: 'machine', kdcube_machine_label: 'Lab Mac', kdcube_machine_id: 'lab-mac-01' },
  grants = { [R]: ['work:relay'] }, operations = { [R]: PROFILE } } = {}) =>
  ({ oauth: { requested_scopes: scopes }, client: { client_metadata: metadata }, selection: { resource_grants: grants, resource_operations: operations } })

test('exactly the machine profile: one sentence naming the machine and its host, its owner, Approve and Deny', () => {
  assert.equal(machineJoinName(draft(['work:profile:machine']), { [R]: ['work:relay'] }, { [R]: PROFILE }), 'Lab Mac (lab-mac-01)')
  assert.match(panel, /\{machineJoin\} wants to join as your machine\./)
  assert.match(panel, /\{oauthDraft\.grantor\.label \? <p className="oauth-machine-join__owner">Owner: \{oauthDraft\.grantor\.label\}<\/p> : null\}/)
  assert.match(panel, /<button className="btn" type="submit" form="oauth-card-form" disabled=\{busy \|\| oauthDecisionBusy \|\| !canSubmit\}>Approve<\/button>/)
  assert.match(panel, /onClick=\{cancelOAuthConsent\}>Deny<\/button>/)
  assert.match(panel, /<details className="oauth-machine-join__details">\s*<summary>Details<\/summary>\s*\{createPane\}/)
})

test('the profile is the board\'s: a profile that grows keeps the short page, and the widget holds no copy of it', () => {
  const grown = [...PROFILE, 'machine.something.new']
  assert.equal(machineJoinName(draft(['work:profile:machine'], { operations: { [R]: grown } }), { [R]: ['work:relay'] }, { [R]: grown }), 'Lab Mac (lab-mac-01)')
  // the regression: the 7 operations the widget once kept matched no real join after the board added its Run operations
  assert.ok(!source.includes('MACHINE_PROFILE_OPERATIONS'))
  for (const name of PROFILE) assert.ok(!source.includes(`'${name}'`), name)
})

test('a draft that claims machine but asks for more, or a selection that was changed, gets the full composer', () => {
  const ops = { [R]: PROFILE }
  const machine = (options) => draft(['work:profile:machine'], options)
  // the selection about to be saved differs from the Hub's own
  assert.equal(machineJoinName(machine(), { [R]: ['work:relay', 'work:coordinate'] }, ops), null)
  assert.equal(machineJoinName(machine(), { [R]: ['work:relay'] }, { [R]: [...PROFILE, 'plan.item.update'] }), null)
  assert.equal(machineJoinName(machine(), { [R]: ['work:relay'] }, { [R]: PROFILE.slice(1) }), null, 'narrowed under Details')
  assert.equal(machineJoinName(machine(), { [R]: ['work:relay'], other: ['x'] }, ops), null)
  assert.equal(machineJoinName(machine(), { other: ['work:relay'] }, { other: PROFILE }), null, 'another resource')
  // the Hub's own selection is not one resource with exactly work:relay and some operations
  assert.equal(machineJoinName(machine({ grants: { [R]: ['work:relay', 'work:coordinate'] } }), { [R]: ['work:relay'] }, ops), null)
  assert.equal(machineJoinName(machine({ grants: { [R]: ['work:relay'], other: ['x'] } }), { [R]: ['work:relay'] }, ops), null)
  assert.equal(machineJoinName(machine({ operations: { [R]: [] } }), { [R]: ['work:relay'] }, { [R]: [] }), null)
  // the scope
  assert.equal(machineJoinName(draft(['work:profile:worker']), { [R]: ['work:relay'] }, ops), null)
  assert.equal(machineJoinName(draft(['work:profile:machine', 'work:profile:worker']), { [R]: ['work:relay'] }, ops), null)
  // the metadata never decides: a non-machine claim with the machine profile's exact request still names the machine
  assert.equal(machineJoinName(machine({ metadata: {} }), { [R]: ['work:relay'] }, ops), 'This machine')
})

test('with Details open there is still one pair of actions', () => {
  const css = readFileSync(new URL('../src/styles.css', import.meta.url), 'utf8')
  assert.match(css, /\.oauth-machine-join__details \.form-actions \{ display: none; \}/)
  assert.match(css, /\.oauth-machine-join__owner \{/)
})

test('every device login says when to approve and shows its code, once, before the choices', () => {
  assert.match(panel, /'Approve only if you started this yourself just now, or asked your agents to\. If somebody sent you this link, choose Deny\.'/)
  assert.match(panel, /'If a code is shown where you started this, it must be the same\.'/)
  assert.match(panel, /const deviceNotice = oauthDraft\?\.device_authorization\s*\? <DeviceLoginNotice code=\{oauthDraft\.device_authorization\.user_code\} \/> : null;/)
  // the short page: the notice, what can be opened, then Deny and Approve as the last thing on it
  for (const page of ['<section className="card oauth-machine-join">', '<section className="card oauth-machine-join oauth-agent-join">']) {
    const start = panel.indexOf(page)
    assert.ok(start > 0)
    assert.match(panel.slice(start, panel.indexOf('</section>', start)), /\{deviceNotice\}[\s\S]*<\/details>[\s\S]*>Deny<\/button>\s*<button[^\n]*>Approve<\/button>\s*<\/div>\s*$/)
  }
  assert.match(panel, /\{machineJoin === null && !agentPage \? deviceNotice : null\}\s*\{oauthDraft \? <OAuthCardRequest draft=\{oauthDraft\} \/> : null\}/)
  // the button the sentence names
  assert.match(panel, /\{oauthDraft\?\.device_authorization \? 'Deny' : 'Cancel'\}/)
})
