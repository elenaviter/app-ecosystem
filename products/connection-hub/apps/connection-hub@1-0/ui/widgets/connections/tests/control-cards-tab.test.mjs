// The Control cards tab: the migration preview says what each owner gains or loses, Apply is
// offered only for the dry run on screen and sends its digest, and a refusal says nothing changed.
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'

import { appliedSummary, applyDigest, previewRows, refusalMessage } from '../src/features/controlCards/controlCardsModel.ts'

const dryRun = {
  ok: true, applied: false, shared_controls: 1, per_user_copies: 2, shared_to_publish: [],
  report_digest: 'sha256:abc',
  copies: [
    { agent: 'urn:kdcube:app:t:p:workspace@1:main', owner: 'user-1', control_id: 'c1', administrator_edited: true,
      differs_from_shared: ['resource_grants', 'properties'], bound_agent_cards: 2, expired_agent_cards: 1,
      own_connectors_lost: ['urn:connection-hub:remote-mcp:x'],
      changes: { resource_grants: { gains: ['linkedin/read'], loses: ['github/write'] },
        properties: { changed: ['limit'] } } },
    { agent: 'urn:kdcube:app:t:p:other@1:main', owner: 'user-2', control_id: 'c2',
      differs_from_shared: ['shared_control_not_published'], bound_agent_cards: 1, changes: {} },
  ],
}

test('each copy reads as what its owner gains and loses, by field', () => {
  const [edited, unpublished] = previewRows(dryRun)
  assert.equal(edited.boundAgentCards, 2)
  assert.equal(edited.expiredAgentCards, 1)
  assert.equal(edited.administratorEdited, true)
  assert.deepEqual(edited.lines, [
    { field: 'Resources', gains: ['linkedin/read'], loses: ['github/write'], changed: [] },
    { field: 'Properties', gains: [], loses: [], changed: ['limit'] },
  ])
  assert.deepEqual(edited.connectorsLost, ['urn:connection-hub:remote-mcp:x'])
  assert.equal(edited.skipped, '')
  assert.match(unpublished.skipped, /not published yet/)
  assert.deepEqual(previewRows(null), [])
})

test('after an apply, each write that was not made says why', () => {
  const [row] = previewRows({ ok: true, applied: true, copies: [{ agent: 'a', owner: 'o', control_id: 'c',
    rebind_failed: [{ access_id: 'card-1', owner: 'o', error: 'card_changed_since_review' }],
    revoke_failed: 'copy_changed_since_review' }] })
  assert.deepEqual(row.problems, ['Agent Card card-1: changed after the dry run; left as it is',
    'The copy changed after the dry run, so it was not revoked'])
  assert.match(appliedSummary({ ok: true, applied: true, counts: { revoke_skipped_changed: 1 } }), /1 copy kept/)
  assert.match(appliedSummary({ ok: true, applied: true, counts: { revoke_skipped_bound: 1 } }), /1 copy kept/)
  const [source] = previewRows({ ok: true, applied: true, copies: [{ agent: 'a', owner: 'o', control_id: 'c',
    rebind_failed: [{ access_id: 'card-2', owner: 'o', error: 'source_copy_changed_since_review' }],
    revoke_failed: 'copy_bound_since_review' }] })
  assert.deepEqual(source.problems, ['Agent Card card-2: its copy changed after the dry run; left on the copy',
    'An Agent Card was bound to the copy after the dry run, so it was not revoked'])
})

test('apply is offered only for a successful dry run that found copies, with its digest', () => {
  assert.equal(applyDigest(dryRun), 'sha256:abc')
  assert.equal(applyDigest({ ...dryRun, per_user_copies: 0 }), '')
  assert.equal(applyDigest({ ...dryRun, applied: true }), '')
  assert.equal(applyDigest({ ok: false, error: 'migration_state_changed' }), '')
  assert.equal(applyDigest(null), '')
})

test('a refused apply says nothing was applied and what to do', () => {
  assert.match(refusalMessage({ ok: false, error: 'migration_state_changed' }), /Nothing was applied.*dry run again/)
  assert.match(refusalMessage({ ok: false, error: 'migration_digest_required' }), /Nothing was applied/)
  assert.match(refusalMessage({ ok: false, error: 'platform_admin_required' }), /platform administrator/)
  assert.equal(refusalMessage(dryRun), '')
})

test('an applied run is summarized from its counts', () => {
  assert.equal(appliedSummary({ ok: true, applied: true, counts: { agent_cards_rebound: 1, copies_revoked: 1 } }),
    'Applied: 1 Agent Card moved to the shared Control, 1 copy revoked.')
  assert.match(appliedSummary({ ok: true, applied: true, counts: { copies_kept_still_bound: 1, skipped_shared_not_published: 1 } }), /2 copies kept/)
  assert.equal(appliedSummary(dryRun), '')
})

test('the apply sends the reviewed digest, and the tab follows Authenticators for everyone', () => {
  const slice = readFileSync(new URL('../src/features/controlCards/controlCardsSlice.ts', import.meta.url), 'utf8')
  assert.match(slice, /'descriptor_controls_migrate', \{ apply: true, expected_digest: digest \}/)
  assert.match(slice, /getOp<ControlCardsListResult>\('control_cards_list'\)/)
  const shell = readFileSync(new URL('../src/components/AppShell.tsx', import.meta.url), 'utf8')
  const authenticators = shell.indexOf('Authenticators\n')
  const controlCards = shell.indexOf('Control cards\n')
  assert.ok(authenticators > 0 && controlCards > authenticators)
  // Not behind the administrator flag: the managed section is for every viewer, by role.
  assert.doesNotMatch(shell.slice(authenticators, controlCards + 40), /showAuthenticators \? \(\s*<button[^]*Control cards/)
  const panel = readFileSync(new URL('../src/features/controlCards/ControlCardsPanel.tsx', import.meta.url), 'utf8')
  assert.match(panel, /list\?\.native \?/)
})
