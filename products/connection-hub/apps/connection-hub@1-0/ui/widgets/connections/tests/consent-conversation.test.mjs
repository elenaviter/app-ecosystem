// A hosted agent's consent link names the conversation the demand was raised in;
// the approval sends it with the grant, and says so when only the Card changed.
import assert from 'node:assert/strict'
import test from 'node:test'

import { agentCardConsentFromParams, conversationNotUpdated } from '../src/features/delegatedAccess/agentCardConsent.ts'
import { agentGrantWirePayload } from '../src/features/delegatedAccess/agentGrantPayload.ts'

const params = (values) => (key) => values[key] ?? ''
const base = { agent_card_consent: '1', agent_client_id: 'kdcube-agent:app@1-0:main', resource: 'r', claims: 'slack:post' }

test('the link conversation and epoch reach the consent request', () => {
  const request = agentCardConsentFromParams(params({ ...base, conversation_id: 'c1', conversation_epoch: '3' }))
  assert.equal(request.conversationId, 'c1')
  assert.equal(request.conversationEpoch, 3)
  const plain = agentCardConsentFromParams(params(base))
  assert.equal(plain.conversationId, undefined)
  assert.equal(plain.conversationEpoch, undefined)
})

test('the grant carries the conversation, and the epoch only with it', () => {
  const sent = agentGrantWirePayload({ clientId: 'c', resource: 'r', claims: [], conversationId: 'c1', conversationEpoch: 0 })
  assert.equal(sent.conversation_id, 'c1')
  assert.equal(sent.conversation_epoch, 0)
  const none = agentGrantWirePayload({ clientId: 'c', resource: 'r', claims: [], conversationEpoch: 2 })
  assert.equal('conversation_id' in none, false)
  assert.equal('conversation_epoch' in none, false)
})

test('a conversation that no longer exists is reported', () => {
  assert.equal(conversationNotUpdated({ ok: true, conversation_slice: { updated: false, reason: 'consent_conversation_gone' } }), true)
  assert.equal(conversationNotUpdated({ ok: true, conversation_slice: { updated: true } }), false)
  assert.equal(conversationNotUpdated({ ok: true }), false)
})
