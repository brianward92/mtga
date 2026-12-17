/** Export the same local summaries as the menu-bar review. Never print raw log events. */
import { loadArenaCards } from '../main/data/arena-cards'
import { findBundleRoot } from '../main/data/bundle'
import { LogWatcher } from '../main/parser/watcher'
import { reviewGames } from '../main/review/games'
import { reviewSnapshot } from '../main/review/snapshot'
import { join } from 'node:path'

async function main(): Promise<void> {
  const files = process.argv.slice(2)
  const html = files[0] === '--html'
  if (html) files.shift()
  const root = findBundleRoot()
  const cards = root ? loadArenaCards(root) : null
  const report = await reviewGames(files.length ? files : new LogWatcher().logFiles().reverse(), id => cards?.name(id))
  console.log(html ? await reviewSnapshot(join(__dirname, '../dist/renderer'), report) : JSON.stringify(report, null, 2))
  if (report.unreadable) process.exitCode = 1
}
void main()
