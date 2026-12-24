// A policy choice saved while that Card's policies are being read survives the stale answer in flight.
import assert from 'node:assert/strict'
import test from 'node:test'
import { launchBrowser, startFixtureServer } from './browser-fixture.mjs'

const FIXTURE = 'tests/fixtures/policy-read-race.html'

test('a save during a policy read is not overwritten by the stale answer; the right Card is marked', async (t) => {
  const browser = await launchBrowser()
  if (!browser) { t.skip('no Chromium available'); return }
  const server = await startFixtureServer()
  const origin = server.resolvedUrls.local[0]
  const page = await browser.newPage()
  await page.route('**/*', (route) => route.request().url().startsWith(origin) ? route.continue() : route.abort())
  try {
    await page.goto(origin + FIXTURE, { waitUntil: 'load' })
    await page.waitForFunction(() => (window).__race, null, { timeout: 20000 })
    const r = await page.evaluate(() => (window).__race)
    assert.deepEqual(r, { dueAfterSave: true, survivedStale: true, finalOnce: true, listCardDue: true, staleIgnored: true, reloadThenStaleRead: true })
  } finally {
    await page.close(); await server.close(); await browser.close()
  }
})
