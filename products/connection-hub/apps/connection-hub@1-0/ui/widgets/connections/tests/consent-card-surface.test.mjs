// W1181: a page that shows the device link in its own frame (Project Board's Add a machine dialog) asks for the
// consent card alone. /oauth/device carries surface=card on to the Hub link; the Hub then draws no AppShell (header,
// account, tabs) around the card being approved, but keeps the errors. Without both the mode and a consent draft,
// the whole Hub page is unchanged.
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'

const app = readFileSync(new URL('../src/App.tsx', import.meta.url), 'utf8')

test('surface=card with a consent draft renders the delegated-access panel without the shell', () => {
  assert.match(app, /const \[consentCardOnly\] = useState\(\(\) => widgetMode === 'card' && Boolean\(oauthConsentId\(\)\)\);/)
  const branch = app.slice(app.indexOf("if (consentInView || (consentCardOnly && activeTab === 'delegatedAccess')) {"), app.indexOf('<AppShell'))
  assert.ok(branch.length > 0, 'the card-only branch comes before the shell')
  assert.match(branch, /<div className="error" key=\{`\$\{i\}-\$\{err\}`\} role="alert" onClick=\{dismissErrors\}>\{err\}<\/div>/)
  assert.match(branch, /<DelegatedAccessPanel\s+key=\{delegatedAccessSummonNonce\}\s+openParams=\{delegatedAccessOpenParams \?\? undefined\}/)
  assert.doesNotMatch(branch, /AppShell|signedInAs|onTabChange/)
})

test('the mode reads the same parameter as the Telegram mini app, so "card" is a new value, not a new parameter', () => {
  assert.match(app, /return \(params\.get\('mode'\) \|\| params\.get\('surface'\) \|\| ''\)\.toLowerCase\(\);/)
  assert.match(app, /import \{ oauthConsentId \} from '\.\/features\/delegatedAccess\/oauthConsent';/)
})
