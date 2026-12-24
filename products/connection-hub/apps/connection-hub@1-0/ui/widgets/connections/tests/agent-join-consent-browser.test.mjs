// W1468: a person approves an agent they started as one question: who asks, what it may do, Approve or Deny; the editor
// stays below, and the list tells the selection as it is after a change. Mounted: the real DelegatedAccessPanel in
// Chromium. AGENT_JOIN_SHOT_DIR keeps the pictures; AGENT_JOIN_BOARD_ROW is a file with the board's own row for each kind.
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'

import { launchBrowser, startFixtureServer } from './browser-fixture.mjs'

const SHOTS = process.env.AGENT_JOIN_SHOT_DIR || ''
const ROWS = process.env.AGENT_JOIN_BOARD_ROW ? JSON.parse(readFileSync(process.env.AGENT_JOIN_BOARD_ROW, 'utf8')) : {}

test('an agent the person started is one question, and what is saved is what the list says', async (t) => {
  const browser = await launchBrowser()
  if (!browser) {
    t.skip('no Chromium available; set PLAYWRIGHT_CHROMIUM_EXECUTABLE to run the mounted screens')
    return
  }
  const server = await startFixtureServer()
  const origin = server.resolvedUrls.local[0]
  const open = async (kind, width, height, row = '') => {
    const page = await browser.newPage({ viewport: { width, height } })
    await page.route('**/*', (route) => route.request().url().endsWith('/csrf')
      ? route.fulfill({ status: 200, contentType: 'application/json', body: '{"csrf_required":false}' })
      : route.request().url().startsWith(origin) ? route.continue() : route.abort())
    if (row) await page.addInitScript(`window.__boardRow = ${row}`)
    await page.goto(`${origin}tests/fixtures/device-login-notice.html?kind=${kind}`)
    await page.getByRole('button', { name: 'Approve', exact: true }).waitFor({ timeout: 20000 })
    await page.getByTestId('agent-may').waitFor({ timeout: 20000 })
    return page
  }
  const groups = async (page) => (await page.getByTestId('agent-may').locator('summary').allInnerTexts()).map((text) => text.replace(/\s+/g, ' ').trim())
  const last = (page) => page.evaluate(() => window.__decisions.at(-1))
  try {
    const warm = await open('worker', 800, 600)
    await warm.waitForTimeout(2000)
    await warm.close()
    for (const [size, width, height] of [['desktop', 1280, 900], ['phone', 390, 844]]) {
      for (const kind of ['worker', 'coordinator']) {
        const page = await open(kind, width, height)
        const said = (await page.locator('.oauth-machine-join__sentence').innerText()).trim()
        assert.equal(said, kind === 'worker' ? 'claude-first wants to work for you.' : 'claude-first wants to work for you, as your project’s coordinator.')
        for (const text of ['Lab Mac (lab-mac-01)', 'Test person', 'person@example.com']) assert.ok(await page.getByText(text).first().isVisible(), text)
        // the application's groups in its order; the operation it manages itself is neither told nor saved
        assert.deepEqual(await groups(page), ['Work 1', 'Plan 2'])
        assert.equal(await page.getByTestId('device-login-notice').count(), 1)
        assert.equal(await page.getByRole('button', { name: 'Save card and connect' }).isVisible(), false)
        assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), `${size}: not wider than the screen`)
        await page.getByRole('button', { name: 'Approve', exact: true }).click()
        await page.waitForFunction(() => window.__decisions.length === 1)
        const sent = await last(page)
        assert.equal(sent.decision, 'approve')
        assert.deepEqual(Object.values(sent.resource_operations)[0].slice().sort(), ['plan.item.create', 'plan.item.update', 'work.accept'])
        await page.close()
      }
    }
    if (SHOTS) {
      for (const [size, width, height] of [['desktop', 1000, 800], ['phone', 390, 844]]) {
        for (const kind of ['worker', 'coordinator']) {
          const shot = await open(kind, width, height, ROWS[kind] ? JSON.stringify(ROWS[kind]) : '')
          await shot.screenshot({ path: `${SHOTS}/agent-join-${kind}-${size}.png`, fullPage: true })
          await shot.close()
        }
      }
    }
    // a change below shows in the list above, and that is what is saved
    const page = await open('worker', 1280, 900)
    await page.getByText('Change what it may do').click()
    const box = page.locator('.oauth-machine-join__details label').filter({ hasText: 'Take work' }).locator('input[type=checkbox]').first()
    for (let turn = 0; turn < 4 && !await box.isVisible(); turn += 1) {
      for (const fold of await page.locator('.oauth-machine-join__details [aria-expanded=false], .oauth-machine-join__details details:not([open]) > summary').all()) {
        if (await fold.isVisible()) await fold.click()
      }
    }
    await box.uncheck()
    assert.deepEqual(await groups(page), ['Plan 2'])
    await page.getByRole('button', { name: 'Approve', exact: true }).click()
    await page.waitForFunction(() => window.__decisions.length === 1)
    assert.deepEqual(Object.values((await last(page)).resource_operations)[0].slice().sort(), ['plan.item.create', 'plan.item.update'])
    await page.close()
  } finally {
    await server.close()
    await browser.close()
  }
})
