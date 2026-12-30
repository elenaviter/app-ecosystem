// A person links an identity only by proving it, with a code that the other side confirms. The page offers no field to
// name one: nothing there may call for that. Telegram's code and Unlink stay, on a computer and on a phone.
import assert from 'node:assert/strict'
import test from 'node:test'

import { launchBrowser, startFixtureServer } from './browser-fixture.mjs'

const EDGE = { edge_id: 'edge-1', from: { authority_id: 'telegram', provider: 'telegram', subject: '100000002', label: 'Garden phone' },
  to: { user_id: 'person-1' }, grants: [] }

test('linked identities: a code or nothing, and a standing link can be ended', async (t) => {
  const browser = await launchBrowser()
  if (!browser) { t.skip('no Chromium available; set PLAYWRIGHT_CHROMIUM_EXECUTABLE'); return }
  const session = new URL('./fixtures/no-session.ts', import.meta.url).pathname
  const server = await startFixtureServer({ '@kdcube/components-core/session': session })
  const origin = server.resolvedUrls.local[0]
  try {
    for (const [name, viewport] of [['computer', { width: 1200, height: 800 }], ['phone', { width: 390, height: 844 }]]) {
      await t.test(name, async () => {
        const page = await browser.newPage({ viewport }); const errors = []; const written = []; let edges = [EDGE]
        page.on('pageerror', (error) => errors.push(String(error)))
        await page.route('**/*', (route) => {
          const url = new URL(route.request().url()); const alias = url.pathname.split('/').pop()
          const json = (body) => route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(body) })
          if (!url.pathname.startsWith('/api/')) return url.href.startsWith(origin) ? route.continue() : route.abort()
          if (alias === 'connection_edges_list') return json({ [alias]: { ok: true, platform_user_id: 'person-1', edges } })
          if (alias.startsWith('connection_edge')) {
            written.push([alias, route.request().postDataJSON()?.data])
            if (alias === 'connection_edge_remove') { edges = []; return json({ [alias]: { ok: true, removed: true } }) }
            if (alias === 'connection_edge_challenge_create') return json({ [alias]: { ok: true, challenge: { challenge_id: 'code-1', provider: 'telegram', status: 'pending' } } })
          }
          return json({ ok: true, tenant: 't', project: 'p', auth: {} })
        })
        await page.goto(`${origin}?tenant=t&project=p&bundle_id=connection-hub&tab=identity`, { waitUntil: 'domcontentloaded' })
        await page.getByText('1 linked identity').waitFor({ timeout: 45_000 })
        assert.equal(await page.getByRole('button', { name: /Link an identity|Add edge/ }).count(), 0)
        assert.equal(await page.getByPlaceholder(/provider subject/).count(), 0)
        await page.getByRole('button', { name: 'Start Telegram connection' }).click()
        await page.getByText('code-1').waitFor()
        if (process.env.SHOTS) await page.screenshot({ path: `${process.env.SHOTS}/linked-identities-${name}.png` })
        await page.getByRole('button', { name: 'Unlink' }).click()
        await page.getByText('No linked identities yet').waitFor()
        assert.deepEqual(written, [['connection_edge_challenge_create', { provider: 'telegram' }],
          ['connection_edge_remove', { authority_id: 'telegram', provider: 'telegram', provider_subject: '100000002' }]])
        assert.deepEqual(errors, []); await page.close()
      })
    }
  } finally {
    await server.close(); await browser.close()
  }
})
