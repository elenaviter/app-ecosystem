// A consent card (a machine joining, an agent asking) is shown as soon as its own request loads, never held behind the
// page's six unrelated startup lists; and every wait says on screen what it waits for and for how long, so a slow
// server is never a blank "Loading…" a person has to guess about.
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'

import {
  SLOW_WAIT_SECONDS,
  accessCardsState,
  approveWaitLine,
  consentDraftWaitLine,
  pendingStartupLoads,
  startupWaitLine,
} from '../src/app/startupWait.ts'

const app = readFileSync(new URL('../src/App.tsx', import.meta.url), 'utf8')
const panel = readFileSync(new URL('../src/features/delegatedAccess/DelegatedAccessPanel.tsx', import.meta.url), 'utf8')

const none = {
  identity: false, authenticators: false, delegatedAccess: false,
  delegatedToKdcube: false, providerConnections: false, remoteMcp: false,
}

test('the startup wait names each list still loading, in start order', () => {
  assert.deepEqual(pendingStartupLoads(none), [])
  assert.deepEqual(
    pendingStartupLoads({ ...none, remoteMcp: true, delegatedAccess: true, providerConnections: true }),
    ['access cards', 'provider connections', 'remote MCP servers'],
  )
  assert.equal(startupWaitLine(['access cards'], 2.7), 'Loading access cards… 2 s')
  assert.equal(
    startupWaitLine(['access cards', 'provider connections', 'remote MCP servers'], 0),
    'Loading access cards, provider connections and remote MCP servers… 0 s',
  )
  assert.equal(startupWaitLine([], 1), 'Loading Connection Hub… 1 s')
})

test('a long wait says it is slow and still going', () => {
  assert.doesNotMatch(startupWaitLine(['access cards'], SLOW_WAIT_SECONDS - 1), /Slower than usual/)
  assert.match(startupWaitLine(['access cards'], SLOW_WAIT_SECONDS), /Slower than usual; still waiting for the server\.$/)
  assert.equal(consentDraftWaitLine(3), 'Loading the request to approve… 3 s')
  assert.match(consentDraftWaitLine(SLOW_WAIT_SECONDS + 5), /^Loading the request to approve… 15 s\. Slower than usual/)
})

test('the page-wide wait never holds a consent card; it names what it waits for', () => {
  assert.match(app, /const consentInView = activeTab === 'delegatedAccess'\s+&& Boolean\(oauthConsentId\(delegatedAccessOpenParams \?\? undefined\)\);/)
  const gate = app.indexOf('if (loading && !started && !consentInView) {')
  assert.ok(gate > 0, 'the startup gate skips a consent in view')
  assert.doesNotMatch(app, /if \(loading\) \{/, 'no unconditional startup gate is left')
  assert.ok(gate < app.indexOf("if (consentCardOnly && activeTab === 'delegatedAccess') {"), 'the gate comes before the card-only branch')
  assert.match(app.slice(gate, gate + 400), /\{startupWaitLine\(pendingLoads, loadingSeconds\)\}/)
  assert.doesNotMatch(app.slice(gate, gate + 400), />Loading…</)
  // The six startup lists still load exactly as before: this changes only what waits for them.
  for (const load of ['loadConnectionEdges', 'loadAuthenticators', 'loadDelegatedAccess', 'loadDelegatedToKdcube', 'loadProviderConnections', 'loadRemoteMcpConnectors']) {
    assert.match(app, new RegExp(`void dispatch\\(${load}\\(\\)\\);`))
  }
})

test("the consent card shows its own wait in seconds, and a failed read can be tried again in place", () => {
  assert.match(panel, /\{consentDraftWaitLine\(oauthDraftSeconds\)\}/)
  assert.match(panel, /const oauthDraftSeconds = useElapsedSeconds\(Boolean\(oauthDraftId\) && oauthDraftLoading\);/)
  assert.match(panel, /\}, \[oauthDraftId, oauthDraftAttempt\]\);/, 'the draft read reruns on Try again')
  const unavailable = panel.slice(panel.indexOf('if (oauthDraftId && !oauthDraft) {'))
  assert.match(unavailable.slice(0, 600), /onClick=\{\(\) => setOAuthDraftAttempt\(\(n\) => n \+ 1\)\}>Try again<\/button>/)
})

test('a disabled Approve on the machine-join card says what it waits for', () => {
  const join = panel.slice(panel.indexOf('if (oauthDraft && machineJoin !== null) {'))
  assert.match(join.slice(0, 900), /\{answerNotes\}/)
  assert.match(panel, /const answerNotes = \([\s\S]{0,300}\{approveWaitNote\}/)
  assert.match(panel, /<p className="muted" role="status" aria-live="polite" data-testid="approve-wait">/)
  // Approve's rule: the request's own selection, and the access-cards list that carries the catalog.
  assert.match(join, /disabled=\{busy \|\| oauthDecisionBusy \|\| !canSubmit\}>Approve<\/button>/)
  assert.match(panel, /&& createUnavailableApplicationOperations\.length === 0\n\s+&& accessCards === 'loaded';/)
})

test('Approve waits for the access-cards list, which carries the catalog the Card is built against', () => {
  assert.equal(accessCardsState({ catalogLoaded: false, loading: true, loadRequestId: '' }), 'loading', 'before the first read')
  assert.equal(accessCardsState({ catalogLoaded: false, loading: false, loadRequestId: 'r1' }), 'loading', 'a read in flight')
  assert.equal(accessCardsState({ catalogLoaded: false, loading: false, loadRequestId: '' }), 'failed')
  assert.equal(accessCardsState({ catalogLoaded: true, loading: true, loadRequestId: 'r2' }), 'loaded', 'a reload keeps the catalog')
  const wait = { deciding: false, decisionSeconds: 0, accessCards: 'loaded', applicationList: 'ready', waitSeconds: 0 }
  assert.equal(approveWaitLine(wait), '')
  assert.equal(approveWaitLine({ ...wait, accessCards: 'loading', waitSeconds: 3.6 }), 'Approve waits for access cards… 3 s')
  assert.match(approveWaitLine({ ...wait, accessCards: 'loading', waitSeconds: SLOW_WAIT_SECONDS }), /Slower than usual; still waiting for Connection Hub\.$/)
  assert.equal(approveWaitLine({ ...wait, accessCards: 'failed' }), 'Access cards could not be loaded, so Approve stays off. Try again.')
  assert.equal(approveWaitLine({ ...wait, applicationList: 'loading', waitSeconds: 2 }), 'Approve waits for the application list… 2 s')
  assert.match(approveWaitLine({ ...wait, applicationList: 'failed' }), /^The application list could not be loaded/)
  // A decision being sent counts its own seconds, not the wait's (a Deny pressed during a wait).
  assert.equal(approveWaitLine({ ...wait, deciding: true, decisionSeconds: 1, accessCards: 'loading', waitSeconds: 40 }), 'Sending your decision… 1 s')
  assert.match(panel, /const decisionSeconds = useElapsedSeconds\(oauthDecisionBusy\);/)
})
