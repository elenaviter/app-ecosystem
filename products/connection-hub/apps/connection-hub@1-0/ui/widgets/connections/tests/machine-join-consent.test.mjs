import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'

// Project Board's walk (6 Dec 2026): the approval of a machine joining as its person's own is one sentence and one
// button ("very clear, no technical skill"); the composer stays under Details and the same form is what Approve saves.
const panel = readFileSync(new URL('../src/features/delegatedAccess/DelegatedAccessPanel.tsx', import.meta.url), 'utf8')

test('a machine draft shows one sentence and Approve, the composer under Details', () => {
  assert.match(panel, /\{machineJoin \|\| 'This machine'\} wants to join the board as your machine\./)
  assert.match(panel, /<button className="btn" type="submit" form="oauth-card-form" disabled=\{busy \|\| oauthDecisionBusy \|\| !canSubmit\}>Approve<\/button>/)
  assert.match(panel, /<details className="oauth-machine-join__details">\s*<summary>Details<\/summary>\s*\{createPane\}/)
  assert.match(panel, /<form id="oauth-card-form" className="form form-flush" onSubmit=\{submit\}>/)
})

test('only the machine profile takes the short page, and the machine shows by its label, never its id', () => {
  const fn = panel.slice(panel.indexOf('export function machineJoinName'))
  assert.match(fn, /kdcube_authorization_profile \|\| ''\) !== 'machine'\) return null/)
  assert.match(fn, /kdcube_machine_label/)
  assert.doesNotMatch(fn, /kdcube_machine_id|client_id/)
})
