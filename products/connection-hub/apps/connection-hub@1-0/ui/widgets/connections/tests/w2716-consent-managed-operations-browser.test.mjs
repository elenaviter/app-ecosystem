// W2716 (23 Dec 2026): a member approves a request that also names operations only the application itself may give. The
// page leaves those out of what it saves; the Once/Always list still held them, so the platform refused every Save
// (oauth_consent_invocation_policy_invalid), and its sentence stood below the long form where nobody saw it. Mounted:
// the real DelegatedAccessPanel in Chromium, a server with the platform's rule. W2716_SHOT_DIR keeps the pictures.
import assert from 'node:assert/strict'
import test from 'node:test'

import { launchBrowser, startFixtureServer } from './browser-fixture.mjs'

const SHOTS = process.env.W2716_SHOT_DIR || ''

test('a request with operations the application manages can be saved, and a refusal is seen beside the buttons', async (t) => {
  const browser = await launchBrowser()
  if (!browser) {
    t.skip('no Chromium available; set PLAYWRIGHT_CHROMIUM_EXECUTABLE to run the mounted form')
    return
  }
  const server = await startFixtureServer()
  try {
    for (const [size, viewport] of [['desktop', { width: 1280, height: 800 }], ['phone', { width: 390, height: 760 }]]) {
      const page = await browser.newPage({ viewport })
      await page.route('**/csrf', (route) => route.fulfill({ status: 200, contentType: 'application/json',
        body: '{"csrf_required":false}' }))
      await page.goto(`${server.resolvedUrls.local[0]}tests/fixtures/consent-catalog-changed.html?managed=1`)
      const save = page.getByRole('button', { name: 'Save card and connect' })
      await page.waitForFunction(() => [...document.querySelectorAll('button')]
        .some((button) => button.textContent.trim() === 'Save card and connect' && !button.disabled))
      await page.evaluate(() => { window.__refuse = true; window.scrollTo(0, 0) })
      await save.click()
      const refusal = page.getByRole('alert').getByText('Every selected operation requires Once or Always.')
      await refusal.waitFor()
      const [said, button] = [await refusal.boundingBox(), await save.boundingBox()]
      assert.ok(said.y >= 0 && said.y + said.height <= viewport.height, `${size}: in view without scrolling`)
      assert.ok(button.y - (said.y + said.height) < 40, `${size}: right above the buttons`)
      if (SHOTS) await page.screenshot({ path: `${SHOTS}/w2716-${size}-refused.png` })

      await page.evaluate(() => { window.__refuse = false })
      await save.click()
      await page.waitForFunction(() => window.location.hash === '#approved')
      const sent = await page.evaluate(() => window.__decisions.at(-1))
      const [operations] = Object.values(sent.resource_operations)
      const [modes] = Object.values(sent.invocation_policies)
      assert.equal(operations.length, 61)
      assert.deepEqual(Object.keys(modes).sort(), [...operations].sort())
      assert.ok(!operations.includes('project.people.invite') && !operations.includes('project.import'))
      await page.close()
    }
  } finally {
    await browser.close()
    await server.close()
  }
})
