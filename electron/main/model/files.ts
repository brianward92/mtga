import { createHash } from 'node:crypto'
import { readFile } from 'node:fs/promises'
import { existsSync } from 'node:fs'
import { join } from 'node:path'

/** Optional sessions count too. A leftover set encoder changes inference. */
export function modelFiles(dir: string): string[] {
  const files = ['card_encoder.onnx', 'card_encoder.onnx.data', 'scorer.onnx', 'scorer.onnx.data',
    'constants.npz', 'featurizer_manifest.json', 'meta.json']
  for (const name of ['set_encoder.onnx', 'set_encoder.onnx.data']) {
    if (existsSync(join(dir, name))) files.push(name)
  }
  return files
}

const sha = (bytes: Buffer) => createHash('sha256').update(bytes).digest('hex')

/** The version directory can be reused by a new export. Hash once per manager. */
export async function modelDigest(dir: string) {
  const digests = await Promise.all(modelFiles(dir).map(async name =>
    [name, sha(await readFile(join(dir, name)))]))
  return sha(Buffer.from(JSON.stringify(digests)))
}

export async function curveDigest(assetsPath: string, modelHash: Promise<string>) {
  const [model, assets] = await Promise.all([modelHash, readFile(assetsPath)])
  return createHash('sha256').update(model).update(assets).digest('hex').slice(0, 16)
}
