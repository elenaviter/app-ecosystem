/** An owner's Save refused because the app's Control moved past the Card's binding.
 *  The server pins a Card to the live Control on Save, so this code reaches the
 *  editor only when the Control changed again between the read and the commit. The
 *  editor retries once and, if that is refused too, says so in plain words: never
 *  the code (W240). */
export const CONTROL_REVISION_CONFLICT = 'agent_capability_control_revision_conflict';

export const CONTROL_CHANGED_MESSAGE =
  "The app's settings for this agent changed while you were editing. Your choices are kept; press Save again.";

export function isControlRevisionConflict(result: { ok?: boolean; error?: string } | null | undefined): boolean {
  return result?.ok === false && result.error === CONTROL_REVISION_CONFLICT;
}

/** Sends a Save, and once more when the Control moved under it. */
export async function saveRetryingControlChange<T extends { ok?: boolean; error?: string }>(
  send: () => Promise<T>,
): Promise<T> {
  const first = await send();
  return isControlRevisionConflict(first) ? send() : first;
}
