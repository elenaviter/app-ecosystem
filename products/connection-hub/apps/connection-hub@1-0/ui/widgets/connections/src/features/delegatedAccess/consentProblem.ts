import { LOST_CHANGE } from '../../api/lostRead.ts';

/** What a decision that failed says. A server that is away for a moment (it is reloaded, or can't be reached) answers
 *  with no sentence of its own; the person's request is still open, so the same button works again afterwards. */
export const CONSENT_SERVER_AWAY = "There is no answer right now. Your choices are still here: wait a moment, then try again.";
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
 *  answers a repeat with what it decided. */
export async function decideThroughDrop<T>(send: () => Promise<T>, waitMs = DECIDE_AGAIN_MS): Promise<T> {
  try {
    return await send();
  } catch (first) {
    if (!answerLost(first)) throw first;
    await new Promise<void>((resolve) => { setTimeout(resolve, waitMs); });
    return send();
  }
}
