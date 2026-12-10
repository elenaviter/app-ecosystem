/**
 * W1347 (the operator, 10 Dec 2026 about 10:10Z: "in our ui we must make the hidden control "anonymize" (toggle) which
 * the agents will 'press' before make video (or me before showing someone the UI). it will then turn the emails shown
 * anywhere to some fake emails (but consistently). same for github acc name and repo name").
 *
 * The contract, shared with Connection Hub by configuration only (each app carries its own copy; neither imports the
 * other, the 9 Dec direction): one browser-storage key on the KDCube frame origin, ANONYMIZE_KEY, holding
 * {"on": boolean, "salt": "<hex>"}; stand-ins are a salted FNV-1a hash of the kind and the real value, so the same
 * value is the same stand-in on every screen, in both apps and after a reload, and a viewer can't confirm a guess
 * without the salt. ANONYMIZE_VECTOR pins it in both apps' tests. Only what is shown changes; nothing stored does.
 */

export const ANONYMIZE_KEY = 'kdcube.display.anonymize'

export interface AnonymizeSetting { on: boolean; salt: string }
export type ValueKind = 'email' | 'login' | 'repo'

interface PreferenceStorage { getItem: (key: string) => string | null; setItem: (key: string, value: string) => void }

const SALT = /^[0-9a-f]{16,64}$/

export function newSalt(): string {
  const bytes = new Uint8Array(16)
  globalThis.crypto.getRandomValues(bytes)
  return Array.from(bytes, (byte) => byte.toString(16).padStart(2, '0')).join('')
}

/** The person's setting in this browser; off when nothing (or nothing valid) is stored. */
export function readAnonymize(storage: PreferenceStorage | undefined = globalThis.localStorage): AnonymizeSetting {
  try {
    const value = JSON.parse(storage?.getItem(ANONYMIZE_KEY) || 'null')
    if (value && typeof value === 'object' && SALT.test(String(value.salt || ''))) return { on: value.on === true, salt: value.salt }
  } catch {
    // an unreadable value is the same as none
  }
  return { on: false, salt: '' }
}

/** Turning it on keeps the salt it had, so the stand-ins a film already showed stay the same. */
export function writeAnonymize(on: boolean, storage: PreferenceStorage | undefined = globalThis.localStorage): AnonymizeSetting {
  const held = readAnonymize(storage)
  const next = { on, salt: held.salt || newSalt() }
  try { storage?.setItem(ANONYMIZE_KEY, JSON.stringify(next)) } catch { /* private mode: on for this page only */ }
  return next
}

function fnv1a(text: string, seed: number): number {
  let hash = seed >>> 0
  for (let index = 0; index < text.length; index += 1) {
    hash ^= text.charCodeAt(index)
    hash = Math.imul(hash, 0x01000193) >>> 0
  }
  return hash
}

function tag(salt: string, kind: ValueKind, value: string): string {
  const text = `${salt}\u0000${kind}\u0000${value}`
  return (fnv1a(text, 0x811c9dc5).toString(16).padStart(8, '0') + fnv1a(text, 0x9e3779b9).toString(16).padStart(8, '0')).slice(0, 6)
}

/** The stand-in for one real value: person-<6>@example.com, acct-<6>, <owner stand-in>/repo-<6>. */
export function standIn(kind: ValueKind, real: string, salt: string): string {
  const value = real.trim().toLowerCase()
  if (kind === 'email') return `person-${tag(salt, kind, value)}@example.com`
  if (kind === 'login') return `acct-${tag(salt, kind, value)}`
  const [owner, ...rest] = value.split('/')
  return `${standIn('login', owner, salt)}/repo-${tag(salt, kind, rest.length ? value : owner)}`
}

/** Both apps' tests check these exact outputs. */
export const ANONYMIZE_VECTOR = {
  salt: '00112233445566778899aabbccddeeff',
  cases: [
    { kind: 'email', real: 'Someone@Example.org' },
    { kind: 'login', real: 'octo-org' },
    { kind: 'repo', real: 'octo-org/widgets' },
  ] as { kind: ValueKind; real: string }[],
}

