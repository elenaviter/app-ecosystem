// W1874: one person confirms one action asked by a registered service (Project Board's Reveal of a project secret).
// The page shows only what the service asked, in its own sentences, with Approve and Deny. Hub issues nothing: the
// service learns the decision and who made it, and checks its own rules again. Only the person the confirmation names
// sees it; anyone else, or after it lapses, sees that there is nothing to confirm.
import { useCallback, useEffect, useState } from 'react';
import { postOp, postReadOp } from '../../api/client';
import { startPlatformSignIn } from '../../api/platformAuth';

interface ActionConfirmation {
  ok?: boolean;
  error?: string;
  confirmation_id?: string;
  service_label?: string;
  lines?: string[];
  state?: string;
  expires_at?: number;
}

type Status = 'checking' | 'confirm' | 'deciding' | 'approved' | 'denied' | 'gone' | 'signin_required' | 'failed';

function errorCode(value: unknown): string {
  if (value && typeof value === 'object' && 'error' in value) return String((value as { error?: unknown }).error || '');
  return value instanceof Error ? value.message : String(value || '');
}

function needsSignIn(code: string): boolean {
  const lowered = code.toLowerCase();
  return lowered.includes('requires_authenticated_user') || lowered.includes('unauthorized')
    || lowered.includes('not authenticated') || lowered.includes('login_required');
}

export function confirmationIdFromLocation(): string {
  const value = new URLSearchParams(window.location.search).get('confirm') || '';
  return /^[A-Za-z0-9_-]{32,64}$/.test(value) ? value : '';
}

export function ActionConfirmationPage({ confirmationId }: { confirmationId: string }) {
  const [status, setStatus] = useState<Status>('checking');
  const [asked, setAsked] = useState<ActionConfirmation | null>(null);

  const settle = useCallback((code: string) => {
    if (needsSignIn(code)) setStatus('signin_required');
    else if (code.endsWith('not_found')) setStatus('gone');
    else if (code === 'action_confirmation_already_decided') setStatus('gone');
    else setStatus('failed');
  }, []);

  useEffect(() => {
    let cancelled = false;
    postReadOp<ActionConfirmation>('action_confirmation_read', { confirmation_id: confirmationId })
      .then((answer) => {
        if (cancelled) return;
        if (answer?.ok !== true) { settle(errorCode(answer)); return; }
        setAsked(answer);
        setStatus(answer.state === 'pending' ? 'confirm' : 'gone');
      })
      .catch((error) => { if (!cancelled) settle(errorCode(error)); });
    return () => { cancelled = true; };
  }, [confirmationId, settle]);

  const decide = useCallback(async (decision: 'approved' | 'denied') => {
    setStatus('deciding');
    try {
      const answer = await postOp<{ ok?: boolean; error?: string }>('action_confirmation_decide',
        { confirmation_id: confirmationId, decision });
      if (answer?.ok === true) setStatus(decision);
      else settle(errorCode(answer));
    } catch (error) {
      settle(errorCode(error));
    }
  }, [confirmationId, settle]);

  const service = asked?.service_label || 'A service';
  return (
    <div className="page claim-page">
      <section className="card claim-card" aria-live="polite">
        <span className="badge badge-ok">Connection Hub</span>
        <h1>Confirm this action</h1>

        {status === 'checking' ? <div className="notice">Checking what you are asked to confirm…</div> : null}

        {status === 'confirm' || status === 'deciding' ? (
          <>
            <p className="muted">{service} asks you, and only you, to confirm:</p>
            <div className="notice action-confirmation-lines">
              {(asked?.lines || []).map((line, index) => <p key={index}>{line}</p>)}
            </div>
            <p className="muted">Approving gives no access to anything. {service} checks its own rules again.</p>
            <div className="button-row">
              <button type="button" className="btn" disabled={status === 'deciding'}
                onClick={() => void decide('approved')}>Approve</button>
              <button type="button" className="btn btn-ghost" disabled={status === 'deciding'}
                onClick={() => void decide('denied')}>Deny</button>
            </div>
          </>
        ) : null}

        {status === 'approved' ? (
          <div className="notice success">Approved. You can close this page and return to {service}.</div>
        ) : null}
        {status === 'denied' ? (
          <div className="notice">Denied. Nothing happens. You can close this page.</div>
        ) : null}
        {status === 'gone' ? (
          <div className="notice">
            There is nothing to confirm here: it was already answered, it lapsed after a few minutes, or it was not
            asked of the account signed in on this device. Ask again from {service} if you still need it.
          </div>
        ) : null}
        {status === 'signin_required' ? (
          <>
            <div className="notice">Sign in to KDCube on this device to see what you are asked to confirm.</div>
            <button type="button" className="btn" onClick={() => void startPlatformSignIn(window.location.href)}>
              Sign in to KDCube
            </button>
          </>
        ) : null}
        {status === 'failed' ? (
          <div className="error" role="alert">This page could not reach Connection Hub. Reload it to try again.</div>
        ) : null}
      </section>
    </div>
  );
}
