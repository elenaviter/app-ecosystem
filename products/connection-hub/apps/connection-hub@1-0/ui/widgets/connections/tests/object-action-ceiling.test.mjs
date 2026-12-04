// The editor reads a Control's object.action exactly as Connection Hub does; the cases
// are shared with the Hub's test (tests/fixtures/object-action-ceiling-cases.json).
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'

import { operationInControl } from '../src/features/delegatedAccess/agentCardConsent.ts'
import { operationOutsideControl } from '../src/features/delegatedAccess/controlCardPreview.ts'
import { controlAllowsNamedOperation } from '../src/features/delegatedAccess/objectActionCeiling.ts'
import { outsideRowKey, removedOutsideControl } from '../src/features/delegatedAccess/controlNarrowing.ts'

const { cases } = JSON.parse(readFileSync(new URL('./fixtures/object-action-ceiling-cases.json', import.meta.url), 'utf8'))

test('the editor applies the Hub rule to every shared case', () => {
  for (const { allowed, operation, allows } of cases) {
    assert.equal(controlAllowsNamedOperation(allowed, operation), allows, `${JSON.stringify(allowed)} ${operation}`)
    assert.equal(operationInControl({ slack: allowed }, 'slack', operation), allows)
    assert.equal(operationOutsideControl({ mode: 'and', controlOperations: { slack: allowed } }, 'slack', operation), !allows)
  }
})

test('a Save names only the outside-Control rows the owner removed', () => {
  const rows = [
    { resource: 'r', namespace: 'slack', operation: 'object.action.post_message' },
    { resource: 'r', namespace: 'slack', operation: 'object.search' },
    { resource: 'r', operation: 'named_services_call' },
    { resource: 'r', claim: 'slack:post' },
  ]
  const removed = new Set([outsideRowKey(rows[0]), outsideRowKey(rows[2])])
  assert.deepEqual(removedOutsideControl(rows, removed), { r: { slack: ['object.action.post_message'] } })
  assert.deepEqual(removedOutsideControl(rows, new Set()), {})
})
