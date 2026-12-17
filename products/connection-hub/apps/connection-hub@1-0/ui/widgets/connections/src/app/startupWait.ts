// What the Hub is waiting for, in words a person reads, with how long it has waited.
//
// The page's startup loads six lists at once. A consent card being approved is shown as soon as its own request
// loads, so the page never holds it behind them. One of them still matters to it: the access-cards list carries the
// service catalog that Approve builds the Card against, so Approve stays off, saying so, until that list has loaded
// (approveWaitLine below). When the page does wait, it names each list it still waits for and the seconds since it
// started, instead of a bare "Loading…" (the operator, 16 Dec 2026: "even if it is slow sometimes it still should
// work and the user must have the indication what happens instead of guess").
export interface StartupLoadFlags {
  identity: boolean;
  authenticators: boolean;
  delegatedAccess: boolean;
  delegatedToKdcube: boolean;
  providerConnections: boolean;
  remoteMcp: boolean;
}

// One name per list, in the order the page starts them.
const STARTUP_LOAD_NAMES: Array<[keyof StartupLoadFlags, string]> = [
  ['identity', 'your account'],
  ['authenticators', 'sign-in methods'],
  ['delegatedAccess', 'access cards'],
  ['delegatedToKdcube', 'linked accounts'],
  ['providerConnections', 'provider connections'],
  ['remoteMcp', 'remote MCP servers'],
];

/** The names of the startup lists still loading, in start order. */
export function pendingStartupLoads(flags: StartupLoadFlags): string[] {
  return STARTUP_LOAD_NAMES.filter(([key]) => flags[key]).map(([, name]) => name);
}

// After this long a wait says that it is slower than usual and still going, so a person knows it has not stopped.
export const SLOW_WAIT_SECONDS = 10;

/** "Loading access cards and provider connections… 3 s" (and a slow note once it runs long). */
export function startupWaitLine(pending: string[], seconds: number): string {
  const what = pending.length === 0
    ? 'Connection Hub'
    : pending.length === 1
      ? pending[0]
      : `${pending.slice(0, -1).join(', ')} and ${pending[pending.length - 1]}`;
  const line = `Loading ${what}… ${Math.max(0, Math.floor(seconds))} s`;
  return seconds >= SLOW_WAIT_SECONDS ? `${line}. Slower than usual; still waiting for the server.` : line;
}

/** The consent card's own wait: the request it shows, with the seconds it has waited. */
export function consentDraftWaitLine(seconds: number): string {
  const line = `Loading the request to approve… ${Math.max(0, Math.floor(seconds))} s`;
  return seconds >= SLOW_WAIT_SECONDS ? `${line}. Slower than usual; still waiting for Connection Hub.` : line;
}

/** Where the access-cards list, and the service catalog that comes with it, stands for Approve. */
export type AccessCardsState = 'loaded' | 'loading' | 'failed';

/** Loaded once it has answered; loading while a read is in flight (or before the first one starts); otherwise failed. */
export function accessCardsState(flags: { catalogLoaded: boolean; loading: boolean; loadRequestId: string }): AccessCardsState {
  if (flags.catalogLoaded) return 'loaded';
  return flags.loading || flags.loadRequestId ? 'loading' : 'failed';
}

export interface ApproveWait {
  /** A decision (Approve or Deny) is being sent. */
  deciding: boolean;
  decisionSeconds: number;
  accessCards: AccessCardsState;
  /** The application list, when the selection holds application operations to check against it. */
  applicationList: 'ready' | 'loading' | 'failed';
  /** Seconds Approve has waited for a list. */
  waitSeconds: number;
}

/** What a disabled Approve is waiting for, in words, or '' when it waits for nothing. */
export function approveWaitLine(wait: ApproveWait): string {
  const seconds = (value: number) => Math.max(0, Math.floor(value));
  if (wait.deciding) return `Sending your decision… ${seconds(wait.decisionSeconds)} s`;
  if (wait.accessCards === 'failed') return 'Access cards could not be loaded, so Approve stays off. Try again.';
  if (wait.accessCards === 'loading') {
    const line = `Approve waits for access cards… ${seconds(wait.waitSeconds)} s`;
    return wait.waitSeconds >= SLOW_WAIT_SECONDS ? `${line}. Slower than usual; still waiting for Connection Hub.` : line;
  }
  if (wait.applicationList === 'failed') {
    return 'The application list could not be loaded, so Approve stays off. Reload this page to try again.';
  }
  if (wait.applicationList === 'loading') return `Approve waits for the application list… ${seconds(wait.waitSeconds)} s`;
  return '';
}
