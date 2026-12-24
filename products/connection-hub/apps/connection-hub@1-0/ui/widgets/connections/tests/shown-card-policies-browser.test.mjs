// Opening the page used to read one stored record per operation of every Card, thousands for a person with many Cards.
// The real panel and store in Chromium: the list asks for no policies, and only the Cards on screen have theirs read.
import assert from 'node:assert/strict'
import test from 'node:test'

import { launchBrowser, startFixtureServer } from './browser-fixture.mjs'

const FIXTURE = 'tests/fixtures/shown-card-policies.html'

async function withBrowser(t, run) {
  const browser = await launchBrowser()
  if (!browser) {
    t.skip('no Chromium available; set PLAYWRIGHT_CHROMIUM_EXECUTABLE to run the shown Cards check')
    return
  }
  const server = await startFixtureServer()
  const origin = server.resolvedUrls.local[0]
  const page = await browser.newPage({ viewport: { width: 1280, height: 900 } })
  await page.route('**/*', (route) => route.request().url().endsWith('/csrf')
    ? route.fulfill({ status: 200, contentType: 'application/json', body: '{"csrf_required":false}' })
    : route.request().url().startsWith(origin) ? route.continue() : route.abort())
  try {
    // Vite prepares its packages on the first load and reloads; a warm-up keeps that out of the run.
    await page.goto(origin + FIXTURE, { waitUntil: 'load' })
    await page.waitForTimeout(3000)
    await run(page, origin)
  } finally {
    await page.close()
    await server.close()
    await browser.close()
  }
}

const reads = (page) => page.evaluate(() => window.__calls
  .filter((call) => call.operation === 'delegated_invocation_policies_read').map((call) => call.data.access_ids))
const readsReach = (page, count) => page.waitForFunction((wanted) => window.__calls
  .filter((call) => call.operation === 'delegated_invocation_policies_read').length >= wanted, count, { timeout: 15000 })
const newest = (from, count) => Array.from({ length: count }, (_, index) => `card-${from - index}`)

test('the list asks for no policies, and only the Cards on screen have theirs read', async (t) => {
  await withBrowser(t, async (page, origin) => {
    await page.goto(origin + FIXTURE, { waitUntil: 'domcontentloaded' })
    await readsReach(page, 1)
    await page.evaluate(() => window.__answerPolicies(true))
    await page.getByText('write: once').first().waitFor({ state: 'visible', timeout: 15000 })
    const lists = await page.evaluate(() => window.__calls.filter((call) => call.operation === 'delegated_access_list'))
    assert.deepEqual(lists.map((call) => [call.method, call.data]), [['GET', { invocation_policies: 'omit' }]])
    assert.deepEqual((await reads(page)).map((ids) => [...ids].sort()), [newest(39, 5).sort()])

    await page.getByRole('button', { name: /^Show more/ }).click()
    await readsReach(page, 2)
    await page.waitForTimeout(500)
    assert.deepEqual((await reads(page)).slice(1).map((ids) => [...ids].sort()), [newest(34, 5).sort()])

    // A list read again has the shown Cards' policies read again, and they stay on screen meanwhile.
    await page.evaluate(() => window.__reload())
    await readsReach(page, 3)
    assert.equal(await page.getByText('write: once').count(), 10)
    await page.waitForTimeout(500)
    assert.deepEqual((await reads(page)).slice(2).map((ids) => ids.length), [10])
  })
})

test('an open Card shows no choice as known and cannot be saved until its policies are read', async (t) => {
  await withBrowser(t, async (page, origin) => {
    await page.goto(`${origin}${FIXTURE}?open=card-30`, { waitUntil: 'domcontentloaded' })
    const edit = page.getByRole('button', { name: 'Edit', exact: true })
    await edit.first().waitFor({ state: 'visible', timeout: 15000 })
    await edit.first().click()
    await page.locator('.tool-choice').first().waitFor({ state: 'attached', timeout: 15000 })
    await page.evaluate(() => document.querySelectorAll('details').forEach((element) => { element.open = true }))
    const save = page.getByRole('button', { name: 'Save', exact: true })
    assert.equal(await save.isDisabled(), true)
    await page.getByText('Reading how often each operation may run.').first().waitFor({ state: 'visible' })

    await page.evaluate(() => window.__answerPolicies(false))
    const again = page.getByRole('button', { name: 'Try again', exact: true })
    await again.first().waitFor({ state: 'visible', timeout: 15000 })
    assert.equal(await save.isDisabled(), true)
    await page.waitForTimeout(500)
    const failed = await reads(page)
    await again.first().click()
    await page.waitForFunction(() => {
      const button = [...document.querySelectorAll('button')].find((element) => element.innerText.trim() === 'Save')
      return button && !button.disabled
    }, null, { timeout: 15000 })
    assert.equal((await reads(page)).length, failed.length + 1, 'a failed read is repeated only when the person asks')
    assert.deepEqual((await reads(page)).at(-1), ['card-30'])
  })
})
