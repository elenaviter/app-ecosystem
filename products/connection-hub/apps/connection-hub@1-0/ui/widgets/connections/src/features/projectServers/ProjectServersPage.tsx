// An owner or admin lets every agent of a project call tools of an outside MCP server of their own. Like the page for
// accounts (projectAccounts): it shows what the Hub kept for this person and this browser, and asks once.
import { useEffect, useState } from 'react';
import { postOp, postReadOp } from '../../api/client';
import { startPlatformSignIn } from '../../api/platformAuth';
import { InfoMark } from '../../components/InfoMark';
import { announceProjectAccounts } from '../projectAccounts/projectAccountWords';

/** ``changed``: tools the server changed since this person's last yes, each with what the server says about it now. */
type AskedServer = { name: string; endpoint: string; tools: string[]; changed?: Record<string, string> };
type Reply = { ok?: boolean; error?: string; project_title?: string; server?: AskedServer; project_ref?: string;
  allowed?: boolean };
type Status = 'reading' | 'asking' | 'saving' | 'allowed' | 'not_now' | 'signin' | 'refused';

const again = 'Choose the server again in the project’s services.';
const refusals: Record<string, string> = {
  project_account_question_gone: `This question is no longer open. ${again}`,
  project_account_owner_or_admin_required: 'Only an owner or admin of the project can do this.',
  project_account_not_yours: `This server is no longer connected as it was. ${again}`,
  project_account_revision_conflict: `This was changed in the meantime. ${again}`,
  project_server_tool_changed: `The server has changed one of these tools. ${again}`,
  project_server_switched_off: 'You have switched this server off.',
  project_server_needs_https: 'This server’s address or sign-in isn’t protected (https), so it can’t be shared.',
  project_server_is_our_own: 'This server can’t be shared: its sign-in is your own access here.',
  project_servers_not_set_up: 'Servers can’t be shared here yet.',
  project_servers_off: 'Servers can’t be shared here yet.',
  project_server_limit_reached: 'This project already has as many servers as it can. Remove one first.',
  lender_must_sign_in_again: 'This server needs a new sign-in first.',
};

function codeOf(value: unknown): string {
  if (value && typeof value === 'object' && 'error' in value) return String((value as Reply).error || '');
  return value instanceof Error ? value.message : '';
}

export function ProjectServersPage({ question }: { question: string }) {
  const [status, setStatus] = useState<Status>('reading');
  const [asked, setAsked] = useState<{ title: string; server: AskedServer } | null>(null);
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
        setAsked({ title: reply.project_title || 'this project', server: reply.server });
        setStatus('asking');
      })
      .catch((error) => { if (active) refuse(error); });
    return () => { active = false; };
  }, [question]);

  const answer = async (allow: boolean) => {
    setStatus('saving');
    try {
      const reply = await postOp<Reply>('project_server_question_answer', { question, allow });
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
        <h1>Let the team use <span className="project-accounts__name">{asked.server.name}</span>?</h1>
        <p><span className="project-accounts__name">{asked.server.endpoint}</span></p>
        <p>Every agent of {asked.title} can then call {asked.server.tools.length === 1 ? 'this tool' : 'these tools'}:</p>
        <ul>{asked.server.tools.map((tool) => <li key={tool}><strong className="project-accounts__name">{tool}</strong>
          {asked.server.changed?.[tool] !== undefined && <> · changed since your last yes
            <span className="project-accounts__words">{asked.server.changed[tool] || 'The server says nothing about it.'}</span></>}</li>)}</ul>
        <p>What agents do there happens under your sign-in. What they send goes to this server.
          {' '}<InfoMark text={'This counts for everybody in the project, also people who join later. '
            + 'Any of these tools can change things there. Their names and descriptions come from the server; nobody has checked them. '
            + 'It ends when you remove it, sign in to the server again, leave the project, or are no longer owner or admin.'} /></p>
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
