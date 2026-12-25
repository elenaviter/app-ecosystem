// The question as a person meets it: said once, answered once, and told to the page that opened it.
import assert from 'node:assert/strict'
import test from 'node:test'

import { launchBrowser, startFixtureServer } from './browser-fixture.mjs'

test('one question, one answer, and the opening page hears only that it was answered', async (t) => {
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
      await page.goto(`${server.resolvedUrls.local[0]}tests/fixtures/project-accounts.html${query}`)
      await page.getByRole('button', { name: 'Allow' }).waitFor()
      await page.evaluate(() => {
        window.__heard = []
        window.__channel = new BroadcastChannel('kdcube-connection-hub')
        window.__channel.onmessage = (event) => window.__heard.push(event.data)
      })
      return page
    }
    const shots = process.env.PROJECT_ACCOUNTS_SHOTS
    const page = await open('')
    const text = await page.locator('.project-accounts').innerText()
    assert.match(text, /Let the team use team@library\.example\?/)
    assert.match(text, /Every agent of Street library can then use it: edit Docs, draft mail\. The team can then see what is in it\./)
    assert.doesNotMatch(text, /lend|loan/i)
    if (shots) await page.screenshot({ path: `${shots}/computer.png` })
    await page.getByRole('button', { name: 'Allow' }).click()
    await page.waitForFunction(() => window.__heard.length === 1)
    assert.deepEqual(await page.evaluate(() => [window.__heard, window.__sent]), [
      [{ type: 'connection_hub.project_accounts.changed', project_ref: 'work:project:fixture', state: 'allowed' }],
      [{ question: 'q', allow: true }]])

    const phone = await open('?several=1', { width: 390, height: 800 })
    assert.match(await phone.locator('.project-accounts').innerText(), /use these 2 accounts\?/)
    assert.equal(await phone.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), true)
    if (shots) await phone.screenshot({ path: `${shots}/phone-several.png` })
    await phone.getByRole('button', { name: 'Not now' }).click()
    await phone.getByText('Nothing changed.').waitFor()

    const refused = await open('?refused=project_account_owner_or_admin_required')
    await refused.getByRole('button', { name: 'Allow' }).click()
    await refused.getByRole('alert').waitFor()
    assert.equal(await refused.getByRole('alert').innerText(), 'Only an owner or admin of the project can do this.')
    assert.deepEqual(await refused.evaluate(() => window.__heard), [])
  } finally {
    await browser.close()
    await server.close()
  }
})
