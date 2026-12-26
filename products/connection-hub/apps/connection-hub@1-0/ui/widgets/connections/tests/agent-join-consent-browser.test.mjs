// A person approves an agent they started as one question: who asks, for which application, what it may do, Approve or
// Deny; the editor stays below, and nothing is saved that the page doesn't name. Mounted: the real
// DelegatedAccessPanel in Chromium. AGENT_JOIN_SHOT_DIR keeps the pictures.
import assert from 'node:assert/strict'
import test from 'node:test'

import { launchBrowser, startFixtureServer } from './browser-fixture.mjs'

const SHOTS = process.env.AGENT_JOIN_SHOT_DIR || ''
const SAVE = 'Save card and connect'
let browser
let server
test.before(async () => {
  browser = await launchBrowser()
  if (!browser) return
  server = await startFixtureServer()
  // Vite optimizes dependencies on the first load and reloads; a warm-up keeps that out of the checked runs.
  const page = await browser.newPage()
  await page.goto(`${server.resolvedUrls.local[0]}tests/fixtures/device-login-notice.html?kind=worker`, { timeout: 60000 })
  await page.waitForTimeout(2000)
  await page.close()
})
test.after(async () => { await server?.close(); await browser?.close() })

async function open(t, kind, { width = 1280, height = 900 } = {}) {
  if (!browser) { t.skip('no Chromium available; set PLAYWRIGHT_CHROMIUM_EXECUTABLE to run the mounted screens'); return null }
  const origin = server.resolvedUrls.local[0]
  const page = await browser.newPage({ viewport: { width, height } })
  t.after(() => page.close())
  await page.route('**/*', (route) => route.request().url().endsWith('/csrf')
    ? route.fulfill({ status: 200, contentType: 'application/json', body: '{"csrf_required":false}' })
    : route.request().url().startsWith(origin) ? route.continue() : route.abort())
  await page.goto(`${origin}tests/fixtures/device-login-notice.html?kind=${kind}`)
  const button = (name) => page.getByRole('button', { name, exact: true })
  const list = page.getByTestId('agent-may')
  return { page, button, list,
    short: async () => { await list.waitFor(); await button('Approve').waitFor() },
    whole: async () => { await button(SAVE).waitFor(); assert.equal(await button('Approve').count() + await list.count(), 0, 'the whole editor alone') },
    said: async () => (await list.locator('p').evaluateAll((rows) => rows.map((row) => row.textContent))).flatMap((text) => text.split(' · ')).sort(),
    // the editor's own folds, opened until the box can be pressed
    box: async (text) => {
      const box = page.locator('label').filter({ hasText: text }).locator('input[type=checkbox]').first()
      if (await page.getByText('Change what it may do').count() && !await page.locator('.oauth-machine-join__details[open]').count()) await page.getByText('Change what it may do').click()
      for (let turn = 0; turn < 5 && !await box.isVisible(); turn += 1) {
        for (const fold of await page.locator('#oauth-card-form [aria-expanded=false], #oauth-card-form details:not([open]) > summary').all()) if (await fold.isVisible()) await fold.click()
      }
      return box
    },
    sent: async () => { await page.waitForFunction(() => window.__decisions.length === 1); return page.evaluate(() => window.__decisions[0]) },
    shot: async (name, fullPage = true) => { if (SHOTS) await page.screenshot({ path: `${SHOTS}/${name}.png`, fullPage }) } }
}
const only = (map) => { assert.equal(Object.keys(map).length, 1, 'one service'); return Object.values(map)[0].slice().sort() }

for (const [size, viewport] of [['wide', { width: 1280, height: 900 }], ['phone', { width: 390, height: 844 }]]) {
  test(`who asks, for what, and what it may do, on a ${size} screen; Approve saves exactly that`, async (t) => {
    const view = await open(t, 'worker', viewport)
    if (!view) return
    await view.short()
    await view.shot(`simple-${size}`)
    assert.equal((await view.page.locator('.oauth-machine-join__sentence').innerText()).trim(), 'claude-first wants to work for you in Library.')
    for (const text of ['Lab Mac (lab-mac-01)', 'Test person', 'person@example.com']) assert.ok(await view.page.getByText(text).first().isVisible(), text)
    // the operation the application manages itself was asked for too: neither told nor saved
    assert.deepEqual(await view.said(), ['Add a book', 'Lend a book', 'Move a book'])
    assert.ok(await view.page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth))
    assert.equal(await view.button('Deny').count(), 1)
    await view.button('Approve').click()
    const sent = await view.sent()
    assert.equal(sent.decision, 'approve')
    assert.deepEqual(only(sent.resource_operations), ['loan.give', 'shelf.add', 'shelf.move'])
    assert.deepEqual(only(sent.resource_grants), ['library:use'])
  })

  test(`a request for much, and one with more to decide, on a ${size} screen`, async (t) => {
    const many = await open(t, 'many', viewport)
    if (!many) return
    await many.short()
    await many.shot(`much-${size}`)
    for (const name of ['Approve', 'Deny']) { const at = await many.button(name).boundingBox(); assert.ok(at.y + at.height <= viewport.height, `${name} in view without scrolling`) }
    assert.equal((await many.said()).length, 93)
    const more = await open(t, 'agent', viewport)
    await more.whole()
    await more.shot(`more-to-decide-${size}`)
  })
}

