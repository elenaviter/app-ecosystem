// An operation that a deployment keeps for administrators answers with a sentence for a person, at the first request of
// a guarded action (its CSRF token) as at the action itself.
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'

import { errorDetail, OPERATION_NOT_ALLOWED } from '../src/api/errorDetail.ts'

test('a hidden operation is refused in plain words', () => {
  assert.equal(errorDetail({ detail: 'Bundle operation remote_mcp_connector_create is not visible to this user' }, 'x'),
    OPERATION_NOT_ALLOWED)
  assert.doesNotMatch(OPERATION_NOT_ALLOWED, /operation|bundle|_/i)
})

test('any other refusal keeps the words of the server', () => {
  for (const detail of ['Bundle operation x is not available', 'Not allowed']) {
    assert.equal(errorDetail({ detail }, 'x'), detail)
  }
})

test('both requests of a guarded action read their refusal the same way', () => {
  const client = readFileSync(new URL('../src/api/client.ts', import.meta.url), 'utf8')
  const token = client.slice(client.indexOf('async function operationCsrfToken'), client.indexOf('export class OperationError'))
  const call = client.slice(client.indexOf('async function request<T>'))
  for (const part of [token, call]) assert.match(part, /errorDetail\(parsed, text \|\| response\.statusText\)/)
})
