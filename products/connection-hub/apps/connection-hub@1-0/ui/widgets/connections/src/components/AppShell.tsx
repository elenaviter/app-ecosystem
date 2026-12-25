import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react';
import { CopyButton } from './CopyControls';
import { TabGuide } from './TabGuide';
import { SWITCH_ACCOUNT_HINT } from './signedInAccount';

export type ConnectionsTab = 'identity' | 'delegatedToKdcube' | 'providerConnections' | 'remoteMcp' | 'delegatedAccess' | 'accessMap' | 'authenticators' | 'controlCards';

export interface AppShellProps {
  errors: string[];
  onDismissError: () => void;
  onRefresh: () => void;
  refreshing?: boolean;
  /** The signed-in platform user id: the owner of everything on every tab. */
  userId?: string;
  /** Who that is (email, else name), from the platform's profile (W304 finding 26). */
  signedInAs?: string;
  /** Sign out and back in as another account, returning to this page. */
  onSwitchAccount?: () => void;
  activeTab: ConnectionsTab;
  onTabChange: (tab: ConnectionsTab) => void;
  telegramConnectStatus?: 'idle' | 'connecting' | 'connected' | 'failed';
  // Authenticator configuration is operator surface; the tab renders only
  // for platform admins (the backend enforces it regardless).
  showAuthenticators?: boolean;
  children: ReactNode;
}

// Page chrome shared by every view: title + Refresh, the standing tip notice, and
// any transient error banners surfaced from the slices.
export function AppShell({
  errors,
  onDismissError,
  onRefresh,
  refreshing,
  userId,
  signedInAs,
  onSwitchAccount,
  activeTab,
  onTabChange,
  telegramConnectStatus = 'idle',
  showAuthenticators = true,
  children,
}: AppShellProps) {
  /* The tab strip is a single-line carousel at EVERY width — the six tabs
   * never wrap into a second row. The strip is honest about its own
   * overflow: an edge fade appears on exactly the side(s) with clipped
   * content (this scroll listener + ResizeObserver keep data-fade-left/
   * right current), and the active tab is always scrolled into view. When
   * the strip fully fits, both fade flags stay false and no fade shows. */
  const tabsRef = useRef<HTMLElement | null>(null);
  const [fade, setFade] = useState({ left: false, right: false });
  const updateFade = useCallback(() => {
    const el = tabsRef.current;
    if (!el) return;
    const left = el.scrollLeft > 1;
    const right = el.scrollLeft + el.clientWidth < el.scrollWidth - 1;
    setFade((prev) => (prev.left === left && prev.right === right ? prev : { left, right }));
  }, []);
  useEffect(() => {
    const el = tabsRef.current;
    if (!el) return;
    updateFade();
    el.addEventListener('scroll', updateFade, { passive: true });
    const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(updateFade);
    observer?.observe(el);
    return () => {
      el.removeEventListener('scroll', updateFade);
      observer?.disconnect();
    };
  }, [updateFade]);
  useEffect(() => {
    // Selection/mount keeps the active tab visible in the scrolling strip.
    tabsRef.current
      ?.querySelector('.tab.active')
      ?.scrollIntoView({ block: 'nearest', inline: 'nearest' });
  }, [activeTab]);

  return (
    <div className="page page-viewport" data-tab={activeTab}>
      <div className="page-head">
        <div>
          <p className="eyebrow">Connection Hub</p>
          <h1>Connections</h1>
        </div>
        <div className="page-head__right">
          {signedInAs ? (
            <span className="whose-list signed-in-as" title="The platform account this page acts for: it owns every Card you approve here.">
              <span className="whose-list-label">signed in as</span>
              <strong className="whose-list-account">{signedInAs}</strong>
              {onSwitchAccount ? (
                <button type="button" className="btn btn-ghost" onClick={onSwitchAccount} title={SWITCH_ACCOUNT_HINT}>
                  Not you? Switch account
                </button>
              ) : null}
            </span>
          ) : null}
          {userId ? (
            // W1150 part 2: the platform user id is for scripts, not the face; it waits in Details.
            <details className="whose-list whose-list-details" title="Your platform user id: the owner of everything on every tab, and what a script names as the grantor.">
              <summary>Details</summary>
              <span className="whose-list-label">your user id</span>
              <code className="whose-list-id">{userId}</code>
              <CopyButton value={userId} label="Copy your user id" />
            </details>
          ) : null}
          <button className="btn btn-ghost" onClick={onRefresh} disabled={refreshing}>
            {refreshing ? 'Refreshing…' : '↻ Refresh'}
          </button>
        </div>
      </div>
      <div
        className="tabs-wrap"
        data-fade-left={fade.left || undefined}
        data-fade-right={fade.right || undefined}
      >
      <nav className="tabs" aria-label="Connection Hub sections" ref={(el) => { tabsRef.current = el; }}>
        <button
          type="button"
          className={`tab ${activeTab === 'delegatedToKdcube' ? 'active' : ''}`}
          onClick={() => onTabChange('delegatedToKdcube')}
        >
          Accounts and links
        </button>
        <button
          type="button"
          className={`tab ${activeTab === 'providerConnections' ? 'active' : ''}`}
          onClick={() => onTabChange('providerConnections')}
        >
          Providers
        </button>
        <button
          type="button"
          className={`tab ${activeTab === 'remoteMcp' ? 'active' : ''}`}
          onClick={() => onTabChange('remoteMcp')}
        >
          External MCP
        </button>
        <button
          type="button"
          className={`tab ${activeTab === 'delegatedAccess' ? 'active' : ''}`}
          onClick={() => onTabChange('delegatedAccess')}
        >
          Access cards
        </button>
        {showAuthenticators ? (
          <button
            type="button"
            className={`tab ${activeTab === 'accessMap' ? 'active' : ''}`}
            onClick={() => onTabChange('accessMap')}
          >
            Access map
          </button>
        ) : null}
        {showAuthenticators ? (
          <button
            type="button"
            className={`tab ${activeTab === 'authenticators' ? 'active' : ''}`}
            onClick={() => onTabChange('authenticators')}
          >
            Authenticators
          </button>
        ) : null}
        {/* Everyone sees it: the native section inside is for platform administrators only. */}
        <button
          type="button"
          className={`tab ${activeTab === 'controlCards' ? 'active' : ''}`}
          onClick={() => onTabChange('controlCards')}
        >
          Control cards
        </button>
      </nav>
      </div>
      <TabGuide tab={activeTab} />
      {telegramConnectStatus === 'connecting' && (
        <div className="notice">Connecting the Telegram account to your signed-in KDCube user…</div>
      )}
      {telegramConnectStatus === 'connected' && (
        <div className="notice success">Telegram account connected. You can close Telegram and continue in KDCube.</div>
      )}
      {telegramConnectStatus === 'failed' && (
        <div className="error" role="alert">
          Telegram connection did not finish. Reopen the Telegram Mini App and start the link again.
        </div>
      )}
      {errors.map((err, i) => (
        <div className="error" key={`${i}-${err}`} role="alert" onClick={onDismissError}>
          {err}
        </div>
      ))}
      {children}
    </div>
  );
}
