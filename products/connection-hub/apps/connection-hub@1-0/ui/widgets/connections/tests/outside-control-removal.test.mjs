// A held choice the Control no longer allows is removed by either natural
// action: "Remove from card" (which now unticks its row too) or unticking the
// row (which now marks it removed). Before, "Remove from card" left the row
// ticked, so the Save sent the choice as selected and nothing changed, and an
// untick alone was read by the Hub as "not sent", so the choice came back.
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'

import {
  outsideOperationKey,
  outsideRowKey,
  outsideRowOfKey,
} from '../src/features/delegatedAccess/controlNarrowing.ts'

const RESOURCE = '*/api/integrations/bundles/*/*/kdcube-services@1-0/public/mcp/named_services*'
const outside = { named_service_operations: { [RESOURCE]: { slack: ['object.action.post_message'] } } }

test('an outside operation has a key, and the key names its row', () => {
  const key = outsideOperationKey(outside, RESOURCE, 'slack', 'object.action.post_message')
  assert.equal(key, outsideRowKey({ resource: RESOURCE, namespace: 'slack', operation: 'object.action.post_message' }))
  assert.deepEqual(outsideRowOfKey(key), { resource: RESOURCE, namespace: 'slack', operation: 'object.action.post_message' })
  assert.equal(outsideOperationKey(outside, RESOURCE, 'slack', 'object.list'), null)
  assert.equal(outsideOperationKey(undefined, RESOURCE, 'slack', 'object.action.post_message'), null)
})

test('Remove from card unticks the row, and an untick of an outside row marks it removed', () => {
  const panel = readFileSync(
    new URL('../src/features/delegatedAccess/DelegatedAccessPanel.tsx', import.meta.url), 'utf8')
  const toggle = panel.slice(panel.indexOf('const toggleRemovedOutside = (key: string) => {'))
  assert.match(toggle.slice(0, 1200), /setEditNamedServiceOperations\(/, 'removing a choice edits the ticked rows too')
  const edit = panel.slice(panel.indexOf('const toggleEditNamedServiceOperation = ('))
  assert.match(edit.slice(0, 1200), /outsideOperationKey\(linkedControlCard\(editing\)\?\.outside_control/,
    'an untick of a held outside choice is recognised')
  assert.match(edit.slice(0, 1200), /if \(checked\) next\.delete\(key\); else next\.add\(key\);/)
})
