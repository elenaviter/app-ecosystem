// A read the network lost is asked again by itself; a refusal of the server, and a change, never are.
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'

import { LOST_CHANGE, LOST_READ, askAgainOnce, changeOnce, readThroughDrops } from '../src/api/lostRead.ts'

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

test('a gateway that answers for a restarting server is no answer: a read is asked again', async () => {
  for (const status of [502, 503, 504]) {
    const page = () => { throw Object.assign(new Error('<html><h1>502 Bad Gateway</h1></html>'), { status }) }
    let asked = 0
    assert.equal(await readThroughDrops(async () => { asked += 1; return asked < 2 ? page() : 'cards' }, [0]), 'cards', String(status))
    await assert.rejects(readThroughDrops(async () => page(), [0]), { message: LOST_READ })
    let sent = 0
    await assert.rejects(changeOnce(async () => { sent += 1; return page() }), { message: LOST_CHANGE })
    assert.equal(sent, 1, 'a change is still sent once')
  }
  const said = Object.assign(new Error('Google does not answer now.'), { status: 503, worded: true })
  await assert.rejects(changeOnce(async () => { throw said }), said, 'a sentence of the server itself stays')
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

test('the token before a change is asked for once more when it was lost; the change itself is not', async () => {
  let asked = 0
  assert.equal(await askAgainOnce(async () => { asked += 1; return asked < 2 ? lost() : 'token' }, 0), 'token')
  asked = 0
  await assert.rejects(changeOnce(() => askAgainOnce(async () => { asked += 1; return lost() }, 0)), { message: LOST_CHANGE })
  assert.equal(asked, 2, 'it stops')
  asked = 0
  await assert.rejects(askAgainOnce(async () => { asked += 1; throw new Error('Not yours') }, 0), { message: 'Not yours' })
  assert.equal(asked, 1, 'a refusal is an answer')
  const client = readFileSync(new URL('../src/api/client.ts', import.meta.url), 'utf8')
  assert.match(client, /askAgainOnce\(\(\) => operationCsrfToken\(/)
  assert.equal(client.match(/askAgainOnce\(/g).length, 1, 'nothing else goes this way')
})

test('only reads go through the repeated way', () => {
  const client = readFileSync(new URL('../src/api/client.ts', import.meta.url), 'utf8')
  const body = (name) => client.slice(client.indexOf(`export function ${name}`)).split('\n}\n')[0]
  for (const name of ['getOp', 'getPublicOp', 'postReadOp', 'getBundlesCatalog']) assert.match(body(name), /readThroughDrops\(/, name)
  for (const name of ['postOp', 'postPublicOp']) assert.match(body(name), /changeOnce\(/, name)
})
