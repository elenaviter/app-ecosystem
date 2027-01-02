import { useEffect, useMemo, useRef, useState } from 'react';
import { openPendingAuthorizationWindow } from '../oauthWindow';
import { useAppDispatch, useAppSelector } from '../../app/hooks';
import { AccountRow, type AccountStatusTone } from '../../components/AccountRow';
import { PaneGroup } from '../../components/Pane';
import { InfoMark } from '../../components/InfoMark';
import { ConsentPlan, type ConsentPlanAction } from './ConsentPlan';
import { armOAuthReturn } from './oauthReturn';
import { connectionProviders } from './connectionProviders';
import type {
  DelegatedToKdcubeAccount,
  DelegatedToKdcubeClaim,
  DelegatedToKdcubeConnectorApp,
  DelegatedToKdcubeProvider,
} from '../../api/types';
import {
  connectDelegatedToKdcubeCredential,
  disconnectDelegatedToKdcube,
  loadDelegatedToKdcube,
  startDelegatedToKdcubeOAuth,
  type ConnectCredentialArgs,
} from './delegatedToKdcubeSlice';

// Consent payloads deep-link here: ?tab=delegated_to_kdcube&provider_id=…
// &connector_app_id=…&claims=a,b&account_id=… — preselect what the tool
// asked for and highlight the affected account.
interface ConsentDeepLink {
  providerId: string;
  connectorAppId: string;
  claims: string[];
  accountId: string;
  // Present when the connect step was reached because an AGENT needed a
  // per-account claim: after the provider step, the panel offers a hand-off to
  // grant it to this agent.
  agentClientId: string;
  agentResource: string;
  // The DOOR claims the hand-off agent grant must cover (can differ from the
  // provider connect claims: mail connects gmail:*, the grant names mail:*).
  agentClaims: string[];
}

function consentDeepLink(openParams?: Record<string, string>): ConsentDeepLink {
  // Host-passed openParams win over the URL — an embedded host may not be able
  // to mutate this frame's URL, so the props ARE the deep link on first summon.
  const url = new URLSearchParams(window.location.search);
  const get = (key: string): string => {
    const fromProps = openParams && typeof openParams[key] === 'string' ? openParams[key] : '';
    return (fromProps || url.get(key) || '').trim();
  };
  return {
    providerId: get('provider_id'),
    connectorAppId: get('connector_app_id'),
    claims: get('claims').split(',').map((item) => item.trim()).filter(Boolean),
    accountId: get('account_id'),
    agentClientId: get('agent_client_id'),
    agentResource: get('agent_resource'),
    agentClaims: get('agent_claims').split(',').map((item) => item.trim()).filter(Boolean),
  };
}

function providerLabel(provider: DelegatedToKdcubeProvider): string {
  return provider.label || provider.provider_id;
}

function claimLabel(claim: DelegatedToKdcubeClaim | undefined, claimId: string): string {
  // The REAL consent is the claim token; that is what renders. The friendly
  // label stays descriptive metadata, shown as a hint where a surface adds one.
  void claim;
  return claimId;
}

function accountTitle(account: DelegatedToKdcubeAccount): string {
  return account.display_name || account.email || account.workspace || account.external_subject || account.account_id;
}

function accountSubtitle(account: DelegatedToKdcubeAccount, provider?: DelegatedToKdcubeProvider): string | undefined {
  // Granted claims render as prominent chips on the row; the subtitle keeps
  // only the account's identity facts.
  const bits = [
    provider ? providerLabel(provider) : account.provider_id,
    account.email,
    account.workspace,
    accountConnectorBit(account, provider),
  ].filter(Boolean);
  return bits.length ? bits.join(' · ') : undefined;
}

// Which connector app holds this account's delegation — shown only when the
// provider carries more than one, otherwise it adds nothing.
function accountConnectorBit(account: DelegatedToKdcubeAccount, provider?: DelegatedToKdcubeProvider): string {
  const apps = provider?.connector_apps || {};
  if (!account.connector_app_id || Object.keys(apps).length < 2) return '';
  return `via ${connectorAppLabel(apps[account.connector_app_id], account.connector_app_id)}`;
}

function accountGrantedChips(account: DelegatedToKdcubeAccount, provider?: DelegatedToKdcubeProvider): string[] {
  return (account.claims || []).map((claimId) => claimLabel(provider?.claims?.[claimId], claimId));
}

function formatCredentialDate(value?: number): string {
  if (!value) return '';
  try {
    return new Date(value * 1000).toLocaleString();
  } catch {
    return '';
  }
}

function formatIsoDate(value?: string): string {
  if (!value) return '';
  try {
    const parsed = new Date(value);
    return Number.isNaN(parsed.getTime()) ? '' : parsed.toLocaleString();
  } catch {
    return '';
  }
}

