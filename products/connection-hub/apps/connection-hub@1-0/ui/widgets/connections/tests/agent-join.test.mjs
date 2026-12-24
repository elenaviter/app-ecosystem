import assert from 'node:assert/strict'
import test from 'node:test'

import { agentJoin, agentMay } from '../src/features/delegatedAccess/agentJoin.ts'

const R = 'https://board/mcp/problem_board'
const draft = (change = {}) => ({
  oauth: { requested_scopes: ['work:profile:worker'] }, device_authorization: { user_code: 'ABCD' }, selection_source: 'request',
  entry_door: { resource: R }, account_requirements: { providers: [], choices: [], unresolved_claims: [], has_gap: false },
  client: { client_metadata: { kdcube_worker_alias: 'claude-first', kdcube_machine_label: 'Lab Mac', kdcube_machine_id: 'lab-mac-01' } },
  selection: { resource_grants: { [R]: ['work:relay'] }, resource_operations: { [R]: ['work.accept'] } }, ...change,
})

test('one of the two agent profiles, asked for alone from a machine, is one question', () => {
  assert.deepEqual(agentJoin(draft()), { name: 'claude-first', machine: 'Lab Mac (lab-mac-01)', coordinator: false })
  assert.equal(agentJoin(draft({ oauth: { requested_scopes: ['work:profile:first-coordinator'] } })).coordinator, true)
  assert.equal(agentJoin(draft({ client: {} })).name, 'An agent')
})

test('anything else to decide gets the whole editor', () => {
  for (const [why, change] of Object.entries({
    'the whole-catalog profile': { oauth: { requested_scopes: ['work:profile:coordinator'] } },
    'a machine': { oauth: { requested_scopes: ['work:profile:machine'] } },
    'a further scope': { oauth: { requested_scopes: ['work:profile:worker', 'work:admin'] } },
    'no device login': { device_authorization: undefined },
    'a Card that exists': { selection_source: 'existing_card' },
    'a second service': { selection: { resource_grants: { [R]: ['work:relay'], other: ['x'] }, resource_operations: { [R]: ['work.accept'] } } },
    'another service': { entry_door: { resource: 'other' } },
    'no operation': { selection: { resource_grants: { [R]: ['work:relay'] }, resource_operations: {} } },
    'an account to choose': { account_requirements: { providers: [], choices: [{ label: 'x', options: [] }], unresolved_claims: [], has_gap: false } },
    'a missing account': { account_requirements: { providers: [], choices: [], unresolved_claims: [], has_gap: true } },
  })) assert.equal(agentJoin(draft(change)), null, why)
})

test('the list tells everything that would be saved: groups, unknown operations, a second service and its actions', () => {
  const options = [
    { resource: R, label: 'Board', operation_groups: [{ group: 'plan', label: 'Plan' }], operations: [
      { name: 'plan.item.create', label: 'Create an item', group: 'plan' }, { name: 'plan.item.delete', label: 'Delete an item', group: 'plan' },
      { name: 'project.import', label: 'Import', group: 'plan', managed: true }] },
    { resource: 'mail', label: 'Mail', operations: [{ name: 'send', label: 'Send' }] },
  ]
  const rows = agentMay({ [R]: ['g'], mail: ['g'], none: [] }, { [R]: ['plan.item.create', 'project.import', 'new.one'], mail: ['send'], none: ['x'] },
    options, R, { mail: { calendar: ['read'], empty: [] } })
  assert.deepEqual(rows.map((row) => [row.label, row.actions]),
    [['Plan', ['Create an item']], ['Other', ['new.one']], ['Mail', ['Send']], ['Mail: calendar', ['read']]])
})
