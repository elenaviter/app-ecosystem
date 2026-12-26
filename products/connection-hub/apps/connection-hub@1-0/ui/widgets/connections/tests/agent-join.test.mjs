import assert from 'node:assert/strict'
import test from 'node:test'

import { LOST_CHANGE } from '../src/api/lostRead.ts'
import { CONSENT_SERVER_AWAY, DECISION_UNKNOWN, decideThroughDrop, decisionProblem } from '../src/features/delegatedAccess/consentProblem.ts'
import { agentJoin, agentMay } from '../src/features/delegatedAccess/agentJoin.ts'

// The form a server answered a real agent's sign-in with: the key is the declared pattern, the entry is empty, a client of
// several services gets the whole catalog, and the asked scope, for which no account stands, is listed as unresolved.
const R = '*/api/apps/*/library/public/mcp/library*'
const draft = (change = {}) => ({
  oauth: { requested_scopes: ['library:profile:helper'] }, device_authorization: { user_code: 'ABCD' }, selection_source: 'request',
  entry_door: { resource: '', label: '' },
  catalog_scope: { mode: 'full', resources: [] },
  account_requirements: { providers: [], choices: [], unresolved_claims: ['library:profile:helper'], has_gap: false },
  client: { client_name: 'Test client', client_metadata: { kdcube_worker_alias: 'claude-first', kdcube_machine_label: 'Lab Mac', kdcube_machine_id: 'lab-mac-01' } },
  selection: { resource_grants: { [R]: ['library:use'] }, resource_operations: { [R]: ['loan.give'] }, named_service_operations: {}, account_scope: {}, properties: {} },
  ...change,
})
const now = (change = {}) => ({ grants: { [R]: ['library:use'] }, services: {}, accounts: {}, ...change })

test('a sign-in with nothing more to decide than yes or no is one question, for every application', () => {
  assert.deepEqual(agentJoin(draft(), now()), { name: 'claude-first', machine: 'Lab Mac (lab-mac-01)', resource: R })
  assert.ok(agentJoin(draft({ oauth: { requested_scopes: ['another:profile'] }, account_requirements: { ...draft().account_requirements, unresolved_claims: ['another:profile'] } }), now()))
  assert.ok(agentJoin(draft({ catalog_scope: { mode: 'entry', resources: [R] } }), now()))
  assert.equal(agentJoin(draft({ client: { client_name: 'Test client' } }), now()).name, 'Test client')
  assert.equal(agentJoin(draft({ client: {} }), now()).name, 'An agent')
  assert.ok(agentJoin(draft(), now({ grants: { [R]: ['library:use'], other: [] }, services: { [R]: { mail: [] } }, accounts: { [R]: {} } })), 'an emptied choice holds nothing')
})

test('anything more to decide gets the whole editor', () => {
  const selection = (change) => ({ selection: { ...draft().selection, ...change } })
  for (const [why, change] of Object.entries({
    'a further scope': { oauth: { requested_scopes: ['library:profile:helper', 'library:own'] } },
    'no scope': { oauth: { requested_scopes: [] } },
    'no device login': { device_authorization: undefined },
    'a Card that exists': { selection_source: 'existing_card' },
    'a second service': selection({ resource_grants: { [R]: ['library:use'], other: ['x'] } }),
    'no operation': selection({ resource_operations: {} }),
    'a named service': selection({ named_service_operations: { [R]: { mail: ['send'] } } }),
    'every named service': selection({ named_service_operations: '*' }),
    'an account in the proposal': selection({ account_scope: { [R]: { mail: ['a'] } } }),
    'a property': selection({ properties: { role: 'x' } }),
    'an account to choose': { account_requirements: { providers: [], choices: [{ label: 'x', options: [] }], unresolved_claims: [], has_gap: false } },
    'an unresolved claim that was not asked for': { account_requirements: { providers: [], choices: [], unresolved_claims: ['library:profile:helper', 'mail:send'], has_gap: false } },
    'a provider': { account_requirements: { providers: [{}], choices: [], unresolved_claims: [], has_gap: false } },
    'a missing account': { account_requirements: { providers: [], choices: [], unresolved_claims: [], has_gap: true } },
  })) assert.equal(agentJoin(draft(change), now()), null, why)
})

