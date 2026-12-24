// The launch consent form offers "Replace agents that work in several projects" only when the project's host can do it,
// never ticks it by itself, never saves it alone, and names it when the consent is revoked. ROTATE_SHARED_SHOT_DIR keeps
// the pictures.
import assert from 'node:assert/strict'
import test from 'node:test'

import { launchBrowser, startFixtureServer } from './browser-fixture.mjs'

const SHOTS = process.env.ROTATE_SHARED_SHOT_DIR || ''
const OPTION = 'Replace agents that work in several projects'
const LAUNCH = ['Start agents', 'Approve agent Cards', 'Add agents to the project']

test('replacing an agent of several projects is offered by the host and is the person\'s own tick', async (t) => {
  const browser = await launchBrowser()
  if (!browser) {
    t.skip('no Chromium available; set PLAYWRIGHT_CHROMIUM_EXECUTABLE to run the mounted form')
    return
  }
  const server = await startFixtureServer()
  const open = async (query, width = 1100) => {
    const page = await browser.newPage({ viewport: { width, height: 1100 } })
    await page.route('**/csrf', (route) => route.fulfill({ status: 200, contentType: 'application/json',
      body: '{"csrf_required":false}' }))
    // the first load also builds the page's packages, which takes longer than 30 s on a busy machine
    await page.goto(`${server.resolvedUrls.local[0]}tests/fixtures/w2438-launch-consent.html${query}`, { timeout: 120_000 })
    await page.getByLabel('Account email 2').waitFor({ timeout: 120_000 })
    return page
  }
  const save = async (page) => {
    await page.getByRole('button', { name: 'Save consent' }).click()
    await page.getByRole('status').getByText('Launch consent saved.').waitFor()
    return page.evaluate(() => window.__sent.filter((row) => row.action === 'grant').at(-1).scope.actions)
  }
  try {
    for (const [name, width] of [['desktop', 1100], ['phone', 390]]) {
      const page = await open('?may_hand_over=1&may_rotate_shared=1', width)
      const option = page.getByRole('checkbox', { name: OPTION })
      assert.equal(await option.isChecked(), false)
      assert.deepEqual(await save(page), ['run', 'approve', 'link'])
      await option.check()
      await page.getByRole('button', { name: 'More about this' }).nth(4).click()
      await page.getByRole('note').getByText('no more rights here than the old one has', { exact: false }).waitFor()
      if (SHOTS) await page.screenshot({ path: `${SHOTS}/rotate-shared-${name}.png`, fullPage: true })
      await page.keyboard.press('Escape')
      assert.deepEqual(await save(page), ['run', 'approve', 'link', 'rotate_shared'])
      await page.getByRole('button', { name: 'Revoke consent' }).click()
      await page.getByText('or replace agents that work in several projects.', { exact: false }).waitFor()
      for (const launch of LAUNCH) await page.getByLabel(launch).uncheck()
      assert.equal(await page.getByRole('button', { name: 'Save consent' }).isDisabled(), true)
      await page.getByText('replacing agents goes with starting', { exact: false }).waitFor()
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth), false)
      await page.close()
    }
    const before = await open('?rotates=1')   // the host can't do it (any more): not offered, and not sent
    assert.equal(await before.getByRole('checkbox', { name: OPTION }).count(), 0)
    assert.deepEqual(await save(before), ['run', 'approve', 'link'])
    await before.close()
  } finally {
    await browser.close()
    await server.close()
  }
})
