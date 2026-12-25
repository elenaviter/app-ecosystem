import { InfoMark } from '../../components/InfoMark';

const HELP = 'This agent can use the accounts that owners and admins of its project let the team use, only as far as the '
  + 'project allows for each account.';

/** ``approval``: a new agent's project isn't known yet, nor whether it uses accounts. */
export function ProjectAccountsSwitch({ on, approval, disabled, onChange }: {
  on: boolean; approval?: boolean; disabled?: boolean; onChange: (on: boolean) => void;
}) {
  return <div className="project-accounts-switch" data-testid="project-accounts-switch">
    <label>
      <input type="checkbox" checked={on} disabled={disabled} onChange={(event) => onChange(event.target.checked)} />
      Accounts of the project{approval ? ', if it uses any' : ''}
    </label>
    <InfoMark text={HELP} />
  </div>;
}
