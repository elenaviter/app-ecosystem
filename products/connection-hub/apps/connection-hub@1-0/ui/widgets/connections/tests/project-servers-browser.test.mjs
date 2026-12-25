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
    assert.deepEqual(await page.evaluate(() => window.__sent), [['project_server_question_answer', { question: 'q', allow: true }]])

    const phone = await open('?long=1', { width: 390, height: 800 })
    assert.equal(await phone.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), true)
    if (shots) await phone.screenshot({ path: `${shots}/server-phone.png`, fullPage: true })
    await phone.getByRole('button', { name: 'Not now' }).click()
    await phone.getByText('Nothing changed.').waitFor()

    const changed = await open('?changed=1')
    assert.deepEqual((await changed.locator('.project-accounts li').allInnerTexts()).map((line) => line.split(/\s*\n\s*/)),
      [['Add_note · changed since your last yes', 'Writes a note and sends it to everybody.'], ['search']])
    if (shots) await changed.screenshot({ path: `${shots}/server-changed.png` })

    const refused = await open('?refused=project_server_is_our_own')
    await refused.getByRole('button', { name: 'Allow' }).click()
    assert.equal(await refused.getByRole('alert').innerText(), 'This server can’t be shared: its sign-in is your own access here.')
  } finally {
    await browser.close()
    await server.close()
  }
})
