import { createHash } from 'node:crypto'
import { readFile } from 'node:fs/promises'
import { join } from 'node:path'
import type { ReviewReport } from '../../shared/review'

function hash(content: string) {
  return "'sha256-" + createHash('sha256').update(content).digest('base64') + "'"
}

/** Inline the built review only. A saved report needs no server or live IPC. */
export async function reviewSnapshot(renderer: string, report: ReviewReport) {
  const page = await readFile(join(renderer, 'review', 'index.html'), 'utf8')
  const script = page.match(/<script type="module"[^>]* src="\.\.\/assets\/(review-[\w-]+\.js)"><\/script>/)
  const style = page.match(/<link rel="stylesheet"[^>]* href="\.\.\/assets\/(review-[\w-]+\.css)">/)
  if (!script || !style || page.split('../assets/').length !== 3) {
    throw new Error('Build the standalone review assets before exporting.')
  }
  const [js, css] = await Promise.all([script, style].map(match =>
    readFile(join(renderer, 'assets', match[1]), 'utf8')))
  if (/<\/script/i.test(js) || /<\/style/i.test(css)) throw new Error('Cannot inline review assets')
  // Even in an inert data block a literal closing script tag ends the block.
  const data = JSON.stringify(report).replaceAll('<', '\\u003c')
  return page.replace("default-src 'self'", "default-src 'none'")
    .replace("script-src 'self'", 'script-src ' + hash(js))
    .replace("style-src 'self'", 'style-src ' + hash(css))
    .replace(style[0], () => `<style>${css}</style>`)
    .replace(script[0], () => `<script type="application/json" id="snapshot">${data}</script><script type="module">${js}</script>`)
}
