import { useCallback, useEffect, useRef, useState } from 'react';
import type { UnknownAction } from '@reduxjs/toolkit';
import { LOST_READ, nextProbeDelay } from './api/lostRead';
import { probeOperationReachable } from './api/client';
import { settings } from './api/settings';
import { signedInAccount, switchPlatformAccount, type SignedInAccount } from './api/platformAuth';
import { useAppDispatch, useAppSelector } from './app/hooks';
import { pendingStartupLoads, startupWaitLine } from './app/startupWait';
import { useElapsedSeconds } from './app/useElapsedSeconds';
import { AppShell, type ConnectionsTab } from './components/AppShell';
import { AuthenticatorsPanel } from './features/authenticators/AuthenticatorsPanel';
import { ControlCardsPanel } from './features/controlCards/ControlCardsPanel';
import { clearAuthenticatorsError, loadAuthenticators } from './features/authenticators/authenticatorsSlice';
import { AccessMapPanel } from './features/accessMap/AccessMapPanel';
import { DelegatedAccessPanel } from './features/delegatedAccess/DelegatedAccessPanel';
import { oauthConsentId } from './features/delegatedAccess/oauthConsent';
import { clearDelegatedAccessError, loadDelegatedAccess } from './features/delegatedAccess/delegatedAccessSlice';
import { ConnectionEdgesPanel } from './features/identity/ConnectionEdgesPanel';
import { clearIdentityError, loadConnectionEdges } from './features/identity/identitySlice';
import { TelegramClaimPage } from './features/identity/TelegramClaimPage';
import { ActionConfirmationPage, confirmationIdFromLocation } from './features/confirm/ActionConfirmationPage';
import { ProjectAccountsPage } from './features/projectAccounts/ProjectAccountsPage';
import { ProjectServersPage } from './features/projectServers/ProjectServersPage';
import { questionFromLocation } from './features/projectAccounts/projectAccountWords';
import { AgentLaunchConsentPage } from './features/delegatedAccess/AgentLaunchConsentPage';
import { TelegramMiniAppLinkPanel } from './features/identity/TelegramMiniAppLinkPanel';
import { DelegatedToKdcubePanel } from './features/delegatedToKdcube/DelegatedToKdcubePanel';
import { clearDelegatedToKdcubeError, loadDelegatedToKdcube } from './features/delegatedToKdcube/delegatedToKdcubeSlice';
import {
  OAUTH_ARMED_EVENT,
  OAUTH_PENDING_KEY,
  RETURN_POLL_MS,
  RETURN_POLL_TRIES,
  accountsSignature,
} from './features/delegatedToKdcube/oauthReturn';
import { ProviderConnectionsPanel, type ProviderSummon } from './features/providerConnections/ProviderConnectionsPanel';
import { clearProviderConnectionsError, loadProviderConnections } from './features/providerConnections/providerConnectionsSlice';
import { RemoteMcpPanel } from './features/remoteMcp/RemoteMcpPanel';
import { FOCUS_PARAM_KEYS } from './features/delegatedAccess/accessCardFocus';
import { isProjectRef, projectNameFor, rememberProjectNames } from './features/delegatedAccess/projectNames';
import { clearRemoteMcpError, loadRemoteMcpConnectors } from './features/remoteMcp/remoteMcpSlice';
import {
  ackConnectionsHubOpen,
  announceConnectionsHubReady,
  parseConnectionsHubOpen,
  splitListParam,
} from './api/surfaceCommand';

function claimChallengeFromLocation(): string {
  const params = new URLSearchParams(window.location.search);
  return params.get('claim_challenge') || params.get('claimChallenge') || '';
}

function widgetModeFromLocation(): string {
  const params = new URLSearchParams(window.location.search);
  return (params.get('mode') || params.get('surface') || '').toLowerCase();
}

type TelegramConnectStatus = 'idle' | 'connecting' | 'connected' | 'failed';

