import { describe, expect, it } from 'vitest'
import { copyFileSync, cpSync, existsSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync, symlinkSync, writeFileSync } from 'fs'
import { join } from 'path'
import { tmpdir } from 'os'
import { ModelManager } from '../main/model/manager'
import { modelDigest } from '../main/model/files'
import { readBundleIndex } from '../main/data/bundle'

const ROOT = join(__dirname, '..', 'resources', 'draftfm')
const haveEcl = existsSync(join(ROOT, 'sets', 'ECL', 'assets.npz'))

/** Set picks_per_pack inside an uncompressed npz, as 0.2.0 shipped ECL (14). */
function withPicksPerPack(npz: Buffer, ppp: number): Buffer {
  const out = Buffer.from(npz)
  const entry = out.indexOf('picks_per_pack.npy')
  const magic = out.indexOf(Buffer.from([0x93, ...Buffer.from('NUMPY')]), entry)
  const headerLen = out.readUInt16LE(magic + 8)
  out.writeBigInt64LE(BigInt(ppp), magic + 10 + headerLen)
  return out
}

type Curves = { loaded: { curve: Float32Array } | null }
const curveOf = (m: ModelManager): Float32Array => Float32Array.from((m as unknown as Curves).loaded!.curve)
const curveFiles = (dir: string): string[] => readdirSync(dir).filter(f => f.startsWith('p1p1-')).sort()

/**
 * The P1P1 grade curve is cached on disk. Its key holds a digest of the set's
 * assets.npz, so a bundle that changes and keeps its row count (ECL's
 * picks-per-pack fix in 0.3.0) computes a new curve instead of reusing the old.
 */
describe('P1P1 curve cache', () => {
  it.skipIf(!haveEcl)('never reuses the curve of another build of the set', async () => {
    const tmp = mkdtempSync(join(tmpdir(), 'curve-'))
    try {
      const root = join(tmp, 'draftfm')
      const ecl = join(root, 'sets', 'ECL')
      mkdirSync(ecl, { recursive: true })
      cpSync(join(ROOT, 'model'), join(root, 'model'), { recursive: true })
      symlinkSync(join(ROOT, 'arena-cards.json'), join(root, 'arena-cards.json'))
      copyFileSync(join(ROOT, 'sets', 'index.json'), join(root, 'sets', 'index.json'))
      copyFileSync(join(ROOT, 'sets', 'ECL', 'cards.json'), join(ecl, 'cards.json'))
      const current = readFileSync(join(ROOT, 'sets', 'ECL', 'assets.npz'))
      const old = withPicksPerPack(current, 14)
      expect(old.equals(current)).toBe(false)
      const cache = join(tmp, 'cache')
      mkdirSync(cache)
      const tag = readBundleIndex(root)!.modelTag

      // 0.2.0 keyed the curve on the feature manifest hash alone. A file under
      // that name, with the right length, must not be read.
      const n = 293
      const legacy = `p1p1-${tag}-ECL-PremierDraft-793b9db78f80.json`
      writeFileSync(join(cache, legacy), JSON.stringify(Array.from({ length: n }, (_, i) => i)))

      writeFileSync(join(ecl, 'assets.npz'), old)
      const first = new ModelManager(cache, root)
      await first.ensure('ECL', 'PremierDraft')
      const oldCurve = curveOf(first)
      expect(oldCurve).toHaveLength(n)
      expect(oldCurve.some(v => !Number.isInteger(v))).toBe(true)
      const [oldName] = curveFiles(cache)
      expect(curveFiles(cache)).toHaveLength(1)
      expect(oldName).not.toBe(legacy)

      // The fixed bundle: same rows, 13 picks per pack.
      writeFileSync(join(ecl, 'assets.npz'), current)
      const second = new ModelManager(cache, root)
      await second.ensure('ECL', 'PremierDraft')
      const newCurve = curveOf(second)
      expect(Array.from(newCurve)).not.toEqual(Array.from(oldCurve))
      const [currentName] = curveFiles(cache)
      expect(curveFiles(cache)).toHaveLength(1)
      expect(currentName).not.toBe(oldName)

      // The same curve as one computed with no cache at all.
      const fresh = new ModelManager(join(tmp, 'empty'), root)
      await fresh.ensure('ECL', 'PremierDraft')
      expect(Array.from(curveOf(fresh))).toEqual(Array.from(newCurve))

      // Re-export under the same tag. Even a correctly sized old curve
      // must be ignored. Changing whitespace keeps the expected scores fixed.
      writeFileSync(join(cache, currentName), JSON.stringify(Array(n).fill(0)))
      const dir = join(root, 'model', tag)
      const meta = join(dir, 'meta.json')
      writeFileSync(meta, readFileSync(meta, 'utf8') + '\n')
      const next = new ModelManager(cache, root)
      await next.ensure('ECL', 'PremierDraft')
      expect(curveOf(next)).toEqual(newCurve)
      expect(curveFiles(cache)).toHaveLength(1)
      expect(curveFiles(cache)).not.toContain(currentName)

      const before = await modelDigest(dir)
      const path = join(dir, 'scorer.onnx.data')
      const weights = readFileSync(path)
      weights[weights.length - 1] ^= 1
      writeFileSync(path, weights)
      expect(await modelDigest(dir)).not.toBe(before)
    } finally {
      rmSync(tmp, { recursive: true, force: true })
    }
  }, 120_000)
})
