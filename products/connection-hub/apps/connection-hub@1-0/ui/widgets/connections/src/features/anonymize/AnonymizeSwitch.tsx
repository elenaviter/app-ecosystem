import { useEffect, useState } from 'react'

import { anonymizeOn, setAnonymize, subscribeAnonymize } from './anonymizeState'

export const ANONYMIZE_LABEL = 'Anonymize'
export const ANONYMIZE_HINT = 'Shows stand-ins for every email, GitHub account and repository, here and on the board, until you turn it off. Only what is shown changes; nothing stored does.'

/** W1347: the person's own switch, on their card. It is theirs only: it lives in their browser, not in the project. */
export function AnonymizeSwitch() {
  const [on, setOn] = useState(anonymizeOn())
  useEffect(() => subscribeAnonymize(setOn), [])
  return <label className="anonymize-switch" title={ANONYMIZE_HINT}>
    <input type="checkbox" role="switch" checked={on} aria-checked={on} onChange={(event) => setAnonymize(event.target.checked)} />
    <span>{ANONYMIZE_LABEL}</span>
    <small>{on ? 'On: stand-ins are shown for emails, GitHub accounts and repositories.' : 'For recordings and demos.'}</small>
  </label>
}
