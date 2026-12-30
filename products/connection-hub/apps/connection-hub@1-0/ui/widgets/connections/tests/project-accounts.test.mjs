// What a person reads before a project may use their account, and the switch on an agent's Card.
import assert from 'node:assert/strict'
import test from 'node:test'

import { moreAbout, questionFromLocation, rightsByAudience, rightsInWords, whatFollows } from '../src/features/projectAccounts/projectAccountWords.ts'
import { projectAccountsOn, saidNoBefore, startsOn } from '../src/features/projectAccounts/cardSwitch.ts'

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

test('one account can have Personal Mail and shared Documents', () => {
  const mixed = { ...account('docs:read', 'mail:read'), own_agents_rights: ['mail:read'] }
  assert.deepEqual(rightsByAudience(mixed), { personal: ['mail:read'], shared: ['docs:read'] })
  assert.equal(rightsInWords(rightsByAudience(mixed).personal), 'search and read mail')
  assert.deepEqual(rightsByAudience(account('docs:read')), { personal: [], shared: ['docs:read'] })
})

test('only a question the Hub made is read from the address', () => {
  assert.equal(questionFromLocation(`?project_accounts_question=${'a'.repeat(32)}`), 'a'.repeat(32))
  for (const search of ['', '?project_accounts_question=', '?project_accounts_question=a/b', '?confirm=1']) {
    assert.equal(questionFromLocation(search), '')
  }
})

test('the page shows what the server says, and no switch where it says nothing', () => {
  assert.equal(projectAccountsOn({ project_accounts_on: true }), true)
  assert.equal(projectAccountsOn({ project_accounts_on: false }), false)
  assert.equal(projectAccountsOn({}), undefined)
  assert.equal(projectAccountsOn(undefined), undefined)
})

test('an approval starts with off after an earlier no, also where the project uses no accounts now', () => {
  const agent = (more, client_id = 'a') => ({ client_id, ...more })
  assert.equal(saidNoBefore([], 'a', false), false)
  assert.equal(saidNoBefore([], 'a', true), true)
  assert.equal(saidNoBefore([agent({ project_accounts_on: true })], 'a', true), false)
  assert.equal(saidNoBefore([agent({ project_accounts_on: false })], 'a', false), true)
  assert.equal(saidNoBefore([agent({ project_accounts_no: true })], 'a', false), true)
  assert.equal(saidNoBefore([agent({ project_accounts_no: true }, 'b')], 'a', false), false)
})

test('a Card cut down to single acts starts with the switch off', () => {
  assert.equal(startsOn({ r: ['read', 'write'] }, { r: ['read', 'write'] }), true)
  assert.equal(startsOn({ r: ['read', 'write'] }, { r: ['read'] }), false)
  assert.equal(startsOn({ r: ['read'] }, {}), false)
})
