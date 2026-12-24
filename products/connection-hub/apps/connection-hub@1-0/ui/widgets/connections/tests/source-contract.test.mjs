import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'

const source = (relativePath) =>
  readFileSync(new URL(`../${relativePath}`, import.meta.url), 'utf8')

test('widget bundle identity comes from its served route', () => {
  const settings = source('src/api/settings.ts')
  const start = settings.indexOf('getBundleId()')
  assert.ok(start >= 0)
  const block = settings.slice(
    start,
    settings.indexOf('}', settings.indexOf('return isPlaceholder', start)),
  )
  assert.match(block, /if \(context\.bundleId\) return context\.bundleId/)
})

test('access map is read-only and visible only to platform administrators', () => {
  const slice = source('src/features/accessMap/accessMapSlice.ts')
  assert.match(slice, /getOp<DelegatedAccessMapResult>\('delegated_access_map'\)/)
  assert.doesNotMatch(slice, /postOp/)
  assert.match(slice, /platform_admin_required/)

  const panel = source('src/features/accessMap/AccessMapPanel.tsx')
  assert.doesNotMatch(panel, /postOp|onSubmit|<form/)
  assert.match(panel, /platform administrators only/)

  const app = source('src/App.tsx')
  assert.match(app, /activeTab === 'accessMap' && authenticatorsAllowed/)
})

test('platform sign-in resolves the authenticator in its referenced authority', () => {
  const pane = source('src/features/authenticators/AuthoritiesPane.tsx')
  assert.match(pane, /selectedAuthenticatorRef\?\.authority_id/)
  assert.match(pane, /row\.authority_id === selectedAuthenticatorAuthorityId/)
  assert.match(pane, /platform\?\.login_authenticator\?\.type/)
  assert.match(pane, /authority\.authority_id === selectedAuthenticatorAuthorityId/)
})

test('every authenticator construct remains an app-defined bundle lookup', () => {
  const constructs = source('src/features/authenticators/authConstructs.ts')
  assert.doesNotMatch(constructs, /authType:\s*'(?:cognito|simple)'/)
  assert.match(constructs, /authType:\s*'bundle'/)
})