test('an action taken away below is gone from the list above and from what is saved', async (t) => {
  const view = await open(t, 'worker')
  if (!view) return
  await view.short()
  await (await view.box('Lend a book')).uncheck()
  assert.deepEqual(await view.said(), ['Add a book', 'Move a book'])
  await view.button('Approve').click()
  assert.deepEqual(only((await view.sent()).resource_operations), ['shelf.add', 'shelf.move'])
})

for (const [name, right, service] of [['a right of the same service that no action needs', /^alone/, 'library'], ['a second service with a right and no action', /^send_as_you/, 'mail']]) {
  test(`${name}: the whole editor is back, and shows it ticked before it is saved`, async (t) => {
    const view = await open(t, 'worker')
    if (!view) return
    await view.short()
    await (await view.box(right)).check()
    await view.whole()
    await view.shot(`right-added-${service}`)
    assert.ok(await (await view.box(right)).isChecked())
    await view.button(SAVE).click()
    const grants = Object.values((await view.sent()).resource_grants).flat()
    assert.ok(grants.includes(service === 'mail' ? 'mail:send_as_you' : 'library:alone'), String(grants))
  })
}

test('a service reached through another one, whose rights a save adds by itself: the whole editor', async (t) => {
  const view = await open(t, 'through')
  if (!view) return
  await view.whole()
  // a request without one address names none: no empty box with a Copy button
  assert.deepEqual(await view.page.locator('.oauth-card-request__facts dt').filter({ hasText: /Authorization route|Entry service/ }).count(), 0)
  assert.equal(await view.page.locator('.door-uri').evaluateAll((all) => all.filter((one) => !one.textContent.trim()).length), 0)
  await view.shot('whole-editor')
  await view.button(SAVE).click()
  const sent = (await view.sent()).resource_grants
  assert.deepEqual(Object.values(sent).flat().sort(), ['door:admin', 'door:use', 'library:use'], 'what the short page would not have told')
})

test('the server is away while the page is open: it says so, and the same page approves afterwards', async (t) => {
  const view = await open(t, 'worker')
  if (!view) return
  await view.short()
  await view.page.evaluate(() => { window.__away = true })
  await view.button('Approve').click()
  const alert = view.page.locator('.oauth-agent-join > .form-actions > [role=alert]')
  await alert.waitFor()
  assert.equal(await alert.innerText(), "Connection Hub isn't answering right now. Your choices are still here: wait a moment, then try again.")
  await view.shot('server-away')
  await view.page.evaluate(() => { window.__away = false })
  await view.button('Approve').click()
  assert.equal((await view.sent()).decision, 'approve')
})

for (const name of ['Approve', 'Deny']) test(`the answer to ${name} is lost on the way: the page sends the same once more and goes on by itself`, async (t) => {
  const view = await open(t, 'worker')
  if (!view) return
  await view.short()
  await view.page.evaluate(() => { window.__loseAnswer = true })
  await view.button(name).click()
  await view.page.waitForFunction(() => window.location.hash === '#decided', null, { timeout: 10000 })
  const sent = await view.page.evaluate(() => window.__decisions)
  assert.equal(sent.length, 2)
  assert.deepEqual(sent[0], sent[1])
  assert.equal(await view.page.getByRole('alert').count(), 0)
})

// The page is shown in a frame of another page, lower than any window: at a laptop of 680 px it has about 410, on a
// small phone 340, less the page's own margins.
for (const [frame, viewport] of [['laptop frame', { width: 522, height: 380 }], ['phone frame', { width: 322, height: 484 }], ['small phone frame', { width: 307, height: 307 }], ['laptop frame, large text', { width: 348, height: 253 }]]) {
  for (const kind of ['machine', 'worker', 'many']) test(`${kind} in a ${frame}: when to say yes, Approve and Deny are in sight, and what is hidden is said`, async (t) => {
    const view = await open(t, kind, viewport)
    if (!view) return
    await view.button('Approve').waitFor()
    const inSight = async (what, name) => { const at = await what.boundingBox(); assert.ok(at.y >= 0 && at.y + at.height <= viewport.height, `${name} ends at ${Math.round(at.y + at.height)} of ${viewport.height}`) }
    for (const name of ['Approve', 'Deny']) await inSight(view.button(name), name)
    await inSight(view.page.locator('.oauth-machine-join__sentence'), 'who asks')
    const bar = await view.page.locator('.oauth-machine-join > .form-actions').boundingBox()
    const notice = await view.page.getByTestId('device-login-notice').locator('p').last().boundingBox()
    assert.ok(notice.y >= 0 && notice.y + notice.height <= bar.y, `the warning and its code end at ${Math.round(notice.y + notice.height)}, the buttons begin at ${Math.round(bar.y)}`)
    assert.equal(await view.page.evaluate(() => ['Approve', 'Deny'].includes(document.activeElement?.textContent || '')), false, 'neither is chosen beforehand')
    await view.shot(`frame-${kind}-${frame.replace(/\W+/g, '-')}`, false)
    assert.ok(await view.page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth))
    if (kind !== 'many') return
    const more = view.page.getByTestId('agent-may-more')
    await inSight(more, 'what it may do, in short')
    assert.match(await more.innerText(), /^It may do 93 things: Loans, Shelves, The house\. Scroll to read them all\.$/)
    // by keyboard: every group is reached, and none lies behind the buttons
    const groups = await view.list.locator('summary').count()
    await view.list.locator('summary').first().focus()
    for (let turn = 0; turn < groups; turn += 1) {
      const [at, edge] = await view.page.evaluate(() => [document.activeElement.getBoundingClientRect().bottom, document.querySelector('.oauth-machine-join > .form-actions').getBoundingClientRect().top])
      assert.ok(at <= edge + 1, `group ${turn + 1} ends at ${Math.round(at)}, the buttons begin at ${Math.round(edge)}`)
      await view.page.keyboard.press('Tab')
    }
    await view.page.getByText('Change what it may do').scrollIntoViewIfNeeded()
    await more.waitFor({ state: 'detached' })
  })
}

