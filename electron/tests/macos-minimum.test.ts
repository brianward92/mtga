import { describe, expect, it } from 'vitest'
import { readFileSync } from 'fs'
import { join } from 'path'

const ROOT = join(__dirname, '..')
const read = (...parts: string[]) => readFileSync(join(ROOT, ...parts), 'utf8')

/**
 * The native helper is the part that needs the newest macOS: it uses
 * SCScreenshotManager, which macOS 14 introduced. swiftc builds it for the
 * MACOS_MIN in build-native.sh. The app's Info.plist minimum and the docs must
 * say the same version, or the app installs where its helper cannot start.
 */
describe('minimum macOS', () => {
  it('is the same in the helper build, the app and the docs', () => {
    const script = read('scripts', 'build-native.sh')
    const min = /^MACOS_MIN=(\d+\.\d+)$/m.exec(script)?.[1]
    expect(min).toBe('14.0')
    expect(script).toContain('-target "arm64-apple-macos$MACOS_MIN"')
    const pkg = JSON.parse(read('package.json')) as { build: { mac: { minimumSystemVersion?: string } } }
    expect(pkg.build.mac.minimumSystemVersion).toBe(min)
    const major = min!.split('.')[0]
    expect(read('README.md')).toContain(`macOS ${major} or later`)
    expect(read('docs', 'RELEASE.md')).toContain(`macOS ${major}.0`)
  })
})
