// The question about an outside server as a person meets it: which address, which tools, under whose sign-in.
import assert from 'node:assert/strict'
import test from 'node:test'

import { launchBrowser, startFixtureServer } from './browser-fixture.mjs'

test('one question names the address, every tool and whose sign-in it is', async (t) => {
  const browser = await launchBrowser()
  if (!browser) {
    t.skip('no Chromium available; set PLAYWRIGHT_CHROMIUM_EXECUTABLE to run the mounted page')
    return
  }
  const session = new URL('./fixtures/no-session.ts', import.meta.url).pathname
  const server = await startFixtureServer({ '@kdcube/components-core/session': session })
  try {
    const open = async (query, size = { width: 1100, height: 700 }) => {
      const page = await browser.newPage({ viewport: size })
      await page.route('**/csrf', (route) => route.fulfill({ status: 200, contentType: 'application/json',
        body: '{"csrf_required":false}' }))
      await page.goto(`${server.resolvedUrls.local[0]}tests/fixtures/project-servers.html${query}`)
      await page.getByRole('button', { name: 'Allow' }).waitFor()
      return page
    }
    const shots = process.env.PROJECT_ACCOUNTS_SHOTS
    const page = await open('')
    const text = await page.locator('.project-accounts').innerText()
    assert.match(text, /Let the team use Our notes\?/)
    assert.match(text, /https:\/\/notes\.example\/mcp/)
    assert.match(text, /Every agent of Street library can then call these tools:\s+Add_note\s+search/)
    assert.match(text, /What agents do there happens under your sign-in\. What they send goes to this server\./)
    if (shots) await page.screenshot({ path: `${shots}/server-computer.png` })
    await page.getByRole('button', { name: 'Allow' }).click()
    await page.getByText('Saved. You can close this page.').waitFor()
    assert.deepEqual(await page.evaluate(() => window.__sent), [['project_server_question_answer', { question: 'q', allow: true, ends: [] }]])

    const phone = await open('?long=1', { width: 390, height: 800 })
    assert.equal(await phone.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), true)
    if (shots) await phone.screenshot({ path: `${shots}/server-phone.png`, fullPage: true })
    await phone.getByRole('button', { name: 'Not now' }).click()
    await phone.getByText('Nothing changed.').waitFor()

    const own = await open('?own=1', { width: 390, height: 800 })
    const said = await own.locator('.project-accounts').innerText()
    assert.match(said, /Let your agents use Our notes\?/)
    assert.match(said, /Only your own agents in Street library can then call these tools:/)
    assert.doesNotMatch(said, /team|[Ee]very agent/)
    if (shots) await own.screenshot({ path: `${shots}/server-own-phone.png` })

    const named = await open('?own=1&service=Notes', { width: 390, height: 800 })
    assert.match(await named.locator('h1').innerText(), /^Let your agents use Notes \(Our notes\)\?$/)
    if (shots) await named.screenshot({ path: `${shots}/server-service-phone.png` })
    assert.match(await (await open('?service=our%20Notes')).locator('h1').innerText(), /^Let the team use Our notes\?$/)

    const changed = await open('?changed=1')
    assert.deepEqual((await changed.locator('.project-accounts li').allInnerTexts()).map((line) => line.split(/\s*\n\s*/)),
      [['Add_note · changed since your last yes', 'Writes a note and sends it to everybody.'], ['search']])
    if (shots) await changed.screenshot({ path: `${shots}/server-changed.png` })

    assert.doesNotMatch(text, /What it is for|They may write to/)
    for (const [writes, says] of [['', 'nobody yet'], ['everyone', 'everyone'], ['unread', 'can’t be read just now'],
      ['ana@example.com,@school.example', 'ana@example.com, @school.example']]) {
      const mail = await open(`?own=1&purpose=Letters%20to%20parents&writes=${writes}`, { width: 390, height: 800 })
      const words = await mail.locator('.project-accounts').innerText()
      assert.match(words, /What it is for: Letters to parents\n/)
      assert.ok(words.includes(`They may write to: ${says}`), words)
      if (shots && writes.includes('@')) await mail.screenshot({ path: `${shots}/server-mail-phone.png` })
      await mail.close()
    }

    const other = await open('?ends=Company', { width: 390, height: 800 })
    assert.match(await other.locator('.project-accounts').innerText(), /Today agents here use the account Company\. If you allow this, they use this one instead\.\n/)
    // the yes says back what the page named, so nothing else ends with it
    for (const [size, width, height] of [['phone', 390, 700], ['computer', 1100, 440]]) {
      const several = await open('?ends=Company,Anna%20at%20home', { width, height })
      assert.match(await several.locator('.project-accounts').innerText(), /Today agents here use the accounts Company, Anna at home\. If you allow this, they use this one instead\.\n/)
      if (shots) await several.screenshot({ path: `${shots}/server-ends-two-${size}.png` })
      await several.getByRole('button', { name: 'Allow' }).click()
      await several.getByText('Saved. You can close this page.').waitFor()
      assert.deepEqual((await several.evaluate(() => window.__sent))[0][1].ends, ['loan-0', 'loan-1'])
    }
    for (const [ends, says, sent] of [['?', 'another account of this service', ['loan-0']], ['Company,?', 'the account Company and another account of this service', ['loan-0', 'loan-1']]]) {
      const unread = await open(`?ends=${encodeURIComponent(ends)}`, { width: 390, height: 800 })
      assert.ok((await unread.locator('.project-accounts').innerText()).includes(`Today agents here use ${says}. If you allow this, they use this one instead.`))
      if (shots) await unread.screenshot({ path: `${shots}/server-ends-unread-${sent.length}.png` })
      await unread.getByRole('button', { name: 'Allow' }).click()
      await unread.getByText('Saved. You can close this page.').waitFor()
      assert.deepEqual((await unread.evaluate(() => window.__sent))[0][1].ends, sent)
      await unread.close()
    }
    for (const [before, name, words] of [
      ['shared', 'server-ends-shared', /Today everybody’s agents here use the account Company\. If you allow this, they can’t any more\.\n/],
      ['own', 'server-ends-own', /Today your agents use the account Company\. If you allow this, they use this one instead\.\n/]]) {
      for (const [size, width, height] of [['phone', 390, 700], ['computer', 1100, 440]]) {
        const mine = await open(`?own=1&ends=Company&before=${before}`, { width, height })
        assert.match(await mine.locator('.project-accounts').innerText(), words)
        if (shots) await mine.screenshot({ path: `${shots}/${name}-${size}.png` })
      }
    }

    const refused = await open('?refused=project_server_is_our_own')
    await refused.getByRole('button', { name: 'Allow' }).click()
    assert.equal(await refused.getByRole('alert').innerText(), 'This server can’t be shared: its sign-in is your own access here.')
  } finally {
    await browser.close()
    await server.close()
  }
})
