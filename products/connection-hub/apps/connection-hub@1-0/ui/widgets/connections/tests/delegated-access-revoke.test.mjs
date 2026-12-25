import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'

import {
  REVOKE_HOLDER_FIELDS,
  REVOKE_RIGHTS_FIELDS,
  REVOKE_STATE_FIELDS,
  applyDelegatedAccessRevokeResult,
  delegatedAccessRevokePayload,
  isRevokeLookAgain,
  isRevokeRevisionConflict,
  revokeAuthorityChanges,
  revokeRightsChangedResult,
  revokeTargetAfterReread,
} from '../src/features/delegatedAccess/delegatedAccessRevoke.ts'

const target = { access_id: 'issuer-card-1', card_revision: 7 }

test('plain revoke and copied JSON preserve the displayed target pair', () => {
  const payload = delegatedAccessRevokePayload(target.access_id, target.card_revision)
  assert.deepEqual(payload, {
    access_id: 'issuer-card-1', expected_access_id: 'issuer-card-1', expected_card_revision: 7,
  })
  // The copied command serializes the very same helper, not an ID-only body.
  assert.deepEqual(JSON.parse(JSON.stringify(payload)), payload)
  target.card_revision = 8
  assert.equal(payload.expected_card_revision, 7)
  target.card_revision = 7
})

test('legacy records retain the owner-only request; no revision is invented', () => {
  assert.deepEqual(delegatedAccessRevokePayload('legacy-owner-card'), {
    access_id: 'legacy-owner-card',
  })
})

function state() {
  return {
    busy: true, error: '', items: [target, { access_id: 'other-card' }],
    focusedCard: target, issuedAccess: target, issuedToken: 'synthetic-token', issuedHeader: 'synthetic-header',
  }
}

test('409 revision conflict keeps the Card and banner and asks for a new confirmation', () => {
  const current = state()
  const before = structuredClone(current)
  const conflict = { ok: false, status: 409, error: 'delegated_card_revision_conflict' }
  assert.equal(isRevokeRevisionConflict(conflict), true)
  applyDelegatedAccessRevokeResult(current, conflict, target.access_id, 7)
  assert.equal(current.busy, false)
  assert.deepEqual(current.items, before.items)
  assert.deepEqual(current.focusedCard, before.focusedCard)
  assert.deepEqual(current.issuedAccess, before.issuedAccess)
  assert.equal(current.issuedToken, before.issuedToken)
  assert.equal(current.issuedHeader, before.issuedHeader)
  assert.match(current.error, /revision 7/)
  assert.match(current.error, /confirm again/)
  assert.match(current.error, /no revocation was retried/)
})

test('an unrelated refusal is not mistaken for a removal or revision conflict', () => {
  const current = state()
  const refusal = { ok: false, status: 409, error: 'issuer_write_refused', message: 'Issuer refused.' }
  assert.equal(isRevokeRevisionConflict(refusal), false)
  applyDelegatedAccessRevokeResult(current, refusal, target.access_id, 7)
  assert.equal(current.items.length, 2)
  assert.equal(current.focusedCard.access_id, target.access_id)
  assert.equal(current.error, 'Issuer refused.')
})

test('successful revocation still removes only its exact Card and clears its banner', () => {
  const current = state()
  applyDelegatedAccessRevokeResult(current, { ok: true, removed: true }, target.access_id, 7)
  assert.deepEqual(current.items, [{ access_id: 'other-card' }])
  assert.equal(current.focusedCard, undefined)
  assert.equal(current.issuedAccess, undefined)
  assert.equal(current.issuedToken, '')
  assert.equal(current.issuedHeader, '')
})

