// A hosted agent's editor after a Save that adds the user's own connector.
// - A reopened editor showed the connector unticked: it seeded from the Card's
//   defaults, which never held the connector, though a new conversation gets it
//   (the Hub's slice guard keeps a connector's own grants). Connectors now seed
//   from the Card's grants, the rest still from the defaults.
// - An owner's Save on an unsynced Card after an administrator's Control change
//   answered a raw retryable code. The Hub now pins the Card to the live Control;
//   if the Control moves again mid-Save the editor retries once, then says so plainly.
import assert from 'node:assert/strict'
import test from 'node:test'

import {
  AGENT_CAPABILITY_DEFAULT_STANDARD_PROPERTY,
  defaultsSeedRecord,
} from '../src/features/delegatedAccess/hostedAgentDefaults.ts'
import {
  CONTROL_CHANGED_MESSAGE,
  CONTROL_REVISION_CONFLICT,
  isControlRevisionConflict,
  saveRetryingControlChange,
} from '../src/features/delegatedAccess/controlChangedSave.ts'

const NAMED = '*/api/integrations/bundles/*/*/kdcube-services@1-0/public/mcp/named_services*'
const CONNECTOR = 'urn:connection-hub:remote-mcp:mcp_0123456789abcdef01234567'

const card = {
  access_id: 'agent-1',
  resource_grants: { [NAMED]: ['named_services:use'], [CONNECTOR]: ['external_mcp:use'] },
  resource_operations: { [NAMED]: ['named_services_list', 'named_services_search'], [CONNECTOR]: ['records.search'] },
  named_service_operations: { [NAMED]: { cnv: ['object.list', 'object.search'] } },
  properties: {
    // As every Card saved before this change holds them: the defaults never name the connector.
    [AGENT_CAPABILITY_DEFAULT_STANDARD_PROPERTY]: {
      resource_grants: { [NAMED]: ['named_services:use'] },
      resource_operations: { [NAMED]: ['named_services_search'] },
      named_service_operations: { [NAMED]: { cnv: ['object.search'] } },
    },
  },
}

test('a reopened editor shows the connector the Card grants', () => {
  const seeded = defaultsSeedRecord(card)
  assert.deepEqual(seeded.resource_grants[CONNECTOR], ['external_mcp:use'])
  assert.deepEqual(seeded.resource_operations[CONNECTOR], ['records.search'])
})

test('the rest still seeds from the defaults', () => {
  const seeded = defaultsSeedRecord(card)
  assert.deepEqual(seeded.resource_operations[NAMED], ['named_services_search'])
  assert.deepEqual(seeded.named_service_operations[NAMED], { cnv: ['object.search'] })
})

test('a connector the Card no longer grants is not seeded from stale defaults', () => {
  const stale = {
    ...card,
    resource_grants: { [NAMED]: ['named_services:use'] },
    resource_operations: { [NAMED]: ['named_services_list', 'named_services_search'] },
    properties: {
      [AGENT_CAPABILITY_DEFAULT_STANDARD_PROPERTY]: {
        ...card.properties[AGENT_CAPABILITY_DEFAULT_STANDARD_PROPERTY],
        resource_grants: { [NAMED]: ['named_services:use'], [CONNECTOR]: ['external_mcp:use'] },
        resource_operations: { [NAMED]: ['named_services_search'], [CONNECTOR]: ['records.search'] },
      },
    },
  }
  const seeded = defaultsSeedRecord(stale)
  assert.equal(seeded.resource_grants[CONNECTOR], undefined)
  assert.equal(seeded.resource_operations[CONNECTOR], undefined)
})

test('a Save the Control moved under is sent once more', async () => {
  const answers = [{ ok: false, error: CONTROL_REVISION_CONFLICT, retryable: true, status: 503 }, { ok: true }]
  let sent = 0
  const result = await saveRetryingControlChange(async () => answers[sent++])
  assert.equal(sent, 2)
  assert.deepEqual(result, { ok: true })
})

test('only once, and any other answer is not retried', async () => {
  let sent = 0
  const conflict = { ok: false, error: CONTROL_REVISION_CONFLICT }
  assert.equal(isControlRevisionConflict(await saveRetryingControlChange(async () => { sent += 1; return conflict })), true)
  assert.equal(sent, 2)
  sent = 0
  await saveRetryingControlChange(async () => { sent += 1; return { ok: false, error: 'delegated_card_revision_conflict', status: 409 } })
  assert.equal(sent, 1)
})

test('the owner reads a plain sentence, never the code', () => {
  assert.doesNotMatch(CONTROL_CHANGED_MESSAGE, /agent_capability|revision|_/)
  assert.match(CONTROL_CHANGED_MESSAGE, /Your choices are kept; press Save again\./)
})
