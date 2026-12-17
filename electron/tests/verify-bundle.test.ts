import { expect, it } from 'vitest'
import { cpSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { tmpdir } from 'node:os'
import { verifyBundle } from '../scripts/verify-bundle'

it('rejects a missing set and stale model bytes even if the index matches', () => {
  const src = join(__dirname, '../resources/draftfm')
  const dst = mkdtempSync(join(tmpdir(), 'verify-draftfm-'))
  try {
    cpSync(src, dst, { recursive: true })
    expect(verifyBundle(src, dst)).toBeGreaterThan(0)
    rmSync(join(dst, 'sets/TRK'), { recursive: true })
    expect(() => verifyBundle(src, dst)).toThrow('missing sets/TRK')
    cpSync(join(src, 'sets/TRK'), join(dst, 'sets/TRK'), { recursive: true })
    writeFileSync(join(dst, 'sets/TRK/assets.npz'), 'stale')
    expect(() => verifyBundle(src, dst)).toThrow('stale sets/TRK/assets.npz')
  } finally {
    rmSync(dst, { recursive: true, force: true })
  }
})
