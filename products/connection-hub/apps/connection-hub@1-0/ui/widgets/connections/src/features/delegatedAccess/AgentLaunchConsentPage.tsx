import { useEffect, useState } from 'react';
import { postOp } from '../../api/client';
import { placesInUse, type Place } from './launchPlaces';

const operation = 'project_agent_launch_consent';
const actionLabels = { run: 'Start agents', approve: 'Approve agent Cards', link: 'Add agents to the project' };
const actionVerbs = { run: 'start agents', approve: 'approve agent Cards', link: 'add agents to the project' };
type Action = keyof typeof actionLabels;
type Account = { runtime: 'claude-code' | 'codex'; account: string };
type Scope = { machines: string[]; accounts: Account[]; actions: Action[]; capacity: number; expires_at: string | null };
type Consent = { revision: number; version: string; scope: Scope | null };
type Machine = { host_id: string; label: string };
type Reply = { ok: boolean; consent?: Consent | null; eligible?: boolean; machines?: Machine[]; in_use?: Place[]; error?: string };


function localExpiry(value: string | null): string {
  if (!value) return '';
  const date = new Date(value);
  return new Date(date.getTime() - date.getTimezoneOffset() * 60_000).toISOString().slice(0, 16);
}

function selected<T>(list: T[], value: T, enabled: boolean): T[] {
  return enabled ? [...list, value] : list.filter((item) => item !== value);
}

function message(code?: string): string {
  if (code === 'agent_launch_consent_revision_conflict') return 'Consent changed in another window. Reload and review it before saving.';
  if (code === 'agent_launch_consent_selected_owner_required') return 'Select your own account in Project Settings to grant launch consent.';
  if (code === 'agent_launch_consent_expiry_invalid') return 'Choose a future expiry or leave it blank.';
  return 'Connection Hub could not save launch consent. Check your choices and try again.';
}