test('tab strip remains a single-row overflow carousel', () => {
  const css = source('src/styles.css')
  const tabsWrapBlock = css.slice(
    css.indexOf('.tabs-wrap {'),
    css.indexOf('}', css.indexOf('.tabs-wrap {')),
  )
  const tabsBlock = css.slice(css.indexOf('.tabs {'), css.indexOf('}', css.indexOf('.tabs {')))
  assert.match(tabsWrapBlock, /position: sticky/)
  assert.match(tabsWrapBlock, /top: 0/)
  assert.match(tabsWrapBlock, /flex: 0 0 auto/)
  assert.match(tabsBlock, /flex-wrap: nowrap/)
  assert.match(tabsBlock, /overflow-x: auto/)
  assert.doesNotMatch(css, /@media \(max-width: 479px\)/)
  assert.match(css, /\.tabs-wrap\[data-fade-left\]::before \{ opacity: 1; \}/)
  assert.match(css, /\.tabs-wrap\[data-fade-right\]::after \{ opacity: 1; \}/)

  const shell = source('src/components/AppShell.tsx')
  assert.match(shell, /querySelector\('\.tab\.active'\)/)
  assert.match(shell, /scrollIntoView\(\{ block: 'nearest', inline: 'nearest' \}\)/)
  assert.match(shell, /addEventListener\('scroll', updateFade/)
  assert.match(shell, /new ResizeObserver\(updateFade\)/)
  assert.match(shell, /el\.scrollLeft > 1/)
  assert.match(shell, /el\.scrollLeft \+ el\.clientWidth < el\.scrollWidth - 1/)
  assert.match(shell, /data-fade-left=\{fade\.left \|\| undefined\}/)
  assert.match(shell, /data-fade-right=\{fade\.right \|\| undefined\}/)
})

test('viewport-bound widget and access-map panel own their sizing', () => {
  assert.match(source('index.html'), /data-kdcube-resize-reporter/)

  const css = source('src/styles.css')
  const block = css.slice(
    css.indexOf('.access-map-body {'),
    css.indexOf('}', css.indexOf('.access-map-body {')),
  )
  assert.match(block, /overflow-y: auto/)
  assert.match(block, /min-height: 0/)
  assert.match(source('src/features/accessMap/AccessMapPanel.tsx'), /className="access-map-body"/)
})

test('access-card tools are visible and selection doors group their services', () => {
  const panel = source('src/features/delegatedAccess/DelegatedAccessPanel.tsx')
  assert.match(panel, /resourceSelectionIndex\(createResources\)/)
  assert.match(panel, />Your configured MCP servers</)
  assert.match(panel, /title="Add an MCP server"/)
  assert.match(panel, /className=\{isSelectionFamily \? 'resource-selection-family' : 'resource-family'\}/)
  assert.match(panel, /resourceLabelFor\(resource\)[\s\S]{0,120}doorAlias\(resource\)/)
  assert.match(panel, /<details[\s\S]{0,160}'resource-edit-section'/)
  assert.match(panel, />Service permissions</)
  assert.match(panel, /className="account-scope-section edit-section"/)
  assert.match(panel, /const providerOpen = event\.currentTarget\.open;/)
  assert.match(panel, /data-section="tools"[\s\S]*open=\{editOpenTools\[resource\]/)
  assert.match(panel, /open=\{editOpenResources\[resource\] \?\? \(isNew \|\| resourceFamilyRoot\)\}/)
  // A hosted Agent Card's family roots, and a descriptor Control's routes, are shown and never submitted.
  assert.match(panel, /const resourceFamilyRoots = familyRoutesFor\(item\)/)
  assert.match(panel, /\.\.\.\(item\.resource_family_roots \|\| \[\]\)/)
  assert.match(panel, /resourceFamilyRoot \|\| selectedSelectionChild/)
  assert.match(panel, /const isSelectionRoute = resourceFamilyRoot \|\| Boolean\(/)
  assert.match(panel, /Object\.keys\(item\.resource_grants \|\| \{\}\)\.map\(\(resource\) => \[resource, false\]\)/)
  assert.match(panel, /materializeSelectionRouteGrants\(/)
  assert.doesNotMatch(panel, /Available through/)
  assert.match(panel, /const open = event\.currentTarget\.open;[\s\S]*\[resource\]: open/)
  assert.doesNotMatch(panel, /setEditOpenTools\(\(current\) => \(\{[\s\S]{0,120}event\.currentTarget\.open/)

  const css = source('src/styles.css')
  assert.match(css, /\.resource-selection-children \{/)
  assert.match(css, /\.resource-selection-family \{[\s\S]*border-left: 2px solid var\(--blue\)/)
  assert.match(css, /\.resource-edit-section \{[\s\S]*width: min\(100%, 980px\)/)
  assert.match(css, /\.resource-edit-section--new \{[\s\S]*width: min\(100%, 940px\)/)
  assert.match(css, /\.account-scope-section \{/)
  assert.match(css, /\.page-viewport \{ max-width: 100%; overflow-x: clip; \}/)
  assert.match(css, /\.form-actions--sticky \{[\s\S]*position: sticky;[\s\S]*bottom: 0;/)
  assert.equal((panel.match(/form-actions form-actions--sticky/g) || []).length, 2)
})

test('an embedded access-card summon refreshes authority before opening its editor', () => {
  const app = source('src/App.tsx')
  const delegatedBranch = app.slice(
    app.indexOf("if (tab === 'delegatedAccess')"),
    app.indexOf("} else if (tab === 'delegatedToKdcube')"),
  )
  assert.match(delegatedBranch, /setDelegatedAccessSummonState\('loading'\)/)
  assert.match(delegatedBranch, /dispatch\(loadDelegatedAccess\(\)\)\.unwrap\(\)/)
  assert.ok(
    delegatedBranch.indexOf('dispatch(loadDelegatedAccess()).unwrap()')
      < delegatedBranch.indexOf('setDelegatedAccessOpenParams({ ...params })'),
  )
  assert.match(app, /delegatedAccessSummonState === 'loading'/)
  assert.match(app, /delegatedAccessSummonState === 'failed'/)

  const slice = source('src/features/delegatedAccess/delegatedAccessSlice.ts')
  assert.match(slice, /loadRequestId: string/)
  assert.match(slice, /state\.loadRequestId !== action\.meta\.requestId/)

  const panel = source('src/features/delegatedAccess/DelegatedAccessPanel.tsx')
  assert.match(panel, /if \(!updated \|\| updated\.ok === false\)/)
  assert.match(panel, /Your draft is (still here|kept)/)
  assert.doesNotMatch(panel, /updated\?\.status === 409 && updated\.access\) startEdit/)
  assert.match(panel, /className="error form-actions__error"/)
})

test('an exact Control Card reuses the Card editor without joining the agent-card list', () => {
  const slice = source('src/features/delegatedAccess/delegatedAccessSlice.ts')
  assert.match(slice, /focusedCard\?: DelegatedAccessRecord/)
  assert.match(slice, /const request = controlCardGetRequest\(/)
  assert.match(slice, /request\.operation/)
  assert.match(slice, /request\.data/)
  // W319 adds the project path to another person's agent Card between the two.
  assert.match(slice, /projectPersonControl\s*\?\s*'project_person_control_update'\s*:\s*projectAgentCard\s*\?\s*'project_agent_card_update'\s*:\s*projectControlCard\s*\?\s*'project_control_card_update'\s*:\s*'delegated_access_update'/)
  assert.match(slice, /projectPersonControl \? 'project_person_control_revoke' : 'delegated_access_revoke'/)
  assert.match(slice, /state\.focusedCard = action\.payload\.access/)
  assert.doesNotMatch(slice, /state\.items\.push\(action\.payload\.access\)/)

  const panel = source('src/features/delegatedAccess/DelegatedAccessPanel.tsx')
  // W587: the Control link's coordinates are built by controlFocusRead (cardFreshness.ts).
  assert.match(panel, /const read = controlFocusRead\(accessCardFocus\);[\s\S]*?dispatch\(loadControlCard\(read\)\)/)
  const freshness = source('src/features/delegatedAccess/cardFreshness.ts')
  assert.match(freshness, /controlId: focus\.accessId,\s+projectRef: focus\.projectRef,\s+targetSubject: focus\.targetSubject,\s+invitationRef: focus\.invitationRef,/)
  assert.match(panel, /projectPersonControl: projectPersonControl \|\| undefined/)
  // The badge names the kind: an operator Card or a Control Card (controlCardKind.ts).
  assert.match(panel, /if \(item\.source === 'control'\) return controlCardLabel\(item\)/)
  // W1150 part 2: 'credentialless' left the face for the card's Details (cardFace.ts).
  assert.match(source('src/features/delegatedAccess/cardFace.ts'), /\{ label: 'credential', value: 'credentialless' \}/)
  assert.match(panel, /aria-label="Control Card composition"/)
  assert.match(panel, /<Field label="Combines with linked cards" wide>/)
  assert.match(panel, /<CopyButton value=\{record\.issuer_ref\} label="Copy issuer reference" \/>/)
  // W424: the linked Card is read through whoever holds it and opened only when it is the bound one.
  assert.match(panel, /dispatch\(loadControlCard\(target\)\)\.unwrap\(\)/)
  // #871: the outcome helper checks the bound Card; the panel switches only to what it verified.
  assert.match(source('src/features/delegatedAccess/accessCardFocus.ts'), /if \(!answer\.access \|\| !isLinkedControlCard\(answer\.access, target\)\) \{/)
  assert.match(panel, /if \(outcome\.open\) switchEdit\(outcome\.open\)/)
  assert.doesNotMatch(panel, /<a href=\{binding\.manage_url\}/)
  assert.match(panel, /Revoke/)
  assert.match(panel, /compositionMode: item\.source === 'control'/)
  assert.match(panel, /projectPersonControl \? 'and' : editCompositionMode/)
  assert.match(panel, /descriptorCapabilityControl \|\| projectPersonControl/)
  assert.match(panel, /The project Card limits the target person\\'s linked authority\./)
  assert.match(panel, /item\.source === 'control'[\s\S]*?keptNamedServiceOperations/)
  assert.match(panel, /Exact catalog snapshot/)
  assert.match(panel, /Historical snapshot needs review/)
  assert.match(panel, /Newly advertised entries remain unselected/)

  const preview = source('src/features/delegatedAccess/controlCardPreview.ts')
  assert.match(preview, /export function controlSnapshotIsExact\(/)
  assert.match(preview, /if \(!controlSnapshotIsExact\(control\)\)/)

  const styles = source('src/styles.css')
  assert.match(styles, /\.card-field--wide\s*\{[^}]*grid-column:\s*1 \/ -1;/s)
  assert.match(styles, /\.control-card-issuer__ref \.claim-chip\s*\{[^}]*text-overflow:\s*ellipsis;/s)
  assert.match(styles, /@media \(max-width: 680px\)[\s\S]*?\.control-card-issuer\s*\{[^}]*flex-direction:\s*column;/)

  const app = source('src/App.tsx')
  assert.match(app, /params\.control_card_id/)
  assert.match(app, /'control_card_id'/)
})

test('an unresolved exact Card deep link is visible instead of becoming an unfiltered list', () => {
  const panel = source('src/features/delegatedAccess/DelegatedAccessPanel.tsx')
  assert.match(panel, /accessCardFocusState === 'unavailable'/)
  // W260: the message carries Connection Hub's own reason.
  assert.match(panel, /unavailableAccessCardMessage\(accessCardFocus, delegatedAccessError\)/)
  // 2026-10-09: an open read that did not answer in time is named first (CONTROL_OPEN_TIMEOUT_MESSAGE).
  assert.match(panel, /<strong>\s*\{focusTimedOut \? 'Card unavailable\.'\s*: isProjectHostRestarting\(delegatedAccessError\) \? 'The project is restarting\.'\s*: isRequestLimitRefusal\(delegatedAccessError\) \? 'Too many requests\.' : 'Card unavailable\.'\}\s*<\/strong>/)
})

test('permission claims are operation prerequisites and tool lists retain exact bulk and individual controls', () => {
  const rules = source('src/features/delegatedAccess/resourceEditing.ts')
  assert.match(rules, /export function retainOperationsWithSelectedClaims\(/)
  assert.match(rules, /required\.every\(\(claim\) => claims\.has\(claim\)\)/)
  assert.doesNotMatch(rules, /selected\.add\(operation\.name\)/)

  const panel = source('src/features/delegatedAccess/DelegatedAccessPanel.tsx')
  assert.equal((panel.match(/retainOperationsWithSelectedClaims\(/g) || []).length, 2)
  assert.match(panel, /const setEveryResourceOperation = \(/)
  assert.match(panel, /const setEveryEditResourceOperation = \(/)
  assert.equal((panel.match(/aria-label="Select tools"/g) || []).length, 2)
  assert.match(panel, /toggleResourceOperation\(/)
  assert.match(panel, /toggleEditResourceOperation\(/)
})

test('agent consent distinguishes resource requests from existing account permissions', () => {
  const panel = source('src/features/delegatedAccess/DelegatedAccessPanel.tsx')
  assert.match(panel, /Service operation/)
  assert.match(panel, /KDCube service permissions/)
  assert.match(panel, /resolvePendingServiceCapability\(pendingGrant, resources, operationRows\)/)
  assert.match(panel, /pendingServiceCapability\.requiredDoorGrants/)
  assert.match(panel, /Connected-account requirements for this capability/)
  assert.match(panel, /Requested changes/)
  assert.match(panel, /focusNextPendingReviewTarget/)
  assert.match(panel, /request-review-section-active/)
  assert.match(panel, /request-review-progress/)
  assert.match(panel, /pendingReviewIndex \+ 1.*pendingReviewTargets\.length/s)
  assert.match(panel, /<PendingStatus status=/)
  assert.match(panel, /checked=\{pendingOperationSelected\}/)
  assert.match(panel, /pendingServiceApprovalReady\(/)
  assert.match(panel, /proposeExactAccountClaim\(/)
  assert.match(panel, /pendingOperationRequested\s*\? !pendingOperationReady/)
  assert.match(panel, /The request is still pending/)
  assert.match(panel, /Connected-account permissions/)
  assert.match(panel, /pendingSelectionStatus\(/)
  assert.match(panel, /existingScope: pendingExistingAccountScope/)
  assert.match(panel, /doorGrantsForOperation\(resourceOption, namespaceOption, operation, grants\)/)

  const projection = source('src/features/delegatedAccess/pendingGrantProjection.ts')
  assert.match(projection, /Already granted/)
  assert.match(projection, /Pending - not granted yet/)
  assert.match(projection, /Required for this request/)

  const catalog = source('src/features/delegatedAccess/DelegatedResourceCatalog.tsx')
  assert.match(catalog, /doorGrantsForOperation\(/)

  const css = source('src/styles.css')
  assert.match(css, /\.request-review-nav \{[\s\S]*position: sticky/)
  assert.match(css, /\.pending-selection-status\[data-state='pending'\][\s\S]*var\(--warn-text\)/)
})

test('OAuth consent names requested authority once and explains the editable seed source', () => {
  const panel = source('src/features/delegatedAccess/DelegatedAccessPanel.tsx')
  const contract = source('src/features/delegatedAccess/oauthConsent.ts')

  assert.equal((panel.match(/<dt>Requested authority<\/dt>/g) || []).length, 1)
  assert.match(panel, /oauthDraft\.selection_source === 'existing_card'/)
  assert.match(panel, /The current Card is selected below/)
  assert.match(panel, /The requested authority is selected below/)
  assert.match(contract, /selection_source: 'request' \| 'existing_card'/)
})

test('an ungranted operation offers one atomic once-or-always grant, chosen beside that operation', () => {
  const app = source('src/App.tsx')
  assert.match(app, /'access_id'/)
  assert.match(app, /'invocation_policy'/)
  assert.match(app, /'invocation_change_id'/)

  // The wire payload is built in one pure module the thunk sends verbatim, so
  // tests/invocation-choice.test.mjs can pin what is submitted.
  const slice = source('src/features/delegatedAccess/delegatedAccessSlice.ts')
  assert.match(slice, /agentGrantWirePayload\(args\)/)
  const payload = source('src/features/delegatedAccess/agentGrantPayload.ts')
  assert.match(payload, /invocation_mode: invocationMode/)
  assert.match(payload, /invocation_change_id: invocationChangeId/)

  const panel = source('src/features/delegatedAccess/DelegatedAccessPanel.tsx')
  // The pending choice renders under the requested operation and is submitted
  // with its grant through the focused transaction; nothing sets a sibling's
  // policy on the way.
  assert.match(panel, /pendingChoiceRequested\(pendingGrant\)/)
  assert.match(panel, /<OperationInvocationChoice\n\s*operation=\{pendingOuterCapability\.operation\.name\}/)
  assert.match(panel, /grantPending\(pendingSubmitMode\)/)
  assert.match(panel, /`Allow \$\{pendingGrant\.outerOperation\} \$\{pendingInvocationMode\}`/)
  assert.match(panel, /focusedGrantArgs\(focusedIdentity, invocationMode, claims/)
  assert.doesNotMatch(panel, />\s*Allow once\s*</)
  assert.doesNotMatch(panel, />\s*Allow always\s*</)
  const grantPendingBody = panel.slice(
    panel.indexOf('const grantPending = async'),
    panel.indexOf('// Toggle one claim on one account'),
  )
  assert.ok(grantPendingBody.length > 0)
  assert.doesNotMatch(grantPendingBody, /setDelegatedInvocationPolicy|setOperationInvocationPolicy/)

  // Ordinary editing: a granted operation keeps its labeled live control; an
  // added one gets the choice and the save waits for it. W755: the one card
  // update carries every selected operation, additions included, with the
  // policy chosen for each addition (no separate focused grant).
  assert.match(panel, /<InvocationPolicyControl\n\s*operation=\{operation\.name\}/)
  assert.match(panel, /\) : selected \? \(\n(?:.*\n){3}\s*<OperationInvocationChoice/)
  assert.match(panel, /disabled=\{busy \|\| editSaveProblems\(item\)\.length > 0 \|\| Boolean\(cardSaveBlockedReason\(item, focusedViewer\)\)\}/)
  assert.match(panel, /resource, \[\.\.\.split\.kept, \.\.\.split\.focused\.map\(\(\{ operation \}\) => operation\)\]\]\)/)
  assert.match(panel, /invocationModes\[resource\] = \{ \.\.\.\(invocationModes\[resource\] \|\| \{\}\), \[operation\]: mode \};/)

  const controls = source('src/features/delegatedAccess/InvocationControls.tsx')
  assert.match(controls, /aria-label=\{`Invocation policy for \$\{operation\}`\}/)
  assert.match(controls, /aria-label=\{`\$\{operation\}: once`\}/)
  assert.match(controls, /aria-label=\{`\$\{operation\}: always`\}/)

  // An existing grant with no stored policy runs every time. The compact
  // live-policy control shows that effective state directly (W872: through
  // policySwitchView, which also shows a click's pending mode at once).
  assert.match(controls, /policySwitchView\(\n\s*policy, draftMode, busy, onceDisabled,/)
  const choice = source('src/features/delegatedAccess/invocationChoice.ts')
  assert.match(choice, /const stored: InvocationMode = policy\?\.mode \|\| 'always';/)
  assert.match(choice, /const shown: InvocationMode = draftMode \|\| stored;/)

  const css = source('src/styles.css')
  for (const cls of ['.outer-operation-editor--policy', '.tool-choice', '.pending-operation-policy']) {
    assert.ok(css.includes(cls), `styles.css lacks ${cls}`)
  }
  assert.match(css, /\.resource-operations \{[\s\S]*grid-template-columns: repeat\(auto-fit, minmax\(380px, 1fr\)\)/)
  assert.equal((panel.match(/operationHelpText\(\{/g) || []).length, 2)
  assert.match(panel, /requiredGrants: operation\.grants,[\s\S]*selectedGrants: resourceGrants\[item\.resource\] \|\| \[\]/)
  assert.match(panel, /requiredGrants: operation\.grants,[\s\S]*selectedGrants: editedGrants/)

  const catalog = source('src/features/delegatedAccess/DelegatedResourceCatalog.tsx')
  assert.match(catalog, /className="resource-boundaries edit-section"/)
  assert.match(catalog, />Service actions</)
  assert.match(catalog, /className="namespace-operation__body"/)
  assert.match(catalog, /className="namespace-operation__title"/)
  assert.match(catalog, /const requiredGrants = doorGrantsForOperation\(/)
  assert.match(catalog, /operationHelpText\(\{[\s\S]*requiredGrants,[\s\S]*selectedGrants,/)
  assert.match(catalog, /missingGrants\.map\(\(grant\)/)
  assert.doesNotMatch(catalog, /through this door/)

  const actionLayout = css.slice(
    css.indexOf('.namespace-operation {'),
    css.indexOf('}', css.indexOf('.namespace-operation {')),
  )
  assert.match(actionLayout, /grid-template-columns: 18px minmax\(0, 1fr\)/)
  assert.doesNotMatch(actionLayout, /\bauto\b/)
})

test('provider-console OAuth stays transient and issued MCP access is client-ready', () => {
  const remotePanel = source('src/features/remoteMcp/RemoteMcpPanel.tsx')
  assert.match(remotePanel, /Client created in provider console/)
  assert.match(remotePanel, /Redirect URI/)
  assert.match(remotePanel, /requestRemoteMcpOAuth\(args\)/)
  assert.match(remotePanel, /setOAuthClientSecret\(''\)/)
  assert.match(remotePanel, /setReplacementOAuthSecret\(''\)/)

  const remoteSlice = source('src/features/remoteMcp/remoteMcpSlice.ts')
  assert.match(remoteSlice, /without retaining provider client credentials in Redux/)
  assert.match(remoteSlice, /Omit<StartRemoteMcpOAuthArgs, 'oauthClient'>/)
  assert.match(remoteSlice, /token_endpoint_auth_method/)
  // A new connector names no connector, so it carries no revision precondition.
  assert.match(remoteSlice, /if \(args\.connectorId\) \{\n\s*payload\.connector_id = args\.connectorId;\n\s*payload\.expected_revision = args\.expectedRevision \?\? 0;\n\s*\}/)
  assert.doesNotMatch(remoteSlice, /expected_revision: args\.expectedRevision \|\| 0/)

  const delegatedPanel = source('src/features/delegatedAccess/DelegatedAccessPanel.tsx')
  assert.match(delegatedPanel, /publicMcpUrl\('remote_mcp_proxy'\)/)
  assert.match(delegatedPanel, /Streamable HTTP endpoint/)
  assert.match(delegatedPanel, /<Field label="Header"><code>Authorization<\/code><\/Field>/)
  assert.match(delegatedPanel, /issuedHeader \|\| `Bearer \$\{issuedToken\}`/)

  // Two cards of one program look identical after a reconnect; the issuance
  // stamp is the only field that separates them. It is scoped to OAuth cards,
  // because a manual or agent card never reaches the token endpoint and its
  // zero would read as "never used".
  assert.match(delegatedPanel, /item\.source === 'oauth' && item\.last_issued_at \?/)
  assert.match(delegatedPanel, /not renewed since consent/)
  assert.match(delegatedPanel, /credentials last issued \{formatDate\(item\.last_issued_at\)\}/)
  assert.doesNotMatch(delegatedPanel, /last used|last sign-?in/i)
})

test('connections widget announces readiness only after runtime setup and command listener installation', () => {
  const app = source('src/App.tsx')
  const listener = app.indexOf("window.addEventListener('message', onSurfaceCommand)")
  const ready = app.indexOf('announceConnectionsHubReady()', listener)
  const effectStart = app.lastIndexOf('useEffect(() => {', listener)
  const effectEnd = app.indexOf('\n  }, [', listener)
  const effect = app.slice(effectStart, effectEnd + 120)

  assert.ok(listener >= 0)
  assert.ok(ready > listener)
  assert.match(effect, /if \(telegramMiniAppMode \|\| claimChallengeId \|\| !runtimeReady\) return;/)
  assert.match(effect, /\[telegramMiniAppMode, claimChallengeId, runtimeReady, changeTab, dispatch\]/)
  assert.match(app, /Loading Connection Hub…/)

  const command = source('src/api/surfaceCommand.ts')
  assert.match(command, /SURFACE_READY_MESSAGE_TYPE = 'kdcube\.surface\.ready'/)
  assert.match(command, /target_surfaces: CONNECTIONS_TARGET_SURFACES/)
})

test('the card editor shows a persisted account claim as granted, not pending', () => {
  const panel = source('src/features/delegatedAccess/DelegatedAccessPanel.tsx')

  // Every edit-mode picker must receive the card's persisted scope. Without it
  // `alreadyGranted` is empty, and each ticked-and-saved claim renders as
  // "Pending - not granted yet" beside a card that already grants it.
  const editCalls = panel
    .split('renderAccountScopePicker(')
    .slice(1)
    .filter((call) => call.slice(0, 200).includes('editAccountScope'))
  assert.ok(editCalls.length >= 2)
  for (const call of editCalls) {
    assert.match(call.slice(0, 400), /existingScope: seedAccountScopeFromRecord\((?:item|record)\)/)
  }

  // The create flow deliberately passes no persisted scope: a card being
  // created grants nothing yet, so "pending" is the truthful label there.
  const createCall = panel
    .split('renderAccountScopePicker(')
    .slice(1)
    .find((call) => call.slice(0, 200).includes('createAccountScope'))
  assert.ok(createCall)
  assert.doesNotMatch(createCall.slice(0, 200), /existingScope/)

  const projection = source('src/features/delegatedAccess/pendingGrantProjection.ts')
  // W929: a held operation whose Once is used up says so; it is still never shown as pending.
  assert.match(projection, /if \(alreadyGranted\) return onceUsed \? 'Used once, approve again' : 'Already granted'/)
})

test('the resource editor never suggests another card for one resident profile', () => {
  const panel = source('src/features/delegatedAccess/DelegatedAccessPanel.tsx')
  assert.match(panel, /It cannot be added to this card\./)
  assert.doesNotMatch(panel, /grant it on a separate card/i)
})

test('external MCP tab exposes the client endpoint, summons the connector form, and discloses tool schemas', () => {
  const panel = source('src/features/remoteMcp/RemoteMcpPanel.tsx')

  // Requirement 1: the client-facing proxy endpoint is derived from settings
  // through the shared builder and labelled apart from the upstream endpoint.
  assert.match(panel, /const clientEndpoint = publicMcpUrl\('remote_mcp_proxy'\)/)
  assert.match(panel, /Client MCP endpoint/)
  assert.match(panel, /<DoorRef value=\{clientEndpoint\}/)
  assert.doesNotMatch(panel, /localhost|ngrok/)

  // Requirement 2: the creation pane is summoned from the tab action row and
  // leads the tab only while open; direct creation clears and closes it.
  assert.match(panel, /const \[connectOpen, setConnectOpen\] = useState\(false\)/)
  assert.match(panel, /className="tab-actions remote-mcp-head__actions"/)
  assert.match(panel, /onClick=\{\(\) => setConnectOpen\(true\)\}/)
  assert.match(panel, /connectOpen \? \[\{\s*id: 'remote-mcp-connect', title: 'Connect MCP server', content: connectorForm, lead: true,/)
  assert.match(panel, /onClick=\{closeConnectForm\}/)
  assert.match(panel, /resetConnectForm\(\);\s*setConnectOpen\(false\);\s*await refreshCardCatalog\(\)/)
  // The pending upstream OAuth link survives outside the pane.
  assert.match(panel, /remote-mcp-pending-oauth/)
  assert.match(panel, /Open it again/)

  // Requirement 3: accessible disclosures over structured schema data, keyed
  // per connector and tool, with pending drift kept apart from accepted tools.
  assert.match(panel, /aria-expanded=\{open\}/)
  assert.match(panel, /aria-controls=\{bodyId\}/)
  assert.match(panel, /summarizeSchema\(tool\.input_schema\)/)
  assert.match(panel, /summarizeSchema\(tool\.output_schema\)/)
  assert.match(panel, /\$\{pending \? 'pending:' : ''\}\$\{connector\.connector_id\}::\$\{tool\.name\}/)
  assert.match(panel, /renderTools\(connector, connector\.pending_tools, true\)/)
  assert.match(panel, /Proxy name/)
  assert.match(panel, /Raw input schema/)
  assert.doesNotMatch(panel, /input_schema[^\n]*\.split\(/)
  assert.doesNotMatch(panel, /className="claim-chip" key=\{tool\.name\}/)

  const schema = source('src/features/remoteMcp/toolSchema.ts')
  assert.match(schema, /export function summarizeSchema/)
  assert.match(schema, /isObject\(schema\.properties\)/)
  assert.match(schema, /Array\.isArray\(schema\.required\)/)
  assert.doesNotMatch(schema, /\.split\('\\n'\)|\.split\(','\)/)

  // The copy control is shared, not duplicated.
  const shared = source('src/components/CopyControls.tsx')
  assert.match(shared, /export function CopyButton/)
  assert.match(shared, /export function DoorRef/)
  const delegated = source('src/features/delegatedAccess/DelegatedAccessPanel.tsx')
  assert.match(delegated, /import \{ CopyButton, DoorRef \} from '\.\.\/\.\.\/components\/CopyControls'/)
  assert.doesNotMatch(delegated, /^function CopyButton/m)
  assert.doesNotMatch(delegated, /^function DoorRef/m)

  const css = source('src/styles.css')
  assert.match(css, /\.remote-mcp-client-endpoint \{/)
  assert.match(css, /\.tool-disclosure__toggle \{/)
  assert.match(css, /\.tool-raw__json \{[\s\S]*overflow: auto/)
})

test('granted-access cards filter from the action row, by exact rules the explainer describes', () => {
  const rules = source('src/features/delegatedAccess/grantFilter.ts')
  assert.match(rules, /export const EXPIRING_SOON_SECONDS = 7 \* 24 \* 3600/)
  assert.match(rules, /export function recordMatches\(/)
  assert.match(rules, /export function agentGroupMatches\(/)
  assert.match(rules, /export function clientMetadataKeys\(/)
  assert.match(rules, /Object\.prototype\.hasOwnProperty\.call\(metadata, key\)/)
  // A missing timestamp matches only an empty window; it is never guessed.
  assert.match(rules, /if \(from === null && to === null\) return true;\n  if \(!seconds\) return false;/)
  // "Active" keeps a credential that is about to expire.
  assert.match(rules, /filter\.state === 'active' \? state !== 'expired' : state === filter\.state/)
  // Text is plain substring matching over the ticked fields; nothing scores.
  assert.match(rules, /text\.toLowerCase\(\)\.includes\(needle\)/)
  assert.doesNotMatch(rules, /score|rank\(|weight/)

  const bar = source('src/features/delegatedAccess/GrantFilterBar.tsx')
  assert.match(bar, /export function GrantFilterControls\(/)
  assert.match(bar, /export function GrantFilterSettings\(/)
  assert.match(bar, /export function GrantFilterInfo\(/)
  assert.match(bar, /aria-pressed=\{settingsOpen\}/)
  assert.match(bar, /aria-controls="grant-filter-settings"/)
  assert.match(bar, /id="grant-filter-settings"/)
  assert.match(bar, /aria-label="Client metadata key"/)
  assert.match(bar, /aria-label="Client metadata value"/)
  assert.match(bar, /aria-label="How card filtering works"/)
  assert.match(bar, /role="dialog"/)
  // The explainer quotes the implemented expiry window rather than a literal.
  assert.match(bar, /ends within \{EXPIRING_DAYS\} days/)
  // The last ticked field cannot be unticked.
  assert.match(bar, /next\.length \? ALL_SEARCH_FIELDS\.filter/)

  const panel = source('src/features/delegatedAccess/DelegatedAccessPanel.tsx')
  assert.doesNotMatch(panel, /grantQuery|grant-search/)
  assert.match(panel, /className="tab-actions grant-filter-row"/)
  assert.match(panel, /<GrantFilterControls[\s\S]*?onOpenInfo=\{\(\) => setGrantInfoOpen\(true\)\}/)
  assert.match(panel, /items\.length > 0 && grantSettingsOpen \? \(\n\s*<GrantFilterSettings/)
  assert.match(panel, /recordMatches\(item, grantFilter, grantFilterContext\)/)
  assert.match(panel, /agentGroupMatches\(clientId, records, grantFilter, grantFilterContext\)/)
  assert.match(panel, /<ClientMetadataDetails metadata=\{item\.client_metadata\}/)
  assert.match(panel, /Reported by the client; not access authority\./)
  // Any filter change returns to the first page.
  assert.match(panel, /setGrantFilter\(\(current\) => \(\{ \.\.\.current, \.\.\.patch \}\)\);\n\s*setGrantLimit\(GRANT_PAGE_SIZE\);/)

  const css = source('src/styles.css')
  for (const cls of ['.grant-filter-row', '.grant-filter__count', '.grant-filter__settings', '.grant-filter__chip.on', '.grant-filter__formula']) {
    assert.ok(css.includes(cls), `styles.css lacks ${cls}`)
  }
  assert.doesNotMatch(css, /\.grant-search/)
})

test('a card edits several resources under one stable identity: sections, add, remove, acceptance', () => {
  const rules = source('src/features/delegatedAccess/resourceEditing.ts')
  assert.match(rules, /export function editedResourceKeys\(/)
  assert.match(rules, /export function saveProblems\(/)
  assert.match(rules, /'no_resources_left'/)
  assert.match(rules, /export function toggleAccepted\(/)

  const parts = source('src/features/delegatedAccess/ResourceEditorParts.tsx')
  assert.match(parts, /export function ResourceSectionHead\(/)
  assert.match(parts, /export function RemovedResourceStub\(/)
  assert.match(parts, /export function ResourceDriftReview\(/)
  assert.match(parts, /export function ResourceOfferPicker\(/)
  // The review says a changed selected operation is suspended until accepted
  // only where that is enforced (a remote MCP connector); on a catalog row it
  // reads as a description change to review (operator, 2026-09-27). A newly
  // advertised one is not granted.
  assert.match(parts, /\{suspends \? 'Changed, suspended until you accept' : 'Description changed, review'\}/)
  assert.match(parts, /const suspends = changedOperationsSuspended\(state\);/)
  assert.match(parts, /Newly advertised, not granted/)
  assert.match(parts, /function DriftTable\(/)
  assert.match(parts, /role="table"/)
  assert.match(parts, /<DriftIdentity/)
  assert.match(parts, /kind="Tool"/)
  assert.match(parts, /kind="Permission"/)
  assert.match(parts, /Accept update/)
  assert.match(parts, /No choice: the service no longer offers it/)
  assert.match(parts, /checked=\{selected\}/)
  assert.match(parts, /onToggleOperation\(/)
  assert.match(parts, /onToggleClaim\(claim, event\.target\.checked\)/)
  assert.match(parts, /<OperationInvocationChoice/)
  assert.match(parts, /offerReasonText\(offer\)/)

  const panel = source('src/features/delegatedAccess/DelegatedAccessPanel.tsx')
  // Both edit paths (agent rows and flat cards) render the same per-resource
  // sections; nothing is duplicated.
  assert.equal((panel.match(/renderEditResourceSections\(item\)/g) || []).length, 2)
  assert.match(panel, /const \[editAddedResources, setEditAddedResources\]/)
  assert.match(panel, /const \[editRemovedResources, setEditRemovedResources\]/)
  assert.match(panel, /const \[editAcceptedOperations, setEditAcceptedOperations\]/)
  // An added resource grants no operation yet, whatever equal names other
  // resources carry; the save submits exactly the edited resource set.
  assert.match(panel, /resource in \(item\.resource_grants \|\| \{\}\) \? \(item\.resource_operations\?\.\[resource\] \|\| \[\]\) : \[\]/)
  assert.match(panel, /editResourceKeys\(item\)\n\s*\.filter\(\(resource\) => editResourceHasAuthority\(item, resource\)\)\n\s*\.forEach\(\(resource\) => \{\n\s*kept\[resource\] = editKeptClaims\(item, resource\);/)
  assert.match(panel, /acceptedOperations: editAcceptedOperations,/)
  assert.match(panel, /const initialProblems = editSaveProblems\(item\);/)
  assert.match(panel, /setEditActionError\(initialProblems/)
  assert.match(panel, /choose Once or Every time for each operation you added/)
  assert.match(panel, /editActionError \|\| delegatedAccessError \|\| problemText/)
  assert.match(panel, /const createAuthorityResources = useMemo/)
  assert.match(panel, /resourceSelectionHasAuthority\(/)
  assert.doesNotMatch(panel, /Object\.entries\(effectiveResourceGrants\)\.filter\(\(\[, grants\]\) => grants\.length > 0\)/)
  assert.match(panel, /Keep this complete draft open so/)

  // W755 (operator, 2026-10-11: "WHY ITS NOT A PART"): one Save is one request, the whole Card with the
  // policy of every operation it adds; no per-operation grant and no resume of a partly finished Save.
  const saveBody = panel.slice(panel.indexOf('const saveEdit = async'), panel.indexOf('// The full delegable catalog'))
  assert.equal((saveBody.match(/updateDelegatedAccess\(\{/g) || []).length, 1)
  assert.doesNotMatch(saveBody, /grantAgentAccess|runFocusedGrants|resumeFor/)
  assert.match(saveBody, /invocationModes,/)
  // The Card and its policies commit together, so no answer means "saved, policy pending": no resume path.
  assert.doesNotMatch(saveBody, /isPolicyPending|Press Save again/)
  // An unchanged Card keeps the editor and its draft open and says so (operator diagram: "nothing to save").
  const nothingToSave = saveBody.slice(
    saveBody.indexOf('if (isNothingToSave(updated))'),
    saveBody.indexOf('clearEditState()'),
  )
  assert.match(nothingToSave, /setEditSaveNotice\(NOTHING_TO_SAVE_MESSAGE\);\s+return;/)
  assert.doesNotMatch(nothingToSave, /clearEditState\(\)|loadDelegatedAccess/)
  // The drift review is per resource and never rendered for a resource being added.
  assert.match(panel, /state=\{item\.catalog_drift\?\.resources\?\.\[resource\]\}/)
  assert.match(panel, /\{!isNew \? \(\n\s*<ResourceDriftReview/)
  // The main Tools list and the in-place drift row share the exact draft maps
  // and mutation functions, including the unsaved invocation choice.
  assert.match(panel, /selectedOperations=\{editResourceOperations\[resource\] \|\| \[\]\}/)
  assert.match(panel, /selectedClaims=\{editedGrants\}/)
  assert.match(panel, /invocationModeFor=\{\(operation\) => editInvocationModes\[`\$\{resource\}:\$\{operation\}`\] \|\| null\}/)
  assert.match(panel, /onToggleOperation=\{\(operation, grants, on\) => toggleEditResourceOperation\(/)
  assert.match(panel, /onToggleClaim=\{\(claim, on\) => toggleEditClaim\(resource, claim, on\)\}/)
  assert.match(panel, /onChooseInvocation=\{\(operation, mode\) => setEditInvocationModes/)

  const slice = source('src/features/delegatedAccess/delegatedAccessSlice.ts')
  assert.match(slice, /accepted_operations: acceptedOperations/)

  const editing = source('src/features/delegatedAccess/resourceEditing.ts')
  assert.match(editing, /export function resourceSelectionHasAuthority/)

  const types = source('src/api/types.ts')
  for (const name of ['resource_acceptance?', 'caller_profile?', 'stable_identity?', 'resource_offers?', 'DelegatedResourceDriftState', 'DelegatedDriftChange']) {
    assert.ok(types.includes(name), `types.ts lacks ${name}`)
  }

  const css = source('src/styles.css')
  for (const cls of ['.resource-section-head', '.resource-removed-stub', '.resource-drift-review', '.resource-offer-picker', '.edit-save-problems']) {
    assert.ok(css.includes(cls), `styles.css lacks ${cls}`)
  }
  assert.match(css, /\.resource-drift-review \{[\s\S]*?container: resource-drift \/ inline-size;/)
  assert.match(css, /\.resource-drift-table__row \{[\s\S]*?grid-template-columns:/)
  assert.match(css, /@container resource-drift \(max-width: 640px\)/)
})

test('linked Card editing keeps both authority views and dialogs use one governed body layer', () => {
  const panel = source('src/features/delegatedAccess/DelegatedAccessPanel.tsx')
  const types = source('src/api/types.ts')
  const preview = source('src/features/delegatedAccess/controlCardPreview.ts')
  const modal = source('src/components/ModalLayer.tsx')
  const confirm = source('src/components/ConfirmDialog.tsx')
  const filters = source('src/features/delegatedAccess/GrantFilterBar.tsx')
  const catalog = source('src/features/delegatedAccess/DelegatedResourceCatalog.tsx')
  const css = source('src/styles.css')

  assert.match(types, /control_authority\?: DelegatedControlCardAuthority/)
  assert.match(panel, /composeControlCardAuthority\(/)
  assert.match(panel, /Preview of access shared by this pending caller edit/)
  assert.doesNotMatch(panel, /editing \? 'caller' : authorityReading/)
  assert.match(preview, /requires the raw credentialless Control Card authority/)
  assert.match(panel, /tools you selected are`\} switched off for this agent/)
  assert.match(panel, /sets what this agent may use/)
  assert.match(panel, /Save keeps your selection/)
  assert.match(panel, /renderEditResourceSections\(record, effectiveComposition, controlBound\)/)
  assert.match(panel, /Caller Card editor with \{controlLabel\} applied as a row diff/)
  assert.doesNotMatch(panel, /effective-composition-guide__legend/)
  assert.match(catalog, /const removedCount = compositionStates\.filter\(\(state\) => state === 'removed'\)\.length/)
  assert.match(catalog, /\{removedCount\} removed by \{composition\?\.controlLabel\}/)
  assert.match(catalog, /\{addedCount\} added by \{composition\?\.controlLabel\}/)
  assert.doesNotMatch(panel, /renderAuthorityPreview/)
  assert.match(preview, /export function compositionRowState/)
  assert.match(preview, /export function outerOperationsExcludedByControl/)

  assert.match(modal, /createPortal\(children, document\.body\)/)
  assert.match(confirm, /<ModalLayer>/)
  assert.match(filters, /<ModalLayer>/)
  assert.match(panel, /<ModalLayer>/)
  assert.match(css, /--layer-modal: 50/)
  assert.match(css, /\.script-modal \{[\s\S]*z-index: var\(--layer-modal\)/)
  assert.match(css, /\.confirm-backdrop \{[\s\S]*z-index: var\(--layer-modal\)/)
  assert.doesNotMatch(css, /z-index:\s*99999980/)

  assert.match(panel, /className="operation-id">\{operation\.name\}/)
  assert.match(catalog, /className="operation-id">\{row\.operation\}/)
  assert.match(panel, /correlatedCardLabel\(\{ \.\.\.item, label: agentLabel \}\)/)
  assert.match(css, /\.id-value \{[\s\S]*overflow-wrap: anywhere;[\s\S]*white-space: normal;/)
  assert.match(css, /\.rail-row__title \{[\s\S]*flex-wrap: wrap;[\s\S]*overflow-wrap: anywhere;/)
})

test('W260: a Card read through a project says so up front, and only its editors save', () => {
  const panel = source('src/features/delegatedAccess/DelegatedAccessPanel.tsx')
  // No Edit button and a disabled Save for a viewer who only reads; a save is
  // refused with the reason before anything is written.
  assert.match(panel, /cardReadOnlyReason\(item, focusedViewer\) \? null : \(/)
  assert.match(panel, /const readOnlyReason = cardSaveBlockedReason\(item, focusedViewer\);\n\s+if \(readOnlyReason\) \{\n\s+setEditActionError\(readOnlyReason\);\n\s+return;/)
  // Every save control is blocked for a reader: Save, Save and revoke unticked, and the two others.
  assert.equal((panel.match(/Boolean\(cardSaveBlockedReason\((item|record), focusedViewer\)\)/g) || []).length, 4)
  // The notice shows on the focused Card; nobody is sent to the board's editor.
  assert.match(panel, /accessCardFocusState === 'resolved' && cardReadOnlyReason\(focusedCard, focusedViewer\)/)
  assert.doesNotMatch(panel, /Open Team &gt; People/)
  const slice = source('src/features/delegatedAccess/delegatedAccessSlice.ts')
  assert.match(slice, /state\.focusedViewer = action\.payload\.viewer;/)
})
