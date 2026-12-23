// W2642: the launch consent form offers "Hand over the coordinator role" only to a person who may move that role, never
// ticks it by itself, and sends it only when the person ticked it. W2642_SHOT_DIR keeps the pictures.
import assert from 'node:assert/strict'
import test from 'node:test'

import { launchBrowser, startFixtureServer } from './browser-fixture.mjs'

const SHOTS = process.env.W2642_SHOT_DIR || ''
const OPTION = 'Hand over the coordinator role'

test('handing over the coordinator role is offered to who may move it, and is the person\'s own tick', async (t) => {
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
    await page.goto(`${server.resolvedUrls.local[0]}tests/fixtures/w2438-launch-consent.html${query}`)
    await page.getByLabel('Account email 2').waitFor()
    return page
  }
  const save = async (page) => {
    await page.getByRole('button', { name: 'Save consent' }).click()
    await page.getByRole('status').getByText('Launch consent saved.').waitFor()
    return page.evaluate(() => window.__sent.filter((row) => row.action === 'grant').at(-1).scope.actions)
  }
  try {
    for (const [name, width] of [['desktop', 1100], ['phone', 390]]) {
      const page = await open('?may_hand_over=1', width)
      const option = page.getByRole('checkbox', { name: OPTION })
      assert.equal(await option.isChecked(), false)   // a consent saved before does not have it
      assert.deepEqual(await save(page), ['run', 'approve', 'link'])
      await option.check()
      await page.getByRole('button', { name: 'More about this' }).nth(3).click()
      await page.getByRole('note').getByText('make another of your agents coordinator', { exact: false }).waitFor()
      if (SHOTS) await page.screenshot({ path: `${SHOTS}/w2642-${name}-ticked.png`, fullPage: true })
      await page.keyboard.press('Escape')
      assert.equal(await option.isChecked(), true)   // its explanation does not tick or untick it
      assert.deepEqual(await save(page), ['run', 'approve', 'link', 'hand_over'])
      for (const name of ['Start agents', 'Approve agent Cards', 'Add agents to the project']) await page.getByLabel(name).uncheck()
      assert.equal(await page.getByRole('button', { name: 'Save consent' }).isDisabled(), true)   // never on its own
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth), false)
      await page.close()
    }
    const member = await open('')
    assert.equal(await member.getByRole('checkbox', { name: OPTION }).count(), 0)
    await member.close()
    // no longer an admin: the option is gone, and the next save leaves it out instead of being refused
    const former = await open('?ticked=1')
    assert.equal(await former.getByRole('checkbox', { name: OPTION }).count(), 0)
    assert.deepEqual(await save(former), ['run', 'approve', 'link'])
    await former.close()
  } finally {
    await browser.close()
    await server.close()
  }
})
