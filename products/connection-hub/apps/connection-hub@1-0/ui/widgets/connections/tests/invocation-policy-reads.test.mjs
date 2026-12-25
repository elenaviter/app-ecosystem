// The list of Cards comes without the policies of its operations (one stored record each); the page reads them for the
// Cards it shows, and never shows a Card's policies as known before they are.
import assert from 'node:assert/strict'
import test from 'node:test'

import {
  POLICY_READ_LIMIT, applyReadIfReading, policiesToRead, policiesUnreadReason, withKnownPolicies, withReadPolicies,
} from '../src/features/delegatedAccess/invocationPolicyReads.ts'

const policy = (id, revision = 1, mode = 'always') => ({ policy_id: id, revision, mode, authority: { access_id: 'a' } })

test('only the shown Cards are read, once, and a failed read waits for the person', () => {
  const items = [{ access_id: 'a' }, { access_id: 'b' }, { access_id: 'c' }, { access_id: 'd' }, { access_id: 'hidden' }]
  const shown = new Set(['a', 'b', 'c', 'd'])
  assert.deepEqual(policiesToRead(items, shown, {}), ['a', 'b', 'c', 'd'])
  assert.deepEqual(policiesToRead(items, shown, { b: 'reading', c: 'failed', d: 'due' }), ['a', 'd'])
  items[0].invocation_policies = []
  assert.deepEqual(policiesToRead(items, shown, { b: 'reading', c: 'failed' }), ['d'])
})

test('one call never names more Cards than the server answers', () => {
  const items = Array.from({ length: 80 }, (_, index) => ({ access_id: `card-${index}` }))
  assert.equal(policiesToRead(items, new Set(items.map((item) => item.access_id)), {}).length, POLICY_READ_LIMIT)
})

test('a list read again keeps what the page knew and has it read again', () => {
  const { items, reads } = withKnownPolicies(
    [{ access_id: 'a', invocation_policies: [policy('p')] }, { access_id: 'gone', invocation_policies: [] }],
    [{ access_id: 'a', label: 'new' }, { access_id: 'b' }],
  )
  assert.deepEqual(items, [{ access_id: 'a', label: 'new', invocation_policies: [policy('p')] }, { access_id: 'b' }])
  assert.deepEqual(reads, { a: 'due' })
})

test('policies the server sent with the list are taken as they are', () => {
  const listed = [{ access_id: 'a', invocation_policies: [policy('p', 2)] }]
  assert.deepEqual(withKnownPolicies([{ access_id: 'a', invocation_policies: [policy('p')] }], listed), { items: listed, reads: {} })
})

test('a late read never undoes a policy saved meanwhile, and drops one that is gone', () => {
  const card = { access_id: 'a', invocation_policies: [policy('p', 3, 'once'), policy('gone')] }
  assert.deepEqual(withReadPolicies(card, { a: [policy('p', 2), policy('q')] }).invocation_policies,
    [policy('p', 3, 'once'), policy('q')])
  assert.equal(withReadPolicies(card, { b: [] }), card)
})

test('a listed Card without its policies cannot be saved; every other Card is as before', () => {
  const unread = [{ access_id: 'a' }]
  assert.match(policiesUnreadReason('a', unread, { a: 'reading' }), /^Reading how often/)
  assert.match(policiesUnreadReason('a', unread, { a: 'failed' }), /Try again/)
  assert.equal(policiesUnreadReason('a', [{ access_id: 'a', invocation_policies: [] }], { a: 'due' }), '')
  assert.equal(policiesUnreadReason('control', unread, {}), '')
})

test('a read under way is taken only for the exact read a Card waits for (the stale answer never wins)', () => {
  const read = { c: [policy('p', 1, 'always')] }
  // The answer is this Card's awaited read: taken.
  assert.deepEqual(applyReadIfReading({ access_id: 'c' }, read, 'R2', 'R2').invocation_policies, read.c)
  // A save, or a newer read, replaced the awaited id: the stale answer applies nothing.
  const saved = { access_id: 'c', invocation_policies: [policy('q', 1, 'once')] }
  assert.deepEqual(applyReadIfReading(saved, read, 'R2', 'R1'), saved)
  // The Card awaits no read (saved and forgotten): unchanged.
  assert.deepEqual(applyReadIfReading(saved, read, undefined, 'R1'), saved)
})
