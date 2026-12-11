// A hosted agent's plain Save changes its defaults and keeps its grants. The
// editor showed the grants, so a reopened editor ticked a permission the owner
// had turned off, and the next plain Save turned it back on for new
// conversations. The editor now seeds from the defaults and lists what existing
// conversations keep apart.
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'

import {
  AGENT_CAPABILITY_DEFAULT_STANDARD_PROPERTY,
  defaultsSeedRecord,
  grantedBeyondDefaults,
} from '../src/features/delegatedAccess/hostedAgentDefaults.ts'

const RESOURCE = '*/api/integrations/bundles/*/*/kdcube-services@1-0/public/mcp/named_services*'
const card = {
  access_id: 'agent-1',
  resource_grants: { [RESOURCE]: ['named_services:use', 'canvas:read'] },
  resource_operations: { [RESOURCE]: ['named_services_list', 'named_services_search'] },
  named_service_operations: { [RESOURCE]: { cnv: ['object.list', 'object.search'] } },
  properties: {
    [AGENT_CAPABILITY_DEFAULT_STANDARD_PROPERTY]: {
      resource_grants: { [RESOURCE]: ['named_services:use', 'canvas:read'] },
      resource_operations: { [RESOURCE]: ['named_services_search'] },
      named_service_operations: { [RESOURCE]: { cnv: ['object.search'] } },
    },
  },
}

test('the editor seeds from the defaults, not from the grants', () => {
  const seed = defaultsSeedRecord(card)
  assert.deepEqual(seed.named_service_operations, { [RESOURCE]: { cnv: ['object.search'] } })
  assert.deepEqual(seed.resource_operations, { [RESOURCE]: ['named_services_search'] })
  assert.equal(seed.access_id, 'agent-1')
})

test('what existing conversations keep beyond the defaults is listed apart', () => {
  assert.deepEqual(grantedBeyondDefaults(card), [{ resource: RESOURCE, namespace: 'cnv', operation: 'object.list' }])
})

test('a Card without separate defaults seeds as before', () => {
  const plain = { ...card, properties: {} }
  assert.equal(defaultsSeedRecord(plain), plain)
  assert.deepEqual(grantedBeyondDefaults(plain), [])
})

test('startEdit seeds every selection from defaultsSeedRecord', () => {
  const panel = readFileSync(
    new URL('../src/features/delegatedAccess/DelegatedAccessPanel.tsx', import.meta.url), 'utf8')
  const start = panel.indexOf('const startEdit = useCallback((item: DelegatedAccessRecord) => {')
  const body = panel.slice(start, panel.indexOf('}, [', start))
  assert.match(body, /const seed = defaultsSeedRecord\(item\);/)
  assert.match(body, /Object\.entries\(seed\.resource_grants/)
  assert.match(body, /seedEditResourceOperations\(seed\)/)
  assert.match(body, /seedNamedServiceOperations\(\s*seed,/)
  assert.match(panel, /<GrantedBeyondDefaultsNotice record=\{record\} \/>/)
})

// Live check of 11 Dec on yaroslav-linux: the owner unticked mem/object.schema,
// saved and reopened, and the checklist showed it ticked again. The editor
// reads effective_named_service_operations first, and the server expands that
// from the grants, so the seed has to carry the defaults' expansion too.
test('the seed carries the defaults as the expansion the editor reads first', () => {
  const withEffective = {
    ...card,
    effective_named_service_operations: { [RESOURCE]: { cnv: ['object.list', 'object.search'] } },
  }
  const seed = defaultsSeedRecord(withEffective)
  assert.deepEqual(seed.effective_named_service_operations, { [RESOURCE]: { cnv: ['object.search'] } })
  assert.deepEqual(seed.named_service_operations, { [RESOURCE]: { cnv: ['object.search'] } })
})

test('an unticked-to-nothing default stays empty after a reopen', () => {
  const none = {
    ...card,
    effective_named_service_operations: { [RESOURCE]: { cnv: ['object.list', 'object.search'] } },
    properties: {
      [AGENT_CAPABILITY_DEFAULT_STANDARD_PROPERTY]: {
        ...card.properties[AGENT_CAPABILITY_DEFAULT_STANDARD_PROPERTY],
        named_service_operations: {},
      },
    },
  }
  const seed = defaultsSeedRecord(none)
  assert.deepEqual(seed.effective_named_service_operations, {})
  assert.deepEqual(seed.named_service_operations, {})
})

test('a wildcard default keeps the server expansion', () => {
  const effective = { [RESOURCE]: { cnv: ['object.list', 'object.search'] } }
  const wild = {
    ...card,
    effective_named_service_operations: effective,
    properties: {
      [AGENT_CAPABILITY_DEFAULT_STANDARD_PROPERTY]: {
        ...card.properties[AGENT_CAPABILITY_DEFAULT_STANDARD_PROPERTY],
        named_service_operations: '*',
      },
    },
  }
  assert.deepEqual(defaultsSeedRecord(wild).effective_named_service_operations, effective)
})
