import test from 'node:test'
import { launchBrowser, startFixtureServer } from './browser-fixture.mjs'
import { noInvocationPolicies } from './fixtures/invocation-policies.ts'
const card = { access_id: 'card-1', source: 'automation', state: 'active', label: 'Garden helper', client_id: '', grantor_subject: 'person-1', card_revision: 1, created_at: 1766000000, expires_at: 0, resource_grants: {}, resource_operations: {}, account_scope: {}, properties: {} }
const CARDS = { ok: true, platform_user_id: 'person-1', grant_options: [], resources: [], items: [card] }
test('counts2', async () => {
  const browser = await launchBrowser(); const server = await startFixtureServer({ '@kdcube/components-core/session': new URL('./fixtures/no-session.ts', import.meta.url).pathname })
  const origin = server.resolvedUrls.local[0]
  const open = async () => {
    const page = await browser.newPage(); const s = { ops: 0, plain: 0, app: true, pol: true, slow: 0 }
    await page.route('**/*', async (route) => {
      const url = new URL(route.request().url()); const json = (b) => route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(b) }).catch(() => {})
      const away = () => route.fulfill({ status: 503, contentType: 'application/json', body: '{"type":"application_not_ready"}' })
      if (url.pathname.includes('/integrations/bundles')) {
        s.ops += 1; if (!s.app && url.pathname.endsWith('/delegated_access_list')) return away()
        if (url.pathname.endsWith('/delegated_access_list')) { if (!url.searchParams.get('invocation_policies') && !url.search.includes('omit')) s.plain += 1
          if (s.slow) await page.clock.runFor ? await new Promise((r) => setTimeout(r, s.slow)) : 0
          return json({ delegated_access_list: CARDS }) }
        if (url.pathname.endsWith('/delegated_invocation_policies_read')) return s.pol ? json({ delegated_invocation_policies_read: noInvocationPolicies(route.request().postDataJSON().data) }) : away()
      }
      if (url.pathname.startsWith('/api/')) return json({ ok: true, tenant: 't', project: 'p', auth: {} })
      return url.href.startsWith(origin) ? route.continue() : route.abort()
    })
    await page.clock.install(); s.page = page
    s.run = async (sec) => { for (let i = 0; i < sec * 2; i += 1) { await page.clock.runFor(500); await page.waitForTimeout(12) } }
    s.has = async (w) => (await page.locator('body').innerText()).includes(w)
    s.start = async () => { await page.goto(`${origin}?tenant=t&project=p&bundle_id=connection-hub&tab=delegatedAccess`, { waitUntil: 'domcontentloaded' }); await s.run(20) }
    return s
  }
  const warm = await open(); await warm.start(); await warm.page.close()
  await Promise.all([
    ...[0, 100, 300].map(async (slow) => { const s = await open(); s.app = false; await s.start(); await s.run(15); s.app = true; s.slow = slow; let at = -1
      for (let i = 0; i < 40 && at < 0; i += 1) { await s.run(10); if (await s.has('Garden helper')) at = (i + 1) * 10 }
      console.log(`E only the Cards were lost, back again, Cards take about ${slow / 24} s: shown after ${at < 0 ? 'NOT within 400' : at} s; heavy reads of the Cards ${s.plain}`) }),
  ])
  await server.close(); await browser.close()
})
