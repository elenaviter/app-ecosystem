import { InfoMark } from '../../components/InfoMark';

const HELP = 'This agent can use the accounts and MCP servers that owners and admins of its project let the team use, only '
  + 'as far as the project allows for each.';

/** ``perhaps``: the project uses no accounts now, or a new agent's project isn't known yet. */
export function ProjectAccountsSwitch({ on, perhaps, disabled, onChange }: {
  on: boolean; perhaps?: boolean; disabled?: boolean; onChange: (on: boolean) => void;
}) {
  return <div className="project-accounts-switch" data-testid="project-accounts-switch">
    <label>
      <input type="checkbox" checked={on} disabled={disabled} onChange={(event) => onChange(event.target.checked)} />
      Accounts of the project{perhaps ? ', if it uses any' : ''}
    </label>
    <InfoMark text={HELP} />
  </div>;
}
