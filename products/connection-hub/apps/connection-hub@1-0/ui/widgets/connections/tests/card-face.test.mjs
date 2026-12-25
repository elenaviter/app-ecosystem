// W1150 part 2 (UX lead's spec on W1150, 5 Dec 2026): a card's face in plain words. Its title is a name, never a
// reference; one kind word; the reference, runtime session and reach go into Details; the panel learns the
// person's project names from the board's open and never asks for them.
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'

import { cardDetailFacts, cardFaceTitle, cardKindWord } from '../src/features/delegatedAccess/cardFace.ts'
import { projectNameFor, rememberProjectNames, resetProjectNames, sanitize } from '../src/features/delegatedAccess/projectNames.ts'

const PROJECT = 'work:project:project-3e0c5a'
const projectCard = { source: 'control', issuer_kind: 'application', label: PROJECT, access_id: 'ctl-1' }
const agentClient = {
  source: 'oauth', credential_reach: 'multi_resource', label: 'ui-check-agent', access_id: 'acc-1',
  client_id: 'claude-code:ui-check-agent:dcdeec9b-1111',
  client_metadata: { kdcube_agent_provider: 'claude-code', kdcube_worker_alias: 'ui-check-agent', kdcube_agent_session_id: 'dcdeec9b-1111' },
}

test('a project access card is titled by the name the board passed, else "Project access"; the reference goes to Details', () => {
  resetProjectNames()
  assert.equal(cardFaceTitle(projectCard), 'Project access')
  rememberProjectNames(JSON.stringify({ [PROJECT]: 'Quickstart works' }))
  assert.equal(cardFaceTitle(projectCard), 'Quickstart works — project access')
  assert.deepEqual(cardDetailFacts(projectCard), [
    { label: 'project', value: PROJECT },
    { label: 'credential', value: 'credentialless' },
  ])
  assert.equal(cardKindWord(projectCard), 'Project access')
  resetProjectNames()
})

test('an agent card reads "<alias> · <runtime>"; its runtime session and reach go to Details', () => {
  assert.equal(cardFaceTitle(agentClient), 'ui-check-agent · Claude Code')
  assert.equal(cardFaceTitle({ ...agentClient, client_metadata: { ...agentClient.client_metadata, kdcube_agent_provider: 'codex' } }), 'ui-check-agent · Codex')
  assert.deepEqual(cardDetailFacts(agentClient), [
    { label: 'runtime session', value: 'claude-code:ui-check-agent:dcdeec9b-1111' },
    { label: 'reach', value: 'multi-resource' },
  ])
  assert.equal(cardKindWord(agentClient), 'Agent')
})

test('one kind word per card, the board\'s names', () => {
  assert.equal(cardKindWord({ source: 'agent' }), 'Agent')
  assert.equal(cardKindWord({ source: 'oauth', credential_reach: 'single_resource' }), 'App')
  assert.equal(cardKindWord({ source: 'manual' }), 'Script')
  assert.equal(cardKindWord({ source: 'control', issuer_kind: 'operator' }), 'Project access')
  // A card the plain-word rules don't cover keeps the panel's own title.
  assert.equal(cardFaceTitle({ source: 'manual', label: 'nightly export' }), '')
})

test('the names map takes only project references and short names; a malformed value changes nothing', () => {
  resetProjectNames()
  assert.deepEqual(sanitize({ [PROJECT]: '  Quickstart works  ', 'cognito:9245': 'x', 'work:project:a': '', 'work:project:b': 7 }),
    { [PROJECT]: 'Quickstart works' })
  rememberProjectNames('{not json')
  rememberProjectNames(JSON.stringify(['work:project:x']))
  assert.equal(projectNameFor(PROJECT), '')
  rememberProjectNames(JSON.stringify({ [PROJECT]: 'A' }))
  rememberProjectNames(JSON.stringify({ 'work:project:other': 'B' }))
  assert.equal(projectNameFor(PROJECT), 'A', 'a later open adds names; it never drops earlier ones')
  resetProjectNames()
})

test('no card face shows a work:, cognito: or claude-code: string, and the face words are plain', () => {
  const panel = readFileSync(new URL('../src/features/delegatedAccess/DelegatedAccessPanel.tsx', import.meta.url), 'utf8')
  const shell = readFileSync(new URL('../src/components/AppShell.tsx', import.meta.url), 'utf8')
  const guide = readFileSync(new URL('../src/components/TabGuide.tsx', import.meta.url), 'utf8')
  const identity = readFileSync(new URL('../src/features/delegatedAccess/CardRuntimeIdentity.tsx', import.meta.url), 'utf8')
  // Titles and the kind chip come from the plain-word rules; the reach chip is gone from the face.
  assert.match(panel, /const faceTitle = cardFaceTitle\(item\);\s+if \(faceTitle\) return faceTitle;/)
  assert.match(panel, /<span className=\{`badge \$\{callerBadgeClass\(item\)\}`\} title=\{callerLabel\(item\)\}>\{cardKindWord\(item\)\}<\/span>/)
  assert.doesNotMatch(panel, /\{item\.source === 'control' \? 'credentialless' : reachLabel\(item\)\}/)
  assert.equal(panel.match(/facts=\{cardDetailFacts\((item|record)\)\}/g)?.length, 3, 'every card view passes its Details facts')
  // A person's own Control card keeps its person title before the plain-word rules.
  assert.ok(panel.indexOf("personControl?.kind === 'person'") < panel.indexOf('const faceTitle = cardFaceTitle(item);'))
  // The user id waits in Details; the provider account's raw identifiers too; the intro is one sentence.
  assert.match(shell, /<details className="whose-list whose-list-details"/)
  assert.match(identity, /<details className="card-id-details provider-account-details">/)
  assert.match(guide, /summary: 'Each card is access you gave to an agent, app or script\.',/)
  assert.match(guide, /\{open && guide\.more \? <p className="tab-guide-more">\{guide\.more\}<\/p> : null\}/)
  // The tab row: a short label, and a strip that stops on a tab's edge.
  assert.match(shell, />\s+Providers\s+</)
  const css = readFileSync(new URL('../src/styles.css', import.meta.url), 'utf8')
  assert.match(css, /scroll-snap-type: x mandatory;/)
  assert.match(css, /\.tab \{\s+scroll-snap-align: start;/)
})

test('the board\'s names arrive with every open and with a direct link; a plain open still ends a focus', () => {
  const app = readFileSync(new URL('../src/App.tsx', import.meta.url), 'utf8')
  assert.match(app, /rememberProjectNames\(params\.project_names\);/)
  // A direct link carries them in the fragment, never the query, and the panel clears it once read.
  assert.match(app, /new URLSearchParams\(window\.location\.hash\.replace\(\/\^#\/, ''\)\)/)
  assert.match(app, /fragment\.delete\('project_names'\);[\s\S]*?window\.history\.replaceState\(/)
  assert.doesNotMatch(app, /location\.search\)\.get\('project_names'\)/)
  assert.match(app, /!Object\.keys\(params\)\.some\(\(key\) => key !== 'project_names'\)/)
})
