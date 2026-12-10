import { ANONYMIZE_KEY, readAnonymize, Registry, writeAnonymize, type AnonymizeSetting } from './anonymize'
import { attachAnonymizer, type Anonymizer } from './anonymizeDom'

/**
 * W1347: the page's one Anonymize state. Real values are collected always, from every way data reaches this app
 * (review, point 1): operation answers (callOperation), the start-up config and its handshake, the
 * profile read, both event streams, and any window message. So turning the switch on hides what is already on screen.
 * Collecting reads only; nothing is changed or kept beyond this page. The screen is scrubbed only while it is on.
 */

let setting: AnonymizeSetting = { on: false, salt: '' }
const registry = new Registry('')
let screen: Anonymizer | null = null
let root: Element | null = null
const listeners = new Set<(on: boolean) => void>()
let started = false

function apply() {
  registry.salt = setting.salt
  if (setting.on && root && !screen) screen = attachAnonymizer(root, registry)
  if (!setting.on && screen) { screen.detach(); screen = null }
  for (const listener of listeners) listener(setting.on)
}

/** Every value seen, whatever its shape: a parsed answer, a JSON text, or plain text. */
export function collectShown(value: unknown): void {
  const before = registry.values.size
  if (typeof value === 'string') {
    try { registry.collect(JSON.parse(value)) } catch { registry.collect(value) }
  } else {
    registry.collect(value)
  }
  if (screen && registry.values.size !== before) screen.sweep()
}

export function anonymizeOn(): boolean { return setting.on }

export function setAnonymize(on: boolean): void {
  setting = writeAnonymize(on)
  apply()
}

export function subscribeAnonymize(listener: (on: boolean) => void): () => void {
  listeners.add(listener)
  return () => { listeners.delete(listener) }
}

/** Once, at start: the root the observer watches (the document body, so dialogs in portals are covered). */
export function startAnonymize(target: Element): void {
  root = target
  if (started) { apply(); return }
  started = true
  setting = readAnonymize()
  // The board (or another tab) turned it on or off: the same key on the same origin
  globalThis.addEventListener?.('storage', (event: StorageEvent) => {
    if (event.key !== ANONYMIZE_KEY) return
    setting = readAnonymize()
    apply()
  })
  // Any origin on purpose: this only learns values to hide from the screen; it never acts on, answers or stores a message.
  globalThis.addEventListener?.('message', (event: MessageEvent) => { collectShown(event.data) })
  apply()
}

/** For tests: the page's registry. */
export function shownRegistry(): Registry { return registry }
