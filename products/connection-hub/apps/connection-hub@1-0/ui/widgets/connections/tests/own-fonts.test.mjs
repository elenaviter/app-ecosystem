// Opening the page tells nobody else: its fonts are its own files, and neither its style sheets nor its first document
// load anything from another address.
import test from 'node:test'
import assert from 'node:assert/strict'
import { existsSync, readFileSync, readdirSync } from 'node:fs'

const page = new URL('../', import.meta.url)
const read = (path) => readFileSync(new URL(path, page), 'utf8')

test('no style sheet and no first document loads from another address', () => {
  const sheets = readdirSync(new URL('src/', page), { recursive: true }).filter((name) => name.endsWith('.css')).map((name) => `src/${name}`)
  assert.ok(sheets.includes('src/styles.css') && sheets.includes('src/fonts/fonts.css'))
  for (const file of [...sheets, 'index.html']) {
    const text = read(file).replace(/\/\*[\s\S]*?\*\//g, '')
    assert.doesNotMatch(text, /@import\s+(url\()?\s*['"]?(https?:)?\/\/|url\(\s*['"]?(https?:)?\/\/|<(link|script)[^>]+(href|src)=['"](https?:)?\/\//, file)
  }
})

test('the page takes its fonts from its own folder, with every file and licence there', () => {
  assert.match(read('src/styles.css'), /@import '\.\/fonts\/fonts\.css';/)
  const css = read('src/fonts/fonts.css')
  const named = new Set([...css.matchAll(/url\('\.\/([^']+)'\)/g)].map((match) => match[1]))
  const there = readdirSync(new URL('src/fonts/', page))
  assert.deepEqual([...named].sort(), there.filter((name) => name.endsWith('.woff2')).sort())
  for (const licence of ['OFL-inter.txt', 'OFL-jetbrains-mono.txt']) assert.ok(existsSync(new URL(`src/fonts/${licence}`, page)), licence)
  assert.match(css, /^\/\*![\s\S]*Open Font License/, 'the copyright and licence stay in the built sheet')
})
