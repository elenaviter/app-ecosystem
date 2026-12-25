// W1347: Anonymize, the model: the shared contract, stand-ins, collection and whole-value scrubbing.
import assert from 'node:assert/strict'
import test from 'node:test'

import {
  ANONYMIZE_KEY, ANONYMIZE_VECTOR, readAnonymize, Registry, standIn, writeAnonymize,
} from '../src/features/anonymize/anonymize.ts'

const SALT = '00112233445566778899aabbccddeeff'
const memory = () => { const data = new Map(); return { getItem: (key) => data.get(key) ?? null, setItem: (key, value) => data.set(key, value), data } }

test('the contract both apps share: the key and the test vector (the board checks the same outputs)', () => {
  assert.equal(ANONYMIZE_KEY, 'kdcube.display.anonymize')
  const out = ANONYMIZE_VECTOR.cases.map(({ kind, real }) => standIn(kind, real, ANONYMIZE_VECTOR.salt))
  assert.deepEqual(out, ['person-2ac6c7@example.com', 'acct-ee6faa', 'acct-ee6faa/repo-dd003b'])
})

test('the same value is the same stand-in; another salt gives another; case does not matter', () => {
  assert.equal(standIn('email', 'A@B.org', SALT), standIn('email', ' a@b.ORG ', SALT))
  assert.notEqual(standIn('email', 'a@b.org', SALT), standIn('email', 'a@b.org', 'ffeeddccbbaa99887766554433221100'))
  assert.match(standIn('repo', 'Octo/Repo', SALT), /^acct-[0-9a-f]{6}\/repo-[0-9a-f]{6}$/)
  assert.equal(standIn('repo', 'octo/repo', SALT).split('/')[0], standIn('login', 'octo', SALT))
})

test('the setting: off by default, the salt kept when turned off and on again, read back after a reload', () => {
  const storage = memory()
  assert.deepEqual(readAnonymize(storage), { on: false, salt: '' })
  const on = writeAnonymize(true, storage)
  assert.equal(on.on, true); assert.match(on.salt, /^[0-9a-f]{32}$/)
  assert.equal(writeAnonymize(false, storage).salt, on.salt)
  assert.deepEqual(readAnonymize(storage), { on: false, salt: on.salt })
  assert.equal(writeAnonymize(true, storage).salt, on.salt)
  storage.setItem(ANONYMIZE_KEY, '{not json')
  assert.deepEqual(readAnonymize(storage), { on: false, salt: '' })
})

test('collection: identity keys, any email, any github URL; the answer is not changed', () => {
  const answer = {
    workers: [{ runtime_account: { email: 'dev@corp.io' }, grantor_email: 'Boss@Corp.io' }],
    access: { login: 'octo-dev', owners: [{ owner: 'octo-org', repositories: [{ repository: 'octo-org/widgets' }] }] },
    note: 'ask ops@corp.io or see https://github.com/other-org/tools.git',
    title: 'main', status: 'working',
  }
  const before = JSON.stringify(answer)
  const registry = new Registry(SALT)
  registry.collect(answer)
  assert.equal(JSON.stringify(answer), before)
  const seen = [...registry.values.keys()].sort()
  assert.deepEqual(seen, ['email:boss@corp.io', 'email:dev@corp.io', 'email:ops@corp.io', 'login:octo-dev', 'login:octo-org',
    'login:other-org', 'repo:octo-org/widgets', 'repo:other-org/tools'])
})

test('scrub: whole values only, longest first; an owner inside another word stays (review point 4)', () => {
  const registry = new Registry(SALT)
  registry.add('login', 'kdcube')
  registry.add('repo', 'kdcube/applications')
  registry.add('login', 'ab')
  const org = standIn('login', 'kdcube', SALT)
  const repo = standIn('repo', 'kdcube/applications', SALT)
  assert.equal(registry.scrub('kdcube/applications and kdcube.'), `${repo} and ${org}.`)
  assert.equal(registry.scrub('the key kdcube.display.anonymize, KDCube, my-kdcube, ab'), 'the key kdcube.display.anonymize, KDCube, my-kdcube, ab')
})

test('scrub: any email and any github URL, even ones never collected; idempotent on its own output', () => {
  const registry = new Registry(SALT)
  const once = registry.scrub('mail x.y@corp.io; https://github.com/someone/thing/pull/2 and git@github.com:someone/thing.git')
  assert.doesNotMatch(once, /corp\.io|someone|thing/)
  assert.equal(registry.scrub(once), once)
  assert.match(once, /https:\/\/github\.com\/acct-[0-9a-f]{6}\/repo-[0-9a-f]{6}\/pull\/2/)
})
