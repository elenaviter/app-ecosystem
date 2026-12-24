import { LOST_CHANGE } from '../../api/lostRead.ts';

/** What a decision that failed says. A server that is away for a moment (it is reloaded, or can't be reached) answers
 *  with no sentence of its own; the person's request is still open, so the same button works again afterwards. */
export const CONSENT_SERVER_AWAY = "Connection Hub isn't answering right now. Your choices are still here: wait a moment, then try again.";
export function decisionProblem(error: unknown): string {
  const { code, status } = (error && typeof error === 'object' ? error : {}) as { code?: unknown; status?: unknown };
  const away = error instanceof TypeError || (error instanceof Error && error.message === LOST_CHANGE) || (!code && [502, 503, 504].includes(Number(status)));
  return away ? CONSENT_SERVER_AWAY : error instanceof Error ? error.message : String(error);
}
