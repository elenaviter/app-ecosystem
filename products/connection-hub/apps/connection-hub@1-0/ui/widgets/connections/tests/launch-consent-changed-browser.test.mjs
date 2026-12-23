// Saving or revoking the launch consent says so once on the shared same-origin channel, with the project and the new
// state and nothing of what was allowed, so the page that opened the form goes on by itself.
import assert from 'node:assert/strict'
import test from 'node:test'

import { launchBrowser, startFixtureServer } from './browser-fixture.mjs'

test('a saved and a revoked consent are each announced once, without what was allowed', async (t) => {
  const browser = await launchBrowser()
  if (!browser) {
    t.skip('no Chromium available; set PLAYWRIGHT_CHROMIUM_EXECUTABLE to run the mounted form')
    return
  }
  const server = await startFixtureServer()
  try {
    const page = await browser.newPage({ viewport: { width: 1100, height: 1100 } })
    await page.route('**/csrf', (route) => route.fulfill({ status: 200, contentType: 'application/json',
      body: '{"csrf_required":false}' }))
    await page.goto(`${server.resolvedUrls.local[0]}tests/fixtures/w2438-launch-consent.html`)
    await page.getByLabel('Account email 2').waitFor()
    await page.evaluate(() => {
      window.__heard = []
      window.__channel = new BroadcastChannel('kdcube-connection-hub')
      window.__channel.onmessage = (event) => window.__heard.push(event.data)
    })
    const heard = (count) => page.waitForFunction((wanted) => window.__heard.length === wanted, count)
      .then(() => page.evaluate(() => window.__heard))
    await page.getByRole('button', { name: 'Save consent' }).click()
    const said = (state) => ({ type: 'connection_hub.launch_consent.changed', project_ref: 'work:project:fixture', state })
    assert.deepEqual(await heard(1), [said('granted')])
    await page.getByRole('button', { name: 'Revoke consent' }).click()
    await page.getByRole('button', { name: 'Confirm' }).click()
    assert.deepEqual(await heard(2), [said('granted'), said('revoked')])
  } finally {
    await browser.close()
    await server.close()
  }
})