// As it is really shown: a frame in the middle of a taller page. The browser then measures from the frame's own edge only
// when it is told to, and nothing of this shows in a page opened by itself.
async function framed(t, kind, { width, height }) {
  if (!browser) { t.skip('no Chromium available; set PLAYWRIGHT_CHROMIUM_EXECUTABLE to run the mounted screens'); return null }
  const origin = server.resolvedUrls.local[0]
  const page = await browser.newPage({ viewport: { width: 1280, height: 900 } })
  t.after(() => page.close())
  await page.route('**/*', (route) => {
    const url = route.request().url()
    if (url.endsWith('/outer')) return route.fulfill({ status: 200, contentType: 'text/html', body: `<body style="margin:0;padding-top:120px"><iframe style="width:${width}px;height:${height}px;border:0" src="/tests/fixtures/device-login-notice.html?kind=${kind}"></iframe>` })
    if (url.endsWith('/csrf')) return route.fulfill({ status: 200, contentType: 'application/json', body: '{"csrf_required":false}' })
    return url.startsWith(origin) ? route.continue() : route.abort()
  })
  await page.goto(`${origin}outer`)
  const frame = page.frames().find((one) => one.parentFrame()) || await page.waitForEvent('frameattached')
  await frame.getByRole('button', { name: 'Approve', exact: true }).waitFor({ timeout: 20000 })
  // where something ends inside the frame, and where the row of answers begins
  const places = (selector) => frame.evaluate((name) => ({ end: [...document.querySelectorAll(name)].at(-1).getBoundingClientRect().bottom, row: document.querySelector('.oauth-machine-join > .form-actions').getBoundingClientRect().top }), selector)
  return { page, frame, places }
}

for (const [size, box] of [['laptop', { width: 522, height: 380 }], ['phone', { width: 322, height: 484 }], ['small phone', { width: 307, height: 307 }], ['large text', { width: 348, height: 253 }]]) {
  test(`in a frame of another page (${size}): the line stays until the last group has come out from behind the buttons`, async (t) => {
    const view = await framed(t, 'many', box)
    if (!view) return
    const more = view.frame.getByTestId('agent-may-more')
    await more.waitFor()
    let before = 0
    for (let step = 0; step < 60; step += 1) {
      await view.frame.evaluate(() => new Promise((done) => requestAnimationFrame(() => setTimeout(done, 40))))
      const last = await view.places('.oauth-agent-join__may li')
      if (!await more.count()) { assert.ok(last.end <= last.row, `the line went while the last group ended at ${last.end}, the buttons at ${last.row}`); break }
      before += 1
      assert.ok(step < 59, 'the line never went')
      await view.frame.evaluate(() => window.scrollBy(0, 8))
    }
    assert.ok(before > 0)
  })

  for (const kind of ['machine', 'many']) test(`in a frame of another page (${size}), ${kind}: an Approve that failed says so in sight`, async (t) => {
    const view = await framed(t, kind, box)
    if (!view) return
    await view.frame.evaluate(() => { window.__away = true })
    await view.frame.getByRole('button', { name: 'Approve', exact: true }).click()
    const alert = view.frame.getByRole('alert')
    await alert.waitFor()
    if (SHOTS) await view.page.screenshot({ path: `${SHOTS}/refused-${kind}-${size.replace(' ', '-')}.png`, clip: { x: 0, y: 120, ...box } })
    const at = await view.frame.evaluate(() => ['[role=alert]', '.oauth-machine-join > .form-actions > .btn', '.oauth-machine-join > .form-actions > .btn-ghost'].map((name) => { const box = document.querySelector(name).getBoundingClientRect(); return [box.top, box.bottom, innerHeight] }))
    for (const [top, bottom, height] of at) assert.ok(top >= 0 && bottom <= height, `${top} to ${bottom} of ${height}`)
  })
}
