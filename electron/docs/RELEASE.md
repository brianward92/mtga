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

Under Node 26, `npm ci` leaves Electron unpacked only in part. Run the
unpack commands of step 3 in [Publish a release](#publish-a-release) right
after it.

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
DSK log, and the repository bundle. It neither replaces nor reads the normally
installed app. `npm run e2e` is headless: it shows no window, Dock icon or
menu-bar item, does not move focus and uses no network. Besides the DOM, it
checks the window state the app asks for, the main-process log and the files
the app writes. `npm run e2e:visual` shows the overlay on screen and saves
screenshots, for a person who wants to look. The release gate is the headless
run. See [`tests/e2e/README.md`](../tests/e2e/README.md) for its assertions
and output.

## Packaged contents

Electron Builder copies the following application payloads:

- compiled main, preload, and renderer code in `Resources/app.asar`;
- the `arena-window-watch` arm64 helper in `Resources/native/`, built for
  macOS 14.0;
- the local DraftFM ONNX model and per-set bundles in `Resources/draftfm/`;
- the Darwin arm64 ONNX Runtime native binding; and
- the app, menu-bar, and tray artwork.

Linux, Windows, and Darwin x64 ONNX Runtime binaries are excluded. The app
does not ship card art, ratings files, a server client, or an implicit Arena-ID
overlay. `Info.plist` sets `LSUIElement=true`, so the installed app lives in the
menu bar rather than the Dock.

The app needs macOS 14.0 or later. The helper uses `SCScreenshotManager`,
which macOS 14 introduced, and the Darwin arm64 ONNX Runtime binaries record
14.0 as their minimum too. `scripts/build-native.sh` builds the helper with
`-target arm64-apple-macos$MACOS_MIN` (`MACOS_MIN=14.0`). Without a target,
swiftc records the build host's macOS as the minimum, so a helper built on
macOS 26 would not start on macOS 14 or 15. The app would then never see the
Arena window and would keep the overlay hidden. `build.mac.minimumSystemVersion` in `package.json`
holds the same value and becomes `LSMinimumSystemVersion` in `Info.plist`.
`tests/macos-minimum.test.ts` checks that the two agree with the README.

A compact artifact audit after packaging:

```bash
APP="release/mac-arm64/MTGA Draft Assistant.app"
VERSION=$(node -p "require('./package.json').version")
DMG="release/MTGA Draft Assistant-${VERSION}-arm64.dmg"

plutil -extract LSUIElement raw -o - "$APP/Contents/Info.plist"
plutil -extract LSMinimumSystemVersion raw -o - "$APP/Contents/Info.plist"
file "$APP/Contents/MacOS/MTGA Draft Assistant"
file "$APP/Contents/Resources/native/arena-window-watch"
vtool -show-build "$APP/Contents/Resources/native/arena-window-watch" | grep minos
jq '.sets | length' "$APP/Contents/Resources/draftfm/sets/index.json"
find "$APP/Contents/Resources/app.asar.unpacked/node_modules/onnxruntime-node/bin" -type f
shasum -a 256 "$DMG"
```

The current package is intentionally not signed or notarized. Electron's
upstream executable may retain an ad-hoc linker signature, but there is no
Team Identifier or sealed application resource signature, and the DMG itself
is unsigned. Do not describe one of these development artifacts as a signed
release. Users may need to Control-click the app and choose **Open** once.

## Publish a release

A release is one commit, one tag and one GitHub release. The tag name is
`overlay-vX.Y.Z`, for example `overlay-v0.3.0`. Earlier tags are lightweight
tags on the release commit (`overlay-v0.1.0`, `overlay-v0.2.0`).

1. Bump the version. Set `version` in `electron/package.json` and in the two
   top entries of `electron/package-lock.json` (the file's own `version` and
   `packages[""].version`). `npm version X.Y.Z --no-git-tag-version` in
   `electron/` does both. The DMG and ZIP names take the version from here.
2. Commit the bump together with the release's set bundles and this guide.
   Tag that commit: `git tag overlay-vX.Y.Z`.
3. Build from the tag in a clean checkout, so uncommitted files in the
   working tree cannot reach the app. Under Node 26, `npm ci` does not
   finish unpacking Electron. It runs Electron's install script, whose unzip
   step (`extract-zip` 2.0.1) stops after 21 of the archive's 255 entries
   and still exits 0. `node_modules/electron/dist` then has no usable
   `Electron.app` and no `path.txt`. So check the cached Electron download
   against the checksum the package ships, and unpack it with `ditto`:

   ```bash
   git worktree add /tmp/overlay-vX.Y.Z overlay-vX.Y.Z
   cd /tmp/overlay-vX.Y.Z/electron
   npm ci
   E=node_modules/electron
   V=$(node -p "require('./$E/package.json').version")
   ZIP=$(find ~/Library/Caches/electron -name "electron-v$V-darwin-arm64.zip" | head -1)
   SUM=$(node -p "require('./$E/checksums.json')['electron-v$V-darwin-arm64.zip']")
   test "$(shasum -a 256 "$ZIP" | cut -d' ' -f1)" = "$SUM" && rm -rf $E/dist &&
     ditto -x -k "$ZIP" $E/dist && printf 'Electron.app/Contents/MacOS/Electron' > $E/path.txt
   npm run typecheck && npm test && npm run build && npm run e2e && npm run package
   ```

   The cache holds the zip once Electron has been downloaded on this Mac. If
   the checksum does not match, nothing is unpacked and `npm run e2e` fails.

   Run the artifact audit above on `release/` in that checkout, and mount the
   DMG to check the app inside it.
4. Write the checksum file. GitHub replaces each space in an uploaded file
   name with a dot, so the file names the DMG the way a user downloads it.
   Then `shasum -a 256 -c` works on the downloaded file:

   ```bash
   cd release
   DMG="MTGA Draft Assistant-X.Y.Z-arm64.dmg"
   echo "$(shasum -a 256 "$DMG" | cut -d' ' -f1)  ${DMG// /.}" > SHA256SUMS-X.Y.Z.txt
   ```

5. Write the release notes as a Markdown file: what is new for a user since
   the last release, how to install an unsigned app (drag to Applications,
   then **System Settings → Privacy & Security → Open Anyway** on first
   launch), the Arena setting the app needs (**Detailed Logs (Plugin
   Support)**), what was and was not validated, the source commit and the
   checksum.
6. Push the tag and upload the DMG and the checksum file:

   ```bash
   git push origin overlay-vX.Y.Z
   gh release create overlay-vX.Y.Z --title "MTGA Draft Assistant X.Y.Z" \
     --notes-file release-notes-X.Y.Z.md \
     "release/MTGA Draft Assistant-X.Y.Z-arm64.dmg" release/SHA256SUMS-X.Y.Z.txt
   ```

7. Remove the build checkout: `git worktree remove /tmp/overlay-vX.Y.Z`.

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
Special Guests. Scryfall's booster flag omits *Plan for All Outcomes* and currently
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

`build_fra_overlay.py` writes 290 rows without the basic lands. Add them
afterwards from the same forecast features, so that all 295 rows equal the
FRA evaluation's (see Basic lands below):

```bash
.venv/bin/python scripts/build_app_bundle.py --set FRA --add-basic-lands \
  --basic-lands electron/resources/draftfm/sets/BRO/assets.npz \
  --basic-land-features data/forecast_20260919/fra/features.npz
```

### Star Trek

TRK has 341 rows: the 306 cards of the set, the 30 cards of its bonus
sheet, Stardates (Scryfall set `sds`), and the five basic lands. A Stardates
card is scored like any other card when one is in a pack. Most packs have
none. In the 17Lands TRK Premier Draft rows (drafts from 2026-11-10 to
2026-12-05), 4,272 of 109,305 opening packs (3.9%) hold one Stardates card,
and none holds two. The Traditional Draft file gives 417 of 10,248 (4.1%).
The bundle was first built on 2026-11-25
without the sheet, and rebuilt on 2026-12-13 from the same 2026-11-25
Scryfall snapshot. The 306 set rows are unchanged by the rebuild. The 30
sheet rows take their features and their `cards.json` entries from the
Stardates printing. The basic lands are BRO's rows. All 341 feature rows
equal those of the TRK evaluation.

Scryfall had no TRK or Stardates Arena ids, so the grpIds come from a one-off
`--arena-ids` JSON made from the installed Arena card database: the primary,
non-token cards with `ExpansionCode` TRK or SDS, keyed by Arena's title with
its markup removed, basic lands left out. That gives 336 names and 336 ids,
and Arena numbers the Stardates cards 106931 to 106960. Arena and the
17Lands draft files spell one card *All Good Things . . .* with spaced dots,
where Scryfall writes *All Good Things...*. `--draft-name` writes the row
under Arena's spelling, so Arena's id table and the draft files both match it
by name. From the repository root:

```bash
HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 PYTHONPATH=. .venv-embed/bin/python \
  scripts/build_app_bundle.py --set TRK --bonus-sheet SDS \
  --scryfall <DATA_ROOT>/scryfall/default_cards-2026-11-25.jsonl.gz \
  --arena-ids arena-ids-TRK-SDS.json \
  --draft-name 'All Good Things...=All Good Things . . .' \
  --basic-lands electron/resources/draftfm/sets/BRO/assets.npz
```

On 2026-12-13 this command, run into a scratch `--out`, gave arrays equal to
the shipped bundle except `built_at`.

`.venv-embed` gives new names their text embeddings. The 2026-12-13 rebuild
ran in `.venv`, because every name was already in the embedding cache. Once
Scryfall publishes the ids, rebuild without `--arena-ids`. The shipped
`arena-cards.json` already names all 336 TRK and Stardates ids, and TRK's own
basic-land printings (ids 106884 to 106903), so it did not need
regenerating. After a newer Arena client, regenerate it with
`scripts/build_arena_mapping.py --emit-app-cards` so the cards sort the way
Arena sorts them.

### Lorwyn Eclipsed

ECL packs hold 13 cards. The public ECL Premier Draft file has `pick_number`
0 to 12, and 12 cards at pick 1. The curation step takes picks per pack from
the data (largest pick number + 1). A rebuild of the curated ECL Premier
Draft and Traditional Draft files on 2026-12-13 recorded `picks_per_pack`
13 in both. The training shards the shipped model was trained on are not on
this machine, so that value was not read from them. The registry
(`mtga/lands/corpus.py`) said 14 until 2026-12-13, and so did the shipped
ECL bundle. On that date `picks_per_pack` in `sets/ECL/assets.npz` and in
`sets/index.json` became 13, with every other array unchanged. A rebuild of
ECL from a Scryfall snapshot is not needed for this.

### Basic lands

Packs and pools hold basic lands, and the model was trained and evaluated
with a row for each of the five. A set with a curated vocab gets them from
the vocab. HOB, FRA and TRK have none, and until 2026-12-13 their bundles had
no basic-land rows. A basic land in a pack then got no score, so it was left
out of the softmax and shown with no grade. In the pool it was dropped from
the model's pool input. The set-size input was five rows short.

`--basic-lands` appends the five rows of another set bundle after the set's
own rows: features, rarity, Arena ids and `cards.json` entries. This is how
the evaluator adds them (`scripts/eval_set_model.py --basic-assets`, BRO by
default). `--add-basic-lands` does it to a built bundle in place, keeping
every existing row. The Arena ids are BRO's list of basic-land printings.
The app adds newer printings, such as TRK's, by name from `arena-cards.json`.

| Set | Rows | Basic-land features from | Rows equal to the evaluation's |
|---|---|---|---|
| TRK | 341 | BRO bundle | 341 of 341 |
| FRA | 295 | `data/forecast_20260919/fra/features.npz` | 295 of 295 |
| HOB | 193 | BRO bundle | 174 of 193 |

The 19 HOB rows that differ are older rows of the HOB bundle. The HOB
evaluation rebuilt its features from sealed source tables
(`data/forecast_20260919/inputs/hob_frozen_features.npz`). In 17 rows the
text embeddings differ by float16 rounding (largest difference 0.00012). In
two rows, *Bifur, Melodic Rider* and *Wizard's Staff*, the text features and
the text embedding differ in about 380 of 775 columns (largest difference
0.022). The HOB bundle keeps its rows. Picks per pack (14) and the set size
equal the evaluation's for all three sets. To add the basic lands to HOB:

```bash
.venv/bin/python scripts/build_app_bundle.py --set HOB --add-basic-lands \
  --basic-lands electron/resources/draftfm/sets/BRO/assets.npz
```

`tests/set-bundles.test.ts` checks that every shipped set has the five.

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