function accountLastError(account: DelegatedToKdcubeAccount): string {
  if (!account.last_error) return '';
  const at = formatIsoDate(account.last_error_at);
  return at ? `Last error (${at}): ${account.last_error}` : `Last error: ${account.last_error}`;
}

function accountStatus(account: DelegatedToKdcubeAccount): { label: string; tone: AccountStatusTone; detail: string } {
  const status = account.credential_status || account.status || '';
  const expires = formatCredentialDate(account.credential_expires_at);
  if (status === 'revoked') {
    return {
      label: 'revoked',
      tone: 'error',
      detail: account.credential_message || 'Access was revoked. Reconnect the account if it is still needed.',
    };
  }
  if (account.reconnect_required || status === 'reconnect_required' || status === 'missing') {
    return {
      label: 'reconnect required',
      tone: 'error',
      detail: account.credential_message || 'Reconnect this account before KDCube can use it.',
    };
  }
  if (status === 'temporarily_unavailable') {
    return {
      label: "can't be read just now",
      tone: 'warn',
      detail: account.credential_message || "This account can't be read just now. Try again in a moment.",
    };
  }
  if (status === 'refreshable') {
    return {
      label: 'refreshes automatically',
      tone: 'warn',
      detail: account.credential_message || (expires ? `Access expired ${expires}; KDCube will refresh on next use.` : ''),
    };
  }
  if (status === 'expires_soon') {
    return {
      label: 'expires soon',
      tone: 'warn',
      detail: expires ? `Access expires ${expires}.` : (account.credential_message || ''),
    };
  }
  return {
    label: 'connected',
    tone: 'ok',
    detail: expires ? `Access valid until ${expires}.` : (account.credential_message || ''),
  };
}

function firstProviderId(providers: DelegatedToKdcubeProvider[]): string {
  return providers[0]?.provider_id || '';
}

function enabledConnectorApps(provider?: DelegatedToKdcubeProvider): DelegatedToKdcubeConnectorApp[] {
  return Object.values(provider?.connector_apps || {}).filter((app) => app.enabled !== false);
}

function connectorAppLabel(app: DelegatedToKdcubeConnectorApp | undefined, connectorAppId: string): string {
  return app?.label || connectorAppId;
}

// A connector with a non-empty allowed_claims ceiling carries only those
// claims; an empty ceiling means the whole provider vocabulary.
function connectorCarries(app: DelegatedToKdcubeConnectorApp, claimIds: string[]): boolean {
  const ceiling = app.allowed_claims || [];
  return !ceiling.length || claimIds.every((claimId) => ceiling.includes(claimId));
}

function connectorBlockedClaims(app: DelegatedToKdcubeConnectorApp, claimIds: string[]): string[] {
  const ceiling = app.allowed_claims || [];
  return ceiling.length ? claimIds.filter((claimId) => !ceiling.includes(claimId)) : [];
}

// The connector app a connect should use when none was named explicitly:
// prefer a connector able to carry the requested claims (so a single capable
// connector is auto-selected), fall back to the first enabled one.
function resolveConnectorAppId(provider: DelegatedToKdcubeProvider | undefined, requestedClaims: string[]): string {
  const enabled = enabledConnectorApps(provider);
  const carriers = requestedClaims.length
    ? enabled.filter((app) => connectorCarries(app, requestedClaims))
    : enabled;
  return (carriers[0] || enabled[0])?.connector_app_id || '';
}

function connectorAppIsEnabled(provider: DelegatedToKdcubeProvider | undefined, connectorAppId?: string): boolean {
  const app = connectorAppId ? provider?.connector_apps?.[connectorAppId] : undefined;
  return Boolean(app && app.enabled !== false);
}

function accountConnectorAppId(
  provider: DelegatedToKdcubeProvider | undefined,
  account: DelegatedToKdcubeAccount,
  requestedClaims: string[],
): string {
  return connectorAppIsEnabled(provider, account.connector_app_id)
    ? account.connector_app_id || ''
    : resolveConnectorAppId(provider, requestedClaims);
}

function firstConnectorAppId(provider?: DelegatedToKdcubeProvider): string {
  return enabledConnectorApps(provider)[0]?.connector_app_id || '';
}

function defaultClaims(provider?: DelegatedToKdcubeProvider, connectorAppId?: string): string[] {
  const app = connectorAppId ? provider?.connector_apps?.[connectorAppId] : undefined;
  const ceiling = app?.allowed_claims || [];
  return ceiling.length ? ceiling : Object.keys(provider?.claims || {});
}

