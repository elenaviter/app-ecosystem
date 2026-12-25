// What a person reads before a project may use their account, and the switch on an agent's Card.
import assert from 'node:assert/strict'
import test from 'node:test'

import { moreAbout, questionFromLocation, rightsInWords, whatFollows } from '../src/features/projectAccounts/projectAccountWords.ts'
import { hasProjectAccounts, projectAccountsOn, startsOn, withProjectAccounts } from '../src/features/projectAccounts/cardSwitch.ts'

const account = (...rights) => ({ provider_id: 'google', name: 'team@library.example', rights })

test('rights are said in words, and one without words by its own name', () => {
  assert.equal(rightsInWords(['docs:read', 'docs:write', 'mail:draft']), 'edit Docs, draft mail')
  assert.equal(rightsInWords(['docs:read']), 'read Docs')
  assert.equal(rightsInWords(['shop:refund']), 'shop:refund')
})

test('what follows for others is said wherever it holds', () => {
  assert.deepEqual(whatFollows([account('docs:read')]), ['The team can then see what is in it.'])
  assert.deepEqual(whatFollows([account('docs:write')]), ['The team can then see what is in it.'])
  assert.deepEqual(whatFollows([account('mail:send', 'mail:read')]),
    ['Mail goes out from this address.', 'The team can then see what is in it.'])
  assert.deepEqual(whatFollows([account('mail:draft')]), [])
  assert.deepEqual(whatFollows([account('docs:read'), account('slack:post')]),
    ['Posts appear under these names.', 'The team can then see what is in them.'])
  assert.match(moreAbout([account('docs:read')]), /join later.*leave the project/s)
})

test('only a question the Hub made is read from the address', () => {
  assert.equal(questionFromLocation(`?project_accounts_question=${'a'.repeat(32)}`), 'a'.repeat(32))
  for (const search of ['', '?project_accounts_question=', '?project_accounts_question=a/b', '?confirm=1']) {
    assert.equal(questionFromLocation(search), '')
  }
})

test('the switch is on until its owner turns it off, and an unchanged one is not saved', () => {
  assert.equal(projectAccountsOn({}), true)
  assert.equal(projectAccountsOn({ project_accounts: 'off' }), false)
  assert.equal(projectAccountsOn({ project_accounts: true }), false)
  assert.deepEqual(withProjectAccounts({ a: 1 }, {}, true), { a: 1 })
  assert.deepEqual(withProjectAccounts({ a: 1 }, {}, false), { a: 1, project_accounts: 'off' })
  assert.deepEqual(withProjectAccounts({}, { project_accounts: 'off' }, true), { project_accounts: 'on' })
})

test('only the owner of an agent that works in a project sees the switch', () => {
  const card = { source: 'client', grantor_subject: 'ana', control_card: { state: 'active', binding: { issuer_kind: 'application' } } }
  assert.equal(hasProjectAccounts(card, 'ana'), true)
  assert.equal(hasProjectAccounts(card, 'ben'), false)
  assert.equal(hasProjectAccounts(card, undefined), false)
  assert.equal(hasProjectAccounts({ ...card, source: 'control' }, 'ana'), false)
  assert.equal(hasProjectAccounts({ ...card, control_card: undefined }, 'ana'), false)
})

test('a Card cut down to single acts starts with the switch off', () => {
  assert.equal(startsOn({ r: ['read', 'write'] }, { r: ['read', 'write'] }), true)
  assert.equal(startsOn({ r: ['read', 'write'] }, { r: ['read'] }), false)
  assert.equal(startsOn({ r: ['read'] }, {}), false)
})
