// What the Hub is waiting for, in words a person reads, with how long it has waited.
//
// The page's startup loads six unrelated lists at once. A consent card being approved needs none of them: it loads
// its own request and decides Approve from that alone. So the page never holds a consent card behind them, and when
// it does wait, it names each list it still waits for and the seconds since it started, instead of a bare
// "Loading…" (the operator, 16 Dec 2026: "even if it is slow sometimes it still should work and the user must have
// the indication what happens instead of guess").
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
