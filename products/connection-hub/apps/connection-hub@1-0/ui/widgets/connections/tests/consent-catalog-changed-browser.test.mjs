// W413: when the service catalog moves while a consent page is open, Approve is refused with consent_catalog_changed
// and the request stays open. The page then reads the request and the access-cards list again by itself, shows the
// current choices, and says in one sentence that they changed and have to be looked at again; the next Approve names
// the current version. Mounted: the real DelegatedAccessPanel and store in Chromium
// (tests/fixtures/consent-catalog-changed.tsx).
import assert from 'node:assert/strict'
import test from 'node:test'

import { launchBrowser, startFixtureServer } from './browser-fixture.mjs'

const NOTICE = 'What can be allowed changed while this page was open, so nothing was approved. '
  + 'The choices shown now are the current ones: look at them again before you approve.'

async function open(browser, origin) {
  const page = await browser.newPage({ viewport: { width: 1280, height: 1200 } })
  await page.route('**/*', (route) => route.request().url().endsWith('/csrf')
    ? route.fulfill({ status: 200, contentType: 'application/json', body: '{"csrf_required":false}' })
    : route.request().url().startsWith(origin) ? route.continue() : route.abort())
  const errors = []
  page.on('pageerror', (error) => errors.push(String(error)))
  const url = `${origin}tests/fixtures/consent-catalog-changed.html`
  // Vite optimizes dependencies on the first load and reloads; a warm-up load keeps that out of the checked run.
  await page.goto(url, { waitUntil: 'load' })
  await page.waitForTimeout(2000)
  await page.goto(url, { waitUntil: 'domcontentloaded' })
  await page.getByText('Card name').first().waitFor({ timeout: 15000 })
  await page.waitForFunction(() => !document.querySelector('[data-testid=approve-wait]'), null, { timeout: 15000 })
  return { page, errors }
}

const approve = (page) => page.getByRole('button', { name: 'Save card and connect' })
const notice = (page) => page.getByTestId('consent-catalog-changed')

test('a catalog that moved while the consent page was open: the page shows the current choices and says so', async (t) => {
  const browser = await launchBrowser()
  if (!browser) {
    t.skip('no Chromium available; set PLAYWRIGHT_CHROMIUM_EXECUTABLE to run the mounted catalog-change check')
    return
  }
  const server = await startFixtureServer()
  const origin = server.resolvedUrls.local[0]
  try {
    const { page, errors } = await open(browser, origin)
    const reads = () => page.evaluate(() => ({ ...window.__reads }))
    const before = await reads()
    assert.equal(await notice(page).count(), 0, 'nothing changed yet: no notice')

    await page.evaluate(() => window.__moveCatalog())
    await approve(page).click()
    await notice(page).waitFor({ timeout: 10000 })
    assert.equal((await notice(page).innerText()).trim(), NOTICE)
    await page.getByText('Problem Board, current').first().waitFor({ timeout: 10000 })

    const after = await reads()
    assert.equal(after.draft, before.draft + 1, 'the request was read again by itself')
    assert.equal(after.list, before.list + 1, 'the access-cards list, which carries the catalog, was read again')
    assert.equal(await page.getByText('Reload the page to see the current choices.').count(), 0,
      'the page did the reload: it does not ask the person to')
    assert.equal(await page.evaluate(() => window.location.hash), '', 'nothing was approved')

    await page.waitForFunction(() => !document.querySelector('[data-testid=approve-wait]'))
    assert.equal(await approve(page).isDisabled(), false, 'the current choices can be approved')
    await approve(page).click()
    await page.waitForFunction(() => window.location.hash === '#approved', null, { timeout: 10000 })
    const sent = await page.evaluate(() => window.__decisions.map((d) => d.expected_catalog_version))
    assert.deepEqual(sent, ['cat-1', 'cat-2'], 'the second Approve names the version the page now shows')
    assert.deepEqual(errors, [])
    await page.close()
  } finally {
    await server.close()
    await browser.close()
  }
})