test('as soon as a right differs from the request, the whole editor is back', () => {
  for (const [why, change] of Object.entries({
    'one more right on the service': { grants: { [R]: ['library:use', 'library:own'] } },
    'another right': { grants: { [R]: ['library:own'] } },
    'no right left': { grants: { [R]: [] } },
    'a second service': { grants: { [R]: ['library:use'], mail: ['mail:send_as_you'] } },
    'an action of a named service': { services: { [R]: { mail: ['send'] } } },
    'an account': { accounts: { [R]: { mail: ['account-1'] } } },
  })) assert.equal(agentJoin(draft(), now(change)), null, why)
})

test('the list names everything that would be saved: groups, an unknown action, and a right no listed action needs', () => {
  const option = { resource: R, label: 'Library', operation_groups: [{ group: 'loans', label: 'Loans' }], operations: [
    { name: 'loan.give', label: 'Lend a book', group: 'loans', grants: ['library:use'] }] }
  const label = (grant) => ({ 'library:alone': { grant, label: 'Hold the keys' } })[grant]
  const rows = agentMay(['library:use', 'library:alone', 'library:plain'], ['loan.give', 'new.one'], option, label)
  assert.deepEqual(rows.map((row) => [row.label, row.actions]), [['Loans', ['Lend a book']], ['Other', ['new.one']], ['Further rights', ['Hold the keys', 'library:plain']]])
  // an application without groups, and a right whose only action was taken away
  assert.deepEqual(agentMay(['a'], ['go'], { operations: [{ name: 'go', grants: ['a'] }] }, label).map((row) => [row.label, row.actions]), [['Actions', ['go']]])
  assert.deepEqual(agentMay(['library:use'], [], option, label).map((row) => row.actions), [['library:use']])
})

test('a server that is away is said plainly; a refusal keeps its own sentence', () => {
  const failed = (more) => Object.assign(new Error('said by the server'), more)
  for (const error of [new TypeError('Failed to fetch'), new Error(LOST_CHANGE), failed({ status: 502, code: '' }), failed({ status: 503 })]) assert.equal(decisionProblem(error), CONSENT_SERVER_AWAY)
  for (const error of [failed({ status: 503, code: 'delegated_cards_unavailable' }), failed({ status: 400 })]) assert.equal(decisionProblem(error), 'said by the server')
})

test('a decision whose answer was lost is sent once more, unchanged; a refusal never', async () => {
  const failed = (more) => Object.assign(new Error('said by the server'), more)
  const run = async (...answers) => {
    let sent = 0
    const send = async () => {
      const answer = answers[sent]
      sent += 1
      if (answer instanceof Error) throw answer
      return answer
    }
    const outcome = await decideThroughDrop(send, 0).catch((error) => error)
    return [sent, outcome]
  }
  const ok = { ok: true, redirect_url: '#done' }
  assert.deepEqual(await run(ok), [1, ok])
  assert.deepEqual(await run(new Error(LOST_CHANGE), ok), [2, ok])
  assert.deepEqual(await run(failed({ status: 502, code: '' }), ok), [2, ok])
  const refused = failed({ status: 409, code: 'consent_catalog_changed' })
  assert.deepEqual(await run(refused, ok), [1, refused])
  // never a third time, and then the button is the person's again
  const [sent, away] = await run(new Error(LOST_CHANGE), new Error(LOST_CHANGE), ok)
  assert.deepEqual([sent, decisionProblem(away)], [2, CONSENT_SERVER_AWAY])
  // a server that keeps no answer says the request is gone: the first press may have counted
  const [, gone] = await run(new Error(LOST_CHANGE), failed({ status: 410, code: 'oauth_consent_draft_unavailable' }))
  assert.equal(decisionProblem(gone), DECISION_UNKNOWN)
  // without a lost answer before it, the same refusal keeps its own sentence
  const [, expired] = await run(failed({ status: 410, code: 'oauth_consent_draft_unavailable' }))
  assert.equal(decisionProblem(expired), 'said by the server')
})
