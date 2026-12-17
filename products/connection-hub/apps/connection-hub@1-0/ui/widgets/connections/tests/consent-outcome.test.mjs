// A consent card ends in a result a person can tell apart: approved, refused, expired, already answered, meant for
// another account, or failed; a machine that is already theirs says so before they approve. The server's refusal
// codes (a draft no longer available, a device decision already made or expired) are never what the person reads.
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'

import {
  APPROVED_OUTCOME,
  DENIED_OUTCOME,
  alreadyYoursLine,
  consentFailureOutcome,
  consentRequestEnded,
} from '../src/features/delegatedAccess/consentOutcome.ts'

const panel = readFileSync(new URL('../src/features/delegatedAccess/DelegatedAccessPanel.tsx', import.meta.url), 'utf8')
const client = readFileSync(new URL('../src/api/client.ts', import.meta.url), 'utf8')
const app = readFileSync(new URL('../src/App.tsx', import.meta.url), 'utf8')

// What the API client throws for a refused call: the server's sentence, with its status and body.
const thrown = (status, body) => Object.assign(new Error(body.error_description || body.error), { status, body })

test('an expired or already-used request reads as expired, with what to do next', () => {
  const draftGone = consentFailureOutcome(thrown(410, {
    error: 'oauth_consent_draft_unavailable', reason: 'not_found',
    error_description: 'This authorization review expired or is not available to this account.',
  }))
  assert.equal(draftGone.kind, 'expired')
  assert.match(draftGone.text, /Start the join again on the machine/)
  assert.equal(draftGone.canRetry, false)
  assert.equal(consentFailureOutcome(thrown(410, { error: 'oauth_device_decision_unavailable', reason: 'expired' })).kind, 'expired')
  assert.equal(consentFailureOutcome(thrown(410, { error: 'something_else' })).kind, 'expired')
})

test('a request answered earlier, or meant for another account, says so', () => {
  const answered = consentFailureOutcome(thrown(409, { error: 'oauth_device_decision_unavailable', reason: 'already_decided' }))
  assert.equal(answered.kind, 'already_answered')
  assert.equal(answered.title, 'This request was already answered')
  const other = consentFailureOutcome(thrown(403, { error: 'oauth_consent_draft_unavailable', reason: 'forbidden' }))
  assert.equal(other.kind, 'other_account')
  assert.match(other.text, /Sign in as the account that started the join/)
  // A body the server answered with ok false is read the same way.
  assert.equal(consentFailureOutcome({ ok: false, error: 'oauth_device_decision_unavailable', reason: 'already_decided' }).kind, 'already_answered')
})

test('anything else is a failure that keeps the server sentence and can be tried again', () => {
  const failed = consentFailureOutcome(thrown(503, {
    error: 'service_unavailable', error_description: 'Connection Hub is restarting.',
  }))
  assert.equal(failed.kind, 'failed')
  assert.equal(failed.text, 'Connection Hub is restarting. Try again; if it keeps failing, start the join again on the machine.')
  assert.equal(failed.canRetry, true)
  assert.equal(consentFailureOutcome(new Error('Failed to fetch')).text, 'Failed to fetch. Try again; if it keeps failing, start the join again on the machine.')
  assert.doesNotMatch(consentFailureOutcome(thrown(500, { error: 'oauth_device_decision_unavailable_x' })).title, /oauth_/)
})

test('approved and refused are results of their own, and an already-yours machine is named before approving', () => {
  assert.equal(APPROVED_OUTCOME.kind, 'approved')
  assert.equal(DENIED_OUTCOME.kind, 'denied')
  assert.equal(alreadyYoursLine('existing_card'), 'This machine is already yours. Approving keeps it connected on its existing card.')
  assert.equal(alreadyYoursLine('request'), '')
})

test('the API client keeps the status and body on a refused call', () => {
  assert.match(client, /throw Object\.assign\(\s+new Error\(errorDetail\(parsed, text \|\| response\.statusText\) \|\| `\$\{operation\} failed: \$\{response\.status\}`\),\s+\{ status: response\.status, body: parsed \},\s+\);/)
})