export function AgentLaunchConsentPage({ projectRef, projectName, onClose }: {
  projectRef: string; projectName: string; onClose: () => void;
}) {
  const [loaded, setLoaded] = useState(false);
  const [eligible, setEligible] = useState(false);
  const [machines, setMachines] = useState<Machine[]>([]);
  const [places, setPlaces] = useState<Place[] | null>(null);
  const [consent, setConsent] = useState<Consent | null>(null);
  const [machineIds, setMachineIds] = useState<string[]>([]);
  const [accounts, setAccounts] = useState<Account[]>([{ runtime: 'codex', account: '' }]);
  const [actions, setActions] = useState<Action[]>([]);
  const [capacity, setCapacity] = useState<number | null>(null);
  const [expiry, setExpiry] = useState('');
  const [saving, setSaving] = useState(false);
  const [confirmRevoke, setConfirmRevoke] = useState(false);
  const [notice, setNotice] = useState('');
  const [error, setError] = useState('');

  useEffect(() => {
    let active = true;
    postOp<Reply>(operation, { project_ref: projectRef, action: 'read' })
      .then((reply) => {
        if (!active) return;
        if (!reply.ok) { setError('Sign in to KDCube or reload to read launch consent.'); return; }
        const scope = reply.consent?.scope;
        setConsent(reply.consent ?? null);
        setEligible(reply.eligible === true);
        setMachines(reply.machines || []);
        setPlaces(Array.isArray(reply.in_use) ? reply.in_use : null);
        setMachineIds(scope?.machines.filter((id) => reply.machines?.some((machine) => machine.host_id === id)) ?? []);
        setAccounts(scope?.accounts ?? [{ runtime: 'codex', account: '' }]);
        setActions(scope?.actions ?? []);
        setCapacity(scope?.capacity ?? null);
        setExpiry(localExpiry(scope?.expires_at ?? null));
        setLoaded(true);
      })
      .catch(() => { if (active) setError('Connection Hub could not read launch consent. Reload to try again.'); });
    return () => { active = false; };
  }, [projectRef]);

  const missing = [
    !machineIds.length && 'a machine',
    accounts.some(({ account }) => !account.trim()) && 'a runtime account email for each row',
    !actions.length && 'an action',
    (!Number.isInteger(capacity) || (capacity ?? 0) < 1 || (capacity ?? 0) > 2147483647)
      && 'how many agents the coordinator may have running for you at once (at least 1)',
  ].filter(Boolean) as string[];
  const missingMessage = `Required to save: ${missing.join(', ')}.`;

  const apply = async (action: 'grant' | 'revoke') => {
    if (action === 'grant' && missing.length) return;
    setSaving(true);
    setNotice('');
    setError('');
    try {
      const request: Record<string, unknown> = { project_ref: projectRef, action, expected_revision: consent?.revision ?? 0 };
      if (action === 'grant') {
        request.scope = { machines: machineIds, accounts, actions, capacity,
          expires_at: expiry ? new Date(expiry).toISOString() : null };
      }
      const reply = await postOp<Reply>(operation, request);
      if (!reply.ok) { setError(message(reply.error)); return; }
      setConsent(reply.consent ?? null);
      setConfirmRevoke(false);
      if (action === 'revoke') {
        setMachineIds([]);
        setAccounts([{ runtime: 'codex', account: '' }]);
        setActions([]);
        setCapacity(null);
        setExpiry('');
      }
      setNotice(action === 'grant' ? 'Launch consent saved.' : 'Launch consent revoked.');
    } catch {
      setError(message());
    } finally {
      setSaving(false);
    }
  };

  const revokeControl = consent?.scope && (confirmRevoke
    ? <span className="revoke-confirm">
      <span className="revoke-confirm__q">
        Revoke launch consent? This removes the coordinator's permission to {consent.scope.actions.map((action) => actionVerbs[action]).join(' or ')}.
      </span>
      <button type="button" className="btn btn-danger" disabled={saving} onClick={() => void apply('revoke')}>Confirm</button>
      <button type="button" className="btn btn-ghost" disabled={saving} onClick={() => setConfirmRevoke(false)}>Cancel</button>
    </span>
    : <button type="button" className="btn btn-danger" disabled={saving}
      onClick={() => setConfirmRevoke(true)}>Revoke consent</button>);

  return <div className="page claim-page">
    <section className="card claim-card agent-launch-consent">
      <button type="button" className="btn btn-ghost" onClick={onClose}>Back to Connections</button>
      <h1>Delegate agent launches</h1>
      {projectName && <p className="agent-launch-project">{projectName} project</p>}
      {loaded && !consent?.scope && <p className="agent-launch-status">No launch consent granted.</p>}
      {loaded && !eligible && <p>Select your KDCube account in the project’s settings to grant consent.</p>}
      {eligible && <form onSubmit={(event) => { event.preventDefault(); void apply('grant'); }}>
        <p>The current coordinator can start, approve, or add agents within the actions and limits you select.</p>
        <fieldset disabled={saving}>
          <legend>Machines on this project</legend>
          {machines.length === 0 && <p>Attach one of your machines to the project to continue.</p>}
          <div className="agent-launch-options">{machines.map((machine) => <label key={machine.host_id}>
            <input type="checkbox" checked={machineIds.includes(machine.host_id)}
              onChange={(event) => setMachineIds(selected(machineIds, machine.host_id, event.target.checked))} />
            {machine.label || machine.host_id}
          </label>)}</div>
        </fieldset>
        <fieldset disabled={saving}>
          <legend>Runtime accounts</legend>
          {accounts.map((account, index) => <div key={index} className="agent-launch-account">
            <select aria-label={`Runtime ${index + 1}`} value={account.runtime}
              onChange={(event) => setAccounts(accounts.map((item, at) => at === index
                ? { ...item, runtime: event.target.value as Account['runtime'] } : item))}>
              <option value="codex">Codex</option>
              <option value="claude-code">Claude Code</option>
            </select>
            <input type="email" aria-label={`Account email ${index + 1}`} placeholder="Account email" required value={account.account}
              onChange={(event) => setAccounts(accounts.map((item, at) => at === index
                ? { ...item, account: event.target.value } : item))} />
            {accounts.length > 1 && <button type="button" className="btn btn-ghost"
              onClick={() => setAccounts(accounts.filter((_item, at) => at !== index))}>Remove account</button>}
          </div>)}
          <button type="button" className="btn btn-ghost" disabled={accounts.length >= 100}
            onClick={() => setAccounts([...accounts, { runtime: 'codex', account: '' }])}>Add account</button>
        </fieldset>
        <fieldset disabled={saving}>
          <legend>Allowed actions</legend>
          {actions.includes('approve') && <p>Card approvals use the standard Project Board worker role.</p>}
          <div className="agent-launch-options">{(Object.keys(actionLabels) as Action[]).map((action) => <label key={action}>
            <input type="checkbox" checked={actions.includes(action)}
              onChange={(event) => setActions(selected(actions, action, event.target.checked))} />
            {actionLabels[action]}
          </label>)}</div>
        </fieldset>
        <div className="agent-launch-limits">
          <label>Agents the coordinator may have running for you at once
            <input type="number" min={1} max={2147483647} step={1} required value={capacity ?? ''}
              aria-describedby="agent-launch-capacity-help"
              disabled={saving} onChange={(event) => setCapacity(event.target.value === '' ? null : event.target.valueAsNumber)} />
            <small id="agent-launch-capacity-help">
              Counts every agent the coordinator started for you from the board that still runs, and a start that
              waits for your sign-in or approval. {placesInUse(places, capacity)}
            </small>
          </label>
          <label>Expires at (optional, local time)
            <input type="datetime-local" value={expiry} disabled={saving} onChange={(event) => setExpiry(event.target.value)} />
          </label>
        </div>
        {missing.length > 0 && <p id="agent-launch-required">{missingMessage}</p>}
        <div className="agent-launch-actions">
          <button type="submit" className="btn" disabled={saving || missing.length > 0}
            aria-describedby={missing.length ? 'agent-launch-required' : undefined}>Save consent</button>
          {revokeControl}
        </div>
      </form>}
      {!eligible && revokeControl}
      {notice && <p role="status">{notice}</p>}
      {error && <p role="alert" className="error">{error}</p>}
      {consent?.scope && <small className="agent-launch-status">Consent version {consent.version}</small>}
    </section>
  </div>;
}
