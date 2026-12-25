// The question as a person meets it: said once, answered once, and told to the page that opened it.
import assert from 'node:assert/strict'
import test from 'node:test'

import { launchBrowser, startFixtureServer } from './browser-fixture.mjs'

test('one question, one answer, and the opening page hears only that it was answered', async (t) => {
  const browser = await launchBrowser()
  if (!browser) {
    t.skip('no Chromium available; set PLAYWRIGHT_CHROMIUM_EXECUTABLE to run the mounted page')
    return
  }
  const session = new URL('./fixtures/no-session.ts', import.meta.url).pathname
  const server = await startFixtureServer({ '@kdcube/components-core/session': session })
  try {
    const open = async (query, size = { width: 1100, height: 700 }) => {
      const page = await browser.newPage({ viewport: size })
      await page.route('**/csrf', (route) => route.fulfill({ status: 200, contentType: 'application/json',
        body: '{"csrf_required":false}' }))
      await page.goto(`${server.resolvedUrls.local[0]}tests/fixtures/project-accounts.html${query}`)
      await page.getByRole('button', { name: 'Allow' }).waitFor()
      await page.evaluate(() => {
        window.__heard = []
        window.__channel = new BroadcastChannel('kdcube-connection-hub')
        window.__channel.onmessage = (event) => window.__heard.push(event.data)
      })
      return page
    }
    const shots = process.env.PROJECT_ACCOUNTS_SHOTS
    const page = await open('')
    const text = await page.locator('.project-accounts').innerText()
    assert.match(text, /Let the team use team@library\.example\?/)
    assert.match(text, /Every agent of Street library can then use it: edit Docs, draft mail\. The team can then see what is in it\./)
    assert.doesNotMatch(text, /lend|loan/i)
    if (shots) await page.screenshot({ path: `${shots}/computer.png` })
    await page.getByRole('button', { name: 'Allow' }).click()
    await page.waitForFunction(() => window.__heard.length === 1)
    assert.deepEqual(await page.evaluate(() => [window.__heard, window.__sent]), [
      [{ type: 'connection_hub.project_accounts.changed', project_ref: 'work:project:fixture', state: 'allowed' }],
      [{ question: 'q', allow: true }]])

    const phone = await open('?several=1', { width: 390, height: 800 })
    assert.match(await phone.locator('.project-accounts').innerText(), /use these 2 accounts\?/)
    assert.equal(await phone.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), true)
    if (shots) await phone.screenshot({ path: `${shots}/phone-several.png` })
    await phone.getByRole('button', { name: 'Not now' }).click()
    await phone.getByText('Nothing changed.').waitFor()

    const refused = await open('?refused=project_account_owner_or_admin_required')
    await refused.getByRole('button', { name: 'Allow' }).click()
    await refused.getByRole('alert').waitFor()
    assert.equal(await refused.getByRole('alert').innerText(), 'Only an owner or admin of the project can do this.')
    assert.deepEqual(await refused.evaluate(() => window.__heard), [])
  } finally {
    await browser.close()
    await server.close()
  }
})

