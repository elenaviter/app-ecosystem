// A consent card is shown before the page's startup lists have loaded, and its Approve builds the Card
// against the service catalog that comes with one of them, the access-cards list. So Approve stays off, saying what it
// waits for, until that list has loaded; a failed list keeps it off and offers Try again. Mounted: the real
// DelegatedAccessPanel and store in Chromium (tests/fixtures/approve-waits-for-access-cards.tsx).
import assert from 'node:assert/strict'
import test from 'node:test'

import { launchBrowser, startFixtureServer } from './browser-fixture.mjs'

async function open(browser, origin) {
  const page = await browser.newPage({ viewport: { width: 1280, height: 1200 } })
  await page.route('**/*', (route) => route.request().url().endsWith('/csrf')
    ? route.fulfill({ status: 200, contentType: 'application/json', body: '{"csrf_required":false}' })
    : route.request().url().startsWith(origin) ? route.continue() : route.abort())
  const errors = []
  page.on('pageerror', (error) => errors.push(String(error)))
  const url = `${origin}tests/fixtures/approve-waits-for-access-cards.html`
  // Vite optimizes dependencies on the first load and reloads; a warm-up load keeps that out of the checked run.
  await page.goto(url, { waitUntil: 'load' })
  await page.waitForTimeout(2000)
  await page.goto(url, { waitUntil: 'domcontentloaded' })
  await page.getByText('Card name').first().waitFor({ timeout: 15000 })
  return { page, errors }
}

const approve = (page) => page.getByRole('button', { name: 'Save card and connect' })
const wait = (page) => page.getByTestId('approve-wait')

test('Approve waits for the access-cards list before it builds the Card', async (t) => {
  const browser = await launchBrowser()
  if (!browser) {
    t.skip('no Chromium available; set PLAYWRIGHT_CHROMIUM_EXECUTABLE to run the mounted Approve wait check')
    return
  }
  const server = await startFixtureServer()
  const origin = server.resolvedUrls.local[0]
  try {
    await t.test('while the list loads, the card is shown, Approve is off and says it waits for access cards', async () => {
      const { page, errors } = await open(browser, origin)
      assert.equal(await approve(page).isDisabled(), true)
      assert.match(await wait(page).innerText(), /^Approve waits for access cards… \d+ s/)
      assert.equal(await page.getByText('No delegable resources are configured.').count(), 0, 'an empty catalog is not presented as the answer')
      assert.deepEqual(await page.evaluate(() => window.__decisions), [], 'nothing was sent')

      await page.evaluate(() => window.__answerList('ok'))
      await page.waitForFunction(() => !document.querySelector('[data-testid=approve-wait]'))
      assert.equal(await approve(page).isDisabled(), false, 'the list loaded: Approve is on')
      await approve(page).click()
      await page.waitForFunction(() => window.__decisions.length === 1)
      const [sent] = await page.evaluate(() => window.__decisions)
      // Built against the loaded catalog: the operation the application manages is left out.
      assert.deepEqual(sent.resource_operations, { 'https://board.example/mcp/problem_board': ['machine.register'] })
      assert.deepEqual(errors, [])
      await page.close()
    })

    await t.test('a failed list keeps Approve off, says so, and Try again loads it', async () => {
      const { page, errors } = await open(browser, origin)
      await page.evaluate(() => window.__answerList('fail'))
      await wait(page).getByText('Access cards could not be loaded, so Approve stays off.').waitFor({ timeout: 5000 })
      assert.equal(await approve(page).isDisabled(), true)
      await wait(page).getByRole('button', { name: 'Try again' }).click()
      assert.match(await wait(page).innerText(), /^Approve waits for access cards… \d+ s/)
      await page.evaluate(() => window.__answerList('ok'))
      await page.waitForFunction(() => !document.querySelector('[data-testid=approve-wait]'))
      assert.equal(await approve(page).isDisabled(), false)
      assert.deepEqual(await page.evaluate(() => window.__decisions), [], 'nothing was sent while it waited')
      assert.deepEqual(errors, [])
      await page.close()
    })
  } finally {
    await server.close()
    await browser.close()
  }
})
