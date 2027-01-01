// A person lets agents of a project call tools of an outside MCP server of their own: an owner or admin every agent
// there, any member only their own agents (``own_agents``). Like the page for
// accounts (projectAccounts): it shows what the Hub kept for this person and this browser, and asks once.
import { Fragment, useEffect, useState } from 'react';
import { postOp, postReadOp } from '../../api/client';
import { startPlatformSignIn } from '../../api/platformAuth';
import { InfoMark } from '../../components/InfoMark';
import { announceProjectAccounts } from '../projectAccounts/projectAccountWords';

/** ``service``: how the person calls the service, '' without a name of its own; ``name`` is their name for the account.
 ``changed``: tools the server changed since this person's last yes, each with what the server says about it now. */
type AskedServer = { name: string; service?: string; endpoint: string; tools: string[]; changed?: Record<string, string> };
type MayWriteTo = { everyone: boolean; recipients: string[] } | null;
type Reply = { ok?: boolean; error?: string; project_title?: string; server?: AskedServer; own_agents?: boolean; project_ref?: string;
  allowed?: boolean; ends?: { loan_id: string; name: string }[]; others_lose_it?: boolean; purpose?: string; may_write_to?: MayWriteTo };
type Status = 'reading' | 'asking' | 'saving' | 'allowed' | 'not_now' | 'signin' | 'refused';

const again = 'Choose the server again in the project’s services.';
const refusals: Record<string, string> = {
  project_account_question_gone: `This question is no longer open. ${again}`,
  project_account_owner_or_admin_required: 'Only an owner or admin of the project can do this.',
  project_account_member_required: 'Only a member of the project can do this.',
  project_does_not_allow_this: 'The project doesn’t use this server in this way now. An owner or admin chooses that.',
  project_account_not_yours: `This server is no longer connected as it was. ${again}`,
  project_account_revision_conflict: `This was changed in the meantime. ${again}`,
  project_server_unmarked: 'Another account shared with this project can’t be read just now. Nothing was changed. Try again in a minute.',
  project_servers_moved: `Another account was shared in the meantime. Nothing was changed. ${again}`,
  project_server_tool_changed: `The server has changed one of these tools. ${again}`,
  project_server_switched_off: 'You have switched this server off.',
  project_server_needs_https: 'This server’s address or sign-in isn’t protected (https), so it can’t be shared.',
  project_server_is_our_own: 'This server can’t be shared: its sign-in is your own access here.',
  project_server_own_client_secret: 'This server was signed in with a client ID and secret of your own. A project can’t use such a server yet.',
  project_servers_not_set_up: 'Servers can’t be shared here yet.',
  project_servers_off: 'Servers can’t be shared here yet.',
  project_server_too_many_tools: 'That is too many tools for this project. Allow fewer, or remove another service first.',
  project_server_accounts_limit_reached: 'You already have eight accounts of this service in this project. Remove one first.',
  project_server_limit_reached: 'This project already has as many servers as it can. Remove one first.',
  lender_must_sign_in_again: 'This server needs a new sign-in first.',
};

/** "Notion (Company)"; one name when both are the same or the service has none. */
function serverName({ name, service }: AskedServer): string {
  return !service || service.trim().toLowerCase() === name.trim().toLowerCase() ? name : `${service} (${name})`;
}

function writesTo(may: MayWriteTo): string {
  if (!may) return 'can’t be read just now';
  if (may.everyone) return 'everyone';
  return may.recipients.length ? may.recipients.join(', ') : 'nobody yet';
}

function codeOf(value: unknown): string {
  if (value && typeof value === 'object' && 'error' in value) return String((value as Reply).error || '');
  return value instanceof Error ? value.message : '';
}

/** The accounts that end with a yes. One that can't be read has no name (''): it ends all the same, so it is said. */
function EndingAccounts({ names }: { names: string[] }) {
  const known = names.filter((one) => one.trim()), others = names.length - known.length;
  return <>{known.length > 0 && <>the {known.length > 1 ? 'accounts' : 'account'} {known.map((one, at) => <Fragment key={at}>{at > 0 && ', '}<span
    className="project-accounts__name">{one}</span></Fragment>)}</>}{others > 0
    && `${known.length ? ' and ' : ''}${others === 1 ? 'another account' : `${others} other accounts`} of this service`}</>;
}

