# MTGA Draft Assistant

A macOS menu-bar app that overlays MTG Arena during a draft and recommends
picks with **DraftFM** — the day-zero draft model from
[the paper](https://papers.ssrn.com/sol3/papers.cfm?abstract_id=7257098) —
running **locally**, weights bundled, no server.

## What it does

- One transparent overlay glued to the Arena window. It follows moves and
  resizes with adaptive polling (up to 60 Hz during movement); card badges are click-through, while a fully opaque
  sidebar owns Arena's full right column from the Deck header to the bottom.
  The sidebar is a dead zone for Arena: neither clicks nor hover reach the
  drafted-pool column underneath it.
- **Card badges** on the pack grid: a frame per card tinted by tier, a chip
  with the pool-conditioned grade (the paper's 13-level ladder), a 5-flame
  conviction signal and the model's within-pack pick probability, `#1`–`#5`
  tags, and a conviction label. A dominant pick in the bottom half of the
  set reads **best left**. The last card has no choice to evaluate. The set
  grade appears beside the pool-conditioned grade when they differ.
- **Draft sidebar**: set·format, P{pack}P{pick}, model and pool rating; a
  fixed-height recommendation block with lazy Scryfall card art and an honest
  probability/pool-fit WHY, scrollable card rules and keyword help, a flip
  control for double-faced art, followed by an aligned #1–#5 table; pool colour
  and lane summaries; then the drafted-card list. Each ranked row shows its
  pool grade, a differing set grade, and the same pick probability as its card
  chip. Conviction remains a separate signal from those probabilities. The pool
  scrolls internally while provenance and compact controls stay at the bottom.
- **Card preview layering**: cursor dwell predicts Arena's enlarged card and
  helpers, lifting intersecting badges while retaining distant ones. These
  geometric predictions are approximate. The sidebar stays fixed and opaque
  in both windowed and fullscreen modes, with the inspected card's rules inside
  it. Arena's menu bar and Escape open an exclusive settings interaction;
  Escape/back returns through settings pages before restoring the overlay.
  The opt-in **Precise layering** menu item captures only the Arena window at
  2 Hz to also detect covered content; captures are never stored. Normal
  cursor-based operation requires no screen capture.
- Inference and card metadata stay local. The only runtime content request is
  the currently displayed recommendation image, fetched directly from
  `cards.scryfall.io`; there is no DraftFM server.

## Draft and Sealed deck guide

Sealed and Traditional Sealed events now show a suggested deck and up to two
alternatives when Arena logs the pool. The assistant compares all ten color
pairs using DraftFM's Premier Draft first-pick ratings, with explicit creature
and mana-curve preferences. Select a build to see its spells, basic lands,
and closest cuts. Sealed places the panel on the right to leave the pool available
for adding cards; Draft places it on the left for cuts. Live deck tracking reads
Arena's visible deck names and quantities locally and updates **Add**, **Cut**,
and **In place** as you edit. Cards follow WUBRG, then mana value/name, with
lands last. Counts include duplicate copies and automatic lands. Add/Cut tabs
move the panel to uncover the area you need; Hide and ⌘⇧O preserve the session.
The reader schedules serial scans at least 400 ms apart for 1.6 seconds
after interaction, allows two confirmation reads, then backs off to five
seconds while idle. It stops outside the deckbuilder.
A matching total is not enough: the guide compares every named card and copy.
When rows are obscured or offscreen, the guide keeps known counts and asks you
to scroll the deck list to sync. It never labels an uncertain read complete.
Arena's saved deck, logged when you press Done, provides final verification.
**Move** switches the panel to the other edge whenever you need access
underneath. **Show Overlay** in the assistant menu bar or **⌘⇧O** brings a hidden
overlay back, including after an Arena menu. Completed pools remain available
until replaced by a new event. **Copy Arena deck** copies a complete 40-card list for the
Arena Decks import screen; it does not change or submit your event deck.

During a partial scan, **Target** shows the full suggested quantities and
**Review** lists excess copies in freshly observed rows. Once verified,
the guide shows exact changes. The curve, creature count and land mix always
describe the selected suggestion. Choose a cut or use the proposed exchange.
Stack several swaps and undo one at a time. Each preview protects earlier
additions, respects pool quantities and updates the checklist and export.
Draft previews also recompute the basic land split.

The builder combines card ratings with curve, creature and mana heuristics.
The ranking measures fit to those rules. It has no calibrated win probability.
Review nonbasic fixing, splashes, sideboarding, and set-specific interactions
manually. Cards without model ratings or usable metadata, and costs requiring
colorless or snow mana, are excluded and counted in the panel. Incomplete
builds are labeled and cannot be exported. Deck suggestions require a bundled
set and Arena's Detailed Logs; reopening Arena can recover an unsubmitted
pool from its course listing.

## Review Limited games

Use **Review Limited Games…** in the menu bar after a match. Refresh reads
the current and previous Arena logs locally. The newest 12 completed Limited
games appear first. The chart uses end-of-turn life. Choose a turn or use
the arrow keys and Return to jump to its cards. The damage buttons show
the leading known source by name and jump to its largest hit.

Expand **Same pool** to compare the submitted decks, follow changes in copy
counts and find cards that damaged you across multiple complete games.
Select a game to inspect its list or a damage figure to jump to the largest
hit. Game numbers refer to the visible logs, oldest first within each pool.
The pool comparison requires a local seat, a matching first-game connection
and a full main deck and sideboard. It matches the set, format and combined
printing counts, ignoring the five free basics. Later games of a sideboarded
match have no assumed deck. The record describes the sample in the logs.

The table distinguishes draws from selections, discards and surveils. An
arrow beneath a cast shows announced targets when Arena identifies them.
Targets can change and a spell can fail to resolve. A partial log can omit
earlier actions. Results come directly from Arena, including concessions.
Log rotation can remove older games. Select **Save all games…** in the
installed app to keep an interactive HTML copy of the games in the sidebar.
It opens offline in a browser. To keep a local JSON snapshot run
`npm run -s review:games > review.json` from this directory. To supply other
files, append `-- <older-log> <newer-log>` before the redirection. After
`npm run build`, use `npm run -s review:games -- --html > review.html` for
the browser version. Both exports omit player names, account and match IDs,
sideboards and hidden opponent cards.

## Visual checkpoints

The strict E2E run produces the canonical UI screenshots below from an
isolated synthetic 42-pick DSK draft. PNGs are test artifacts, not checked-in
product assets. Generate them with `npm run build && npm run e2e`. That run is
headless: nothing appears on screen, and it saves the PNGs from the hidden
window together with a JSON record of each checked state. To watch the overlay
during the run, use `npm run e2e:visual`.

| Screenshot | What it verifies |
| --- | --- |
| `00-idle.png` | Tiny click-through idle glyph and no draft UI leakage |
| `04-sheet.png` | Full right-column sidebar and fixed #1–#5 probability table |
| `06-p2p6.png` | Populated Pack 2 pool with internal scrolling and pinned footer |
| `08-complete.png` | Compact deck guide with Add/Cut progress and collapsed full pool |

The complete checkpoint list and harness controls live in
[`tests/e2e/README.md`](tests/e2e/README.md).

## Requirements

- macOS 14 or later on Apple silicon, MTG Arena with **Detailed Logs** enabled
  (Options → Account → Detailed Logs (Plugin Support)).
- Live deck tracking and optional **Precise layering** need Screen Recording.
  The draft recommendations and log-based saved-deck verification work without
  it. Captures contain only Arena, are processed locally, and are never saved.

## Package / install

```bash
cd electron
npm install
npm run package                     # unsigned Apple-silicon DMG + ZIP in release/
```

Open the DMG and drag **MTGA Draft Assistant** to Applications. Because this
development build is unsigned, macOS may require Control-clicking the app and
choosing **Open** on first launch. For a local development install, run
`npm run install:local -- --launch`; it typechecks, tests, builds, and copies
the app to `/Applications`, and refuses to replace a running copy.

Run `npm run verify:installed` to compare the installed model, feature files,
Arena printing metadata and set index with the checkout. Packaging and local
installation run this check automatically. The event label and even full card
names can come from Arena when a scoring bundle is missing. Use
`npm run bench:overlay` for a real TRK pack replay and local timing samples.
Use `npm run -s audit:cards` for a per-set JSON report of Arena additions,
corrected printing IDs, competing aliases and model rows with no printing.
It accepts the same optional resource directory as the benchmark. Package
verification also checks row counts, reachability and display types. The
first-pick grade cache includes both set assets and model file contents.

`npm run dev` runs from source. The app lives in the menu bar (card icon):
toggles for badges / HUD / Precise layering, grid calibration, quit.
See [`docs/TESTING.md`](docs/TESTING.md) for automated, source E2E, and live
verification checklists plus the development seams.
See [`docs/RELEASE.md`](docs/RELEASE.md) for the full verification gate,
artifact audit, set-update workflow, and signing/permission boundaries.

## The model bundle

`resources/draftfm/` ships with the app (`Resources/draftfm` in the bundle):

```
model/<tag>/{card_encoder.onnx,card_encoder.onnx.data,scorer.onnx,scorer.onnx.data,constants.npz,meta.json,featurizer_manifest.json}
sets/index.json
sets/<SET>/assets.npz    # model features, name order, and Arena grpId aliases
sets/<SET>/cards.json    # name-keyed identity: rarity, colours, cost, value, type
```

Inference is `main/model/draftfm.ts` (onnxruntime-node), a bit-for-bit port
of `mtga/models/draftfm.py` (`tests/draftfm.test.ts` checks against Python
reference fixtures). Set-relative grades come from scoring the whole set at
P1P1 with an empty pool once per set build (cached under the app's userData,
keyed by a digest of the set's `assets.npz`).

Set bundles use one external card-data source: a dated raw Scryfall
`default_cards` bulk snapshot. Scryfall `arena_id` values supply Arena grpId
aliases; `cards.json` contains no art or card-stat payload. `sets/index.json`
records the model/manifest hashes, snapshot `updated_at`, build time, and
per-set counts. The HUD displays the active provenance as
`DraftFM <model tag> · Scryfall <snapshot date>`.

**Supporting a new set** = shipping a new `sets/<SET>/` (an app update):

```bash
# From the repo root, with the DraftFM data root and a dated snapshot available:
MTGA_DATA_ROOT=/path/to/data .venv/bin/python scripts/build_app_bundle.py \
  --set DSK --scryfall /path/to/default_cards-2026-08-15.jsonl.gz

# Or fetch the current Scryfall bulk snapshot first:
MTGA_DATA_ROOT=/path/to/data .venv/bin/python scripts/build_app_bundle.py \
  --set DSK --fetch --min-date 2026-08-15

# Optional day-zero escape hatch when Scryfall has not published Arena ids:
MTGA_DATA_ROOT=/path/to/data .venv/bin/python scripts/build_app_bundle.py \
  --set XYZ --scryfall /path/to/default_cards-2026-08-15.jsonl.gz \
  --arena-ids /path/to/arena-ids.json
```

`--arena-ids` accepts an explicit JSON object mapping card names to non-empty
grpId arrays; no such overlay ships in the repository or loads implicitly.
Sparse missing Scryfall ids in normal sets are fully reported. HOB is the
stricter day-zero case: it fails loudly until Scryfall publishes its ids or a
complete explicit overlay is supplied. Missing required text embeddings also
fail unless the builder's opt-in zero-fill mode is requested. The weights only
change when a new model is exported.

## Layout

```
main/            Electron main process
  index.ts       wiring: log → parser → coordinator → overlay; tray, shortcuts
  draft/         DraftCoordinator: draft state machine + scoring + history
  model/         DraftFM (onnxruntime), ModelManager (bundle, P1P1 curve), npz reader
  data/          set bundle loader, JSONL draft history
  overlay/       overlay window, layer detector, occlusion math, calibration
  parser/        Player.log watcher + draft parser
  arena-geometry.ts  native helper client (window rect, frontmost, frames)
renderer/overlay/  the single overlay page (badges, HUD, sheet, calibration)
shared/          pure logic used by both sides (state contract, grid layout, ladder…)
native/          arena-window-watch.swift (CGWindowList + one-shot SCK captures)
resources/draftfm/  bundled model + set bundles
```

## Data & files on your machine

- `~/.mtga-tracker/prefs.json` — toggles + grid calibrations
- `~/Library/Application Support/mtga-tracker/draft-history.jsonl` — your picks
  and what the model recommended
- `~/Library/Application Support/mtga-tracker/model-cache/` — P1P1 curves, one
  file per set build. A new build of a set replaces its file.

Set `MTGA_LOG_PATH` to replay a different log; `MTGA_FAKE_ARENA_FILE` (JSON
rect) fakes the Arena window; `MTGA_BUNDLE_DIR` points at another bundle.