test('cutting a Card down switches the accounts off with it, shown before Save, unless the person says otherwise', async (t) => {
  const browser = await launchBrowser()
  if (!browser) {
    t.skip('no Chromium available; set PLAYWRIGHT_CHROMIUM_EXECUTABLE to run the mounted page')
    return
  }
  const server = await startFixtureServer()
  const shots = process.env.PROJECT_ACCOUNTS_SHOTS
  try {
    const open = async (query, size = { width: 1280, height: 900 }) => {
      const page = await browser.newPage({ viewport: size })
      await page.route('**/csrf', (route) => route.fulfill({ status: 200, contentType: 'application/json',
        body: '{"csrf_required":false}' }))
      await page.goto(`${server.resolvedUrls.local[0]}tests/fixtures/w755-save.html${query}`)
      await page.getByRole('button', { name: 'Edit', exact: true }).first().click()
      await page.locator('.tool-choice').first().waitFor({ state: 'attached' })
      await page.evaluate(() => document.querySelectorAll('details').forEach((element) => { element.open = true }))
      return page
    }
    const box = (page) => page.getByTestId('project-accounts-switch').getByRole('checkbox')
    const act = (page, name) => page.locator(`.tool-choice label.grant-chip[title="${name}"]`).locator('input')
    const save = async (page) => {
      await page.getByRole('button', { name: 'Save', exact: true }).click()
      await page.waitForFunction(() => window.__calls.some((call) => call.operation === 'delegated_access_update'))
      await page.waitForTimeout(400)
      return page.evaluate(() => window.__calls.filter((call) => /_update$|switch_choose$/.test(call.operation))
        .map((call) => [call.operation, call.data.on]))
    }
    const UPDATE = ['delegated_access_update', undefined]
    const chosen = (on) => ['project_account_switch_choose', on]

    const cut = await open('?project=on')
    assert.equal(await box(cut).isChecked(), true)
    if (shots) {
      await box(cut).scrollIntoViewIfNeeded()
      await cut.screenshot({ path: `${shots}/switch-computer.png` })
    }
    await act(cut, 'write').click()
    assert.equal(await box(cut).isChecked(), false)
    assert.deepEqual(await save(cut), [UPDATE, chosen(false)])

    const put = await open('?project=on')   // taken away and put back: as before, nothing to say about the accounts
    await act(put, 'write').click()
    await act(put, 'write').click()
    assert.equal(await box(put).isChecked(), true)
    assert.deepEqual(await save(put), [UPDATE])

    const own = await open('?project=on', { width: 390, height: 800 })
    await act(own, 'write').click()
    await box(own).click()
    assert.equal(await box(own).isChecked(), true)
    if (shots) {
      await box(own).scrollIntoViewIfNeeded()
      await own.screenshot({ path: `${shots}/switch-phone.png` })
    }
    assert.doesNotMatch(await own.getByTestId('project-accounts-switch').innerText(), /if it uses any/)
    assert.deepEqual(await save(own), [UPDATE, chosen(true)])

    // Its project uses no accounts now: the same switch, so what is taken away here holds when the project starts to.
    const before = await open('?project=on&none-now=1', { width: 390, height: 800 })
    assert.match(await before.getByTestId('project-accounts-switch').innerText(), /^Accounts of the project, if it uses any/)
    await act(before, 'write').click()
    if (shots) {
      await box(before).scrollIntoViewIfNeeded()
      await before.screenshot({ path: `${shots}/switch-none-now-phone.png` })
    }
    assert.deepEqual(await save(before), [UPDATE, chosen(false)])

    const off = await open('?project=off')
    assert.equal(await box(off).isChecked(), false)
    assert.deepEqual(await save(off), [UPDATE])
    assert.equal(await box(await open('?')).count(), 0)
  } finally {
    await browser.close()
    await server.close()
  }
})

test("somebody's first agent: the approval offers the switch, and a Card cut down there keeps the agent out", async (t) => {
  const browser = await launchBrowser()
  if (!browser) {
    t.skip('no Chromium available; set PLAYWRIGHT_CHROMIUM_EXECUTABLE to run the mounted page')
    return
  }
  const server = await startFixtureServer()
  const shots = process.env.PROJECT_ACCOUNTS_SHOTS
  try {
    const open = async (size = { width: 1280, height: 900 }) => {
      const page = await browser.newPage({ viewport: size })
      await page.route('**/csrf', (route) => route.fulfill({ status: 200, contentType: 'application/json',
        body: '{"csrf_required":false}' }))
      await page.goto(`${server.resolvedUrls.local[0]}tests/fixtures/consent-catalog-changed.html?agent=1`)
      await page.getByTestId('project-accounts-switch').waitFor({ state: 'attached' })
      await page.waitForFunction(() => !document.querySelector('[data-testid=approve-wait]'))
      await page.evaluate(() => document.querySelectorAll('details').forEach((element) => { element.open = true }))
      return page
    }
    const box = (page) => page.getByTestId('project-accounts-switch').getByRole('checkbox')
    const approve = async (page) => {
      await page.getByRole('button', { name: /^(Save card and connect|Approve|Allow)$/ }).click()
      await page.waitForFunction(() => window.location.hash === '#approved')
      return page.evaluate(() => window.__chosen)
    }
    const saved = (on) => [[0, { client_id: 'dcr-client', on }]]   // before the Card is given

    const whole = await open()
    assert.match(await whole.getByTestId('project-accounts-switch').innerText(), /Accounts of the project, if it uses any/)
    assert.equal(await box(whole).isChecked(), true)
    if (shots) await whole.screenshot({ path: `${shots}/first-computer.png`, fullPage: true })
    assert.deepEqual(await approve(whole), saved(true))

    const cut = await open({ width: 390, height: 800 })
    await cut.locator('label.grant-chip[title="project.write"]').locator('input').click()
    assert.equal(await box(cut).isChecked(), false)
    if (shots) await cut.screenshot({ path: `${shots}/first-phone.png`, fullPage: true })
    assert.deepEqual(await approve(cut), saved(false))
  } finally {
    await browser.close()
    await server.close()
  }
})