// One tab-token normalizer for both entry paths: the URL (?tab=…/#…) and the
// scene's `connections.hub.open` surface command.
function tabFromValue(raw: string): ConnectionsTab | null {
  const value = String(raw || '').trim().toLowerCase();
  if (value === 'authenticators') return value;
  if (value === 'controlcards' || value === 'control-cards' || value === 'control_cards') return 'controlCards';
  // Linked identities live on the accounts tab now; old links still land.
  if (value === 'identity' || value === 'links') return 'delegatedToKdcube';
  if (value === 'accessmap' || value === 'access-map' || value === 'access_map') return 'accessMap';
  if (
    value === 'accounts'
    || value === 'delegatedintegrations'
    || value === 'delegated-integrations'
    || value === 'delegated_integrations'
    || value === 'delegatedtokdcube'
    || value === 'delegated-to-kdcube'
    || value === 'delegated_to_kdcube'
  ) return 'delegatedToKdcube';
  if (
    value === 'providerconnections'
    || value === 'provider-connections'
    || value === 'provider_connections'
    || value === 'providers'
  ) return 'providerConnections';
  if (value === 'remotemcp' || value === 'remote-mcp' || value === 'remote_mcp' || value === 'externalmcp' || value === 'external-mcp') return 'remoteMcp';
  if (value === 'delegatedaccess' || value === 'delegated-access' || value === 'delegated_access') return 'delegatedAccess';
  if (value === 'delegatedbykdcube' || value === 'delegated-by-kdcube' || value === 'delegated_by_kdcube') return 'delegatedAccess';
  return null;
}

