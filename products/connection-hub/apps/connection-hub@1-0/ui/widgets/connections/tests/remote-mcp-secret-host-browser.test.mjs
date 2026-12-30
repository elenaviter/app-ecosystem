// A typed-in client secret goes to the sign-in server that an outside MCP server names. The person sees that host and
// says yes before the secret is sent there. Mounted: the real RemoteMcpPanel and store in Chromium.
import assert from 'node:assert/strict'
import test from 'node:test'

import { launchBrowser, startFixtureServer } from './browser-fixture.mjs'

const starts = (page) => page.evaluate(() => window.__starts)
const question = (page) => page.getByText('The client secret goes to')

async function fill(page, reconnect) {
  if (reconnect) await page.getByRole('button', { name: 'OAuth client' }).click()
  else {
    await page.getByRole('button', { name: 'Connect MCP server' }).click()
    await page.getByLabel('Name', { exact: true }).fill('Shelf')
    await page.locator('input[type=url]').fill('https://mcp.example.test/mcp')
    await page.getByLabel('Upstream authentication').selectOption('oauth')
  }
  await page.getByLabel('OAuth client registration').selectOption('provisioned')
  await page.getByLabel('Client ID').fill('client-1')
  await page.getByLabel('Client secret', { exact: true }).fill('typed-secret')
  await page.getByRole('button', { name: reconnect ? 'Authorize with this client' : 'Authorize MCP server' }).click()
  await question(page).waitFor({ timeout: 5000 })
}

test('A client secret is sent only after the person saw its host', async (t) => {
  const browser = await launchBrowser()
  if (!browser) {
    t.skip('no Chromium available; set PLAYWRIGHT_CHROMIUM_EXECUTABLE to run the mounted check')
    return
  }
  const server = await startFixtureServer()
  const origin = server.resolvedUrls.local[0]
  const url = `${origin}tests/fixtures/remote-mcp-secret-host.html`
  const open = async (viewport, query = '') => {
    const page = await browser.newPage({ viewport })
    await page.route('**/*', (route) => route.request().url().endsWith('/csrf')
      ? route.fulfill({ status: 200, contentType: 'application/json', body: '{"csrf_required":false}' })
      : route.continue())
    await page.goto(url + query, { waitUntil: 'load' })
    await page.waitForTimeout(1500)
    await page.goto(url + query, { waitUntil: 'domcontentloaded' })
    await page.getByRole('button', { name: 'OAuth client' }).waitFor({ timeout: 15000 })
    return page
  }
  try {
    for (const [what, reconnect, viewport] of [
      ['a new server', false, { width: 1200, height: 1000 }],
      ['a server connected before', true, { width: 390, height: 844 }],
    ]) {
      await t.test(`${what}: the host is named, No sends nothing more, Yes sends it there`, async () => {
        const page = await open(viewport)
        await fill(page, reconnect)
        assert.match(await question(page).innerText(), /auth\.example\.test\. Did you create the client there\?/)
        assert.equal((await starts(page))[0].oauth_client.confirmed_secret_hosts, undefined)
        const box = await page.getByRole('button', { name: 'Yes, send it' }).boundingBox()
        assert.ok(box.y >= 0 && box.y + box.height <= viewport.height, 'the question is on the screen')
        if (process.env.PICTURES) await page.screenshot({ path: `${process.env.PICTURES}/secret-${viewport.width}.png` })
        await page.getByRole('button', { name: 'No', exact: true }).click()
        assert.equal(await question(page).count(), 0)
        assert.equal((await starts(page)).length, 1)

        await page.getByLabel('Client secret', { exact: true }).fill('typed-secret')
        await page.getByRole('button', { name: /^Authorize/ }).click()
        await question(page).waitFor({ timeout: 5000 })
        await page.getByRole('button', { name: 'Yes, send it' }).click()
        await page.waitForFunction(() => window.__starts.length === 3)
        const sent = (await starts(page))[2]
        assert.deepEqual(sent.oauth_client.confirmed_secret_hosts, ['auth.example.test'])
        assert.equal(sent.connector_id, reconnect ? 'mcp_1' : undefined)
        await page.waitForFunction(() => !document.body.innerText.includes('The client secret goes to'))
        await page.close()
      })
    }

    await t.test('the server names another host in between: asked again, with the new name', async () => {
      const page = await open({ width: 1200, height: 1000 })
      await fill(page, false)
      await page.evaluate(() => { window.__hosts = ['other.example.test'] })
      await page.getByRole('button', { name: 'Yes, send it' }).click()
      await page.getByText('other.example.test').waitFor({ timeout: 5000 })
      assert.equal((await starts(page)).length, 2)
      await page.close()
    })

    // An address the page puts together itself is not the one the sign-in uses: the service would refuse it.
    const short = 'https://hub.example.test/sites/connect/callback'
    const long = 'https://hub.example.test/api/integrations/bundles/t/p/connection-hub@1-0/public/remote_mcp_oauth_callback'
    for (const [what, said, fresh, known] of [
      ['an account whose app is from before keeps the long address, a new one gets the short', { new: short, known: long }, short, long],
      ['an account whose app was made with the short one', { new: short, known: short }, short, short],
      ['the server says nothing of the account: none is shown there', { new: short }, short, null],
      ['the server says nothing at all: none is shown', {}, null, null],
    ]) {
      await t.test(`Redirect URI: ${what}`, async () => {
        const page = await open({ width: 1200, height: 1000 }, `?${new URLSearchParams(said)}`)
        const shown = async () => {
          await page.getByLabel('OAuth client registration').selectOption('provisioned')
          await page.getByLabel('Client ID').waitFor({ timeout: 5000 })
          const field = page.getByLabel('Redirect URI')
          return await field.count() ? field.inputValue() : null
        }
        await page.getByRole('button', { name: 'OAuth client' }).click()
        assert.equal(await shown(), known)
        await page.getByRole('button', { name: 'Cancel' }).last().click()
        await page.getByRole('button', { name: 'Connect MCP server' }).click()
        await page.getByLabel('Upstream authentication').selectOption('oauth')
        assert.equal(await shown(), fresh)
        await page.close()
      })
    }
  } finally {
    await server.close()
    await browser.close()
  }
})
