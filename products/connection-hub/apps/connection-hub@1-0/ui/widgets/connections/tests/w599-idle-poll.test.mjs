// W599: an open Connections page asked up to 24 requests every 30 s while a list could not be read. It now sends one
// small liveness request on a growing, jittered pause, and re-reads the lists only when the server answers again.
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'

import { MISSING_PROBE_BASE_MS, MISSING_PROBE_MAX_MS, nextProbeDelay } from '../src/api/lostRead.ts'

test('the pause doubles each time up to the cap', () => {
  const noJitter = () => 0
  assert.equal(nextProbeDelay(0, noJitter), MISSING_PROBE_BASE_MS, '2 s to start')
  assert.equal(nextProbeDelay(1, noJitter), MISSING_PROBE_BASE_MS * 2)
  assert.equal(nextProbeDelay(2, noJitter), MISSING_PROBE_BASE_MS * 4)
  assert.equal(nextProbeDelay(5, noJitter), MISSING_PROBE_MAX_MS, '2 s * 2^5 = 64 s, capped to 60 s')
  assert.equal(nextProbeDelay(40, noJitter), MISSING_PROBE_MAX_MS, 'stays at the cap, never overflows')
})

test('a random part of up to one pause is added, so pages do not all ask at the same moment', () => {
  for (const attempt of [0, 1, 3, 8]) {
    const base = Math.min(MISSING_PROBE_BASE_MS * 2 ** attempt, MISSING_PROBE_MAX_MS)
    assert.equal(nextProbeDelay(attempt, () => 0), base, 'no jitter: exactly the pause')
    assert.ok(Math.abs(nextProbeDelay(attempt, () => 0.5) - base * 1.5) < 1e-9, 'half jitter: one and a half pauses')
    const high = nextProbeDelay(attempt, () => 0.999999)
    assert.ok(high >= base && high < 2 * base, `attempt ${attempt}: within [pause, 2*pause)`)
  }
})

test('the probe is one small request to the liveness endpoint, never a re-read of the six lists', () => {
  const client = readFileSync(new URL('../src/api/client.ts', import.meta.url), 'utf8')
  const start = client.indexOf('export async function probeServerReachable')
  assert.ok(start >= 0, 'probeServerReachable exists')
  const probe = client.slice(start, start + 900)
  assert.match(probe, /\/api\/cp-frontend-config/, 'hits the liveness endpoint')
  assert.match(probe, /method: 'GET'/, 'a read')
  assert.match(probe, /AbortController/, 'has a short time limit')
  assert.match(probe, /\[502, 503, 504\]/, 'a gateway page for a restarting server is not an answer')
  assert.doesNotMatch(probe, /readThroughDrops|delegated_access_list|delegated_invocation_policies_read/, 'not a list read')
})

test('while a list is lost the page probes once on a growing pause, never all six on a fixed clock', () => {
  const app = readFileSync(new URL('../src/App.tsx', import.meta.url), 'utf8')
  const start = app.indexOf('const readMissing =')
  assert.ok(start >= 0, 'the readMissing effect exists')
  const effect = app.slice(start, app.indexOf('[readMissing, refresh]'))
  assert.match(effect, /probeServerReachable\(\)/, 'it sends the small probe')
  assert.match(effect, /nextProbeDelay\(/, 'it waits a growing pause between probes')
  assert.match(effect, /void refresh\(\)/, 'when the server answers it reads the lists')
  assert.doesNotMatch(effect, /setInterval/, 'no fixed-clock interval that re-reads the lists')
  assert.doesNotMatch(app, /MISSING_AGAIN_MS/, 'the old 30 s fixed clock is gone')
})