test('the panel sets an outcome on every end of the read, the approval and the refusal, and shows it', () => {
  assert.equal((panel.match(/setOAuthOutcome\(consentFailureOutcome\(/g) || []).length, 6, 'read, approve and deny: refused body and thrown error each')
  assert.match(panel, /setOAuthOutcome\(APPROVED_OUTCOME\);\n\s+window\.location\.assign\(result\.redirect_url\);/)
  assert.match(panel, /setOAuthOutcome\(DENIED_OUTCOME\);\n\s+window\.location\.assign\(result\.redirect_url\);/)
  const join = panel.slice(panel.indexOf('if (oauthDraft && machineJoin !== null) {'))
  assert.match(join.slice(0, 2000), /alreadyYoursLine\(oauthDraft\.selection_source\)/)
  assert.match(join.slice(0, 2000), /<strong>\{oauthOutcome\.title\}\.<\/strong> \{oauthOutcome\.text\}… \{outcomeSeconds\} s/)
  const unavailable = panel.slice(panel.indexOf('if (oauthDraftId && !oauthDraft) {'))
  assert.match(unavailable.slice(0, 900), /\{oauthOutcome\?\.title \|\| 'Connection card unavailable'\}/)
  assert.match(unavailable.slice(0, 900), /\{!oauthOutcome \|\| oauthOutcome\.canRetry \? \(/, 'no Try again for an expired or answered request')
})

test('the access-cards wait after a summon shows its seconds', () => {
  assert.match(app, /Loading current access cards and service catalog… \{summonSeconds\} s/)
})

// The operator, 16 Dec 2026 about 23:56Z, on the machine approval: "why we have tehre so many everything. is it needed
// for this approval?" A consent link is a focused screen: the card alone, and none of the page's unrelated reads.
test('a consent link draws the card alone and starts only the read the card uses', () => {
  const startup = app.slice(app.indexOf('void settings.setupParentListener()'), app.indexOf('void dispatch(loadRemoteMcpConnectors());'))
  assert.match(startup, /if \(oauthConsentId\(\)\) \{\n\s+void dispatch\(loadDelegatedAccess\(\)\);\n\s+return;\n\s+\}\n\s+void dispatch\(loadConnectionEdges\(\)\);/)
  const branch = app.slice(app.indexOf("if (consentInView || (consentCardOnly && activeTab === 'delegatedAccess')) {"), app.indexOf('<AppShell'))
  assert.ok(branch.length > 0, 'the focused branch comes before the shell')
  assert.doesNotMatch(branch, /AppShell|signedInAs|onTabChange/)
})

test('the machine-join card says which account approves and what the machine may do', () => {
  assert.match(panel, /oauth-machine-join__owner">Account: \{oauthDraft\.grantor\.label\}/)
  assert.match(panel, /<p className="oauth-machine-join__reach">\{machineJoinReachLine\(oauthDraft\)\}<\/p>/)
  const fn = panel.slice(panel.indexOf('export function machineJoinReachLine'), panel.indexOf('\n}\n', panel.indexOf('export function machineJoinReachLine')) + 2)
  const reach = new Function(`${fn.replace('export ', '').replace(': OAuthConsentDraft): string', ')')}; return machineJoinReachLine`)()
  assert.equal(reach({ entry_door: { label: 'Project Board', resource: 'r', operations: [{}, {}, {}] } }),
    'It may: use Project Board as you (3 operations, listed under Details).')
  assert.equal(reach({ entry_door: { label: '', resource: 'https://board/mcp', operations: [{}] } }),
    'It may: use https://board/mcp as you (1 operation, listed under Details).')
  assert.equal(reach({ entry_door: { label: 'Project Board', operations: [] } }), 'It may: use Project Board as you.')
})

// Review of the first cut: a terminal answer left Approve and Refuse on the card. The server ends the request on
// device_card_mismatch, device_card_revision_conflict and card_continuity_required (it denies the device and consumes
// the draft before its 409), so those read as over, with a new join as the only way on.
test('a request the server ended reads as over, with the server sentence and a new join', () => {
  for (const code of ['device_card_mismatch', 'device_card_revision_conflict', 'card_continuity_required']) {
    const outcome = consentFailureOutcome(thrown(409, { error: code, error_description: 'The requested Card changed; restart device authorization.' }))
    assert.equal(outcome.kind, 'card_changed', code)
    assert.equal(outcome.canRetry, false, code)
    assert.equal(outcome.text, 'The requested Card changed; restart device authorization. Start the join again on the machine; it shows a new code.')
  }
})

// What the card offers after each answer, as the panel decides it: the decision buttons are drawn, and the two
// handlers act, only while consentRequestEnded(outcome) is false.
const offered = (outcome) => (consentRequestEnded(outcome) ? [] : ['Approve', 'Refuse'])
test('after each answer the card offers a decision only while one can still be made', () => {
  const cases = [
    [null, ['Approve', 'Refuse']],
    [APPROVED_OUTCOME, []],
    [DENIED_OUTCOME, []],
    [consentFailureOutcome(thrown(410, { error: 'oauth_device_decision_unavailable', reason: 'expired' })), []],
    [consentFailureOutcome(thrown(409, { error: 'oauth_device_decision_unavailable', reason: 'already_decided' })), []],
    [consentFailureOutcome(thrown(403, { error: 'oauth_consent_draft_unavailable', reason: 'forbidden' })), []],
    [consentFailureOutcome(thrown(409, { error: 'device_card_mismatch' })), []],
    [consentFailureOutcome(new Error('Failed to fetch')), ['Approve', 'Refuse']],
    [consentFailureOutcome(thrown(503, { error: 'service_unavailable' })), ['Approve', 'Refuse']],
  ]
  for (const [outcome, expected] of cases) assert.deepEqual(offered(outcome), expected, outcome?.kind ?? 'no outcome')
})

test('the panel draws and runs the decisions only through that check, in both card forms', () => {
  assert.match(panel, /\{consentRequestEnded\(oauthOutcome\) \? null : \(\n\s+<div className="form-actions">\n\s+<button className="btn" type="submit" form="oauth-card-form"/)
  assert.match(panel, /\{oauthDraft && consentRequestEnded\(oauthOutcome\) \? null : \(\n\s+<div className="form-actions form-actions--sticky">/)
  assert.match(panel, /if \(oauthDraft\) \{\n\s+if \(oauthDecisionBusy \|\| consentRequestEnded\(oauthOutcome\)\) return;/)
  assert.match(panel, /if \(!oauthDraft \|\| oauthDecisionBusy \|\| consentRequestEnded\(oauthOutcome\)\) return;/)
})