function oauthEnabled(provider?: DelegatedToKdcubeProvider, connectorAppId?: string): boolean {
  const app = connectorAppId ? provider?.connector_apps?.[connectorAppId] : undefined;
  // github.app is OAuth too: a GitHub App authorizes users by the web flow.
  const adapter = provider?.adapter || '';
  return Boolean((adapter.includes('oauth') || adapter === 'github.app') && app?.client_id);
}

// One-line help lives behind a small info mark next to a label, so a form
// stays bare; the mark reveals its line on hover or keyboard focus.
function Info({ tip }: { tip: string }) {
  return <span className="info" tabIndex={0} role="img" aria-label={tip} data-tip={tip}>i</span>;
}

export function DelegatedToKdcubePanel({ openParams }: { openParams?: Record<string, string> } = {}) {
  const dispatch = useAppDispatch();
  const { enabled, providers, accounts, busy, accessLeft } = useAppSelector((s) => s.delegatedToKdcube);
  const { connectable, visible } = useMemo(() => {
    const lists = connectionProviders(providers, accounts);
    const byLabel = (a: DelegatedToKdcubeProvider, b: DelegatedToKdcubeProvider) =>
      providerLabel(a).localeCompare(providerLabel(b));
    return { connectable: lists.connectable.sort(byLabel), visible: lists.visible.sort(byLabel) };
  }, [providers, accounts]);
  const [deepLink] = useState<ConsentDeepLink>(() => consentDeepLink(openParams));
  const [providerId, setProviderId] = useState(deepLink.providerId);
  const selectedProviderId = providers[providerId]?.dedicated_connection ? firstProviderId(connectable)
    : providerId || firstProviderId(connectable);
  const selectedProvider = providers[selectedProviderId];
  const [connectorAppId, setConnectorAppId] = useState(deepLink.providerId ? deepLink.connectorAppId : '');
  const claimIds = Object.keys(selectedProvider?.claims || {});
  const [claims, setClaims] = useState<string[]>(deepLink.providerId ? deepLink.claims : []);
  // The ticked claims drive connector narrowing; an explicitly named connector
  // (deep link or the user's own pick) keeps absolute precedence, otherwise the
  // form resolves to a connector that can carry them (auto-selecting the single
  // capable one) and falls back to the first enabled connector.
  const enabledConnectors = useMemo(() => enabledConnectorApps(selectedProvider), [selectedProvider]);
  const selectedConnectorAppId = connectorAppIsEnabled(selectedProvider, connectorAppId)
    ? connectorAppId
    : resolveConnectorAppId(selectedProvider, claims);
  const suggestedClaims = defaultClaims(selectedProvider, selectedConnectorAppId);
  // Deep-links and prefills may carry claims of another provider; only
  // claims this provider declares may reach the OAuth start. If nothing
  // survives the filter, fall back to the provider's suggested claims.
  const rawSelectedClaims = claims.length ? claims : suggestedClaims;
  const providerScopedClaims = claimIds.length
    ? rawSelectedClaims.filter((claimId) => claimIds.includes(claimId))
    : rawSelectedClaims;
  const selectedClaims = providerScopedClaims.length ? providerScopedClaims : suggestedClaims;
  const [email, setEmail] = useState('');
  const [displayName, setDisplayName] = useState('');
  const [workspace, setWorkspace] = useState('');
  const [secretKind, setSecretKind] = useState<ConnectCredentialArgs['secretKind']>('app_password');
  const [secretValue, setSecretValue] = useState('');
  const [formNotice, setFormNotice] = useState('');
  // Claims a just-picked connector could not carry: the pick drops them and
  // this names what was dropped.
  const [droppedNotice, setDroppedNotice] = useState('');
  // Account whose access the form is managing; its checked set replaces the
  // account's claims on approval. Empty = connecting a new account.
  const [managedAccountId, setManagedAccountId] = useState('');
  const formRef = useRef<HTMLFormElement | null>(null);
  const canStartOAuth = oauthEnabled(selectedProvider, selectedConnectorAppId) && selectedClaims.length > 0;

  const launchOAuth = async (
    targetProviderId: string,
    targetConnectorAppId: string,
    targetClaims: string[],
    opts?: {accountId?: string; claimsMode?: 'add' | 'replace'},
  ) => {
    console.info('[connect-route] launchOAuth', {
      provider: targetProviderId, connectorApp: targetConnectorAppId,
      claims: targetClaims, accountId: opts?.accountId || '', claimsMode: opts?.claimsMode || '',
    });
    // Opened now, inside the click: Safari blocks a tab opened after the await below.
    const signIn = openPendingAuthorizationWindow();
    const result = await dispatch(startDelegatedToKdcubeOAuth({
      providerId: targetProviderId,
      connectorAppId: targetConnectorAppId,
      claims: targetClaims,
      returnHint: window.location.href,
      accountId: opts?.accountId,
      claimsMode: opts?.claimsMode,
    })).unwrap().catch((err) => {
      console.warn('[connect-route] startOAuth dispatch FAILED', err);
      return undefined;
    });
    if (result?.authorize_url) {
      console.info('[connect-route] launchOAuth -> opening provider tab', result.authorize_url);
      // Arms the return watch in App: the one-shot focus refresh and a
      // bounded re-read until the accounts change (oauthReturn.ts).
      armOAuthReturn();
      if (!signIn.go(result.authorize_url)) console.warn('[connect-route] the browser blocked the provider tab');
    } else {
      signIn.cancel();
      console.warn('[connect-route] launchOAuth got NO authorize_url — nothing opened', {
        provider: targetProviderId, connectorApp: targetConnectorAppId, result,
      });
    }
  };

  // Re-run provider approval for an existing account: same connector app,
  // same claims. OAuth accounts go straight to the provider; credential
  // accounts get the form prefilled so the user pastes a fresh secret.
  const reconnect = (account: DelegatedToKdcubeAccount) => {
    const provider = providers[account.provider_id];
    const appId = accountConnectorAppId(provider, account, account.claims || []);
    const accountClaims = account.claims?.length ? account.claims : defaultClaims(provider, appId);
    if (oauthEnabled(provider, appId)) {
      void launchOAuth(account.provider_id, appId, accountClaims, {
        accountId: account.account_id,
        claimsMode: 'replace',
      });
      return;
    }
    prefillForAccount(account, accountClaims, 'Enter a fresh credential to reconnect this account.');
  };

  // Manage access: prefill the form with the account's current claims
  // checked. The checked set is authoritative on re-approval — ticking adds
  // access, unticking removes it.
  const manageAccess = (account: DelegatedToKdcubeAccount) => {
    const provider = providers[account.provider_id];
    const merged = Array.from(new Set([
      ...(account.claims || []),
      ...(deepLink.accountId === account.account_id ? deepLink.claims : []),
    ]));
    const targetClaims = merged.length ? merged : defaultClaims(provider, accountConnectorAppId(provider, account, merged));
    const appId = accountConnectorAppId(provider, account, targetClaims);
    const needsCredential = !oauthEnabled(provider, appId);
    prefillForAccount(
      account,
      targetClaims,
      needsCredential
        ? 'Enter a fresh credential with exactly the checked access: tick to add, untick to remove, then reconnect.'
        : 'This account keeps exactly the checked access: tick to add, untick to remove, then re-approve.',
    );
  };

  const prefillForAccount = (
    account: DelegatedToKdcubeAccount,
    targetClaims: string[],
    notice: string,
  ) => {
    // The pane is summoned by managedAccountId; log the inputs so a "nothing
    // happened" click is diagnosable from the console, not by inspecting DOM.
    const provider = providers[account.provider_id];
    const appId = accountConnectorAppId(provider, account, targetClaims);
    console.info('[connect-route] prefillForAccount -> summoning connect pane', {
      accountId: account.account_id,
      provider: account.provider_id,
      storedConnectorApp: account.connector_app_id || '(none)',
      resolvedConnectorApp: appId || '(none)',
      oauthEnabled: oauthEnabled(provider, appId),
      claims: targetClaims,
    });
    setProviderId(account.provider_id);
    setConnectorAppId(appId);
    setManagedAccountId(account.account_id);
    setClaims(targetClaims);
    setEmail(account.email || '');
    setDisplayName(account.display_name || '');
    setWorkspace(account.workspace || '');
    setFormNotice(notice);
    setDroppedNotice('');
    // NOT scrolled here: the connect pane mounts on demand, so the form does
    // not exist yet at this point. The effect below scrolls once it renders.
  };

  // Managing/reconnecting an account summons the connect pane; bring it into
  // view AFTER it has mounted, otherwise the click appears to do nothing.
  useEffect(() => {
    if (!managedAccountId) return undefined;
    const frame = window.requestAnimationFrame(() => {
      formRef.current?.scrollIntoView({ behavior: 'smooth', block: 'start' });
    });
    return () => window.cancelAnimationFrame(frame);
  }, [managedAccountId]);

  // ── consent-plan (deep-link) wiring ────────────────────────────────────
  const [planDismissed, setPlanDismissed] = useState(false);
  // The connect form is folded behind its call to action (see connectPane).
  const [connectOpen, setConnectOpen] = useState(false);
  const requestedProvider = providers[deepLink.providerId];
  const planProvider = requestedProvider?.dedicated_connection ? undefined : requestedProvider;
  useEffect(() => {
    console.info('[connect-route] delegated-to-kdcube panel mount', {
      deepLink,
      planProviderResolved: Boolean(planProvider),
      knownProviders: Object.keys(providers || {}),
      location: window.location.search,
    });
    // Mount-time snapshot only — the summon remounts the panel by key.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  const planRequestedClaims = useMemo(() => {
    if (!planProvider) return [] as string[];
    const declared = Object.keys(planProvider.claims || {});
    const requested = deepLink.claims.filter((claimId) => declared.includes(claimId));
    return requested.length ? requested : defaultClaims(planProvider, deepLink.connectorAppId || firstConnectorAppId(planProvider));
  }, [planProvider, deepLink]);
  const planAccount = useMemo(() => {
    if (!planProvider) return undefined;
    const candidates = accounts.filter((account) =>
      account.provider_id === deepLink.providerId
      && (!deepLink.connectorAppId || accountConnectorAppId(planProvider, account, planRequestedClaims) === deepLink.connectorAppId));
    if (deepLink.accountId) {
      const exact = candidates.find((account) => account.account_id === deepLink.accountId);
      if (exact) return exact;
    }
    // Prefer the account that already approved most of what was requested.
    return [...candidates].sort((a, b) => {
      const approvedIn = (account: DelegatedToKdcubeAccount) =>
        planRequestedClaims.filter((claimId) => (account.claims || []).includes(claimId)).length;
      return approvedIn(b) - approvedIn(a);
    })[0];
  }, [planProvider, accounts, deepLink, planRequestedClaims]);

  // The plan hands over the claims to submit: the account's held claims plus
  // whatever the user kept ticked in step 3 (they may untick any requested
  // claim before connecting).
  const runPlanAction = (action: ConsentPlanAction, planClaims: string[]) => {
    if (!planProvider) {
      console.warn('[connect-route] runPlanAction with NO planProvider — button did nothing', { action });
      return;
    }
    const targetClaims = planClaims.length ? planClaims : planRequestedClaims;
    // An explicit deep-link connector wins; otherwise pick one able to carry
    // the plan's claims (a mis-matched first connector must not swallow them).
    const appId = deepLink.connectorAppId || resolveConnectorAppId(planProvider, targetClaims);
    console.info('[connect-route] runPlanAction', {
      action, provider: planProvider.provider_id, appId,
      oauthEnabled: oauthEnabled(planProvider, appId), targetClaims,
      hasPlanAccount: Boolean(planAccount),
    });
    if (action === 'connect') {
      if (oauthEnabled(planProvider, appId)) {
        void launchOAuth(planProvider.provider_id, appId, targetClaims);
        return;
      }
      console.info('[connect-route] runPlanAction connect: OAuth NOT enabled -> prefill credential form (no direct connect)');
      setProviderId(planProvider.provider_id);
      setConnectorAppId(appId);
      setManagedAccountId('');
      setClaims(targetClaims);
      setFormNotice(`Enter the ${providerLabel(planProvider)} account details and its credential below.`);
      formRef.current?.scrollIntoView({ behavior: 'smooth', block: 'start' });
      return;
    }
    if (!planAccount) return;
    const accountAppId = accountConnectorAppId(planProvider, planAccount, targetClaims) || appId;
    if (oauthEnabled(planProvider, accountAppId)) {
      // A consent-plan approval ADDS to the account's held access; the
      // server unions the claims so nothing already approved is dropped.
      void launchOAuth(planProvider.provider_id, accountAppId, targetClaims, {
        accountId: planAccount.account_id,
        claimsMode: action === 'reconnect' ? 'replace' : 'add',
      });
      return;
    }
    prefillForAccount(
      planAccount,
      targetClaims,
      action === 'reconnect'
        ? 'Enter a fresh credential to reconnect this account.'
        : 'Check the additional access this account should approve, then reconnect it.',
    );
  };

  const toggleClaim = (claimId: string) => {
    setClaims((current) => {
      const base = current.length ? current : suggestedClaims;
      return base.includes(claimId)
        ? base.filter((item) => item !== claimId)
        : [...base, claimId];
    });
  };

  const changeProvider = (nextProviderId: string) => {
    setProviderId(nextProviderId);
    setConnectorAppId('');
    setClaims([]);
    setFormNotice('');
    setDroppedNotice('');
    setManagedAccountId('');
  };

  // Picking a connector keeps the ticked claims it can carry and drops the
  // rest, naming what was dropped. Managing an account is left behind: a
  // different connector means a fresh connect, not a re-approval of that
  // account (reconnect always keeps the account's own connector).
  const changeConnectorApp = (nextConnectorAppId: string) => {
    const nextApp = selectedProvider?.connector_apps?.[nextConnectorAppId];
    const dropped = nextApp ? connectorBlockedClaims(nextApp, claims) : [];
    if (dropped.length) {
      setClaims(claims.filter((claimId) => !dropped.includes(claimId)));
      setDroppedNotice(
        `${connectorAppLabel(nextApp, nextConnectorAppId)} cannot carry: ${dropped.join(', ')} — dropped from the selection.`,
      );
    } else {
      setDroppedNotice('');
    }
    setConnectorAppId(nextConnectorAppId);
    setFormNotice('');
    setManagedAccountId('');
  };

  // Closing the summoned form forgets everything typed into it, including a
  // managed account it was editing, so reopening starts clean.
  const closeConnectForm = () => {
    setConnectOpen(false);
    setEmail('');
    setDisplayName('');
    setWorkspace('');
    setSecretValue('');
    setClaims([]);
    setManagedAccountId('');
    setFormNotice('');
    setDroppedNotice('');
  };

  const submit = async () => {
    if (
      !selectedProviderId
      || !selectedConnectorAppId
      || selectedClaims.length === 0
      || !secretValue
    ) return;
    await dispatch(connectDelegatedToKdcubeCredential({
      providerId: selectedProviderId,
      connectorAppId: selectedConnectorAppId,
      ...(managedAccountId ? { accountId: managedAccountId, claimsMode: 'replace' as const } : {}),
      // The account email is the user-facing identity of a pasted-in
      // credential; a separate provider subject is an OAuth-callback concern.
      externalSubject: email,
      email,
      displayName,
      workspace,
      claims: selectedClaims,
      secretKind,
      secretValue,
    })).unwrap().catch(() => undefined);
    setEmail('');
    setDisplayName('');
    setWorkspace('');
    setSecretValue('');
    setManagedAccountId('');
    setClaims([]);
    void dispatch(loadDelegatedToKdcube());
  };

  const startOAuth = async () => {
    console.info('[connect-route] startOAuth (connect-pane button)', {
      selectedProviderId, selectedConnectorAppId, canStartOAuth,
      selectedClaims, managedAccountId,
    });
    if (!selectedProviderId || !selectedConnectorAppId || !canStartOAuth) {
      console.warn('[connect-route] startOAuth guard blocked — nothing launched', {
        selectedProviderId, selectedConnectorAppId, canStartOAuth,
      });
      return;
    }
    await launchOAuth(
      selectedProviderId,
      selectedConnectorAppId,
      selectedClaims,
      managedAccountId ? {accountId: managedAccountId, claimsMode: 'replace'} : undefined,
    );
  };

  const disconnect = (accountId: string) => {
    void dispatch(disconnectDelegatedToKdcube({ accountId })).then(() => dispatch(loadDelegatedToKdcube()));
  };

  if (!enabled) {
    return (
      <section className="card">
        <div className="card-head">
          <h2>Accounts</h2>
        </div>
        <p className="muted">No external account delegation providers are enabled in this environment.</p>
      </section>
    );
  }

  const managedAccount = managedAccountId
    ? accounts.find((account) => account.account_id === managedAccountId)
    : undefined;
  // The connect pane also opens for an existing account (the user came here to edit).
  const connectPaneOpen = connectable.length > 0 && (connectOpen || Boolean(managedAccount));
  const existingPane = (
    <section className="card">
      {accessLeft ? (
        <div className="notice warning" role="alert">
          {accessLeft.message} <a href={accessLeft.url} target="_blank" rel="noopener noreferrer">Open the settings</a>
        </div>
      ) : null}
      <div className="card-head card-head--row">
        <span className="whose-list">
          <span className="whose-list-label">{accounts.length} account{accounts.length === 1 ? '' : 's'} on {visible.length} provider{visible.length === 1 ? '' : 's'}</span>
          <InfoMark text="Connecting an account is step one. Each agent or app still needs its own grant, per account, for what it may do with it, under Access cards." />
        </span>
        {!connectPaneOpen && connectable.length > 0 ? (
          <button className="btn" type="button" onClick={() => setConnectOpen(true)}>
            Connect a new account
          </button>
        ) : null}
      </div>

      {planProvider && !planDismissed ? (
        <ConsentPlan
          request={{
            provider: planProvider,
            connectorAppId: deepLink.connectorAppId,
            providerLabel: providerLabel(planProvider),
            requestedClaims: planRequestedClaims,
            account: planAccount,
          }}
          claimLabel={(claimId) => claimLabel(planProvider.claims?.[claimId], claimId)}
          busy={busy}
          onAction={runPlanAction}
          onDismiss={() => setPlanDismissed(true)}
          agentHandoff={deepLink.agentClientId ? {
            clientId: deepLink.agentClientId,
            resource: deepLink.agentResource,
            accountId: planAccount?.account_id || deepLink.accountId,
            claim: planRequestedClaims[0] || '',
            claims: deepLink.agentClaims,
          } : undefined}
        />
      ) : null}

      <div className="integration-provider-list">
        {visible.map((provider) => {
          const providerAccounts = accounts.filter((account) => account.provider_id === provider.provider_id);
          const caps = Object.entries(provider.claims || {});
          return (
            <div className="integration-provider" key={provider.provider_id}>
              <div className="integration-provider-head">
                <div className="account-title">
                  {providerLabel(provider)}
                  {caps.length ? (
                    <InfoMark text={`Access this provider can delegate: ${caps.map(([claimId, claim]) => claimLabel(claim, claimId)).join(', ')}.`} />
                  ) : null}
                  <span className="account-sub">
                    {providerAccounts.length} account{providerAccounts.length === 1 ? '' : 's'}
                  </span>
                </div>
              </div>
              {providerAccounts.length ? (
                <ul className="accounts">
                  {providerAccounts.map((account) => {
                    const status = accountStatus(account);
                    const needsReconnect = status.tone === 'error';
                    return (
                      <AccountRow
                        key={account.account_id}
                        title={accountTitle(account)}
                        subtitle={accountSubtitle(account, provider)}
                        grantedChips={accountGrantedChips(account, provider)}
                        statusLabel={status.label}
                        statusTone={status.tone}
                        detail={provider.dedicated_connection ? undefined : status.detail}
                        lastError={!provider.dedicated_connection && needsReconnect ? accountLastError(account) : ''}
                        highlighted={deepLink.accountId === account.account_id}
                        busy={busy}
                        actions={!provider.dedicated_connection && (
                          <>
                            <button
                              className={needsReconnect ? 'btn' : 'btn btn-ghost'}
                              type="button"
                              disabled={busy}
                              onClick={() => reconnect(account)}
                            >
                              Reconnect
                            </button>
                            <button
                              className="btn btn-ghost"
                              type="button"
                              disabled={busy}
                              onClick={() => manageAccess(account)}
                            >
                              Manage access
                            </button>
                          </>
                        )}
                        onDisconnect={() => disconnect(account.account_id)}
                      />
                    );
                  })}
                </ul>
              ) : (
                <p className="muted integration-provider-empty">No account connected yet.</p>
              )}
            </div>
          );
        })}
      </div>
    </section>
  );


  const connectPane = (
    <section className="card">
      <form
        ref={formRef}
        className="form form-flush"
        onSubmit={(event) => {
          event.preventDefault();
          if (!busy) void submit();
        }}
      >
        {managedAccount ? (
          <p className="muted" style={{ margin: 0 }}>
            Managing <strong>{accountTitle(managedAccount)}</strong> — the checked
            access is what this account keeps after re-approval.{' '}
            <button
              type="button"
              className="btn btn-ghost"
              disabled={busy}
              onClick={() => {
                setManagedAccountId('');
                setClaims([]);
                setFormNotice('');
                setDroppedNotice('');
              }}
            >
              Connect a different account instead
            </button>
          </p>
        ) : (
          <p className="muted" style={{ margin: 0 }}>
            Pick the provider, choose what KDCube may do with the account, then
            approve. The result appears in Connected accounts.
          </p>
        )}
        {formNotice ? <p className="notice success">{formNotice}</p> : null}
        {droppedNotice ? <p className="notice warning">{droppedNotice}</p> : null}
        <div className="inline-fields">
          <select className="input" value={selectedProviderId} onChange={(event) => changeProvider(event.target.value)}>
            {connectable.map((provider) => (
              <option key={provider.provider_id} value={provider.provider_id}>
                {providerLabel(provider)}
              </option>
            ))}
          </select>
        </div>

        {enabledConnectors.length > 1 ? (
          // The provider carries several connector apps; each row names what
          // that connector can carry. A row that cannot carry the ticked
          // claims stays pickable — picking it drops those claims (named in
          // the warning above). With one connector the choice does not exist
          // and nothing renders.
          <div className="connector-pick" role="radiogroup" aria-label="Connect through">
            {enabledConnectors.map((app) => {
              const checked = app.connector_app_id === selectedConnectorAppId;
              const blocked = connectorBlockedClaims(app, claims);
              const optionClass = [
                'connector-option',
                checked ? 'connector-option-checked' : '',
                blocked.length ? 'connector-option-blocked' : '',
              ].filter(Boolean).join(' ');
              return (
                <label key={app.connector_app_id} className={optionClass}>
                  <input
                    type="radio"
                    name="connector-app"
                    checked={checked}
                    onChange={() => changeConnectorApp(app.connector_app_id)}
                    disabled={busy}
                  />
                  <span className="connector-option-body">
                    <span className="connector-option-title">{connectorAppLabel(app, app.connector_app_id)}</span>
                    {app.description ? (
                      <span className="connector-option-sub connector-option-description">{app.description}</span>
                    ) : null}
                    <span className="connector-option-sub">
                      {app.allowed_claims?.length
                        ? app.allowed_claims.map((claimId) => claimLabel(selectedProvider?.claims?.[claimId], claimId)).join(' · ')
                        : 'all provider permissions'}
                    </span>
                    {blocked.length ? (
                      <span className="connector-option-sub connector-option-reason">
                        cannot carry: {blocked.join(', ')}
                      </span>
                    ) : null}
                  </span>
                </label>
              );
            })}
          </div>
        ) : null}

        {claimIds.length ? (
          <div className="scope-list">
            {claimIds.map((claimId) => (
              <label className="scope-item" key={claimId}>
                <input
                  type="checkbox"
                  checked={selectedClaims.includes(claimId)}
                  onChange={() => toggleClaim(claimId)}
                  disabled={busy}
                />
                <span>{claimLabel(selectedProvider?.claims?.[claimId], claimId)}</span>
              </label>
            ))}
          </div>
        ) : null}

        {canStartOAuth ? (
          <>
            <p className="small">
              Opens {providerLabel(selectedProvider)}'s approval page in a new tab. The account
              details come back from the provider and the result appears in Connected accounts.
            </p>
            <div className="form-actions form-actions--sticky">
              <button className="btn" type="button" disabled={busy} onClick={() => void startOAuth()}>
                {managedAccount
                  ? `Re-approve with ${providerLabel(selectedProvider)}`
                  : `Connect with ${providerLabel(selectedProvider)}`}
              </button>
              <button className="btn btn-ghost" type="button" disabled={busy} onClick={closeConnectForm}>
                Cancel
              </button>
            </div>
          </>
        ) : (
          <>
            <div className="field-grid">
              <label className="field">
                <span className="field-label">
                  Account email
                  <Info tip="The login of the account you are connecting. It names the account in KDCube." />
                </span>
                <input className="input" value={email} onChange={(event) => setEmail(event.target.value)} placeholder="name@example.com" autoComplete="username" />
              </label>
              <label className="field">
                <span className="field-label">
                  Label <span className="muted">(optional)</span>
                  <Info tip="A friendlier name for this account wherever KDCube lists it." />
                </span>
                <input className="input" value={displayName} onChange={(event) => setDisplayName(event.target.value)} placeholder="for example: Work mail" />
              </label>
              <label className="field">
                <span className="field-label">
                  Mailbox or workspace <span className="muted">(optional)</span>
                  <Info tip="Only when the credential reaches several mailboxes or workspaces and you want one of them. Empty means the default." />
                </span>
                <input className="input" value={workspace} onChange={(event) => setWorkspace(event.target.value)} />
              </label>
              <label className="field">
                <span className="field-label">
                  Credential type
                  <Info tip="What the provider issued. An app password is created in the account's security settings, separate from the account's own password." />
                </span>
                <select className="input" value={secretKind} onChange={(event) => setSecretKind(event.target.value as ConnectCredentialArgs['secretKind'])}>
                  <option value="app_password">App password</option>
                  <option value="access_token">Access token</option>
                  <option value="api_key">API key</option>
                  <option value="secret">Other secret</option>
                </select>
              </label>
              <label className="field field--wide">
                <span className="field-label">
                  Credential
                  <Info tip={`Paste it once. KDCube keeps it on the trusted side, uses it only for the access ticked above, and never shows it again.`} />
                </span>
                <input
                  className="input"
                  type="password"
                  value={secretValue}
                  onChange={(event) => setSecretValue(event.target.value)}
                  autoComplete="new-password"
                />
              </label>
            </div>
            <div className="form-actions form-actions--sticky">
              <button className="btn" type="submit" disabled={busy || !selectedProviderId || !selectedConnectorAppId || !secretValue || selectedClaims.length === 0}>
                {managedAccount ? 'Reconnect' : 'Connect'}
              </button>
              <button className="btn btn-ghost" type="button" disabled={busy} onClick={closeConnectForm}>
                Cancel
              </button>
            </div>
          </>
        )}
      </form>
    </section>
  );

  // The connect form is summoned from the tab's action row; managing an
  // existing account opens it directly (the user came here to edit).
  return (
    <>
      <PaneGroup
        panes={[
          // The summoned connect/manage surface leads while it is open.
          ...(connectPaneOpen ? [{
            id: 'connect',
            title: managedAccount ? 'Manage account access' : 'Connect a new account',
            content: connectPane,
            lead: true,
            onClose: closeConnectForm,
          }] : []),
          { id: 'accounts', title: 'Connected accounts', content: existingPane },
        ]}
      />
    </>
  );
}
