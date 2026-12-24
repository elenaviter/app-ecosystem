// W3046, seen on the live board on 24 Dec 2026: one lost read left "Failed to fetch" and "Nothing granted yet" on the
// page although 246 cards were there, until the page was loaded again. The whole page in Chromium, its server answered
// here: the read of the cards is cut off as a changed network cuts it, then answers.
import assert from 'node:assert/strict'
import test from 'node:test'

import { launchBrowser, startFixtureServer } from './browser-fixture.mjs'
import { noInvocationPolicies } from './fixtures/invocation-policies.ts'

const CARDS = { ok: true, platform_user_id: 'person-1', grant_options: [], resources: [], items: [{
  access_id: 'card-1', source: 'automation', state: 'active', label: 'Garden helper', client_id: '', grantor_subject: 'person-1',
  card_revision: 1, created_at: 1_766_000_000, expires_at: 0, resource_grants: {}, resource_operations: {}, account_scope: {}, properties: {},
}] }

test('the page finds its cards again by itself after a lost read', async (t) => {
  const browser = await launchBrowser()
  if (!browser) { t.skip('no Chromium available; set PLAYWRIGHT_CHROMIUM_EXECUTABLE'); return }
  const session = new URL('./fixtures/no-session.ts', import.meta.url).pathname
  const server = await startFixtureServer({ '@kdcube/components-core/session': session })
  const origin = server.resolvedUrls.local[0]
  // React's development build starts the page's reads twice, so a break is ended by the test, not counted.
  const cutOff = (route) => route.abort('connectionreset')
  const restarting = (route) => route.fulfill({ status: 502, contentType: 'text/html', body: '<html><h1>502 Bad Gateway</h1></html>' })
  // W599: `cutProbe()` makes the small liveness probe (GET /api/cp-frontend-config) fail too — a real drop or a
  // restarting server stops answering everything, not just one list. `probes` counts those liveness requests. The
  // probe stays healthy at startup so the page initialises as usual; a test turns it off once the outage is in effect.
  const open = async (broken, { fail = cutOff, list = 'delegated_access_list', tab = 'delegatedAccess' } = {}) => {
    const page = await browser.newPage({ viewport: { width: 1000, height: 800 } })
    const errors = []; let asked = 0; let probes = 0; let cards = CARDS; let cut = broken; let probeDown = false
    page.on('pageerror', (error) => errors.push(String(error)))
    await page.route('**/*', (route) => {
      const url = new URL(route.request().url())
      const json = (body) => route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(body) })
      if (url.pathname.endsWith(`/${list}`)) {
        asked += 1
        if (cut) return fail(route)
        if (list !== 'delegated_invocation_policies_read') return json({ [list]: list === 'delegated_access_list' ? cards : { ok: true, edges: [] } })
      }
      if (url.pathname.endsWith('/delegated_invocation_policies_read')) return json({ delegated_invocation_policies_read: noInvocationPolicies(route.request().postDataJSON().data) })
      if (url.pathname.endsWith('/delegated_access_list')) return json({ delegated_access_list: cards })
      if (url.pathname.endsWith('/api/cp-frontend-config')) {
        probes += 1
        if (probeDown) return fail(route)
        return json({ ok: true, tenant: 't', project: 'p', auth: {} })
      }
      if (url.pathname.startsWith('/api/')) return json({ ok: true, tenant: 't', project: 'p', auth: {} })
      return url.href.startsWith(origin) ? route.continue() : route.abort()
    })
    await page.clock.install()
    await page.goto(`${origin}?tenant=t&project=p&bundle_id=connection-hub&tab=${tab}`, { waitUntil: 'domcontentloaded' })
    const until = async (seconds, done) => { for (let i = 0; i < seconds * 2 && !(await done()); i += 1) { await page.clock.runFor(500); await page.waitForTimeout(20) } }
    // The connection coming back fires the browser's own 'online' event; the page tries at once rather than waiting out its pause.
    const online = () => page.evaluate(() => window.dispatchEvent(new Event('online')))
    return { page, errors, until, online, asked: () => asked, probes: () => probes, answer: (next) => { cards = next }, cutProbe: () => { probeDown = true }, mend: () => { cut = false; probeDown = false } }
  }
  const text = (page) => page.locator('body').innerText()
  const shows = (page, words) => async () => (await text(page)).includes(words)
  try {
    const warm = await open(false); await warm.until(20, shows(warm.page, 'Garden helper')); await warm.page.close()

    await t.test('one lost read: a second later the cards are there, and no error was shown', async () => {
      const { page, errors, until, asked, mend } = await open(true)
      await until(10, () => asked() > 0); mend()
      await until(20, shows(page, 'Garden helper'))
      assert.match(await text(page), /Garden helper/)
      assert.doesNotMatch(await text(page), /Failed to fetch|connection dropped|Nothing granted yet/)
      assert.deepEqual(errors, []); await page.close()
    })

    await t.test('a longer break: the page says so in plain words, never that nothing is granted, and recovers by itself', async () => {
      const { page, errors, until, asked, mend } = await open(true)
      await until(40, shows(page, 'could not be read'))
      assert.deepEqual(errors, [])
      const broken = await text(page)
      assert.match(broken, /Your access cards could not be read\./)
      assert.match(broken, /The connection dropped/)
      assert.doesNotMatch(broken, /Failed to fetch|Nothing granted yet/)
      if (process.env.SHOTS) await page.screenshot({ path: `${process.env.SHOTS}/w3046-broken.png` })
      mend()
      await until(45, shows(page, 'Garden helper'))
      const again = await text(page)
      assert.match(again, /Garden helper/)
      assert.doesNotMatch(again, /The connection dropped|could not be read/, 'its line is taken back')
      const reads = asked()
      await page.clock.runFor(120_000)
      assert.equal(asked(), reads, 'once everything is read, the page asks no more')
      assert.deepEqual(errors, []); await page.close()
    })

    await t.test('W599: while the server is unreachable the page sends only small probes, not the six lists, and recovers', async () => {
      const { page, errors, until, asked, probes, online, cutProbe, mend } = await open(true)
      await until(40, shows(page, 'could not be read'))
      assert.match(await text(page), /Your access cards could not be read\./)
      // Now the whole server stops answering — the liveness probe fails too, as a real drop or restart makes it.
      cutProbe()
      await until(15, () => false) // let any read already in flight exhaust its own retries
      const listReads = asked(); const probesBefore = probes()
      await until(120, () => false) // two minutes unreachable
      assert.equal(asked(), listReads, 'the six lists are not re-read while the server is unreachable')
      const probesWhileDown = probes() - probesBefore
      assert.ok(probesWhileDown > 0, 'it keeps checking with the small probe')
      assert.ok(probesWhileDown <= 6, `a few probes on a growing pause over two minutes, not 24 every 30 s (saw ${probesWhileDown})`)
      assert.deepEqual(errors, [])
      // The connection returns and fires 'online': the page reads the lists once and shows the cards.
      mend(); await online()
      await until(20, shows(page, 'Garden helper'))
      assert.match(await text(page), /Garden helper/)
      assert.doesNotMatch(await text(page), /could not be read|connection dropped/)
      assert.deepEqual(errors, []); await page.close()
    })

    await t.test('a restarting server answers 502: read again by itself, and its raw page is never shown', async () => {
      const once = await open(true, { fail: restarting })
      await once.until(10, () => once.asked() > 0); once.mend()
      await once.until(20, shows(once.page, 'Garden helper'))
      assert.match(await text(once.page), /Garden helper/); await once.page.close()

      const { page, errors, until, mend } = await open(true, { fail: restarting })
      await until(40, shows(page, 'could not be read'))
      assert.match(await text(page), /Your access cards could not be read\./)
      assert.doesNotMatch(await text(page), /502|Bad Gateway|<html>|Nothing granted yet/)
      mend()
      await until(45, shows(page, 'Garden helper'))
      assert.match(await text(page), /Garden helper/)
      assert.doesNotMatch(await text(page), /could not be read/)
      assert.deepEqual(errors, []); await page.close()
    })

    await t.test('how often each operation may run is asked again too, when only that read is lost', async () => {
      const { page, errors, until, asked, mend } = await open(true, { list: 'delegated_invocation_policies_read' })
      await until(20, () => asked() > 0); mend()
      const before = asked()
      await until(20, () => asked() > before)
      await until(2, () => false)
      assert.match(await text(page), /Garden helper/)
      assert.doesNotMatch(await text(page), /could not be read|connection dropped|Failed to fetch/)
      assert.deepEqual(errors, []); await page.close()
    })

    await t.test('linked identities that could not be read are not called none', async () => {
      const { page, until, mend } = await open(true, { list: 'connection_edges_list', tab: 'identity' })
      await until(40, shows(page, 'linked identities could not be read'))
      assert.match(await text(page), /Your linked identities could not be read\./)
      assert.doesNotMatch(await text(page), /No linked identities yet|0 linked/)
      mend()
      await until(45, shows(page, 'No linked identities yet'))
      assert.match(await text(page), /No linked identities yet/); await page.close()
    })

    await t.test('a person who really has no card still reads that nothing is granted', async () => {
      const { page, until, answer } = await open(false); answer({ ...CARDS, items: [] })
      await until(60, shows(page, 'Nothing granted yet'))
      assert.match(await text(page), /Nothing granted yet/); await page.close()
    })
  } finally {
    await server.close(); await browser.close()
  }
})
