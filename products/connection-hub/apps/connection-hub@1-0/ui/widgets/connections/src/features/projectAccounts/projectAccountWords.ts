// What a person reads before a project may use their account. A right this page has no words for is shown by its own
// name: nobody allows something the page kept quiet about.
import { CONNECTION_HUB_CHANNEL } from '../delegatedAccess/myCardGithub.ts';

export type AskedAccount = { provider_id: string; name: string; rights: string[]; own_agents_rights?: string[] };

const WORDS: Record<string, string> = {
  'docs:read': 'read Docs', 'docs:write': 'edit Docs',
  'sheets:read': 'read Sheets', 'sheets:write': 'edit Sheets',
  'slides:read': 'read Slides', 'slides:write': 'edit Slides',
  'mail:read': 'search and read mail', 'mail:draft': 'draft mail', 'mail:send': 'send mail',
  'slack:read': 'read Slack', 'slack:post': 'post in Slack',
  'linkedin:read': 'read LinkedIn', 'linkedin:post': 'post on LinkedIn',
};
const READS = /:(read|write|edit)$/;
export const ACCOUNT_PERMISSION_ENDS = 'It ends when you remove it, leave the project, or are no longer owner or admin.';

/** "edit Docs, draft mail": editing says reading too, so reading isn't said again beside it. */
export function rightsInWords(rights: string[]): string {
  return rights
    .filter((right) => !(right.endsWith(':read') && rights.includes(right.replace(/:read$/, ':write'))))
    .map((right) => WORDS[right] || right).join(', ');
}

/** What it means for others, before the yes. */
export function whatFollows(accounts: AskedAccount[]): string[] {
  const rights = accounts.flatMap((account) => account.rights);
  const one = accounts.length === 1;
  return [
    rights.includes('mail:send') && `Mail goes out from ${one ? 'this address' : 'these addresses'}.`,
    rights.some((right) => right.endsWith(':post')) && `Posts appear under ${one ? 'this name' : 'these names'}.`,
    rights.some((right) => right.endsWith(':delete')) && 'What agents delete there is gone.',
    rights.some((right) => READS.test(right)) && `The team can then see what is in ${one ? 'it' : 'them'}.`,
  ].filter(Boolean) as string[];
}

export function moreAbout(accounts: AskedAccount[]): string {
  const one = accounts.length === 1;
  return 'This counts for everybody in the project, also people who join later. '
    + `What agents write goes out from ${one ? 'this address' : 'these addresses'}. `
    + ACCOUNT_PERMISSION_ENDS;
}

export function rightsByAudience(account: AskedAccount): { personal: string[]; shared: string[] } {
  const personal = new Set(account.own_agents_rights);
  return {
    personal: account.rights.filter((right) => personal.has(right)),
    shared: account.rights.filter((right) => !personal.has(right)),
  };
}

export function questionFromLocation(search: string = window.location.search, parameter = 'project_accounts_question'): string {
  const value = new URLSearchParams(search).get(parameter) || '';
  return /^[A-Za-z0-9_-]{24,128}$/.test(value) ? value : '';
}

export const PROJECT_ACCOUNTS_CHANGED = 'connection_hub.project_accounts.changed';

/** Only that it was answered, for which project: never which account or what was allowed. */
export function announceProjectAccounts(projectRef: string, allowed: boolean): void {
  try {
    const channel = new BroadcastChannel(CONNECTION_HUB_CHANNEL);
    channel.postMessage({ type: PROJECT_ACCOUNTS_CHANGED, project_ref: projectRef, state: allowed ? 'allowed' : 'not_now' });
    channel.close();
  } catch {
    // No BroadcastChannel in this browser: the opening page reads again when the person comes back to it.
  }
}
