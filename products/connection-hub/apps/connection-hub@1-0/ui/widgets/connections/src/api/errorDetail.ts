/** The sentence a refused call shows (2026-09-28): the server's own words,
 *  never its raw JSON body. OAuth routes answer `error_description`, others
 *  `message` or `detail`; only a body without any of them shows as text. */
const HIDDEN_OPERATION = /^Bundle operation \S+ is not visible to this user$/;

/** What a person reads when a deployment keeps an operation for a higher account level or role. The platform's own
 *  text names the operation, which means nothing to them. */
export const OPERATION_NOT_ALLOWED = "You can't do this here. An administrator can.";

export function errorDetail(parsed: unknown, fallback: string): string {
  if (parsed && typeof parsed === 'object') {
    const body = parsed as Record<string, unknown>;
    for (const key of ['error_description', 'message', 'detail']) {
      const value = body[key];
      if (typeof value === 'string' && value.trim()) {
        return HIDDEN_OPERATION.test(value.trim()) ? OPERATION_NOT_ALLOWED : value.trim();
      }
    }
    if (typeof body.error === 'string' && body.error.trim()) return body.error.trim();
  }
  return fallback;
}
