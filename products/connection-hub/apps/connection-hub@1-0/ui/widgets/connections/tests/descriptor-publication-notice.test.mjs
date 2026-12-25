// Before an administrator opens or saves an agent's shared descriptor Control, Connection Hub asks the
// agent's application to publish its current descriptor. The editor says when that changed the Control,
// and when it could not be checked it shows the published Control with its revision and time.
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'

import { isStaleEditRefusal } from '../src/features/delegatedAccess/cardFreshness.ts'
import { descriptorPublicationNotice } from '../src/features/delegatedAccess/descriptorPublication.ts'

const at = '2026-11-28T20:00:00Z'

test('a current, unchanged Control needs no notice', () => {
  for (const state of ['unchanged', 'recent']) {
    assert.equal(descriptorPublicationNotice({ state, current: true, control_changed: false }), null)
  }
  assert.equal(descriptorPublicationNotice(undefined), null)
})

test('a Control the application just republished asks for a review', () => {
  const notice = descriptorPublicationNotice({ state: 'published', current: true, control_changed: true,
    published_revision: 7, published_at: at })
  assert.equal(notice.title, "The agent's descriptor changed; review the new Control")
  assert.match(notice.body, /revision 7/)
})

test('a busy, unready or unbound application shows the published Control with its revision and time', () => {
  for (const [state, reason] of [['busy', 'being deployed'], ['unavailable', 'not ready'],
    ['not_bound', 'cannot publish it on request'], ['failed', 'did not answer']]) {
    const notice = descriptorPublicationNotice({ state, current: false, published_revision: 3, published_at: at })
    assert.equal(notice.tone, 'warn')
    assert.match(notice.body, /published Control, revision 3 \(saved /)
    assert.match(notice.body, new RegExp(reason))
  }
})

test('an agent the application no longer declares is named', () => {
  const notice = descriptorPublicationNotice({ state: 'refused:agent_not_declared', current: false })
  assert.equal(notice.title, 'The application no longer declares this agent')
})

test('a Save refused because the descriptor changed pins the editor until the Control is reloaded', () => {
  assert.equal(isStaleEditRefusal({ status: 409, error: 'descriptor_control_changed' }), true)
  const panel = readFileSync(new URL('../src/features/delegatedAccess/DelegatedAccessPanel.tsx', import.meta.url), 'utf8')
  assert.match(panel, /<DescriptorPublicationBanner publication=\{record\.descriptor_publication\} \/>/)
  assert.match(panel, /updated\?\.error === DESCRIPTOR_CONTROL_CHANGED/)
})