test('widget integration sends the pair, keeps 409 results and refreshes reads without retry', () => {
  const panel = readFileSync(new URL('../src/features/delegatedAccess/DelegatedAccessPanel.tsx', import.meta.url), 'utf8')
  const slice = readFileSync(new URL('../src/features/delegatedAccess/delegatedAccessSlice.ts', import.meta.url), 'utf8')
  const revoke = panel.slice(panel.indexOf('const revoke = async'), panel.indexOf('// Expiry as the server saw it'))
  assert.match(revoke, /setConfirmRevokeId\(null\)/)
  assert.match(revoke, /expectedCardRevision: item\.card_revision/)
  assert.equal((revoke.match(/dispatch\(revokeDelegatedAccess\(/g) || []).length, 1)
  assert.match(revoke, /dispatch\(loadDelegatedAccess\(\)\)/)
  assert.match(revoke, /isRevokeLookAgain\(result\)/)
  assert.match(revoke, /shown: item/)
  assert.match(revoke, /dispatch\(loadControlCard\(/)
  assert.match(panel, /JSON\.stringify\(delegatedAccessRevokePayload\(accessId, item\.card_revision\)\)/)
  assert.match(panel, /Revoke\{item\.card_revision !== undefined/)
  const thunk = slice.slice(slice.indexOf('export const revokeDelegatedAccess'), slice.indexOf('/** A fresh token'))
  assert.match(thunk, /delegatedAccessRevokePayload\(accessId, sendRevision\)/)
  assert.match(thunk, /getOp<DelegatedAccessListResult>\('delegated_access_list', \{ invocation_policies: 'omit' \}\)/)
  assert.match(thunk, /revokeTargetAfterReread\(shown, listed\)/)
  assert.match(thunk, /if \(target\.kind === 'changed'\) return revokeRightsChangedResult/)
  // Read once, send once: a refusal after the re-read is never retried here.
  assert.equal((thunk.match(/postOp<DelegatedAccessRevokeResult>\(/g) || []).length, 1)
  assert.match(thunk, /if \(res\?\.ok === false && res\?\.status === 409\) return \{ \.\.\.res, sent_card_revision: sendRevision \}/)
  assert.match(slice, /applyDelegatedAccessRevokeResult\(/)
})

// W2212: a Revoke compares the rights, the holder and the state of the Card,
// never its revision alone. These are exactly the fields that count.
test('the fields that count are named: rights, holder, state', () => {
  assert.deepEqual([...REVOKE_RIGHTS_FIELDS], [
    'operations', 'resource_operations', 'resource_grants', 'named_service_operations',
    'account_scope', 'identity_scope', 'entry_resource', 'credential_reach', 'composition_mode',
  ])
  assert.deepEqual([...REVOKE_HOLDER_FIELDS], ['delegate_subject', 'client_id', 'grantor_subject'])
  assert.deepEqual([...REVOKE_STATE_FIELDS], ['state'])
})

const machineCard = {
  access_id: 'machine-card-1', card_revision: 4, state: 'active', client_id: 'pb-relay',
  delegate_subject: 'machine:host-a', grantor_subject: 'person:owner',
  operations: ['work.read', 'mail.send'], resource_grants: { 'board:*': ['read'] },
  expires_at: 1000, last_issued_at: 900, provenance: { rotated: 3 },
}

test('a refresh alone sends the fresh revision at the first press', () => {
  const refreshed = { ...machineCard, card_revision: 5, expires_at: 4600, last_issued_at: 1000, provenance: { rotated: 4 } }
  assert.deepEqual(revokeAuthorityChanges(machineCard, refreshed), [])
  assert.deepEqual(revokeTargetAfterReread(machineCard, [{ access_id: 'other' }, refreshed]), { kind: 'send', cardRevision: 5 })
})

test('the same rights in another order are the same rights', () => {
  const reordered = { ...machineCard, card_revision: 5, operations: ['mail.send', 'work.read'] }
  assert.deepEqual(revokeTargetAfterReread(machineCard, [reordered]), { kind: 'send', cardRevision: 5 })
})

for (const [field, value] of [
  ['operations', ['work.read', 'mail.send', 'work.write']],
  ['resource_grants', { 'board:*': ['read', 'write'] }],
  ['delegate_subject', 'machine:host-b'],
  ['state', 'revoked'],
]) {
  test(`a changed ${field} is shown and nothing is sent`, () => {
    const changed = { ...machineCard, card_revision: 5, [field]: value }
    const target = revokeTargetAfterReread(machineCard, [changed])
    assert.equal(target.kind, 'changed')
    assert.deepEqual(target.fields, [field])
    assert.equal(target.current, changed)
  })
}

test('a read that fails or does not list the Card keeps the shown revision, and the server decides', () => {
  assert.deepEqual(revokeTargetAfterReread(machineCard, undefined), { kind: 'send', cardRevision: 4 })
  assert.deepEqual(revokeTargetAfterReread(machineCard, []), { kind: 'send', cardRevision: 4 })
})

test('a changed right asks to look again: the Card stays, shown as it is now', () => {
  const current = state()
  const changed = { ...target, card_revision: 8, operations: ['more'] }
  const result = revokeRightsChangedResult(['operations'], changed)
  assert.equal(isRevokeLookAgain(result), true)
  assert.equal(isRevokeRevisionConflict(result), false)
  applyDelegatedAccessRevokeResult(current, result, target.access_id, 7)
  assert.equal(current.busy, false)
  assert.equal(current.items.length, 2)
  assert.equal(current.items[0], changed)
  assert.equal(current.focusedCard, changed)
  assert.equal(current.issuedToken, 'synthetic-token')
  assert.match(current.error, /operations changed since you looked/)
  assert.match(current.error, /press Revoke again; nothing was revoked/)
})

test('a refresh between the re-read and the send takes the same look-again path, never a dead end', () => {
  const current = state()
  const refused = { ok: false, status: 409, error: 'delegated_card_revision_conflict', sent_card_revision: 8 }
  assert.equal(isRevokeLookAgain(refused), true)
  applyDelegatedAccessRevokeResult(current, refused, target.access_id, 7)
  assert.equal(current.items.length, 2)
  assert.match(current.error, /revision 8/)
  assert.match(current.error, /confirm again/)
})
