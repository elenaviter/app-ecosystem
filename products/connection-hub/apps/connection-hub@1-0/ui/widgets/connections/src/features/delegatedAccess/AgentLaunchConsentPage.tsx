import { useEffect, useState } from 'react';
import { postOp } from '../../api/client';
import { ConfirmDialog } from '../../components/ConfirmDialog';
import { InfoMark } from '../../components/InfoMark';
import { announceLaunchConsent } from './launchConsentChanged';
import { placesInUse, type Place } from './launchPlaces';

const operation = 'project_agent_launch_consent';
const actionLabels = { run: 'Start agents', approve: 'Approve agent Cards', link: 'Add agents to the project',
  hand_over: 'Hand over the coordinator role', rotate_shared: 'Replace agents that work in several projects' };
const actionVerbs = { run: 'start agents', approve: 'approve agent Cards', link: 'add agents to the project',
  hand_over: 'hand over the coordinator role', rotate_shared: 'replace agents that work in several projects' };
// Each is offered only when the project's host says so, and never stands without one of the first three.
const offered = ['hand_over', 'rotate_shared'] as const;
const needsOffer = (action: string) => (offered as readonly string[]).includes(action);
type Action = keyof typeof actionLabels;
type Account = { runtime: 'claude-code' | 'codex'; account: string };
type Scope = { machines: string[]; accounts: Account[]; actions: Action[]; capacity: number; expires_at: string | null };
type Consent = { revision: number; version: string; scope: Scope | null };
type Machine = { host_id: string; label: string };
type Reply = { ok: boolean; consent?: Consent | null; eligible?: boolean; machines?: Machine[]; in_use?: Place[];
  may_hand_over?: boolean; may_rotate_shared?: boolean; error?: string };

// W2438: every field says what it does behind an info mark, and the form's own small acts are icons with a tooltip.
const help = {
  machines: 'The coordinator may start agents for you only on the machines you tick.',
  accounts: 'The AI accounts your agents may use, each with its program and its email. An agent on any other account is refused.',
  actions: 'Start runs a new agent. Approve gives it the standard Project Board worker Card. Add puts it in the project. '
    + 'Tick all three and a started agent joins with nothing for you to press.',
  handOver: 'The coordinator can make another of your agents coordinator, for example before its week runs out. '
    + 'You get a message each time, and Make coordinator moves the role back.',
  rotateShared: 'When one of your agents works in this project and in others, a new agent of yours can take over from it in '
    + 'all of them at once, with nothing for you to press. The new one gets no more rights here than the old one has. '
    + 'Each of those projects needs this tick.',
  capacity: 'Counts every agent the coordinator started for you from the board that still runs, and a start that '
    + 'waits for your sign-in or approval. When all places are taken, the coordinator can start no more until one is free.',
  expires: 'From this time the coordinator can no longer start, approve or add agents for you. Agents already running keep '
    + 'running. Leave it blank for no end.',
};
const icons = {
  trash: 'M3 4.5h10M6.5 4.5V3h3v1.5M4.5 4.5l.5 8.5h6l.5-8.5M7 7v3.5M9 7v3.5',
  tick: 'M3.5 8.5l3 3 6-6',
  plus: 'M8 3.5v9M3.5 8h9',
};

