// W3046: a read the network lost is asked again by itself; a refusal of the server, and a change, never are.
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'

import { LOST_CHANGE, LOST_READ, changeOnce, readThroughDrops } from '../src/api/lostRead.ts'

const lost = () => { throw new TypeError('Failed to fetch') }

test('a read lost on its way is asked again, and its answer counts', async () => {
  let asked = 0
  assert.equal(await readThroughDrops(async () => { asked += 1; return asked < 3 ? lost() : 'cards' }, [0, 0, 0]), 'cards')
  assert.equal(asked, 3)
})

test('a read that stays lost ends, in words of ours and never the browser\'s', async () => {
  let asked = 0
  await assert.rejects(readThroughDrops(async () => { asked += 1; return lost() }, [0, 0]), { message: LOST_READ })
  assert.equal(asked, 3, 'it stops')
  for (const words of [LOST_READ, LOST_CHANGE]) assert.doesNotMatch(words, /fetch|Load failed|TypeError/)
})

test('a refusal of the server is an answer: it is not asked again', async () => {
  let asked = 0
  await assert.rejects(readThroughDrops(async () => { asked += 1; throw new Error('Not yours') }, [0]), { message: 'Not yours' })
  assert.equal(asked, 1)
})

test('a change is sent once, and when its answer is lost the page says to look first', async () => {
  let sent = 0
  await assert.rejects(changeOnce(async () => { sent += 1; return lost() }), { message: LOST_CHANGE })
  assert.equal(sent, 1)
})

test('only reads go through the repeated way', () => {
  const client = readFileSync(new URL('../src/api/client.ts', import.meta.url), 'utf8')
  const body = (name) => client.slice(client.indexOf(`export function ${name}`)).split('\n}\n')[0]
  for (const name of ['getOp', 'getPublicOp', 'postReadOp', 'getBundlesCatalog']) assert.match(body(name), /readThroughDrops\(/, name)
  for (const name of ['postOp', 'postPublicOp']) assert.match(body(name), /changeOnce\(/, name)
})
