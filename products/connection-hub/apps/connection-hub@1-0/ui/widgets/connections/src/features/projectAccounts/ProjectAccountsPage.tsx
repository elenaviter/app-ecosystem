// An owner or admin lets agents of a project use accounts of their own. The page shows what the Hub kept for
// this person and this browser, asks once, and says the answer to the page that opened it.
import { useEffect, useState } from 'react';
import { postOp, postReadOp } from '../../api/client';
import { startPlatformSignIn } from '../../api/platformAuth';
import { InfoMark } from '../../components/InfoMark';
import { ACCOUNT_PERMISSION_ENDS, announceProjectAccounts, moreAbout, rightsByAudience, rightsInWords, whatFollows,
  type AskedAccount } from './projectAccountWords';

type Reply = { ok?: boolean; error?: string; retryable?: boolean; project_title?: string; accounts?: AskedAccount[];
  project_ref?: string; allowed?: boolean };
type Status = 'reading' | 'asking' | 'saving' | 'allowed' | 'not_now' | 'signin' | 'refused';

const refusals: Record<string, string> = {
  project_account_question_gone: 'This question is no longer open. Choose the account again in the project’s services.',
  project_account_owner_or_admin_required: 'Only an owner or admin of the project can do this.',
  project_account_not_yours: 'This account is no longer connected. Choose it again in the project’s services.',
  lender_must_sign_in_again: 'This account needs a new sign-in first, under Accounts.',
  lender_must_allow_at_the_provider: 'This account doesn’t allow that yet. Sign in to it again under Accounts.',
  project_account_revision_conflict: 'This was changed in the meantime. Choose the account again in the project’s services.',
};

function codeOf(value: unknown): string {
  if (value && typeof value === 'object' && 'error' in value) return String((value as Reply).error || '');
  return value instanceof Error ? value.message : '';
}

export function ProjectAccountsPage({ question }: { question: string }) {
  const [status, setStatus] = useState<Status>('reading');
  const [asked, setAsked] = useState<{ title: string; accounts: AskedAccount[] } | null>(null);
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
    postReadOp<Reply>('project_account_question_read', { question })
      .then((reply) => {
        if (!active) return;
        if (reply?.ok !== true || !reply.accounts?.length) { refuse(reply); return; }
        setAsked({ title: reply.project_title || 'this project', accounts: reply.accounts });
        setStatus('asking');
      })
      .catch((error) => { if (active) refuse(error); });
    return () => { active = false; };
  }, [question]);

  const answer = async (allow: boolean) => {
    setStatus('saving');
    try {
      const reply = await postOp<Reply>('project_account_question_answer', { question, allow });
      if (reply?.ok !== true) { refuse(reply); return; }
      announceProjectAccounts(reply.project_ref || '', reply.allowed === true);
      setStatus(reply.allowed === true ? 'allowed' : 'not_now');
      window.close();   // only a window another page opened closes; else the words below stay
    } catch (error) {
      refuse(error);
    }
  };

  const accounts = asked?.accounts ?? [];
  const one = accounts.length === 1;
  const audiences = accounts.map(rightsByAudience);
  const hasPersonal = audiences.some(({ personal }) => personal.length > 0);
  const sharedAccounts = accounts.flatMap((account, index) => {
    const rights = audiences[index].shared;
    return rights.length ? [{ ...account, rights }] : [];
  });
  const who = hasPersonal ? (sharedAccounts.length ? 'your agents and the team' : 'your agents') : 'the team';
  return <div className="page claim-page">
    <section className="card claim-card project-accounts" aria-live="polite">
      {(status === 'asking' || status === 'saving') && asked && <>
        <h1>{one ? <>Let {who} use <span className="project-accounts__name">{accounts[0].name}</span>?</>
          : `Let ${who} use these ${accounts.length} accounts?`}</h1>
        {hasPersonal ? <>
          <ul>{accounts.map((account, index) => {
            const { personal, shared } = audiences[index];
            return <li key={index}>
              {!one && <strong className="project-accounts__name">{account.name}</strong>}
              {personal.length > 0 && <p>Only your own agents in {asked.title} can then use it to{' '}
                <strong>{rightsInWords(personal)}</strong>.</p>}
              {shared.length > 0 && <p>Every agent in {asked.title} can then use it to{' '}
                <strong>{rightsInWords(shared)}</strong>.</p>}
            </li>;
          })}</ul>
          {sharedAccounts.length > 0 && <p>{whatFollows(sharedAccounts).join(' ')}{' '}
            <InfoMark text={moreAbout(sharedAccounts)} /></p>}
          <p>{ACCOUNT_PERMISSION_ENDS}</p>
        </> : one
          ? <p>Every agent of {asked.title} can then use it: <strong>{rightsInWords(accounts[0].rights)}.</strong>
            {' '}{whatFollows(accounts).join(' ')} <InfoMark text={moreAbout(accounts)} /></p>
          : <>
            <p>Every agent of {asked.title} can then use them:</p>
            <ul>{accounts.map((account, index) => <li key={index}>
              <span className="project-accounts__name">{account.name}</span>: <strong>{rightsInWords(account.rights)}</strong>
            </li>)}</ul>
            <p>{whatFollows(accounts).join(' ')} <InfoMark text={moreAbout(accounts)} /></p>
          </>}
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
