import { InfoMark } from '../../components/InfoMark';

const HELP = 'This agent can use the accounts that owners and admins of its project let the team use, only as far as the '
  + 'project allows for each account.';

export function ProjectAccountsSwitch({ on, disabled, onChange }: {
  on: boolean; disabled?: boolean; onChange: (on: boolean) => void;
}) {
  return <div className="project-accounts-switch" data-testid="project-accounts-switch">
    <label>
      <input type="checkbox" checked={on} disabled={disabled} onChange={(event) => onChange(event.target.checked)} />
      Accounts of the project
    </label>
    <InfoMark text={HELP} />
  </div>;
}