export const EMAIL = /[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}/g
const GITHUB_URL = /github\.com[/:]([A-Za-z0-9-]{1,39})\/([A-Za-z0-9._-]{1,100}?)(?:\.git)?(?=[/?#\s"')]|$)/g
const STAND_IN_LOGIN = /^acct-[0-9a-f]{6}$/
const LOGIN = /^[A-Za-z0-9](?:[A-Za-z0-9-]{1,38})$/
const REPO = /^([A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))\/([A-Za-z0-9._-]{1,100})$/

const EMAIL_KEYS = /(^|_)(email|account|owner|sender_label|principal_key|grantor)(_|$)/i
const LOGIN_KEYS = /^(login|github_login|owner|owner_login|organization|organisation|org|github_owner)$/i
const REPO_KEYS = /^(repository|full_name|repo|github_repository|repository_full_name)$/i

/** The real values one app has seen, by kind, with their stand-ins. */
export class Registry {
  readonly values = new Map<string, { kind: ValueKind; real: string }>()
  private pattern: RegExp | null = null
  salt: string
  constructor(salt: string) { this.salt = salt }

  add(kind: ValueKind, real: string): void {
    const value = real.trim()
    if (!value) return
    if (kind === 'login' && (!LOGIN.test(value) || value.length < 3)) return
    if (kind === 'repo' && !REPO.test(value)) return
    if (kind === 'repo') this.add('login', value.split('/')[0])
    const key = `${kind}:${kind === 'email' ? value.toLowerCase() : value}`
    if (this.values.has(key)) return
    this.values.set(key, { kind, real: value })
    this.pattern = null
  }

  /** Every email, GitHub URL and identity-keyed value in an operation's answer; the answer itself is not changed. */
  collect(answer: unknown, depth = 0): void {
    if (depth > 40 || answer === null || answer === undefined) return
    if (typeof answer === 'string') {
      for (const match of answer.matchAll(EMAIL)) this.add('email', match[0])
      for (const match of answer.matchAll(GITHUB_URL)) this.add('repo', `${match[1]}/${match[2]}`)
      return
    }
    if (Array.isArray(answer)) { for (const item of answer) this.collect(item, depth + 1); return }
    if (typeof answer !== 'object') return
    for (const [key, value] of Object.entries(answer as Record<string, unknown>)) {
      if (typeof value === 'string') {
        if (REPO_KEYS.test(key) && REPO.test(value)) this.add('repo', value)
        else if (LOGIN_KEYS.test(key) && !value.includes('@')) this.add('login', value)
        else if (EMAIL_KEYS.test(key) && value.includes('@')) this.add('email', value)
      }
      this.collect(value, depth + 1)
    }
  }

  /** The text with every known value, and any email or GitHub URL, as its stand-in. */
  scrub(text: string): string {
    if (!text) return text
    // Idempotent: the screen is scrubbed again after each change, its own included, so a stand-in is never re-hashed.
    let out = text.replace(GITHUB_URL, (whole, owner: string, name: string) => STAND_IN_LOGIN.test(owner) ? whole
      : whole.replace(`${owner}/${name}`, standIn('repo', `${owner}/${name}`, this.salt)))
    out = out.replace(EMAIL, (email) => (/@example\.com$/i.test(email) && /^person-[0-9a-f]{6}@/.test(email) ? email : standIn('email', email, this.salt)))
    const pattern = this.known()
    return pattern ? out.replace(pattern, (whole) => this.standInFor(whole)) : out
  }

  private standInFor(found: string): string {
    const repo = this.values.get(`repo:${found}`)
    if (repo) return standIn('repo', repo.real, this.salt)
    return standIn('login', found, this.salt)
  }

  /** Logins and repositories, longest first, case as shown (so "KDCube" the product stays when "kdcube" the org hides). */
  private known(): RegExp | null {
    if (this.pattern) return this.pattern
    const words = [...this.values.values()].filter((value) => value.kind !== 'email').map((value) => value.real)
      .sort((left, right) => right.length - left.length)
      .map((word) => word.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'))
    if (!words.length) return null
    this.pattern = new RegExp(`(?<![A-Za-z0-9_.@-])(?:${words.join('|')})(?![A-Za-z0-9_-]|\\.[A-Za-z0-9])`, 'g')
    return this.pattern
  }
}
