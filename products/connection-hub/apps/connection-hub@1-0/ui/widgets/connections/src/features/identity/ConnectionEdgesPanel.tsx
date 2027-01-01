import { useAppDispatch, useAppSelector } from '../../app/hooks';
import { PaneGroup } from '../../components/Pane';
import { InfoMark } from '../../components/InfoMark';
import {
  clearTelegramLinkChallenge,
  createTelegramLinkChallenge,
  loadConnectionEdges,
  removeConnectionEdge,
} from './identitySlice';

interface ConnectionEdgesPanelProps {
  telegramConnectStatus?: 'idle' | 'connecting' | 'connected' | 'failed';
}

export function ConnectionEdgesPanel({ telegramConnectStatus = 'idle' }: ConnectionEdgesPanelProps) {
  const dispatch = useAppDispatch();
  const { edges, telegramChallenge, busy, loading, read } = useAppSelector((s) => s.identity);
  const challenge = telegramChallenge?.challenge;
  const challengePending = challenge?.status === 'pending';
  const telegramLinked = challenge?.status === 'completed' || telegramConnectStatus === 'connected';

  const remove = async (authorityId: string, providerValue: string, subjectValue: string) => {
    await dispatch(removeConnectionEdge({ authorityId, provider: providerValue, providerSubject: subjectValue })).unwrap().catch(() => undefined);
    void dispatch(loadConnectionEdges());
  };

  const startTelegramLink = async () => {
    await dispatch(createTelegramLinkChallenge()).unwrap().catch(() => undefined);
  };

  const linkedPane = (
    <section className="card">
      <div className="card-head card-head--row">
        <span className="whose-list">
          <span className="whose-list-label">{read ? `${edges.length} linked identit${edges.length === 1 ? 'y' : 'ies'}` : 'Linked identities'}</span>
          <InfoMark text="An identity on another channel, such as a Telegram account, that KDCube recognises as you. Linking proves it is yours; it grants no access by itself." />
        </span>
      </div>

      <div className="proof-link">
        <div>
          <div className="form-title">Connect Telegram</div>
          <p className="muted">
            Use this when you are signed into KDCube and want to attach your Telegram account.
          </p>
          <ol className="flow-steps">
            <li className={challenge ? 'done' : 'active'}>Create a short-lived link code here.</li>
            <li className={challengePending ? 'active' : telegramLinked ? 'done' : ''}>Open the Telegram Mini App that owns this bot and enter the code.</li>
            <li className={telegramLinked ? 'done' : ''}>Return here. KDCube will show the account as connected.</li>
          </ol>
        </div>
        <button className="btn" type="button" disabled={busy || challengePending} onClick={startTelegramLink}>
          Start Telegram connection
        </button>
      </div>

      {telegramChallenge?.challenge && (
        <div className={`challenge ${telegramLinked ? 'challenge-ok' : ''}`}>
          <div className="challenge-row">
            <span>Status</span>
            <strong>{telegramLinked ? 'connected' : telegramChallenge.challenge.status}</strong>
          </div>
          <div className="challenge-row muted-row">
            <span>Link code</span>
            <code>{telegramChallenge.challenge.challenge_id}</code>
          </div>
          {telegramLinked ? (
            <p className="muted">Telegram is connected to this KDCube user.</p>
          ) : (
            <p className="muted">
              Open the Telegram Mini App that owns this account and enter this
              link code there.
            </p>
          )}
          {telegramLinked && (
            <button className="btn btn-ghost" type="button" onClick={() => dispatch(clearTelegramLinkChallenge())}>
              Dismiss
            </button>
          )}
        </div>
      )}

      {edges.length ? (
        <ul className="accounts">
          {edges.map((edge) => {
            const source = edge.from || {};
            const authorityId = source.authority_id || '';
            const providerValue = source.provider || '';
            const subjectValue = source.subject || '';
            return (
            <li className="account" key={edge.edge_id || `${providerValue}:${subjectValue}`}>
              <div>
                <div className="account-title">
                  {source.label || subjectValue}
                  <span className="badge badge-ok">{providerValue}</span>
                </div>
                <div className="account-sub">{subjectValue}</div>
                {edge.grants?.length ? <div className="account-sub">Grants: {edge.grants.join(', ')}</div> : null}
              </div>
              <button
                className="btn btn-danger"
                disabled={busy}
                onClick={() => remove(authorityId, providerValue, subjectValue)}
              >
                Unlink
              </button>
            </li>
            );
          })}
        </ul>
      ) : read ? (
        <p className="muted">No linked identities yet.</p>
      ) : loading ? (
        <p className="muted" role="status">Reading your linked identities…</p>
      ) : (
        <p className="muted" role="status">
          Your linked identities could not be read.{' '}
          <button type="button" className="inline-more" onClick={() => void dispatch(loadConnectionEdges())}>
            Try again
          </button>
        </p>
      )}
    </section>
  );

  return (
    <>
      <PaneGroup
        panes={[
          { id: 'edges', title: 'Linked identities', content: linkedPane },
        ]}
      />
    </>
  );
}
