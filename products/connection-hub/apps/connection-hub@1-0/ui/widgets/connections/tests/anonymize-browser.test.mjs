// W1347: Anonymize on a mounted React panel in Chromium: stand-ins on, the real screen back at once on off (no
// re-render), React's later updates still land and are scrubbed, a field goes read-only and its state stays real,
// a value that never came from an operation answer is hidden, and the switch reaches another tab through storage.
import assert from 'node:assert/strict'
import test from 'node:test'
import { launchBrowser, startFixtureServer } from './browser-fixture.mjs'

const REAL = /ana\.dev@corp\.example|octo-dev|octo-org|applications/

async function screen(page) {
  return page.evaluate(() => {
    const field = document.querySelector('.typed')
    const link = document.querySelector('.gh a')
    return {
      text: document.body.innerText, title: document.querySelector('.who').getAttribute('title'),
      href: link.getAttribute('href'), field: field.value, readOnly: field.readOnly, state: window.__typed(),
    }
  })
}

test('W1347: on, off, re-render, read-only fields, every entry point, and the switch shared through storage', async (t) => {
  const browser = await launchBrowser()
  if (!browser) { t.skip('no Chromium'); return }
  const server = await startFixtureServer()
  try {
    const context = await browser.newContext()
    const page = await context.newPage()
    const errors = []
    page.on('pageerror', (error) => errors.push(error.message))
    await page.goto(`${server.resolvedUrls.local[0]}tests/fixtures/anonymize.html`)
    await page.waitForSelector('.typed')
    const before = await screen(page)
    assert.match(before.text, /ana\.dev@corp\.example/)

    // a login that reaches the page only in a window message (as the start-up handshake does), never in an answer
    await page.evaluate(() => window.postMessage({ type: 'config', user: { login: 'quiet-login' } }, '*'))
    await page.evaluate(() => window.__rerender({ note: 'Ask ana.dev@corp.example; quiet-login joined; the key kdcube.display.anonymize stays.' }))

    await page.evaluate(() => window.__anonymize(true))
    await page.waitForTimeout(100)
    const on = await screen(page)
    assert.doesNotMatch(`${on.text} ${on.title} ${on.href} ${on.field}`, REAL)
    assert.doesNotMatch(on.text, /quiet-login/)
    assert.match(on.text, /kdcube\.display\.anonymize/)
    assert.match(on.href, /^https:\/\/github\.com\/acct-[0-9a-f]{6}\/repo-[0-9a-f]{6}$/)
    assert.equal(on.readOnly, true)
    assert.equal(on.state, 'ana.dev@corp.example')

    // React updates after a replacement: no error, the new value lands and is scrubbed too
    await page.evaluate(() => window.__rerender({ email: 'other.person@corp.io', login: 'octo-dev' }))
    await page.waitForTimeout(100)
    const rerendered = await screen(page)
    assert.doesNotMatch(rerendered.text, /other\.person@corp\.io|octo-dev/)
    assert.match(rerendered.text, /person-[0-9a-f]{6}@example\.com/)

    // The review's probe (10 Dec): a state change that renders identical props makes React write the
    // controlled field's real value back as a property (no mutation record). It must never be painted: read it in a frame
    // callback (before paint) and at 0 and 500 ms.
    const seen = await page.evaluate(async () => {
      const field = () => document.querySelector('.typed').value
      window.__rerender({ unrelated: Date.now() })
      const inFrame = await new Promise((resolve) => requestAnimationFrame(() => resolve(field())))
      const at0 = field()
      await new Promise((resolve) => setTimeout(resolve, 500))
      return [inFrame, at0, field()]
    })
    for (const value of seen) assert.doesNotMatch(value, /ana\.dev@corp\.example/, `the real value was on screen: ${JSON.stringify(seen)}`)

    // the same switch in another tab of the same origin (Connection Hub's frame shares it the same way)
    const other = await context.newPage()
    await other.goto(`${server.resolvedUrls.local[0]}tests/fixtures/anonymize.html`)
    await other.waitForSelector('.typed')
    await other.waitForTimeout(100)
    assert.doesNotMatch((await screen(other)).text, /ana\.dev@corp\.example/)

    // off: the real screen at once, with no re-render
    await page.evaluate(() => window.__anonymize(false))
    const off = await screen(page)
    assert.match(off.text, /other\.person@corp\.io/)
    assert.match(off.text, /octo-dev/)
    assert.equal(off.title, 'Signed in as other.person@corp.io')
    assert.equal(off.href, 'https://github.com/octo-org/applications')
    assert.equal(off.field, 'ana.dev@corp.example')
    assert.equal(off.readOnly, false)
    await other.waitForTimeout(200)
    assert.match((await screen(other)).text, /ana\.dev@corp\.example/)
    assert.deepEqual(errors, [])
  } finally {
    await server.close()
    await browser.close()
  }
})
