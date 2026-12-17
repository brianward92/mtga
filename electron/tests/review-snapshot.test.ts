import { afterEach, beforeEach, expect, it } from 'vitest'
import { mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises'
import { createHash } from 'node:crypto'
import { join } from 'node:path'
import { tmpdir } from 'node:os'
import { reviewSnapshot } from '../main/review/snapshot'
import type { ReviewReport } from '../shared/review'

let root: string
const template = `<meta content="default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'none'">
<script type="module" crossorigin src="../assets/review-3z_0.js"></script>
<link rel="stylesheet" crossorigin href="../assets/review-dv-j.css">`
const report: ReviewReport = {
  games: [{ event: '</SCRIPT><img src=x> $&', result: 'Draw', partial: false,
    onPlay: false, opening: [], turns: [] }], unreadable: false
}

beforeEach(async () => {
  root = await mkdtemp(join(tmpdir(), 'review-snapshot-'))
  await mkdir(join(root, 'review'))
  await mkdir(join(root, 'assets'))
  await writeFile(join(root, 'review/index.html'), template)
  await writeFile(join(root, 'assets/review-3z_0.js'), "const name = '$&'")
  await writeFile(join(root, 'assets/review-dv-j.css'), 'body{}')
})
afterEach(() => rm(root, { force: true, recursive: true }))

it('keeps game data inert and authorizes only the built CSS and script by content hash', async () => {
  const html = await reviewSnapshot(root, report)
  expect(html).not.toMatch(/\.\.\/assets|<img|'self'|'unsafe-inline'/)
  expect(html).toContain("connect-src 'none'")
  expect(JSON.parse(html.match(/id="snapshot">([^<]+)/)![1])).toEqual(report)
  for (const text of ["const name = '$&'", 'body{}']) {
    expect(html).toContain(text)
    expect(html).toContain("sha256-" + createHash('sha256').update(text).digest('base64'))
  }
})

it('rejects a split renderer or a script that cannot be safely inlined', async () => {
  await writeFile(join(root, 'assets/review-3z_0.js'), 'const end = "</script>"')
  await expect(reviewSnapshot(root, report)).rejects.toThrow('inline')
  await writeFile(join(root, 'review/index.html'), template + '<link href="../assets/shared.js">')
  await expect(reviewSnapshot(root, report)).rejects.toThrow('standalone')
})