function Icon({ name }: { name: keyof typeof icons }) {
  return <svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true">
    <path d={icons[name]} fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" />
  </svg>;
}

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
  if (code === 'agent_launch_consent_selected_owner_required') return 'Open the project\'s settings on the board to lend your machines, then save again.';
  if (code === 'agent_launch_consent_hand_over_not_allowed') return 'Only a project admin can allow handing over the coordinator role. Untick it, then save again.';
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
  const [offers, setOffers] = useState<string[]>([]);
  const [capacity, setCapacity] = useState<number | null>(null);
  const [expiry, setExpiry] = useState('');
  const [saving, setSaving] = useState(false);
  const [confirmRevoke, setConfirmRevoke] = useState(false);
  const [removing, setRemoving] = useState<number | null>(null);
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
        const open = offered.filter((action) => reply[`may_${action}`] === true) as string[];
        setOffers(open);
        setActions((scope?.actions ?? []).filter((action) => !needsOffer(action) || open.includes(action)));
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
    !actions.some((action) => !needsOffer(action)) && (actions.length
      ? `one more action (${actions.includes('hand_over') ? 'handing over' : 'replacing agents'} goes with starting, approving or adding agents)` : 'an action'),
    (!Number.isInteger(capacity) || (capacity ?? 0) < 1 || (capacity ?? 0) > 2147483647)
      && 'how many agents the coordinator may have running for you at once (at least 1)',
  ].filter(Boolean) as string[];
  const missingMessage = `Required to save: ${missing.join(', ')}.`;

  const removeAccount = (index: number) => {
    setAccounts(accounts.filter((_item, at) => at !== index));
    setRemoving(null);
  };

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
      announceLaunchConsent(projectRef, action === 'grant' ? 'granted' : 'revoked');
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
      {loaded && !eligible && <p>Open the project’s settings on the board to lend your machines.</p>}
      {eligible && <form onSubmit={(event) => { event.preventDefault(); void apply('grant'); }}>
        <p>The project’s coordinator, which may be another person’s agent, can start agents on your computer and give them work.
          They run as you: they can open your files there and use your account.</p>
        <fieldset disabled={saving}>
          <legend>Machines on this project<InfoMark text={help.machines} /></legend>
          {machines.length === 0 && <p>Attach one of your machines to the project to continue.</p>}
          <div className="agent-launch-options">{machines.map((machine) => <label key={machine.host_id}>
            <input type="checkbox" checked={machineIds.includes(machine.host_id)}
              onChange={(event) => setMachineIds(selected(machineIds, machine.host_id, event.target.checked))} />
            {machine.label || machine.host_id}
          </label>)}</div>
        </fieldset>
        <fieldset disabled={saving}>
          <legend>Runtime accounts<InfoMark text={help.accounts} /></legend>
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
            {accounts.length > 1 && <button type="button" className="icon-btn icon-btn--danger"
              title="Remove account" aria-label={`Remove account ${account.account.trim() || index + 1}`}
              onClick={() => (account.account.trim() ? setRemoving(index) : removeAccount(index))}><Icon name="trash" /></button>}
          </div>)}
          <button type="button" className="icon-btn" title="Add account" aria-label="Add account" disabled={accounts.length >= 100}
            onClick={() => setAccounts([...accounts, { runtime: 'codex', account: '' }])}><Icon name="plus" /></button>
        </fieldset>
        <fieldset disabled={saving}>
          <legend>Allowed actions<InfoMark text={help.actions} /></legend>
          <div className="agent-launch-options">{(Object.keys(actionLabels) as Action[]).filter((action) => !needsOffer(action) || offers.includes(action)).map((action) => <label key={action}>
            <input type="checkbox" checked={actions.includes(action)}
              onChange={(event) => setActions(selected(actions, action, event.target.checked))} />
            {actionLabels[action]}
            {action === 'hand_over' && <InfoMark text={help.handOver} />}
            {action === 'rotate_shared' && <InfoMark text={help.rotateShared} />}
          </label>)}</div>
        </fieldset>
        <div className="agent-launch-limits">
          <div className="agent-launch-field">
            <span><label htmlFor="agent-launch-capacity">Agents the coordinator may have running for you at once</label>
              <InfoMark text={help.capacity} /></span>
            <input id="agent-launch-capacity" type="number" min={1} max={2147483647} step={1} required value={capacity ?? ''}
              aria-describedby={places ? 'agent-launch-capacity-places' : undefined}
              disabled={saving} onChange={(event) => setCapacity(event.target.value === '' ? null : event.target.valueAsNumber)} />
            {places && <small id="agent-launch-capacity-places">{placesInUse(places, capacity)}</small>}
          </div>
          <div className="agent-launch-field">
            <span><label htmlFor="agent-launch-expires">Expires at (optional, local time)</label>
              <InfoMark text={help.expires} /></span>
            <input id="agent-launch-expires" type="datetime-local" value={expiry} disabled={saving}
              onChange={(event) => setExpiry(event.target.value)} />
          </div>
        </div>
        {missing.length > 0 && <p id="agent-launch-required">{missingMessage}</p>}
        <div className="agent-launch-actions">
          <button type="submit" className="icon-btn icon-btn--save" title="Save consent" aria-label="Save consent"
            disabled={saving || missing.length > 0}
            aria-describedby={missing.length ? 'agent-launch-required' : undefined}><Icon name="tick" /></button>
          {revokeControl}
        </div>
      </form>}
      <ConfirmDialog open={removing !== null} tone="danger" confirmLabel="Remove"
        title={`Remove ${removing === null ? 'this account' : accounts[removing]?.account.trim() || 'this account'}?`}
        body="The coordinator can no longer start agents on it once you save."
        onConfirm={() => { if (removing !== null) removeAccount(removing); }} onCancel={() => setRemoving(null)} />
      {!eligible && revokeControl}
      {notice && <p role="status">{notice}</p>}
      {error && <p role="alert" className="error">{error}</p>}
      {consent?.scope && <small className="agent-launch-status">Consent version {consent.version}</small>}
    </section>
  </div>;
}
