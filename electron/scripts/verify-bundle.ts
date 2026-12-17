/** Compare packaged DraftFM data with this checkout before replacing the installed app. */
import { readFileSync, readdirSync, statSync } from 'node:fs'
import { basename, join, resolve } from 'node:path'
import { modelFiles } from '../main/model/files'
import { auditCards } from './audit-cards'

export function verifyBundle(source: string, target: string): number {
  const indexFile = join('sets', 'index.json')
  const index = JSON.parse(readFileSync(join(source, indexFile), 'utf8'))
  const sets = Object.keys(index.sets)
  if (!sets.length || !index.model_id || !index.model_manifest_hash) throw new Error('Incomplete source index')
  const model = join('model', basename(index.model_id))
  const meta = JSON.parse(readFileSync(join(source, model, 'meta.json'), 'utf8'))
  if (meta.model_id !== index.model_id || meta.manifest_hash !== index.model_manifest_hash) {
    throw new Error('Model and set index disagree')
  }
  const models = new Set([source, target].flatMap(root => modelFiles(join(root, model))))
  const files = ['arena-cards.json', ...Array.from(models, f => join(model, f))]
  for (const set of sets) {
    if (index.sets[set].manifest_hash !== meta.manifest_hash) throw new Error(`Incompatible ${set} features`)
    files.push(join('sets', set, 'cards.json'), join('sets', set, 'assets.npz'))
  }
  const issues: string[] = []
  // The runtime also discovers unindexed sets and the last model directory.
  // A leftover export can silently change which weights get used.
  for (const root of new Set([source, target])) {
    for (const [folder, expected] of [['sets', sets], ['model', [basename(index.model_id)]]] as const) {
      const actual = readdirSync(join(root, folder), { withFileTypes: true }).filter(d => d.isDirectory()).map(d => d.name)
      for (const name of actual) if (!expected.includes(name)) issues.push(`unexpected ${folder}/${name}`)
      for (const name of expected) if (!actual.includes(name)) issues.push(`missing ${folder}/${name}`)
    }
  }
  for (const file of [...files, indexFile]) {
    const src = join(source, file)
    const dst = join(target, file)
    if (!statSync(src, { throwIfNoEntry: false })?.size) issues.push(`empty or missing source ${file}`)
    else if (!statSync(dst, { throwIfNoEntry: false })?.size) issues.push(`empty or missing ${file}`)
    else if (!readFileSync(src).equals(readFileSync(dst))) issues.push(`stale ${file}`)
  }
  if (issues.length) throw new Error(issues.join(', '))
  // Matching bytes alone would also accept an unusable source bundle.
  const audit = auditCards(target)
  if (audit.problems.length) throw new Error(audit.problems.join(', '))
  return sets.length
}

if (require.main === module) {
  try {
    const target = join(resolve(process.argv[2] || '/Applications/MTGA Draft Assistant.app'), 'Contents/Resources/draftfm')
    const count = verifyBundle(resolve('resources/draftfm'), target)
    console.log(`Verified model and all ${count} sets in ${target}`)
  } catch (err) {
    console.error('DraftFM verification failed.', (err as Error).message)
    process.exitCode = 1
  }
}