export function ProjectServersPage({ question }: { question: string }) {
  const [status, setStatus] = useState<Status>('reading');
  const [asked, setAsked] = useState<{ title: string; server: AskedServer; own: boolean; ends: { loan_id: string; name: string }[]; othersLoseIt: boolean; purpose: string; mayWriteTo?: MayWriteTo } | null>(null);
  const [said, setSaid] = useState('');

  const refuse = (value: unknown) => {
    const code = codeOf(value);
    if (/requires_person|requires_authenticated_user|unauthorized|not authenticated|login_required/i.test(code)) {
      setStatus('signin');
      return;
    }
    setSaid(refusals[code] || 'Changes not saved');
    setStatus('refused');
  };

  useEffect(() => {
    let active = true;
    postReadOp<Reply>('project_server_question_read', { question })
      .then((reply) => {
        if (!active) return;
        if (reply?.ok !== true || !reply.server?.tools?.length) { refuse(reply); return; }
        setAsked({ title: reply.project_title || 'this project', server: reply.server, own: reply.own_agents === true, ends: reply.ends || [],
          othersLoseIt: reply.others_lose_it === true, purpose: reply.purpose || '', mayWriteTo: reply.may_write_to });
        setStatus('asking');
      })
      .catch((error) => { if (active) refuse(error); });
    return () => { active = false; };
  }, [question]);

  const answer = async (allow: boolean) => {
    setStatus('saving');
    try {
      const reply = await postOp<Reply>('project_server_question_answer', { question, allow, ends: asked?.ends.map((one) => one.loan_id) });
      if (reply?.ok !== true) { refuse(reply); return; }
      announceProjectAccounts(reply.project_ref || '', reply.allowed === true);
      setStatus(reply.allowed === true ? 'allowed' : 'not_now');
      window.close();   // only a window another page opened closes; else the words below stay
    } catch (error) {
      refuse(error);
    }
  };

  return <div className="page claim-page">
    <section className="card claim-card project-accounts" aria-live="polite">
      {(status === 'asking' || status === 'saving') && asked && <>
        <h1>Let {asked.own ? 'your agents' : 'the team'} use <span className="project-accounts__name">{serverName(asked.server)}</span>?</h1>
        <p><span className="project-accounts__name">{asked.server.endpoint}</span></p>
        <p>{asked.own ? 'Only your own agents in' : 'Every agent of'} {asked.title} can then call {asked.server.tools.length === 1 ? 'this tool' : 'these tools'}:</p>
        <ul>{asked.server.tools.map((tool) => <li key={tool}><strong className="project-accounts__name">{tool}</strong>
          {asked.server.changed?.[tool] !== undefined && <> · changed since your last yes
            <span className="project-accounts__words">{asked.server.changed[tool] || 'The server says nothing about it.'}</span></>}</li>)}</ul>
        {asked.purpose && <p>What it is for: <span className="project-accounts__name">{asked.purpose}</span></p>}
        {asked.mayWriteTo !== undefined && <p>They may write to: {writesTo(asked.mayWriteTo)}
          {' '}<InfoMark text="You set this in the project’s services. At most 30 drafts and messages an hour leave from one mailbox." /></p>}
        {asked.ends.length > 0 && <p>Today {asked.othersLoseIt ? 'everybody’s agents here' : asked.own ? 'your agents' : 'agents here'} use{' '}
          <EndingAccounts names={asked.ends.map((one) => one.name)} />. If you allow this, they {asked.othersLoseIt
            ? 'can’t any more' : 'use this one instead'}.</p>}
        <p>What agents do there happens under your sign-in. What they send goes to this server.
          {' '}<InfoMark text={(asked.own ? 'This counts for all your agents in the project, also new ones, and for nobody else’s. '
              : 'This counts for everybody in the project, also people who join later. ')
            + 'Any of these tools can change things there. Their names and descriptions come from the server; nobody has checked them. '
            + (asked.own ? 'It ends when you remove it, sign in to the server again or leave the project.'
              : 'It ends when you remove it, sign in to the server again, leave the project, or are no longer owner or admin.')} /></p>
        <div className="button-row project-accounts__answers">
          <button type="button" className="btn btn-ghost" disabled={status === 'saving'}
            onClick={() => void answer(false)}>Not now</button>
          <button type="button" className="btn" disabled={status === 'saving'}
            onClick={() => void answer(true)}>Allow</button>
        </div>
      </>}
      {status === 'allowed' && <p role="status">Saved. You can close this page.</p>}
      {status === 'not_now' && <p role="status">Nothing changed. You can close this page.</p>}
      {status === 'signin' && <button type="button" className="btn"
        onClick={() => void startPlatformSignIn(window.location.href)}>Sign in</button>}
      {status === 'refused' && <p role="alert" className="error">{said}</p>}
    </section>
  </div>;
}
