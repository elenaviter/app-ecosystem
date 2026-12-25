import { LOST_CHANGE } from '../../api/lostRead.ts';

/** What a decision that failed says. A server that is away for a moment (it is reloaded, or can't be reached) answers
 *  with no sentence of its own; the person's request is still open, so the same button works again afterwards. */
export const CONSENT_SERVER_AWAY = "Connection Hub isn't answering right now. Your choices are still here: wait a moment, then try again.";
export const DECISION_UNKNOWN = 'The connection dropped, and this request is closed now. Look in the program that asked whether it went through.';
function answerLost(error: unknown): boolean {
  const { code, status } = (error && typeof error === 'object' ? error : {}) as { code?: unknown; status?: unknown };
  return error instanceof TypeError || (error instanceof Error && error.message === LOST_CHANGE) || (!code && [502, 503, 504].includes(Number(status)));
}
export function decisionProblem(error: unknown): string {
  return answerLost(error) ? CONSENT_SERVER_AWAY : error instanceof Error ? error.message : String(error);
}

/** How long the page waits before it sends a decision again whose answer was lost. */
export const DECIDE_AGAIN_MS = 1500;

/** Send a decision; when its answer is lost, send exactly the same once more. The server decides a request once and
 *  answers a repeat with what it decided. Where it can't, it says that the request is gone: then the first one may have
 *  counted, and the person hears that instead of "expired". */
export async function decideThroughDrop<T>(send: () => Promise<T>, waitMs = DECIDE_AGAIN_MS): Promise<T> {
  try {
    return await send();
  } catch (first) {
    if (!answerLost(first)) throw first;
    await new Promise<void>((resolve) => { setTimeout(resolve, waitMs); });
    try {
      return await send();
    } catch (again) {
      if ((again as { code?: unknown } | null)?.code === 'oauth_consent_draft_unavailable') throw new Error(DECISION_UNKNOWN);
      throw again;
    }
  }
}
