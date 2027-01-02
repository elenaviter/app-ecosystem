// W599: an open Connections page asked up to 24 requests every 30 s while a list could not be read. It now sends one
// small request — a single read of a missing list — on a growing, jittered pause, and re-reads the lists only when a
// read works. The pause grows up to 60 s while any list stays missing, whatever the probe said.
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'

import { MISSING_PROBE_BASE_MS, MISSING_PROBE_MAX_MS, MISSING_PROBE_TIMEOUT_MS, nextProbeDelay } from '../src/api/lostRead.ts'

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

test('the probe is one single-attempt read of a missing list, the page own light read, with a time limit above a slow read', () => {
  const client = readFileSync(new URL('../src/api/client.ts', import.meta.url), 'utf8')
  const start = client.indexOf('export async function probeOperationReachable')
  assert.ok(start >= 0, 'probeOperationReachable(operation, query, timeoutMs) exists')
  const probe = client.slice(start, start + 1200)
  assert.match(probe, /apiUrl\('operations', operation\)/, "reads the given operation on the Hub app, not the platform's config")
  assert.doesNotMatch(probe, /cp-frontend-config/, 'no longer the platform endpoint, which answers while the app restarts')
  assert.match(probe, /method: 'GET'/, 'a read')
  assert.match(probe, /searchParams\.set/, "sends the page's own query (finding 3: the light read, with omit), not the heavy form")
  assert.match(probe, /MISSING_PROBE_TIMEOUT_MS/, 'a time limit far above a slow but working read')
  assert.doesNotMatch(probe, /\b2000\b|2_000/, 'not the old 2 s limit that cut off a slow read')
  assert.match(probe, /\[502, 503, 504\]/, 'a gateway page while the app restarts is not an answer')
  assert.doesNotMatch(probe, /readThroughDrops/, 'one attempt, without its three repeats')
})

test('the probe time limit is well above a slow but working read', () => {
  assert.ok(MISSING_PROBE_TIMEOUT_MS >= 20_000, `far above a few-second read (is ${MISSING_PROBE_TIMEOUT_MS} ms)`)
})

test('while a list is lost the page probes one missing list on a growing pause, never all six on a fixed clock', () => {
  const app = readFileSync(new URL('../src/App.tsx', import.meta.url), 'utf8')
  const start = app.indexOf('const readMissing =')
  assert.ok(start >= 0, 'the readMissing effect exists')
  const effect = app.slice(start, app.indexOf('[readMissing, refresh]'))
  assert.match(effect, /probeOperationReachable\(op\.operation, op\.query\)/, 'it probes one missing list with its own query')
  assert.match(effect, /missingOpsRef\.current\[0\]/, 'it asks a list that is actually away')
  assert.match(effect, /delegated_access_list', query: \{ invocation_policies: 'omit' \}/, 'the Cards probe is the light read, omit included (finding 3)')
  assert.match(effect, /nextProbeDelay\(/, 'it waits a growing pause between probes')
  assert.match(effect, /void refresh\(\)/, 'when a read works it reads the lists once')
  assert.doesNotMatch(effect, /setInterval/, 'no fixed-clock interval that re-reads the lists')
  assert.doesNotMatch(app, /MISSING_AGAIN_MS/, 'the old 30 s fixed clock is gone')
})

test('the pause grows whatever the probe said; it resets only on a read that worked or the person returning', () => {
  const app = readFileSync(new URL('../src/App.tsx', import.meta.url), 'utf8')
  const effect = app.slice(app.indexOf('const readMissing ='), app.indexOf('[readMissing, refresh]'))
  // One timer and one probe, however often the person returns (finding 2): the schedule clears before it sets, and a
  // second probe cannot start beside the first.
  assert.match(effect, /let inFlight = false/, 'a guard against a second probe')
  assert.match(effect, /if \(stopped \|\| inFlight\) return/, 'the probe steps aside while one is already under way')
  assert.match(effect, /clearTimer\(\);\n\s*timer = setTimeout/, 'the schedule clears the pending timer before it sets one')
  // Reset the pause (attempt = 0) in exactly two places: a read that worked, and the person coming back (`now`).
  assert.equal((effect.match(/(?<!let )attempt = 0/g) || []).length, 2, 'the pause drops back only on a read that worked or a return')
  assert.match(effect, /const now = \(\) => \{[\s\S]*?attempt = 0;[\s\S]*?schedule\(0\)/, 'a return tries at once from the base pause')
})
