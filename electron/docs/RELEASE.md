# Release guide

The release target is an unsigned, unnotarized Apple-silicon macOS app. The
packaging scripts deliberately disable signing discovery, so producing
a local artifact never depends on a developer certificate.

## Build and verify

Install the locked JavaScript dependencies, run the behavior gates, then
package from `electron/`:

```bash
cd electron
npm ci
npm run typecheck
npm test
npm run build
npm run e2e
npm run package
```

`npm run package` builds the Swift window helper and Electron bundles again,
then writes these ignored artifacts under `release/`:

- `MTGA Draft Assistant-<version>-arm64.dmg`
- `MTGA Draft Assistant-<version>-arm64-mac.zip`
- `mac-arm64/MTGA Draft Assistant.app`

The DMG and ZIP are release artifacts. `npm run package:dir` creates only the
unpacked app, and `npm run install:local -- --launch` is a development helper:
it repeats typecheck/tests/build, refuses to replace a running copy, and copies
the app to `/Applications`. Packaging alone never installs or launches it.

The E2E harness uses an isolated home, fake Arena rectangle, synthetic 42-pick
DSK log, and the repository bundle. It opens a temporary overlay but neither
replaces nor reads the normally installed app. See
[`tests/e2e/README.md`](../tests/e2e/README.md) for its assertions and output.

## Packaged contents

Electron Builder copies the following application payloads:

- compiled main, preload, and renderer code in `Resources/app.asar`;
- the `arena-window-watch` arm64 helper in `Resources/native/`;
- the local DraftFM ONNX model and per-set bundles in `Resources/draftfm/`;
- the Darwin arm64 ONNX Runtime native binding; and
- the app, menu-bar, and tray artwork.

Linux, Windows, and Darwin x64 ONNX Runtime binaries are excluded. The app
does not ship card art, ratings files, a server client, or an implicit Arena-ID
overlay. `Info.plist` sets `LSUIElement=true`, so the installed app lives in the
menu bar rather than the Dock.

A compact artifact audit after packaging:

```bash
APP="release/mac-arm64/MTGA Draft Assistant.app"
VERSION=$(node -p "require('./package.json').version")
DMG="release/MTGA Draft Assistant-${VERSION}-arm64.dmg"

plutil -extract LSUIElement raw -o - "$APP/Contents/Info.plist"
file "$APP/Contents/MacOS/MTGA Draft Assistant"
file "$APP/Contents/Resources/native/arena-window-watch"
jq '.sets | length' "$APP/Contents/Resources/draftfm/sets/index.json"
find "$APP/Contents/Resources/app.asar.unpacked/node_modules/onnxruntime-node/bin" -type f
shasum -a 256 "$DMG"
```

The current package is intentionally not signed or notarized. Electron's
upstream executable may retain an ad-hoc linker signature, but there is no
Team Identifier or sealed application resource signature, and the DMG itself
is unsigned. Do not describe one of these development artifacts as a signed
release. Users may need to Control-click the app and choose **Open** once.

## Add or rebuild a set

Set assets are built from the frozen model manifest, the model's curated name
vocabulary when available, cached text embeddings, and one external card-data
source: a dated raw Scryfall `default_cards` snapshot. From the repository
root:

```bash
MTGA_DATA_ROOT=/path/to/data .venv/bin/python scripts/build_app_bundle.py \
  --set XYZ --scryfall /path/to/default_cards-YYYY-MM-DD.jsonl.gz

# Or fetch the current Scryfall bulk snapshot and enforce a minimum date:
MTGA_DATA_ROOT=/path/to/data .venv/bin/python scripts/build_app_bundle.py \
  --set XYZ --fetch --min-date YYYY-MM-DD
```

Review and commit both `electron/resources/draftfm/sets/XYZ/` and the updated
`electron/resources/draftfm/sets/index.json`. A set directory contains
`assets.npz` and name-keyed `cards.json`; it must not contain `ratings.json`.
The index records model/manifest hashes, Scryfall `updated_at`, build time, and
per-set counts.

`--all` attempts every curated set plus HOB and continues after a per-set
failure. HOB intentionally fails until Scryfall supplies its Arena IDs or a
complete explicit mapping is passed with `--arena-ids PATH`. That JSON escape
hatch is strictly validated and never loaded implicitly; no mapping file ships
in the repository. Sparse Scryfall ID gaps in ordinary sets are reported in
full. Missing text embeddings fail with setup guidance unless the explicit
zero-fill option is chosen.

After changing set assets, repeat the full build/E2E/package gate and inspect
the mounted artifact—not only the source directory—before publishing it.

### Reality Fracture

FRA uses the saved September 20 forecast feature rows, including its ten
Special Guests. The five display-only basic lands are omitted from the scored
bundle. Scryfall's booster flag omits *Plan for All Outcomes* and currently
lacks most FRA Arena ids, so the ordinary set builder cannot reproduce this
bundle. With the saved forecast inputs and a current installed Arena card
database, rebuild it from the repository root:

```bash
MTGA_DATA_ROOT=/path/to/data .venv/bin/python scripts/build_fra_overlay.py \
  --scryfall /path/to/default_cards-2026-09-25.jsonl.gz
```

The builder checks the forecast CSV, frozen features, and model manifest,
then resolves every scored name against Arena's own FRA/SPG ids. The overlay
uses its normal serving condition (from the model metadata), which differs
from the saved P1P1 forecast condition. Therefore live grades need not match
the paper's FRA letter grades exactly.

### Star Trek

TRK (built 2026-11-25 from the 2026-11-25 Scryfall snapshot) uses the
ordinary builder, but Scryfall had no TRK Arena ids yet. The grpIds came from
a one-off `--arena-ids` JSON generated from the installed Arena card database
(`ExpansionCode = 'TRK'`, primary non-token cards, matched by normalised name;
Arena spells *All Good Things . . .* with spaced dots). Run the builder with
`.venv-embed/bin/python` so the new names get text embeddings. Once Scryfall
publishes the ids, rebuild without the overlay. Regenerate `arena-cards.json`
with `scripts/build_arena_mapping.py --emit-app-cards` so TRK cards sort the
way Arena sorts them.

## Permissions

Draft recommendations use permission-free Arena window geometry and the
cursor position. Live deck tracking and optional **Precise layering** require
Screen Recording; both capture only the Arena window, process it locally,
and never store images. Saved-deck verification from Arena's logs works without
Screen Recording. The app does not require Accessibility permission. Building,
packaging, and installing do not grant permissions automatically.

## Sealed recommendation validation (0.2.0)

Sealed shares the trained Premier Draft P1P1 rating cache. It does not use an
untrained Sealed format embedding or pass the whole sealed pool as draft
context. The renderer compares all ten color pairs using those ratings and
explicit creature/curve penalties; these scores are not displayed as win rates.

Run the standard gate above. `sealed.test.ts` covers color-pair comparison,
curve/creature balance, duplicate ownership, hybrid/devoid costs, modal faces,
unknown cards, unsupported mana, and exact forty-card exports. Parser and
coordinator tests cover separate event entries and pool recovery after replay.
The E2E run additionally feeds a synthetic 90-card FRA pool through the real
parser/model, switches the visible alternative, and checks live Add/Cut counts
and compact panel geometry. A live FRA Sealed session verified additions,
cuts, duplicate quantities, pool paging, automatic lands, and recovery of the
exact saved forty-card deck from Arena's course data. Recommendation strength
still needs broader player validation.
