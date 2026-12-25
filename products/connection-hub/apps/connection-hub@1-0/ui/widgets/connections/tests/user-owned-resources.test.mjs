import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'

import {
  materializeSelectionRouteGrants,
  resourceSelectionIndex,
} from '../src/features/delegatedAccess/resourceEditing.ts'
import {
  DESCRIPTOR_CONTROL_ACCOUNTS_NOTE,
  cardTakesAccountBinding,
  familyRouteResources,
  isDescriptorControlCard,
  withoutFamilyRoutes,
} from '../src/features/delegatedAccess/userOwnedResources.ts'

// Two classes of authority (Connection Hub delegated-cards.md): the discovery
// container of the user's own MCP servers is never Card authority on a hosted
// Agent Card or a descriptor Control, and a descriptor Control takes no accounts.
const ROUTE = '*/api/integrations/bundles/*/*/connection-hub@1-0/public/mcp/remote_mcp_proxy*'
const CONNECTOR = 'urn:connection-hub:remote-mcp:mcp_0123456789abcdef01234567'
const SERVICE = 'https://host/api/mcp/named-services*'
const DESCRIPTOR_PROPERTIES = {
  'kdcube.agent_descriptor_control': {
    schema: 'connection_hub.agent_descriptor_control.v1',
    resource: 'urn:kdcube:app:t:p:app@1-0:worker',
  },
}
const options = [
  { resource: SERVICE, grants: ['named_services:use'] },
  { resource: ROUTE, grants: ['external_mcp:use'], resource_selection: true, selectable_resources: [CONNECTOR] },
  { resource: CONNECTOR, grants: ['external_mcp:use'] },
]

function editorSelection() {
  // What the editor materializes from the ticked rows: the connector's own
  // grant makes the route's grant appear, as transport.
  return materializeSelectionRouteGrants(options, resourceSelectionIndex(options), {
    [SERVICE]: ['named_services:use'],
    [CONNECTOR]: ['external_mcp:use'],
  })
}

test('a hosted Agent Card Save submits the connector and never its discovery container', () => {
  const materialized = editorSelection()
  assert.deepEqual(materialized[ROUTE], ['external_mcp:use'], 'the route is materialized as transport')

  const hostedAgent = { source: 'agent', properties: {}, resource_family_roots: [ROUTE] }
  const submitted = withoutFamilyRoutes(materialized, familyRouteResources({ item: hostedAgent }))

  assert.deepEqual(Object.keys(submitted).sort(), [CONNECTOR, SERVICE].sort())
  assert.ok(!Object.keys(submitted).some((resource) => resource.includes('remote_mcp_proxy')))
  assert.deepEqual(submitted[CONNECTOR], ['external_mcp:use'])
})

test('a concrete Card key is matched to its container row too', () => {
  const concrete = 'https://host/api/integrations/bundles/t/p/connection-hub@1-0/public/mcp/remote_mcp_proxy'
  const submitted = withoutFamilyRoutes(
    { [concrete]: ['external_mcp:use'], [CONNECTOR]: ['external_mcp:use'] },
    new Set([ROUTE]),
    (resource) => (resource === concrete ? ROUTE : resource),
  )
  assert.deepEqual(Object.keys(submitted), [CONNECTOR])
})

test('a connected client Card keeps the route it enters through', () => {
  const oauthClient = { source: 'oauth', properties: {} }
  const routes = familyRouteResources({
    item: oauthClient, candidates: [ROUTE], isSelectionRoute: (resource) => resource === ROUTE,
  })
  assert.equal(routes.size, 0)
  assert.deepEqual(withoutFamilyRoutes(editorSelection(), routes), editorSelection())
})

test('a descriptor Control shows the family route read-only and never submits it', () => {
  const control = { source: 'control', properties: DESCRIPTOR_PROPERTIES }
  assert.equal(isDescriptorControlCard(control), true)
  const routes = familyRouteResources({
    item: control, candidates: [SERVICE, ROUTE], isSelectionRoute: (resource) => resource === ROUTE,
  })
  assert.deepEqual([...routes], [ROUTE])
  assert.deepEqual(
    withoutFamilyRoutes({ [SERVICE]: ['named_services:use'], [ROUTE]: ['external_mcp:use'] }, routes),
    { [SERVICE]: ['named_services:use'] },
  )
  // Any other Control (a project or person Control) keeps its rows.
  const projectControl = { source: 'control', properties: {} }
  assert.equal(familyRouteResources({
    item: projectControl, candidates: [ROUTE], isSelectionRoute: () => true,
  }).size, 0)
})

test('only the native descriptor Control editor offers no account binding', () => {
  assert.equal(cardTakesAccountBinding({ source: 'control', properties: DESCRIPTOR_PROPERTIES }), false)
  assert.equal(cardTakesAccountBinding({ source: 'control', properties: {} }), true)
  assert.equal(cardTakesAccountBinding({ source: 'agent', properties: {} }), true)
  assert.equal(cardTakesAccountBinding({ source: 'oauth', properties: {} }), true)
  assert.match(DESCRIPTOR_CONTROL_ACCOUNTS_NOTE, /takes no connected accounts/)
})

test('the editor applies both rules on Save and in its account section', () => {
  const panel = readFileSync(
    new URL('../src/features/delegatedAccess/DelegatedAccessPanel.tsx', import.meta.url), 'utf8')
  // Save and the Control preview submit the selection without discovery containers.
  assert.match(panel, /const routedKept = editSubmittedRoutes\(item, withHeldRoutes\(item, materializeSelectionRouteGrants\(/)
  assert.match(panel, /const routed = editSubmittedRoutes\(item, withHeldRoutes\(item, materializeSelectionRouteGrants\(/)
  assert.match(panel, /resourceGrants: routedKept,/)
  // A descriptor Control sends no accounts and draws no account picker.
  assert.match(panel, /accountScope: cardTakesAccountBinding\(item\) \? editAccountScope : \{\},/)
  assert.match(panel, /\{cardTakesAccountBinding\(record\) \? renderAccountScopePicker\(/)
  assert.match(panel, /\{editing && cardTakesAccountBinding\(item\)\n\s+\? renderAccountScopePicker\(/)
  assert.match(panel, /DESCRIPTOR_CONTROL_ACCOUNTS_NOTE/)
})

test('the administrator preset says its resource families set a default, never a gate', () => {
  const panel = readFileSync(
    new URL('../src/features/delegatedAccess/DelegatedAccessPanel.tsx', import.meta.url), 'utf8')
  // The preset's switch writes only the Control's defaults; the descriptor's ceiling bounds a user's own resources.
  assert.match(panel, /Resource families here set the default for new Agent Cards only/)
  assert.match(panel, /resource-family ceiling is what bounds a user's own MCP servers and accounts/)
  assert.doesNotMatch(panel, /switches the family on or off/)
  assert.match(DESCRIPTOR_CONTROL_ACCOUNTS_NOTE, /sets their default for new Agent Cards/)
})
