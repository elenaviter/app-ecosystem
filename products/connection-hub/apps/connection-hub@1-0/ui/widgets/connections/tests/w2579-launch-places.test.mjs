import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'

import { placesInUse } from '../src/features/delegatedAccess/launchPlaces.ts'

// W2579: the launch number says what it counts and which agents hold its places
test('the launch number shows its places in use, by name, and how many are free', () => {
  assert.equal(placesInUse([
    { alias: 'ana', state: 'running' },
    { alias: 'ben', state: 'running' },
    { alias: 'cleo', state: 'signing_in', until: '2026-12-22T17:33:00+00:00' },
  ], 3), '3 in use now (ana, ben, cleo (sign-in open until 17:33Z)), 0 free.')
  assert.equal(placesInUse([{ alias: 'dan', state: 'waiting_approval', until: '2026-12-22T17:41:00+00:00' }], 2),
    '1 in use now (dan (waits for your approval until 17:41Z)), 1 free.')
  assert.equal(placesInUse([], 2), '0 in use now, 2 free.')
  assert.equal(placesInUse([{ alias: 'ana', state: 'starting' }], null), '1 in use now (ana (starting)).')
  assert.equal(placesInUse(null, 3), '')
})

test('the field says what it counts', () => {
  const page = readFileSync(new URL('../src/features/delegatedAccess/AgentLaunchConsentPage.tsx', import.meta.url), 'utf8')
  assert.match(page, /Agents the coordinator may have running for you at once/)
  assert.match(page, /Counts every agent the coordinator started for you from the board that still runs/)
  assert.match(page, /\{placesInUse\(places, capacity\)\}/)
  assert.doesNotMatch(page, /Maximum concurrent agents/)
})
