// W2438: the real launch consent form in Chromium, on a desktop and a phone: each field explains itself, add, remove and
// save are icon buttons, and a filled account goes only after Remove is confirmed. W2438_SHOT_DIR keeps the pictures.
import assert from 'node:assert/strict'
import test from 'node:test'

import { launchBrowser, startFixtureServer } from './browser-fixture.mjs'

const SHOTS = process.env.W2438_SHOT_DIR || ''

test('the launch consent form explains its fields and works by its icons', async (t) => {
  const browser = await launchBrowser()
  if (!browser) {
    t.skip('no Chromium available; set PLAYWRIGHT_CHROMIUM_EXECUTABLE to run the mounted form')
    return
  }
  const server = await startFixtureServer()
  try {
    for (const [name, width] of [['desktop', 1100], ['phone', 390]]) {
      const page = await browser.newPage({ viewport: { width, height: 1100 } })
      const shot = async (step) => { if (SHOTS) await page.screenshot({ path: `${SHOTS}/w2438-${name}-${step}.png`, fullPage: true }) }
      await page.route('**/csrf', (route) => route.fulfill({ status: 200, contentType: 'application/json',
        body: '{"csrf_required":false}' }))
      await page.goto(`${server.resolvedUrls.local[0]}tests/fixtures/w2438-launch-consent.html`)
      await page.getByLabel('Account email 2').waitFor()
      await shot('form')
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth), false)

      const marks = page.getByRole('button', { name: 'More about this' })
      assert.equal(await marks.count(), 5)
      await marks.nth(3).click()
      await page.getByRole('note').getByText('When all places are taken', { exact: false }).waitFor()
      await shot('info')
      await page.keyboard.press('Escape')

      const saves = () => page.evaluate(() => window.__sent.filter((row) => row.action === 'grant'))
      await page.getByRole('button', { name: 'Remove account ben@example.com' }).click()
      const dialog = page.getByRole('dialog', { name: 'Remove ben@example.com?' })
      await shot('remove')
      await dialog.getByRole('button', { name: 'Cancel' }).click()
      assert.equal(await page.getByLabel('Account email 2').inputValue(), 'ben@example.com')
      await page.getByRole('button', { name: 'Remove account ben@example.com' }).click()
      await dialog.getByRole('button', { name: 'Remove', exact: true }).click()
      await page.getByLabel('Account email 2').waitFor({ state: 'detached' })
      await page.getByRole('button', { name: 'Add account' }).click()
      assert.equal(await page.getByRole('button', { name: 'Save consent' }).isDisabled(), true)
      await page.getByRole('button', { name: 'Remove account 2' }).click()   // an empty row has nothing to lose
      await page.getByLabel('Account email 2').waitFor({ state: 'detached' })
      assert.equal((await saves()).length, 0)
      await page.getByRole('button', { name: 'Save consent' }).click()
      await page.getByRole('status').getByText('Launch consent saved.').waitFor()
      const [saved] = await saves()
      assert.deepEqual(saved.scope.accounts, [{ runtime: 'claude-code', account: 'ana@example.com' }])
      assert.equal(saved.scope.capacity, 3)
      await page.close()
    }
  } finally {
    await browser.close()
    await server.close()
  }
})
