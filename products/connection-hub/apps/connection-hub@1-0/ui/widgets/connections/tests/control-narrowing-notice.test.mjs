import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'

import { controlNarrowingRows, controlNarrowingSource, controlNarrowingWording } from '../src/features/delegatedAccess/controlNarrowing.ts'

const NAMED = 'https://hub/mcp/named-services'

test('the notice lists each choice the Control no longer allows, operations before permissions', () => {
  const rows = controlNarrowingRows({
    by: 'administrator',
    named_service_operations: { [NAMED]: { docs: ['object.action.insert_page_break', 'object.action.export'] } },
    outer_operations: { [NAMED]: ['named_services_action'] },
    claims: { [NAMED]: ['docs:write'] },
  })
  assert.deepEqual(rows, [
    { resource: NAMED, namespace: 'docs', operation: 'object.action.insert_page_break' },
    { resource: NAMED, namespace: 'docs', operation: 'object.action.export' },
    { resource: NAMED, operation: 'named_services_action' },
    { resource: NAMED, claim: 'docs:write' },
  ])
})

test('the notice says who narrowed the Control', () => {
  assert.match(controlNarrowingSource({ by: 'administrator' }), /administrator/)
  assert.match(controlNarrowingSource({ by: 'descriptor' }), /descriptor/)
  assert.deepEqual(controlNarrowingRows(undefined), [])
})

test('the notice says in plain words who switched the choices off and what to do', () => {
  const admin = controlNarrowingWording({ by: 'administrator' }, 27)
  assert.equal(admin.title, 'Switched off by an administrator (27 choices)')
  assert.match(admin.body, /^An administrator switched off these choices for this agent, so the agent can't use them now\./)
  assert.match(admin.body, /You don't need to do anything\. To drop one for good, press Remove from card, then Save\./)
  const app = controlNarrowingWording({ by: 'descriptor' }, 1)
  assert.equal(app.title, 'No longer offered by this app (1 choice)')
  assert.match(app.body, /^The app no longer offers this choice for this agent, so the agent can't use it now\. This choice stays on your Card and works again if it's offered again\./)
  for (const text of [admin.title, admin.body, app.title, app.body]) {
    assert.doesNotMatch(text, /Control|descriptor|Caller Card/, 'no internal terms')
  }
})

test('the editor and the listing render the notice beside the catalog drift, from server data only', () => {
  const panel = readFileSync(new URL('../src/features/delegatedAccess/DelegatedAccessPanel.tsx', import.meta.url), 'utf8')
  assert.equal((panel.match(/<ControlNarrowingNotice/g) || []).length, 2)
  assert.match(panel, /outside=\{linkedControlCard\(record\)\?\.outside_control\}/)
  assert.match(panel, /outside=\{linkedControlCard\(item\)\?\.outside_control\}/)
  assert.match(panel, /The last update from this agent's descriptor was refused/)
  // An outside-Control row never says a Save removes it.
  const notice = panel.slice(panel.indexOf('function ControlNarrowingNotice'), panel.indexOf('const STALE_EDIT_MESSAGE'))
  assert.match(notice, /stays on this Card when you save/)
})
