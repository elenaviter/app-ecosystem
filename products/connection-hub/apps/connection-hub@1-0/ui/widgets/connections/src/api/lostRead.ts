/** A request the network lost before its answer came (a Wi-Fi change, a machine's network that changes) is not
 *  an answer of the server. fetch, and reading a body cut short, reject with a TypeError then, in the browser's own
 *  words ("Failed to fetch", "Load failed"), which no person can use. A server that is restarting answers through its
 *  gateway with 502, 503 or 504 and a raw page, which is no answer of the application either. */

/** What the page says when the lists could not be read, also after READ_AGAIN_MS. */
export const LOST_READ = 'The connection dropped, so this may be out of date. The page tries again by itself.';

/** A change whose answer was lost may still have been saved, so it is never sent again by itself. */
export const LOST_CHANGE = 'The connection dropped before the answer came. Look whether it was saved before you repeat it.';

/** How long the page waits before it asks again, once for each entry. */
export const READ_AGAIN_MS = [1000, 3000, 8000];

/** While a list is still missing, the page asks again this often, only while it is in view. */
export const MISSING_AGAIN_MS = 30_000;

const wait = (ms: number) => new Promise<void>((resolve) => { setTimeout(resolve, ms); });

const GATEWAY = [502, 503, 504];

function lost(cause: unknown): boolean {
  return cause instanceof TypeError || GATEWAY.includes(Number((cause as { status?: unknown } | null)?.status));
}

/** Run a read; one the network lost, or a gateway answered while the server restarts, is asked again; a refusal of the
 *  server never. */
export async function readThroughDrops<T>(read: () => Promise<T>, waits: number[] = READ_AGAIN_MS): Promise<T> {
  for (let i = 0; ; i += 1) {
    try {
      return await read();
    } catch (cause) {
      if (!lost(cause)) throw cause;
      if (i >= waits.length) throw new Error(LOST_READ);
      await wait(waits[i]);
    }
  }
}

/** The question before a change, for its token: it changes nothing, so one the network lost is asked once more after a
 *  second. A connection that broke while the page stood open is only noticed by the first call after it. */
export async function askAgainOnce<T>(ask: () => Promise<T>, after = READ_AGAIN_MS[0]): Promise<T> {
  try {
    return await ask();
  } catch (cause) {
    if (!lost(cause) || (cause as { worded?: boolean }).worded) throw cause;
    await wait(after);
    return ask();
  }
}

/** Run a change once; when its answer is lost, say so in words a person can act on. A sentence the server itself gave
 *  with a 502, 503 or 504 stays (``worded``). */
export async function changeOnce<T>(change: () => Promise<T>): Promise<T> {
  try {
    return await change();
  } catch (cause) {
    if (lost(cause) && !(cause as { worded?: boolean }).worded) throw new Error(LOST_CHANGE);
    throw cause;
  }
}
