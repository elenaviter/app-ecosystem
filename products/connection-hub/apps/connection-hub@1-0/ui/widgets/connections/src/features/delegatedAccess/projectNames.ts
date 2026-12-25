/**
 * W1150 part 2: a project's access card is titled by the project's name, never its reference.
 *
 * A project's access card is a credentialless Control card the board created; its stored label is the
 * project's reference (`work:project:…`), and nothing in the card carries the name. The board knows the
 * person's own projects, so it passes `project_names`, a small `{reference: name}` map, each time it opens
 * this panel. The panel keeps what it was told for the browser session (a name is not a card focus: W1150's
 * rule that a plain reopen forgets the focused card does not apply) and never asks for names itself.
 */

const STORAGE_KEY = 'connection-hub.project-names';
const MAX_NAMES = 200;
const MAX_NAME_LENGTH = 200;
const PROJECT_REF = /^work:project:[A-Za-z0-9._-]{1,200}$/;

let known: Record<string, string> | null = null;

function storage(): Storage | null {
  try {
    return typeof window === 'undefined' ? null : window.sessionStorage;
  } catch {
    return null;
  }
}

function load(): Record<string, string> {
  if (known) return known;
  known = {};
  try {
    const raw = storage()?.getItem(STORAGE_KEY);
    if (raw) known = sanitize(JSON.parse(raw));
  } catch {
    known = {};
  }
  return known;
}

/** Keep only `work:project:` references mapped to short, non-empty names. */
export function sanitize(value: unknown): Record<string, string> {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return {};
  const out: Record<string, string> = {};
  for (const [ref, name] of Object.entries(value as Record<string, unknown>)) {
    if (Object.keys(out).length >= MAX_NAMES) break;
    if (!PROJECT_REF.test(ref) || typeof name !== 'string') continue;
    const clean = name.trim().slice(0, MAX_NAME_LENGTH);
    if (clean) out[ref] = clean;
  }
  return out;
}

/** Merge the names an open carried (a JSON object, as the board sends it). A malformed value changes nothing. */
export function rememberProjectNames(raw: string | undefined | null): void {
  if (!raw) return;
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    console.warn('code=hub_project_names_unreadable step=parse');
    return;
  }
  const names = sanitize(parsed);
  if (!Object.keys(names).length) return;
  known = { ...load(), ...names };
  try {
    storage()?.setItem(STORAGE_KEY, JSON.stringify(known));
  } catch {
    // Private mode: the names last for this page only.
  }
}

/** The project's name when the panel was told it, or ''. */
export function projectNameFor(ref: string | undefined | null): string {
  return ref ? load()[ref] || '' : '';
}

export function isProjectRef(value: string | undefined | null): boolean {
  return PROJECT_REF.test(String(value || ''));
}

/** For tests: forget everything. */
export function resetProjectNames(): void {
  known = null;
  try {
    storage()?.removeItem(STORAGE_KEY);
  } catch {
    // nothing to forget
  }
}
