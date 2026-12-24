import test from 'node:test'
import { launchBrowser, startFixtureServer } from './browser-fixture.mjs'
import { noInvocationPolicies } from './fixtures/invocation-policies.ts'
const CARDS = { ok: true, platform_user_id: 'person-1', grant_options: [], resources: [], items: [] }
test('counts', async () => {
  const browser = await launchBrowser(); if (!browser) { console.log('NO CHROMIUM'); return }
  const server = await startFixtureServer({ '@kdcube/components-core/session': new URL('./fixtures/no-session.ts', import.meta.url).pathname })
  const origin = server.resolvedUrls.local[0]
  const open = async () => {
    const page = await browser.newPage(); const s = { ops: 0, probes: 0, app: true, all: true }
    await page.route('**/*', (route) => {
      const url = new URL(route.request().url()); const json = (b) => route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(b) })
      if (url.pathname.endsWith('/api/cp-frontend-config')) { s.probes += 1; return s.all ? json({ ok: true, tenant: 't', project: 'p', auth: {} }) : route.abort('connectionreset') }
      if (url.pathname.includes('/integrations/bundles')) {
        s.ops += 1
        if (!s.all) return route.abort('connectionreset')
        if (!s.app) return route.fulfill({ status: 503, contentType: 'application/json', body: '{"type":"application_not_ready","state":"preparing","retryable":true}' })
        if (url.pathname.endsWith('/delegated_access_list')) return json({ delegated_access_list: CARDS })
        if (url.pathname.endsWith('/delegated_invocation_policies_read')) return json({ delegated_invocation_policies_read: noInvocationPolicies(route.request().postDataJSON().data) })
      }
      if (url.pathname.startsWith('/api/')) return json({ ok: true, tenant: 't', project: 'p', auth: {} })
      return url.href.startsWith(origin) ? route.continue() : route.abort()
    })
    await page.clock.install()
    s.run = async (sec) => { for (let i = 0; i < sec * 2; i += 1) { await page.clock.runFor(500); await page.waitForTimeout(12) } }
    s.page = page
    s.start = async () => { await page.goto(`${origin}?tenant=t&project=p&bundle_id=connection-hub&tab=delegatedAccess`, { waitUntil: 'domcontentloaded' }); await s.run(20) }
    return s
  }
  const warm = await open(); await warm.start(); await warm.page.close()
  await Promise.all([
    (async () => { const s = await open(); s.app = false; await s.start(); await s.run(10); const [o, p] = [s.ops, s.probes]; const m = []
      for (let i = 0; i < 3; i += 1) { const a = s.ops; await s.run(60); m.push(s.ops - a) }
      console.log(`A app answers 503, platform answers: list reads per minute ${m.join(', ')}; probes in 3 min ${s.probes - p}`)
      s.app = true; const b = s.ops; await s.run(30); console.log(`A app back: reads in the next 30 s ${s.ops - b}`); const c = s.ops; await s.run(60); console.log(`A afterwards, reads in 60 s ${s.ops - c}`) })(),
    ...[0, 3].map(async (returns) => { const s = await open(); s.all = false; await s.start(); await s.run(15)
      for (let i = 0; i < returns; i += 1) { await s.page.evaluate(() => { document.dispatchEvent(new Event('visibilitychange')); window.dispatchEvent(new Event('focus')) }); await s.run(15) }
      await s.run(180); const [p, o] = [s.probes, s.ops]; await s.run(600)
      console.log(`B server away, person came back ${returns} times, then 10 quiet minutes: probes ${s.probes - p}, list reads ${s.ops - o}`) }),
  ])
  await server.close(); await browser.close()
})
