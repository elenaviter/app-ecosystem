import { useId } from 'react';

export const SWITCH_NAME = 'Accounts and outside servers of the project';
/** Always in sight: this yes counts for what is shared later too. */
export const SWITCH_WORDS = 'This agent may use what an admin shares with the project, now or later, and only as far as they allow. '
  + "You can switch this off at any time on this agent's card.";

export function ProjectAccountsSwitch({ on, disabled, onChange }: {
  on: boolean; disabled?: boolean; onChange: (on: boolean) => void;
}) {
  const words = useId();
  return <div className="project-accounts-switch" data-testid="project-accounts-switch">
    <label>
      <input type="checkbox" checked={on} disabled={disabled} aria-describedby={words} onChange={(event) => onChange(event.target.checked)} />
      {SWITCH_NAME}
    </label>
    <p id={words} className="muted">{SWITCH_WORDS}</p>
  </div>;
}
