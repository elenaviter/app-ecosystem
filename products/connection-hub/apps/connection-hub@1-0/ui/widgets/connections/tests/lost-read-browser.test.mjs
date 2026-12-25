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
  // W599: the page learns whether a missing list can be read again by reading one of the missing lists itself (one
  // attempt), so a broken list makes that probe fail too — the Hub's own app answers 502/503 while it restarts, and
  // the pause keeps growing. `asked` counts reads of the list under test (its probes, and the refresh that reads it on
  // recovery); `other` counts reads of a different list (connection_edges_list), which only a full refresh touches, so
  // a wasteful refresh during the outage would show.
  const open = async (broken, { fail = cutOff, list = 'delegated_access_list', tab = 'delegatedAccess' } = {}) => {
    const page = await browser.newPage({ viewport: { width: 1000, height: 800 } })
    const errors = []; let asked = 0; let other = 0; let heavy = 0; let cards = CARDS; let cut = broken
    page.on('pageerror', (error) => errors.push(String(error)))
    await page.route('**/*', (route) => {
      const url = new URL(route.request().url())
      const json = (body) => route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(body) })
      if (url.pathname.endsWith(`/${list}`)) {
        asked += 1
        // W599 finding 3: a read of the Cards list without invocation_policies is the heavy per-Card form; the page's
        // own read and the probe both send it, so this must stay zero.
        if (list === 'delegated_access_list' && !url.searchParams.has('invocation_policies')) heavy += 1
        if (cut) return fail(route)
        if (list !== 'delegated_invocation_policies_read') return json({ [list]: list === 'delegated_access_list' ? cards : { ok: true, edges: [] } })
      }
      if (url.pathname.endsWith('/delegated_invocation_policies_read')) return json({ delegated_invocation_policies_read: noInvocationPolicies(route.request().postDataJSON().data) })
      if (url.pathname.endsWith('/delegated_access_list')) return json({ delegated_access_list: cards })
      if (url.pathname.endsWith('/connection_edges_list')) { other += 1; return json({ connection_edges_list: { ok: true, edges: [] } }) }
      if (url.pathname.startsWith('/api/')) return json({ ok: true, tenant: 't', project: 'p', auth: {} })
      return url.href.startsWith(origin) ? route.continue() : route.abort()
    })
    await page.clock.install()
    await page.goto(`${origin}?tenant=t&project=p&bundle_id=connection-hub&tab=${tab}`, { waitUntil: 'domcontentloaded' })
    const until = async (seconds, done) => { for (let i = 0; i < seconds * 2 && !(await done()); i += 1) { await page.clock.runFor(500); await page.waitForTimeout(20) } }
    // The connection coming back fires the browser's own 'online' event; the page tries at once rather than waiting out its pause.
    const online = () => page.evaluate(() => window.dispatchEvent(new Event('online')))
    // Returning to the tab fires visibilitychange and focus right after each other (the pair that once spawned extra loops).
    const returnToTab = () => page.evaluate(() => { document.dispatchEvent(new Event('visibilitychange')); window.dispatchEvent(new Event('focus')) })
    return { page, errors, until, online, returnToTab, asked: () => asked, other: () => other, heavy: () => heavy, answer: (next) => { cards = next }, mend: () => { cut = false } }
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
      const { page, errors, until, asked, online, mend } = await open(true)
      await until(40, shows(page, 'could not be read'))
      assert.deepEqual(errors, [])
      const broken = await text(page)
      assert.match(broken, /Your access cards could not be read\./)
      assert.match(broken, /The connection dropped/)
      assert.doesNotMatch(broken, /Failed to fetch|Nothing granted yet/)
      if (process.env.SHOTS) await page.screenshot({ path: `${process.env.SHOTS}/w3046-broken.png` })
      mend(); await online()
      await until(45, shows(page, 'Garden helper'))
      const again = await text(page)
      assert.match(again, /Garden helper/)
      assert.doesNotMatch(again, /The connection dropped|could not be read/, 'its line is taken back')
      const reads = asked()
      await page.clock.runFor(120_000)
      assert.equal(asked(), reads, 'once everything is read, the page asks no more')
      assert.deepEqual(errors, []); await page.close()
    })

    await t.test('W599 finding 1: a list that keeps failing is asked on a growing pause, not every few seconds, and no full refresh runs until it is back', async () => {
      const { page, errors, until, asked, other, mend } = await open(true)
      await until(40, shows(page, 'could not be read'))
      assert.match(await text(page), /Your access cards could not be read\./)
      // From here only the W599 probe reads the list (the initial read has exhausted its own three retries).
      const readsAtStart = asked(); const otherAtStart = other()
      await until(150, () => false) // two and a half minutes with the list still away
      const probes = asked() - readsAtStart
      assert.ok(probes >= 1 && probes <= 10, `a few probes on a growing pause over 150 s, not dozens every few seconds (saw ${probes})`)
      assert.equal(other(), otherAtStart, 'no full refresh of the other lists while the list is away')
      assert.deepEqual(errors, [])
      // The list can be read again. With no browser event, the next scheduled probe (<= 120 s) reads it and recovers.
      mend()
      await until(150, shows(page, 'Garden helper'))
      assert.match(await text(page), /Garden helper/)
      assert.ok(other() > otherAtStart, 'recovery reads all the lists once')
      assert.doesNotMatch(await text(page), /could not be read|connection dropped/)
      assert.deepEqual(errors, []); await page.close()
    })

    await t.test('W599 finding 2: coming back to the tab does not multiply the probe loops', async () => {
      // A full outage that is never mended: the probe fails every time, so reads of the list are exactly its probes.
      const measure = async (returns) => {
        const s = await open(true)
        await s.until(40, shows(s.page, 'could not be read'))
        for (let i = 0; i < returns; i += 1) { await s.returnToTab(); await s.until(15, () => false) }
        await s.until(180, () => false)       // let the pause re-grow to the 60 s cap after any returns
        const before = s.asked()
        await s.until(600, () => false)       // ten quiet minutes
        const probes = s.asked() - before
        assert.deepEqual(s.errors, [])
        await s.page.close()
        return probes
      }
      const none = await measure(0)
      const three = await measure(3)
      // One loop at the 60 s cap makes ~5 to 10 probes in ten minutes; the old bug left four loops (~40) after three returns.
      assert.ok(none >= 1 && none <= 15, `one loop over ten minutes (saw ${none})`)
      assert.ok(three <= none + 6, `three returns leave one loop, not four (no return ${none}, three returns ${three})`)
    })

    await t.test('W599 finding 3: the Cards probe is the light read (omit), never the heavy per-Card form, and it recovers', async () => {
      const { page, errors, until, asked, heavy, online, mend } = await open(true)
      await until(40, shows(page, 'could not be read'))
      const askedAtStart = asked()
      await until(120, () => false) // the probe reads the Cards several times while they are away
      assert.ok(asked() > askedAtStart, 'the probe keeps reading the Cards list while it is away')
      assert.equal(heavy(), 0, 'every Cards read — startup and every probe — sends invocation_policies=omit, never the heavy per-Card form')
      assert.deepEqual(errors, [])
      mend(); await online()
      await until(45, shows(page, 'Garden helper'))
      assert.match(await text(page), /Garden helper/)
      assert.equal(heavy(), 0, 'recovery reads the Cards in the light form too')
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
      // A restarting server fires no 'online' event, so recovery waits for the next scheduled probe (<= 120 s).
      mend()
      await until(150, shows(page, 'Garden helper'))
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
      const { page, until, online, mend } = await open(true, { list: 'connection_edges_list', tab: 'identity' })
      await until(40, shows(page, 'linked identities could not be read'))
      assert.match(await text(page), /Your linked identities could not be read\./)
      assert.doesNotMatch(await text(page), /No linked identities yet|0 linked/)
      mend(); await online()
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
