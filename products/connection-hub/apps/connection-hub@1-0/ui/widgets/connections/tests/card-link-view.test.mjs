import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'

import {
  accessCardFocusFromParams,
  accessCardFocusRequestsEdit,
} from '../src/features/delegatedAccess/accessCardFocus.ts'

// W304 finding 21: a link to a Card opened it straight in the editor, and
// Cancel or Save left the person on the full list with the Card gone. A link
// now opens the Card to read, on its own; only a link that asks for a change
// opens the editor; Save and Cancel come back to the same Card.

const focus = (values) => accessCardFocusFromParams((key) => String(values[key] || ''))

test('a plain Card link opens it to read, a request-bound link opens the editor', () => {
  assert.equal(accessCardFocusRequestsEdit(focus({ access_id: 'card-one' })), false)
  assert.equal(accessCardFocusRequestsEdit(focus({ access_id: 'card-one', resource: 'problem-board' })), false)
  assert.equal(accessCardFocusRequestsEdit(focus({ access_id: 'card-one', resource: 'problem-board', outer_operation: 'work.report' })), true)
  assert.equal(accessCardFocusRequestsEdit(focus({ access_id: 'card-one', account_claim: 'gmail:read' })), true)
  assert.equal(accessCardFocusRequestsEdit(focus({ access_id: 'card-one', claims: 'docs:read' })), true)
})

const panel = readFileSync(new URL('../src/features/delegatedAccess/DelegatedAccessPanel.tsx', import.meta.url), 'utf8')

