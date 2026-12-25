import type { Registry } from './anonymize'

/**
 * W1347: the screen half. One MutationObserver on the app root shows stand-ins in what a person sees: text, the
 * attributes a person or a film sees (title, placeholder, aria-label, alt, a link's href) and the value of a text
 * field. The review (10 Dec), point 3: only what React owns is changed, and only in place:
 * a text node's nodeValue, an attribute's value, an input's value property. No node is ever replaced, split or wrapped,
 * so React's next update finds the nodes it made. A field whose value was replaced is made read-only, so a stand-in is
 * never typed over or saved; the form keeps its own state. Point 2: every original is kept, and detach writes each one
 * back where the screen still shows our stand-in, so turning it off restores the screen at once, without a re-render.
 */

const ATTRIBUTES = ['title', 'placeholder', 'aria-label', 'alt', 'href'] as const
export const READ_ONLY_TITLE = 'Turn Anonymize off to edit.'

interface Written { original: string; shown: string }
interface FieldWritten { original: string; shown: string; readOnly: boolean; title: string | null }

export interface Anonymizer {
  /** Scrub the whole root again (after the registry learned new values). */
  sweep: () => void
  /** Stop, and put every original back. */
  detach: () => void
}

function isField(node: Node): node is HTMLInputElement | HTMLTextAreaElement {
  const name = (node as Element).tagName
  if (name === 'TEXTAREA') return true
  if (name !== 'INPUT') return false
  const type = ((node as HTMLInputElement).type || 'text').toLowerCase()
  return ['text', 'email', 'url', 'search', ''].includes(type)
}

export function attachAnonymizer(root: Element, registry: Registry): Anonymizer {
  const texts = new Map<Text, Written>()
  const attributes = new Map<Element, Map<string, Written>>()
  const fields = new Map<HTMLInputElement | HTMLTextAreaElement, FieldWritten>()

  const text = (node: Text) => {
    const now = node.nodeValue || ''
    const held = texts.get(node)
    // React wrote a new value since we last did: that is the new original
    const original = held && now === held.shown ? held.original : now
    const shown = registry.scrub(original)
    if (shown === original) { if (held) texts.delete(node); return }
    texts.set(node, { original, shown })
    if (now !== shown) node.nodeValue = shown
  }

  const attribute = (element: Element, name: string) => {
    const now = element.getAttribute(name)
    let held = attributes.get(element)
    const was = held?.get(name)
    if (now === null) { held?.delete(name); return }
    const original = was && now === was.shown ? was.original : now
    const shown = registry.scrub(original)
    if (shown === original) { held?.delete(name); return }
    if (!held) { held = new Map(); attributes.set(element, held) }
    held.set(name, { original, shown })
    if (now !== shown) element.setAttribute(name, shown)
  }

  const field = (element: HTMLInputElement | HTMLTextAreaElement) => {
    const held = fields.get(element)
    const now = element.value
    const original = held && now === held.shown ? held.original : now
    const shown = registry.scrub(original)
    if (shown === original) {
      if (held) { element.readOnly = held.readOnly; restoreTitle(element, held.title); fields.delete(element) }
      return
    }
    fields.set(element, { original, shown, readOnly: held ? held.readOnly : element.readOnly, title: held ? held.title : element.getAttribute('title') })
    if (now !== shown) element.value = shown
    // Each write only when it changes something: the observer sees its own attribute writes, and an unconditional one
    // would wake it again for ever.
    if (!element.readOnly) element.readOnly = true
    if (element.getAttribute('title') !== READ_ONLY_TITLE) element.setAttribute('title', READ_ONLY_TITLE)
  }

  const visit = (node: Node) => {
    if (node.nodeType === 3) { text(node as Text); return }
    if (node.nodeType !== 1) return
    const element = node as Element
    if (element.tagName === 'SCRIPT' || element.tagName === 'STYLE') return
    for (const name of ATTRIBUTES) if (element.hasAttribute(name)) attribute(element, name)
    if (isField(element)) field(element)
    for (let child = element.firstChild; child; child = child.nextSibling) visit(child)
  }

  const sweepFields = () => {
    root.querySelectorAll('input, textarea').forEach((element) => {
      if (!isField(element)) return
      const held = fields.get(element)
      if (held && element.value === held.shown) return
      field(element)
    })
  }

  const observer = new MutationObserver((records) => {
    for (const record of records) {
      if (record.type === 'characterData') text(record.target as Text)
      else if (record.type === 'attributes' && record.attributeName) attribute(record.target as Element, record.attributeName)
      else record.addedNodes.forEach(visit)
    }
    // A controlled field's value is a property React sets without a mutation record: read them all again
    sweepFields()
  })

  const sweep = () => { visit(root) }
  sweep()
  observer.observe(root, { subtree: true, childList: true, characterData: true, attributes: true, attributeFilter: [...ATTRIBUTES] })
  const onFocus = (event: Event) => { if (event.target && isField(event.target as Node)) field(event.target as HTMLInputElement) }
  root.addEventListener('focusin', onFocus)
  // The review (10 Dec): React writes a controlled field's value property on every update whose
  // DOM value differs from its prop (ours always does while on), and a property write makes no mutation record. A
  // frame loop reads the fields again before each paint, so the real value is never painted. While on only; detach stops it.
  const raf = typeof requestAnimationFrame === 'function' ? requestAnimationFrame : undefined
  let frame = 0
  const everyFrame = () => { sweepFields(); frame = raf ? raf(everyFrame) : 0 }
  if (raf) frame = raf(everyFrame)

  const detach = () => {
    observer.disconnect()
    root.removeEventListener('focusin', onFocus)
    if (frame && typeof cancelAnimationFrame === 'function') cancelAnimationFrame(frame)
    frame = 0
    for (const [node, written] of texts) if (node.nodeValue === written.shown) node.nodeValue = written.original
    for (const [element, held] of attributes) {
      for (const [name, written] of held) if (element.getAttribute(name) === written.shown) element.setAttribute(name, written.original)
    }
    for (const [element, written] of fields) {
      if (element.value === written.shown) element.value = written.original
      element.readOnly = written.readOnly
      restoreTitle(element, written.title)
    }
    texts.clear(); attributes.clear(); fields.clear()
  }
  return { sweep, detach }
}

function restoreTitle(element: Element, title: string | null) {
  if (title === null) element.removeAttribute('title')
  else element.setAttribute('title', title)
}