function tabFromLocation(): ConnectionsTab {
  const params = new URLSearchParams(window.location.search);
  const value = params.get('tab') || window.location.hash.replace(/^#/, '') || '';
  return tabFromValue(value) ?? 'delegatedToKdcube';
}

// W1150 part 2: a direct link (a standalone board's new tab) carries the project names in its fragment, never its
// query (titles can be private: the address bar, history and logs never see them). Read once, then cleared.
function rememberProjectNamesFromLocation(): void {
  try {
    const fragment = new URLSearchParams(window.location.hash.replace(/^#/, ''));
    const names = fragment.get('project_names');
    if (!names) return;
    rememberProjectNames(names);
    fragment.delete('project_names');
    const url = new URL(window.location.href);
    url.hash = fragment.toString();
    window.history.replaceState(window.history.state, '', url.toString());
  } catch {
    // An unreadable address or a frame without history changes nothing: cards keep their plain titles.
  }
}

export default function App() {
  const dispatch = useAppDispatch();
  useState(rememberProjectNamesFromLocation);
  const [claimChallengeId] = useState(claimChallengeFromLocation);
  // W1874: ?confirm=<id> is one action a service asks the signed-in person to confirm; the page shows it alone.
  const [confirmationId] = useState(confirmationIdFromLocation);
  // One question of a project's services page: may the team use these accounts of mine? The page shows it alone.
  const [accountsQuestion] = useState(() => questionFromLocation());
  const [serversQuestion] = useState(() => questionFromLocation(window.location.search, 'project_servers_question'));
  const [launchConsentProject, setLaunchConsentProject] = useState(
    () => new URLSearchParams(window.location.search).get('agent_launch_project') || '',
  );
  const [widgetMode] = useState(widgetModeFromLocation);
  const telegramMiniAppMode = widgetMode === 'telegram-miniapp' || widgetMode === 'telegram_miniapp';
  // W1181: a page that shows the device link in its own frame (Project Board's Add a machine dialog) asks, through
  // /oauth/device's surface=card, for the consent card alone: no header, account or tabs around the card being approved.
  const [consentCardOnly] = useState(() => widgetMode === 'card' && Boolean(oauthConsentId()));
  const [runtimeReady, setRuntimeReady] = useState(false);
  const [activeTab, setActiveTab] = useState<ConnectionsTab>(tabFromLocation);
  const [hubSummon, setHubSummon] = useState<ProviderSummon | null>(null);
  // A fresh nonce remounts the delegated panel so it re-reads the URL deep
  // link a summon just wrote (0 = stable initial mount).
  const [delegatedSummonNonce, setDelegatedSummonNonce] = useState(0);
  // Same remount trick for the delegated-access panel (Access cards):
  // the `connections.hub.open` command carries its pending grant request as
  // PROPS (the URL write is deep-link parity only — an embedded frame may not
  // allow history mutation, and the pane must not depend on it).
  const [delegatedAccessSummonNonce, setDelegatedAccessSummonNonce] = useState(0);
  const [delegatedAccessOpenParams, setDelegatedAccessOpenParams] =
    useState<Record<string, string> | null>(null);
  // W1150: the summon listener reads the current request without re-subscribing on every change.
  const delegatedAccessOpenParamsRef = useRef(delegatedAccessOpenParams);
  delegatedAccessOpenParamsRef.current = delegatedAccessOpenParams;
  const [delegatedAccessSummonState, setDelegatedAccessSummonState] =
    useState<'ready' | 'loading' | 'failed'>('ready');
  const delegatedAccessSummonSerial = useRef(0);
  // Same props-carry-the-request pattern for the connect panel — so an embedded
  // host (where URL mutation is unavailable) still delivers the deep-link and the
  // guided consent plan renders on the FIRST summon (no second click).
  const [delegatedToKdcubeOpenParams, setDelegatedToKdcubeOpenParams] =
    useState<Record<string, string> | null>(null);
  const [telegramConnectStatus] = useState<TelegramConnectStatus>('idle');
  const authenticatorsLoading = useAppSelector((s) => s.authenticators.loading);
  const authenticatorsAllowed = useAppSelector((s) => s.authenticators.allowed);
  const delegatedAccessLoading = useAppSelector((s) => s.delegatedAccess.loading);
  const identityLoading = useAppSelector((s) => s.identity.loading);
  const delegatedToKdcubeLoading = useAppSelector((s) => s.delegatedToKdcube.loading);
  const providerConnectionsLoading = useAppSelector((s) => s.providerConnections.loading);
  const remoteMcpLoading = useAppSelector((s) => s.remoteMcp.loading);
  const authenticatorsError = useAppSelector((s) => s.authenticators.error);
  const delegatedAccessError = useAppSelector((s) => s.delegatedAccess.error);
  const identityError = useAppSelector((s) => s.identity.error);
  const delegatedToKdcubeError = useAppSelector((s) => s.delegatedToKdcube.error);
  const providerConnectionsError = useAppSelector((s) => s.providerConnections.error);
  const remoteMcpError = useAppSelector((s) => s.remoteMcp.error);
  const platformUserId = useAppSelector((s) => s.identity.platformUserId || s.delegatedAccess.platformUserId);
  // W304 finding 26: who this page acts for, by name, before anything is approved.
  const [account, setAccount] = useState<SignedInAccount | null>(null);
  useEffect(() => {
    if (!runtimeReady || telegramMiniAppMode || claimChallengeId) return;
    let live = true;
    void signedInAccount().then((found) => { if (live) setAccount(found); });
    return () => { live = false; };
  }, [runtimeReady, telegramMiniAppMode, claimChallengeId, platformUserId]);
  // A profile of another user than the one the hub answers for is never shown as "signed in as".
  const signedInAs = account && (!account.userId || !platformUserId || account.userId === platformUserId) ? account.label : '';
  const switchAccount = useCallback(() => { void switchPlatformAccount(window.location.href); }, []);

  useEffect(() => {
    void settings.setupParentListener().then(async () => {
      setRuntimeReady(true);
      if (telegramMiniAppMode || claimChallengeId) return;
      void dispatch(loadConnectionEdges());
      void dispatch(loadAuthenticators());
      void dispatch(loadDelegatedAccess());
      void dispatch(loadDelegatedToKdcube());
      void dispatch(loadProviderConnections());
      void dispatch(loadRemoteMcpConnectors());
    });
  }, [claimChallengeId, dispatch, telegramMiniAppMode]);

  const [refreshing, setRefreshing] = useState(false);
  const loading = identityLoading || authenticatorsLoading || delegatedAccessLoading || delegatedToKdcubeLoading || providerConnectionsLoading || remoteMcpLoading;
  const pendingLoads = pendingStartupLoads({
    identity: identityLoading,
    authenticators: authenticatorsLoading,
    delegatedAccess: delegatedAccessLoading,
    delegatedToKdcube: delegatedToKdcubeLoading,
    providerConnections: providerConnectionsLoading,
    remoteMcp: remoteMcpLoading,
  });
  const loadingSeconds = useElapsedSeconds(loading);
  // W3046: the page gives way to "Loading…" only at its start. A list read again later fills in where it stands, so
  // nothing the person is writing is taken from them.
  const [started, setStarted] = useState(false);
  useEffect(() => { if (runtimeReady && !loading) setStarted(true); }, [runtimeReady, loading]);
  const errors = [...new Set([identityError, authenticatorsError, delegatedAccessError, delegatedToKdcubeError, providerConnectionsError, remoteMcpError].filter(Boolean) as string[])];

  const dismissErrors = () => {
    dispatch(clearIdentityError());
    dispatch(clearAuthenticatorsError());
    dispatch(clearDelegatedAccessError());
    dispatch(clearDelegatedToKdcubeError());
    dispatch(clearProviderConnectionsError());
    dispatch(clearRemoteMcpError());
  };

  // Re-fetch after finishing OAuth in another tab. Doesn't blank the page.
  const refreshInFlight = useRef(false);
  const refresh = useCallback(async () => {
    if (refreshInFlight.current) return;
    refreshInFlight.current = true;
    setRefreshing(true);
    // W3046: a list that is read again takes back its own line that it could not be read; a refusal stays to be read.
    const again = async (list: 'identity' | 'authenticators' | 'delegatedAccess' | 'delegatedToKdcube' | 'providerConnections' | 'remoteMcp', load: () => { unwrap: () => Promise<unknown> }, clear: () => UnknownAction) => {
      try {
        await load().unwrap();
        dispatch((run, state) => { if (state()[list].error === LOST_READ) run(clear()); });
        return true;
      } catch {
        return false;
      }
    };
    try {
      await Promise.all([
        again('identity', () => dispatch(loadConnectionEdges()), clearIdentityError),
        again('authenticators', () => dispatch(loadAuthenticators()), clearAuthenticatorsError),
        again('delegatedAccess', () => dispatch(loadDelegatedAccess()), clearDelegatedAccessError)
          .then((read) => { if (read) setDelegatedAccessSummonState((current) => (
            current === 'failed' ? 'ready' : current
          )); }),
        again('delegatedToKdcube', () => dispatch(loadDelegatedToKdcube()), clearDelegatedToKdcubeError),
        again('providerConnections', () => dispatch(loadProviderConnections()), clearProviderConnectionsError),
        again('remoteMcp', () => dispatch(loadRemoteMcpConnectors()), clearRemoteMcpError),
      ]);
    } finally {
      refreshInFlight.current = false;
      setRefreshing(false);
    }
  }, [dispatch]);

  // W599: while a list could not be read, send one small request on a growing, jittered pause to learn whether it can
  // be read again — not all six lists on a fixed 30 s clock. The probe reads one of the missing lists itself, so it
  // asks the Hub's own app (which answers 503 while it restarts), never the platform behind it. The pause grows up to
  // 60 s for as long as any list stays missing, whatever the probe said; only a read that worked, or the person coming
  // back, sets it to the base pause. When a read works, readMissing turns false and the cleanup stops the loop.
  const readMissing = errors.includes(LOST_READ);
  // The operations whose own read is missing right now, so the probe asks one that is actually away (a single list that
  // keeps failing, or the whole app). Each carries the same query its own read sends, so the probe is the light read
  // the list uses (delegated_access_list omits the per-operation policies — delegatedAccessSlice.ts). Kept in a ref so
  // the loop reads the current set without re-subscribing.
  const missingOps: { operation: string; query?: Record<string, string> }[] = [];
  if (identityError === LOST_READ) missingOps.push({ operation: 'connection_edges_list' });
  if (authenticatorsError === LOST_READ) missingOps.push({ operation: 'authenticators_list' });
  if (delegatedAccessError === LOST_READ) missingOps.push({ operation: 'delegated_access_list', query: { invocation_policies: 'omit' } });
  if (delegatedToKdcubeError === LOST_READ) missingOps.push({ operation: 'delegated_to_kdcube_catalog' });
  if (providerConnectionsError === LOST_READ) missingOps.push({ operation: 'connections_catalog' });
  if (remoteMcpError === LOST_READ) missingOps.push({ operation: 'remote_mcp_connectors_list' });
  const missingOpsRef = useRef(missingOps);
  missingOpsRef.current = missingOps;
  useEffect(() => {
    if (!readMissing) return undefined;
    let stopped = false;
    let timer: ReturnType<typeof setTimeout> | null = null;
    let attempt = 0;
    // One probe under way and one timer at any moment, however often the person returns to the tab: `schedule` always
    // clears the pending timer before it sets one, and `inFlight` stops a second probe from starting beside the first.
    let inFlight = false;
    const clearTimer = () => { if (timer !== null) { clearTimeout(timer); timer = null; } };
    const schedule = (delay: number) => {
      clearTimer();
      timer = setTimeout(() => { timer = null; void probe(); }, delay);
    };
    async function probe() {
      if (stopped || inFlight) return;
      // Out of view: send nothing, but keep lengthening the pause so a page left in the background is never a cost.
      if (document.visibilityState !== 'visible') { schedule(nextProbeDelay(attempt)); attempt += 1; return; }
      const op = missingOpsRef.current[0];
      inFlight = true;
      let back = false;
      try { back = op ? await probeOperationReachable(op.operation, op.query) : true; }
      finally { inFlight = false; }
      if (stopped) return;
      if (back) {
        // A missing list can be read again: read them all once, and drop back to the base pause so recovery is prompt.
        void refresh();
        attempt = 0;
      }
      // The pause grows whatever the probe said — so a list that keeps failing is asked on a lengthening pause up to
      // 60 s, never every 2 to 4 seconds. It drops back only above (a read that worked) or in `now` (the person came back).
      schedule(nextProbeDelay(attempt));
      attempt += 1;
    }
    const now = () => {
      if (stopped) return;
      attempt = 0;
      schedule(0);
    };
    schedule(nextProbeDelay(attempt));
    attempt += 1;
    window.addEventListener('online', now);
    window.addEventListener('focus', now);
    document.addEventListener('visibilitychange', now);
    return () => {
      stopped = true;
      clearTimer();
      window.removeEventListener('online', now);
      window.removeEventListener('focus', now);
      document.removeEventListener('visibilitychange', now);
    };
  }, [readMissing, refresh]);

  // The OAuth approval happens in another tab. Primary completion signal:
  // the callback page pushes a same-origin BroadcastChannel message the
  // moment it loads (instant, even while this tab is backgrounded).
  // Fallback: a ONE-SHOT focus refresh, armed only while an approval is in
  // flight (sessionStorage flag set when the approval tab is opened) — no
  // standing focus/visibility polling.
  const connectedAccounts = useAppSelector((s) => s.delegatedToKdcube.accounts);
  const accountsRef = useRef(connectedAccounts);
  accountsRef.current = connectedAccounts;

  // While an approval is in flight, re-read the accounts on a bounded clock
  // until they change (oauthReturn.ts): embedded in the board, neither the
  // broadcast nor the focus below may arrive (W371, 2026-09-28).
  useEffect(() => {
    if (telegramMiniAppMode || claimChallengeId || !runtimeReady) return;
    let timer: ReturnType<typeof setInterval> | null = null;
    const stop = () => {
      if (timer) clearInterval(timer);
      timer = null;
    };
    const watch = () => {
      stop();
      const before = accountsSignature(accountsRef.current);
      let tries = 0;
      timer = setInterval(() => {
        tries += 1;
        if (tries > RETURN_POLL_TRIES) {
          stop();
          return;
        }
        void dispatch(loadDelegatedToKdcube()).unwrap().then((result) => {
          if (accountsSignature(result?.accounts) === before) return;
          stop();
          try {
            sessionStorage.removeItem(OAUTH_PENDING_KEY);
          } catch {
            // Nothing to clear.
          }
          void refresh();
        }).catch(() => undefined);
      }, RETURN_POLL_MS);
    };
    window.addEventListener(OAUTH_ARMED_EVENT, watch);
    return () => {
      window.removeEventListener(OAUTH_ARMED_EVENT, watch);
      stop();
    };
  }, [telegramMiniAppMode, claimChallengeId, runtimeReady, refresh, dispatch]);

  useEffect(() => {
    if (telegramMiniAppMode || claimChallengeId || !runtimeReady) return;
    const consumePending = () => {
      if (sessionStorage.getItem('kdc-oauth-pending') !== '1') return false;
      sessionStorage.removeItem('kdc-oauth-pending');
      return true;
    };
    const onReturn = () => {
      if (document.visibilityState === 'visible' && consumePending()) void refresh();
    };
    window.addEventListener('focus', onReturn);
    document.addEventListener('visibilitychange', onReturn);
    let channel: BroadcastChannel | null = null;
    try {
      channel = new BroadcastChannel('kdcube-connection-hub');
      channel.onmessage = (event) => {
        const type = String((event.data as { type?: string } | null)?.type || '');
        if (
          type.startsWith('delegated_to_kdcube.')
          || type.startsWith('provider_connections.')
          || type.startsWith('remote_mcp.')
        ) {
          sessionStorage.removeItem('kdc-oauth-pending');
          void refresh();
        }
      };
    } catch {
      // BroadcastChannel unavailable (very old browser); the armed focus
      // refresh covers it.
    }
    return () => {
      window.removeEventListener('focus', onReturn);
      document.removeEventListener('visibilitychange', onReturn);
      channel?.close();
    };
  }, [telegramMiniAppMode, claimChallengeId, runtimeReady, refresh]);

  // A non-admin can still land on the tab via URL/stale state; send them home.
  useEffect(() => {
    if (!authenticatorsAllowed && (activeTab === 'authenticators' || activeTab === 'accessMap')) {
      setActiveTab('delegatedToKdcube');
    }
  }, [authenticatorsAllowed, activeTab]);

  const changeTab = useCallback((next: ConnectionsTab) => {
    setActiveTab(next);
    try {
      const url = new URL(window.location.href);
      url.searchParams.set('tab', next);
      window.history.replaceState({}, '', url.toString());
    } catch {
      // Embedded/test contexts may not allow history mutation.
    }
  }, []);

  // Scene hosts summon this widget with a `connections.hub.open` surface
  // command: ui_event carries the consent deep link's tab plus its query
  // params verbatim. Apply the same state the URL deep-link path produces, at
  // runtime, and ack the host.
  //
  // Delegated-to-KDCube summons (provider_id / connector_app_id / claims /
  // account_id) land by writing those params into the URL and remounting the
  // panel — its consentDeepLinkFromLocation idiom then seeds the numbered
  // consent plan exactly as a direct link would.
  useEffect(() => {
    if (telegramMiniAppMode || claimChallengeId || !runtimeReady) return;
    const onSurfaceCommand = (event: MessageEvent) => {
      const command = parseConnectionsHubOpen(event.data);
      if (!command) return;
      console.info('[consent-route] hub received', command.tab, JSON.stringify(command.params));
      const params = command.params;
      // W1150 part 2: the board passes the person's own project names, so project access cards read by name.
      rememberProjectNames(params.project_names);
      if (isProjectRef(params.agent_launch_project)) {
        setLaunchConsentProject(params.agent_launch_project);
        ackConnectionsHubOpen(command, 'applied');
        return;
      }
      setLaunchConsentProject('');
      const tab = tabFromValue(command.tab)
        ?? ((params.pending_agent_grant || params.agent_client_id || params.manual_access_id || params.control_card_id || params.access_id || params.oauth_consent)
          ? 'delegatedAccess'
          : (params.provider_id || params.connector_app_id || params.claims)
            ? 'delegatedToKdcube'
            : (params.provider || params.tiers || params.account_id)
              ? 'providerConnections'
              : null);
      if (tab === 'delegatedAccess') {
        // A pending per-agent grant summon (a chat consent card / the picker's
        // Grant): the request rides the URL so the delegated-access panel can
        // offer its one-click grant pane; the nonce remounts it to re-read.
        try {
          const url = new URL(window.location.href);
          (['pending_agent_grant', 'agent_client_id', 'manual_access_id', 'control_card_id', 'access_id', 'project_ref', 'target_subject', 'target_label', 'invitation_ref', 'oauth_consent', 'resource', 'claims', 'namespace', 'operation', 'outer_operation', 'invocation_policy', 'invocation_change_id', 'request_bound', 'request_digest', 'request_approval_ticket', 'request_card_revision', 'request_authority_revision', 'approval_application_id', 'account_id', 'account_claim'] as const).forEach((key) => {
            const value = (params[key] || '').trim();
            if (value) url.searchParams.set(key, value);
            else url.searchParams.delete(key);
          });
          window.history.replaceState({}, '', url.toString());
          console.info('[consent-route] hub URL params applied', url.search);
        } catch (err) {
          // Embedded/test contexts may not allow history mutation — harmless:
          // the pane seeds from the open-command params below, never the URL.
          console.warn('[consent-route] hub URL mutation unavailable (props carry the request)', err);
        }
        // This panel stays mounted while a scene host hides it. Refresh the
        // card and service catalog before remounting the focused editor, so a
        // descriptor rename cannot leave the embedded picker on its startup
        // snapshot. While the request is in flight, do not expose that stale
        // picker as an editable surface.
        const summonSerial = delegatedAccessSummonSerial.current + 1;
        delegatedAccessSummonSerial.current = summonSerial;
        setDelegatedAccessSummonState('loading');
        changeTab(tab);
        void dispatch(loadDelegatedAccess()).unwrap()
          .then(() => {
            const current = delegatedAccessSummonSerial.current === summonSerial;
            if (current) {
              setDelegatedAccessOpenParams({ ...params });
              setDelegatedAccessSummonNonce(Date.now());
              setDelegatedAccessSummonState('ready');
            }
            ackConnectionsHubOpen(command, current ? 'applied' : 'superseded');
          })
          .catch(() => {
            const current = delegatedAccessSummonSerial.current === summonSerial;
            if (current) setDelegatedAccessSummonState('failed');
            ackConnectionsHubOpen(command, current ? 'refresh_failed' : 'superseded');
          });
        return;
      } else if (tab === 'delegatedToKdcube') {
        try {
          const url = new URL(window.location.href);
          (['provider_id', 'connector_app_id', 'claims', 'account_id', 'agent_client_id', 'agent_resource', 'agent_claims'] as const).forEach((key) => {
            const value = (params[key] || '').trim();
            if (value) url.searchParams.set(key, value);
            else url.searchParams.delete(key);
          });
          window.history.replaceState({}, '', url.toString());
        } catch {
          // Embedded/test contexts may not allow history mutation — the props
          // below carry the request, so the guided plan still renders at once.
        }
        setDelegatedToKdcubeOpenParams({ ...params });
        setDelegatedSummonNonce(Date.now());
      } else if (tab === 'providerConnections' && params.provider) {
        setHubSummon({
          nonce: Date.now(),
          provider: params.provider,
          tiers: splitListParam(params.tiers || ''),
          accountId: params.account_id || '',
        });
      } else if (!tab && !Object.keys(params).some((key) => key !== 'project_names')) {
        // W1150 (the operator, 5 Dec: "it remembers something and there's no any way to get to the list"): a plain
        // open (no parameters but the project names), the host's panel opened by the person rather than by a link, ends a card focus an earlier link left,
        // so Access cards shows every card again. The current tab stays as the person left it.
        let focusInAddress = false;
        try {
          const url = new URL(window.location.href);
          focusInAddress = FOCUS_PARAM_KEYS.some((key) => url.searchParams.has(key));
          if (focusInAddress) {
            FOCUS_PARAM_KEYS.forEach((key) => url.searchParams.delete(key));
            window.history.replaceState({}, '', url.toString());
          }
        } catch {
          // An embedded frame may not allow history changes; the panel's own copy is dropped below either way.
        }
        if (delegatedAccessOpenParamsRef.current !== null || focusInAddress) {
          setDelegatedAccessOpenParams(null);
          setDelegatedAccessSummonNonce(Date.now());
        }
      }
      if (tab) changeTab(tab);
      ackConnectionsHubOpen(command, 'applied');
    };
    window.addEventListener('message', onSurfaceCommand);
    announceConnectionsHubReady();
    return () => window.removeEventListener('message', onSurfaceCommand);
  }, [telegramMiniAppMode, claimChallengeId, runtimeReady, changeTab, dispatch]);

  if (!runtimeReady) {
    return (
      <div className="page">
        <p className="muted">Loading Connection Hub…</p>
      </div>
    );
  }

  if (telegramMiniAppMode) {
    return <TelegramMiniAppLinkPanel />;
  }

  if (confirmationId) {
    return <ActionConfirmationPage confirmationId={confirmationId} />;
  }
  if (accountsQuestion) {
    return <ProjectAccountsPage question={accountsQuestion} />;
  }
  if (serversQuestion) {
    return <ProjectServersPage question={serversQuestion} />;
  }
  if (isProjectRef(launchConsentProject)) {
    return <AgentLaunchConsentPage key={launchConsentProject} projectRef={launchConsentProject}
      projectName={projectNameFor(launchConsentProject)} onClose={() => {
        const url = new URL(window.location.href);
        url.searchParams.delete('agent_launch_project');
        window.history.replaceState({}, '', url.toString());
        setLaunchConsentProject('');
      }} />;
  }
  if (claimChallengeId) {
    return <TelegramClaimPage challengeId={claimChallengeId} />;
  }

  // A consent card being approved (a machine joining, an agent asking) is shown as soon as its own request loads, never
  // behind the page's startup lists: those fill in around it as they arrive. Its Approve still waits, saying so, for
  // the access-cards list, which carries the catalog the Card is built against (DelegatedAccessPanel, approveWaitLine).
  // Every other wait names what it is waiting for and for how long.
  const consentInView = activeTab === 'delegatedAccess'
    && Boolean(oauthConsentId(delegatedAccessOpenParams ?? undefined));
  if (loading && !started && !consentInView) {
    return (
      <div className="page">
        <h1>Integrations</h1>
        <p className="muted" role="status" aria-live="polite">{startupWaitLine(pendingLoads, loadingSeconds)}</p>
      </div>
    );
  }

  if (consentCardOnly && activeTab === 'delegatedAccess') {
    return (
      <div className="page page-consent-card">
        {errors.map((err, i) => (
          <div className="error" key={`${i}-${err}`} role="alert" onClick={dismissErrors}>{err}</div>
        ))}
        <DelegatedAccessPanel
          key={delegatedAccessSummonNonce}
          openParams={delegatedAccessOpenParams ?? undefined}
          onFocusDone={() => setDelegatedAccessOpenParams(null)}
        />
      </div>
    );
  }

  return (
    <AppShell
      errors={errors}
      onDismissError={dismissErrors}
      onRefresh={refresh}
      refreshing={refreshing}
      userId={platformUserId}
      signedInAs={signedInAs}
      onSwitchAccount={switchAccount}
      activeTab={activeTab}
      onTabChange={changeTab}
      telegramConnectStatus={telegramConnectStatus}
      showAuthenticators={authenticatorsAllowed}
    >
      {activeTab === 'authenticators' && authenticatorsAllowed ? <AuthenticatorsPanel /> : null}
      {activeTab === 'accessMap' && authenticatorsAllowed ? <AccessMapPanel /> : null}
      {activeTab === 'controlCards' ? <ControlCardsPanel /> : null}
      {activeTab === 'delegatedAccess' ? (
        delegatedAccessSummonState === 'loading' ? (
          <div className="notice" role="status">Loading current access cards and service catalog...</div>
        ) : delegatedAccessSummonState === 'failed' ? (
          <div className="error" role="alert">
            Current access cards and service catalog are unavailable. Refresh to try again.
          </div>
        ) : (
          <DelegatedAccessPanel
            key={delegatedAccessSummonNonce}
            openParams={delegatedAccessOpenParams ?? undefined}
            // W1150: once the person leaves the card it was opened on, the request is dropped, not replayed.
            onFocusDone={() => setDelegatedAccessOpenParams(null)}
          />
        )
      ) : null}
      {activeTab === 'delegatedToKdcube' ? (
        // Accounts and links side by side on a wide pane, so both are in
        // reach without scrolling past an unbounded list; stacked when narrow.
        <div className="tab-split">
          <div className="tab-split__main">
            <DelegatedToKdcubePanel key={delegatedSummonNonce} openParams={delegatedToKdcubeOpenParams ?? undefined} />
          </div>
          <aside className="tab-split__side">
            <ConnectionEdgesPanel telegramConnectStatus={telegramConnectStatus} />
          </aside>
        </div>
      ) : null}
      {activeTab === 'providerConnections' ? <ProviderConnectionsPanel summon={hubSummon ?? undefined} /> : null}
      {activeTab === 'remoteMcp' ? <RemoteMcpPanel /> : null}
    </AppShell>
  );
}