test('the linked Card is shown on its own, read only, until Edit', () => {
  assert.match(panel, /setViewAccessId\(item\.access_id\);\s+\/\/ A link opens the Card to read\.[^]*?if \(accessCardFocusRequestsEdit\(accessCardFocus\)\) \{[^]*?void beginEdit\(item\)/)
  // The old unconditional edit on every resolved link is gone.
  assert.doesNotMatch(panel, /focusedAccessId\.current = accessCardFocus\.accessId;\s+startEdit\(item\);/)
  assert.match(panel, /\{!editingRecord && viewRecord \? \(/)
  assert.match(panel, /aria-label="Linked card"/)
  assert.match(panel, /renderDetailedAgentCard\(viewRecord\)\s+: renderDetailedOtherCard\(viewRecord\)/)
  // The full list stays hidden while the linked Card is shown.
  assert.match(panel, /\{!editingRecord && !viewRecord && compactList \? renderCompactList\(\) : null\}/)
  assert.match(panel, /\{!editingRecord && !viewRecord && !compactList \? \(/)
})

test('Save and Cancel return to the linked Card; All cards leaves it', () => {
  // clearEditState (Save, Cancel) never clears the linked Card, so the view
  // above renders again; only the All cards buttons and a new link do.
  const clear = panel.slice(panel.indexOf('const clearEditState = () => {'), panel.indexOf('};', panel.indexOf('const clearEditState = () => {')))
  assert.doesNotMatch(clear, /setViewAccessId/)
  assert.match(panel, /onClick=\{\(\) => \{\s+setViewAccessId\(null\);\s+if \(editDirty\) setPendingLeave\(\{ kind: 'leave' \}\);\s+else clearEditState\(\);/)
  assert.match(panel, /onClick=\{leaveFocusedCard\}[^>]*>\s+‹ All cards/)
})

// W1150 (the operator, 5 Dec 2026, with the panel opened from a project: "it remembers something and there's no any
// way to get to the list of entities on this screen").
test('the linked card view leads with the way back, and leaving drops the request everywhere', () => {
  const view = panel.slice(panel.indexOf('aria-label="Linked card"'), panel.indexOf('{!editingRecord && !viewRecord && compactList'))
  assert.ok(view.indexOf('‹ All cards') < view.indexOf('renderDetailedAgentCard(viewRecord)'), 'the back control comes before the card')
  assert.match(view, /aria-label=\{`Back to all cards \(\$\{items\.length\}\)`\}/)
  const leave = panel.slice(panel.indexOf('const leaveFocusedCard = () => {'), panel.indexOf('const viewRecord = viewAccessId'))
  assert.match(leave, /setViewAccessId\(null\);/)
  assert.match(leave, /FOCUS_PARAM_KEYS\.forEach\(\(key\) => url\.searchParams\.delete\(key\)\);/)
  assert.match(leave, /onFocusDone\?\.\(\);/)
  const app = readFileSync(new URL('../src/App.tsx', import.meta.url), 'utf8')
  assert.match(app, /onFocusDone=\{\(\) => setDelegatedAccessOpenParams\(null\)\}/)
})

test('every key a focus reads is one the leave removes', async () => {
  const { FOCUS_PARAM_KEYS } = await import('../src/features/delegatedAccess/accessCardFocus.ts')
  const read = []
  accessCardFocusFromParams((key) => { read.push(key); return '' })
  for (const key of read) assert.ok(FOCUS_PARAM_KEYS.includes(key), key)
})

test('Show more belongs to the list: it is not offered under the linked card', () => {
  assert.match(panel, /\{!editingRecord && !viewRecord && !compactList && hiddenGrantCount \+ hiddenAgentCount > 0 \? \(/)
})

test('a card\'s ids and addresses sit in one closed Details, not on its face', () => {
  const agent = panel.slice(panel.indexOf('const renderDetailedAgentCard'), panel.indexOf('const renderDetailedOtherCard'))
  const other = panel.slice(panel.indexOf('const renderDetailedOtherCard'), panel.indexOf('aria-label="Linked card"'))
  for (const face of [agent, other]) {
    assert.doesNotMatch(face, /<ClientIdRef /, 'no id on the face')
    assert.doesNotMatch(face, /<DoorRef /, 'no address on the face')
    assert.match(face, /<CardDetails\s/)
  }
  const details = panel.slice(panel.indexOf('function CardDetails('), panel.indexOf('function CountFold('))
  assert.match(details, /<details className="card-id-details">\s*<summary>Details<\/summary>/)
  assert.match(details, /if \(!shownIds\.length && !shownDoors\.length && !shownFacts\.length\) return null;/)
})

test('the detailed view decides Edit through detailedCardOffersEdit, for the linked Card too', () => {
  const other = panel.slice(panel.indexOf('const renderDetailedOtherCard'))
  assert.match(other, /\{detailedCardOffersEdit\(item, viewAccessId\) \? \(\s*<span className="action-row">\s*\{editButton\(item\)\}/)
  const agent = panel.slice(panel.indexOf('const renderDetailedAgentCard'), panel.indexOf('const renderDetailedOtherCard'))
  assert.match(agent, /<span className="action-row">\s*\{editButton\(item\)\}/)
  // The read view renders through exactly these two.
  assert.match(panel, /renderDetailedAgentCard\(viewRecord\)\s+: renderDetailedOtherCard\(viewRecord\)/)
  // editButton still hides itself for a viewer who may only read.
  assert.match(panel, /cardReadOnlyReason\(item, focusedViewer\) \? null : \(\s*<button className="btn" type="button" disabled=\{busy\} onClick=\{\(\) => \{ void beginEdit\(item\); \}\}>/)
})

test('a plain open (no tab, no keys but the project names) ends a card focus an earlier link left, without changing the tab', () => {
  const app = readFileSync(new URL('../src/App.tsx', import.meta.url), 'utf8')
  const plain = app.slice(app.indexOf("} else if (!tab && !Object.keys(params).some((key) => key !== 'project_names')) {"), app.indexOf('if (tab) changeTab(tab);'))
  assert.ok(plain.length > 0, 'the plain-open branch exists')
  assert.match(plain, /FOCUS_PARAM_KEYS\.forEach\(\(key\) => url\.searchParams\.delete\(key\)\);/)
  assert.match(plain, /if \(delegatedAccessOpenParamsRef\.current !== null \|\| focusInAddress\) \{\s+setDelegatedAccessOpenParams\(null\);\s+setDelegatedAccessSummonNonce\(Date\.now\(\)\);/)
  assert.doesNotMatch(plain, /changeTab\(/)
})
