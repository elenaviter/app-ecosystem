import { useEffect } from 'react';
import { useAppDispatch, useAppSelector } from '../../app/hooks';
import {
  appliedSummary,
  applyDigest,
  previewRows,
  refusalMessage,
  type ControlCardRow,
} from './controlCardsModel';
import { applyMigration, dryRunMigration, loadControlCards } from './controlCardsSlice';

function CardTable({ rows, empty, showOwner }: { rows: ControlCardRow[]; empty: string; showOwner?: boolean }) {
  if (!rows.length) return <p className="muted">{empty}</p>;
  return (
    <table className="control-cards-table">
      <thead>
        <tr>
          <th>Control</th>
          <th>Issuer</th>
          {showOwner ? <th>Owner</th> : <th>Held by</th>}
          <th>Revision</th>
          <th>Agent Cards</th>
        </tr>
      </thead>
      <tbody>
        {rows.map((row) => (
          <tr key={row.control_id}>
            <td>
              <div>{row.label || row.control_id}</div>
              <code className="muted">{row.control_id}</code>
            </td>
            <td>
              <div>{row.issuer_ref}</div>
              <span className="muted">{row.issuer_kind}</span>
            </td>
            <td>{showOwner ? <code>{row.owner}</code> : row.holder === 'application' ? 'its application' : row.holder}</td>
            <td>{row.revision ?? ''}</td>
            <td>
              {row.bound_agent_cards ?? 0}
              {row.unused ? <span className="badge">not used yet</span> : null}
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function MigrationPanel() {
  const dispatch = useAppDispatch();
  const { report, reviewedDigest, busy, migrationError } = useAppSelector((s) => s.controlCards);
  const rows = previewRows(report);
  const digest = applyDigest(report) && applyDigest(report) === reviewedDigest ? reviewedDigest : '';
  const refusal = refusalMessage(report);
  const applied = appliedSummary(report);

  const apply = async () => {
    await dispatch(applyMigration(digest));
    void dispatch(loadControlCards());
  };

  return (
    <div className="control-cards-migration">
      <div className="form-title">Move per-user copies to the shared Control</div>
      <p className="muted">
        A dry run lists each person's own copy of an agent's descriptor Control and what moving their Agent Cards to
        the agent's one shared Control changes for them. Apply moves exactly what the dry run showed; if any Card
        changed since, nothing is applied and the dry run must be repeated.
      </p>
      <div className="row-actions">
        <button className="btn" type="button" disabled={busy} onClick={() => void dispatch(dryRunMigration())}>
          {busy && !digest ? 'Running…' : 'Dry run'}
        </button>
        <button className="btn btn-danger" type="button" disabled={busy || !digest} onClick={() => void apply()}
          title={digest ? `Applies the reviewed dry run ${digest.slice(0, 19)}…` : 'Run a dry run first'}>
          Apply
        </button>
      </div>
      {migrationError ? <div className="error" role="alert">{migrationError}</div> : null}
      {refusal ? <div className="error" role="alert">{refusal}</div> : null}
      {applied ? <div className="notice success">{applied}</div> : null}
      {report && report.ok === true ? (
        <>
          <p className="muted">
            {report.per_user_copies ?? 0} per-user cop{report.per_user_copies === 1 ? 'y' : 'ies'},{' '}
            {report.shared_controls ?? 0} shared Control{report.shared_controls === 1 ? '' : 's'}
            {report.shared_to_publish?.length ? `; the apply first publishes: ${report.shared_to_publish.join(', ')}` : ''}
            {report.report_digest ? <> · dry run <code>{report.report_digest.slice(0, 19)}…</code></> : null}
          </p>
          {rows.length ? (
            <table className="control-cards-table">
              <thead>
                <tr>
                  <th>Agent and owner</th>
                  <th>Agent Cards</th>
                  <th>What changes for the owner</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((row) => (
                  <tr key={row.key}>
                    <td>
                      <div>{row.agent}</div>
                      <code className="muted">{row.owner}</code>
                      {row.administratorEdited ? <span className="badge">administrator's edits are not carried over</span> : null}
                    </td>
                    <td>
                      {row.boundAgentCards} bound
                      {row.expiredAgentCards ? `, ${row.expiredAgentCards} expired (left unrenewed)` : ''}
                    </td>
                    <td>
                      {row.skipped ? <div className="muted">Kept: {row.skipped}.</div> : null}
                      {!row.skipped && !row.lines.length ? <span className="muted">Nothing: same as the shared Control.</span> : null}
                      {row.lines.map((line) => (
                        <div key={line.field} className="control-cards-change">
                          <strong>{line.field}:</strong>
                          {line.gains.length ? <span className="gain"> gains {line.gains.join(', ')}</span> : null}
                          {line.loses.length ? <span className="lose"> loses {line.loses.join(', ')}</span> : null}
                          {line.changed.length ? <span> differ: {line.changed.join(', ')}</span> : null}
                        </div>
                      ))}
                      {row.problems.map((problem) => <div key={problem} className="lose">{problem}</div>)}
                      {row.connectorsLost.length ? (
                        <div className="lose">Own connectors lost: {row.connectorsLost.join(', ')}</div>
                      ) : null}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          ) : <p className="muted">No per-user copies to move.</p>}
        </>
      ) : null}
    </div>
  );
}

export function ControlCardsPanel() {
  const dispatch = useAppDispatch();
  const { list, loading, error } = useAppSelector((s) => s.controlCards);
  useEffect(() => {
    void dispatch(loadControlCards());
  }, [dispatch]);

  if (loading && !list) return <section className="card"><p className="muted">Loading Control Cards…</p></section>;
  return (
    <>
      {error ? <div className="error" role="alert">{error}</div> : null}
      {list?.native ? (
        <section className="card">
          <div className="form-title">KDCube native Control Cards</div>
          <p className="muted">Each agent's descriptor Control. Platform administrators only.</p>
          <h3>Shared, one per agent</h3>
          <CardTable rows={list.native.shared} empty="No shared descriptor Controls yet." />
          <h3>Per-user copies</h3>
          <CardTable rows={list.native.copies} empty="No per-user copies left." showOwner />
          <MigrationPanel />
        </section>
      ) : null}
      <section className="card">
        <div className="form-title">Control Cards managed by apps</div>
        <CardTable rows={list?.managed ?? []} empty="No Control Cards you can see." />
      </section>
    </>
  );
}
