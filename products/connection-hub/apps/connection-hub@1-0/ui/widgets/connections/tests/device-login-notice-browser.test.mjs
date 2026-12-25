// The approval screen of a device login says when to approve and shows the code to compare, on the short page of a
// joining computer and on the full composer, on a desktop and a phone; a client with its own return address has neither.
// Mounted: the real DelegatedAccessPanel in Chromium. DEVICE_NOTICE_SHOT_DIR keeps the pictures.
import assert from 'node:assert/strict'
import test from 'node:test'

import { launchBrowser, startFixtureServer } from './browser-fixture.mjs'

const SHOTS = process.env.DEVICE_NOTICE_SHOT_DIR || ''
const NOTICE = 'Approve only if you started this yourself just now, or asked your agents to. '
  + 'If somebody sent you this link, choose Deny.'
const CODE = 'Code ABCD-EFGH. If a code is shown where you started this, it must be the same.'

test('a device login says when to approve and shows its code, in view when the page opens', async (t) => {
  const browser = await launchBrowser()
  if (!browser) {
    t.skip('no Chromium available; set PLAYWRIGHT_CHROMIUM_EXECUTABLE to run the mounted screens')
    return
  }
  const server = await startFixtureServer()
  const origin = server.resolvedUrls.local[0]
  const open = async (kind, width, height) => {
    const page = await browser.newPage({ viewport: { width, height } })
    await page.route('**/*', (route) => route.request().url().endsWith('/csrf')
      ? route.fulfill({ status: 200, contentType: 'application/json', body: '{"csrf_required":false}' })
      : route.request().url().startsWith(origin) ? route.continue() : route.abort())
    const errors = []
    page.on('pageerror', (error) => errors.push(String(error)))
    await page.goto(`${origin}tests/fixtures/device-login-notice.html?kind=${kind}`)
    await page.getByRole('button', { name: kind === 'machine' ? 'Approve' : 'Save card and connect', exact: true })
      .waitFor({ timeout: 20000 })
    return { page, errors }
  }
  try {
    // Vite optimizes dependencies on the first load and reloads; a warm-up keeps that out of the checked runs.
    const warm = await open('machine', 800, 600)
    await warm.page.waitForTimeout(2000)
    await warm.page.close()
    // The low one is where a long list pushes the end of the form out of view while its buttons stay.
    for (const [size, width, height] of [['desktop', 1280, 900], ['phone', 390, 844], ['low', 1280, 420]]) {
      for (const kind of ['machine', 'agent']) {
        const { page, errors } = await open(kind, width, height)
        const notice = page.getByTestId('device-login-notice')
        assert.equal(await notice.count(), 1, `${kind} ${size}: once`)
        const lines = (await notice.locator('p').allInnerTexts()).map((line) => line.trim())
        assert.deepEqual(lines, [NOTICE, CODE])
        const box = await notice.boundingBox()
        assert.ok(box.y >= 0 && box.y + box.height <= height, `${kind} ${size}: in view without scrolling`)
        const deny = page.getByRole('button', { name: 'Deny', exact: true })
        assert.equal(await deny.count(), 1, `${kind} ${size}: the button the sentence names`)
        const wide = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth)
        assert.ok(wide <= 0, `${kind} ${size}: ${wide}px wider than the screen`)
        if (SHOTS) await page.screenshot({ path: `${SHOTS}/device-notice-${kind}-${size}.png`, fullPage: true })
        await deny.click()
        await page.waitForFunction(() => window.__decisions.length === 1, null, { timeout: 10000 })
        assert.notEqual(await page.evaluate(() => window.__decisions[0].decision), 'approve')
        assert.deepEqual(errors, [])
        await page.close()
      }
    }
    const { page } = await open('browser', 1280, 900)
    assert.equal(await page.getByTestId('device-login-notice').count(), 0)
    assert.equal(await page.getByRole('button', { name: 'Cancel', exact: true }).count(), 1)
    await page.close()
  } finally {
    await server.close()
    await browser.close()
  }
})
