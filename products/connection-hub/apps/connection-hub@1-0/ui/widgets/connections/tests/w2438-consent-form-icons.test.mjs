// W2438: the launch consent form explains its fields, and its small acts are icons.
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'

const page = readFileSync(new URL('../src/features/delegatedAccess/AgentLaunchConsentPage.tsx', import.meta.url), 'utf8')

test('every field of the launch consent form explains itself behind an info mark', () => {
  for (const field of ['machines', 'accounts', 'actions', 'capacity', 'expires']) {
    assert.match(page, new RegExp(`<InfoMark text=\\{help\\.${field}\\} />`))
  }
  // the mark is a button of its own, never inside the field's label
  assert.doesNotMatch(page, /<label[^>]*>[^<]*<InfoMark/)
})

test('add, remove and save are icons with a tooltip and a name', () => {
  for (const [label, icon] of [['Add account', 'plus'], ['Save consent', 'tick']]) {
    assert.match(page, new RegExp(`title="${label}" aria-label="${label}"[\\s\\S]{0,260}?<Icon name="${icon}" />`))
  }
  assert.match(page, /title="Remove account" aria-label=\{`Remove account /)
  assert.match(page, /<Icon name="trash" \/>/)
})

test('a filled account is removed only after the person confirms', () => {
  assert.match(page, /account\.account\.trim\(\) \? setRemoving\(index\) : removeAccount\(index\)/)
  assert.match(page, /<ConfirmDialog open=\{removing !== null\} tone="danger" confirmLabel="Remove"/)
})
