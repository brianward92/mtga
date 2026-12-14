# E2E test harness

Drives a complete synthetic DSK Quick Draft and a synthetic FRA sealed pool
through the built Electron app, with no Arena and no server, and checks the
overlay at each checkpoint. The run uses the repository's local DraftFM bundle
and fails on missing UI states or renderer errors.

It has two modes:

- **Headless** (`npm run e2e`, the default and the release gate). Nothing
  appears on screen: no window, no Dock icon, no menu-bar item, and focus does
  not move. Where a person would look at a picture, the run checks state
  instead: the DOM, the main-process log, the window state the app asked for
  and the files it wrote.
- **Visual** (`npm run e2e:visual`). The overlay is shown on screen for about
  15 seconds and each checkpoint is saved as a screenshot, for a person who
  wants to look.

## How it works

`drive.mjs` creates a temporary, isolated environment:

- a fresh `HOME` and `MTGA_USER_DATA` for preferences, history, and caches
- an empty fake `Player.log` and a fixed `MTGA_FAKE_ARENA_FILE` window rect
- `MTGA_BUNDLE_DIR` pointing at `resources/draftfm` in this checkout
- a generated 42-pick log from `gen-draft-log.mjs`

It launches the repository's built `dist/` app with the local Electron binary,
connects Puppeteer over CDP, streams the generated log and waits on renderer
test hooks. This does not install, replace, or read data from the normal app.

### Headless mode

The app code is the shipped code. The driver changes only how it is launched:

1. It runs a copy-on-write clone of `Electron.app` in the sandbox, with
   `LSUIElement` set, as in the packaged app. The bare `Electron.app`
   registers with macOS as a regular app, with a Dock icon, before any
   JavaScript runs. The clone never does. The Electron executable is only
   linker-signed, so the edited `Info.plist` leaves its signature valid.
   macOS keeps a LaunchServices record of the clone and of its GPU helper
   app, and the records outlive the sandbox. At the end of every run, pass,
   fail or Ctrl-C, the driver stops the app, removes those records with
   `lsregister -u` for the clone and each helper app in it, and then deletes
   the sandbox.
2. It passes `headless-main.cjs` with `electron --require`, ahead of the app.
   Electron is not pointed at the app's folder. It loads a stub app in the
   sandbox, whose main script starts the real app through the preload and
   exits at once if the preload did not load. So without the preload no app code runs,
   and no window or menu-bar item can appear. The driver waits up to 5
   seconds for the preload's record that it started the app. If the record
   does not come, it stops Electron and fails before the DOM checks. An error
   while the preload loads is recorded and ends the process, instead of
   reaching Electron's error dialog. The preload makes the process an
   accessory app and gives the app recording versions of a few Electron
   modules:
   - `BrowserWindow` creates every window hidden, at 0 opacity and at the
     fake Arena position (10000, 10000), which is off every display. `show`,
     `showInactive`, `focus` and `moveTop` only record the request.
     `isVisible()` answers with the requested state, as in the visual run.
     Bounds that would touch a display are refused and recorded.
   - The menu-bar `Tray`, `globalShortcut`, `shell.openExternal` and
     clipboard writes are recorders.
   - Card art from `cards.scryfall.io` gets a local placeholder image and any
     other web request gets a 404, so the run uses no network.
   - Every 50 ms it samples the native window state: visible, focused, Dock
     icon shown, bounds on a display, opacity.
3. It adds Chromium switches that keep a hidden renderer running at full
   speed. The app already turns off background throttling for the overlay.

Page screenshots still work from the hidden window, so headless also saves a
PNG at each checkpoint, next to a JSON record of the checked state. If a
capture fails or stalls for 5 seconds, the run continues with JSON only.

Headless adds these assertions to the shared DOM checkpoints:

| when | assertion |
| --- | --- |
| launch | the preload starts the app within 5 seconds, or the run stops before any app code runs |
| idle | the window is asked to show over the fake Arena rect, floating on top, and click-through with mouse forwarding |
| idle | moving the fake Arena window moves the overlay bounds, and moving it back restores them |
| idle | the renderer viewport is 1512×949 |
| sidebar dwell | the pointer on the sidebar makes the window take clicks |
| Hide | the window is asked to hide, and the tray menu offers **Show Overlay** |
| toggle | the window is asked to show again at the Arena rect, and the tray menu offers **Hide Overlay** |
| end | resizing the fake Arena window to 1280×800 resizes the overlay and the renderer viewport, and the old size comes back |
| after exit | one overlay window, created as a transparent, frameless, non-focusable, always-on-top panel that skips the taskbar |
| after exit | no native show or focus, no refused bounds, no app or window focus request, no Dock show, no shell or clipboard call |
| after exit | at least 100 native samples, with 0 visible, 0 focused, 0 on a display, 0 with the Dock icon, and opacity 0 throughout |
| after exit | one tray item and exactly the two global shortcuts (⌘⇧O and ⌘⇧B) |
| after exit | card art was requested only at Scryfall art URLs, and no other web request was made |
| after exit | the main log has the watcher, bundle, model (DSK and FRA) and log-archive lines, and no error lines |
| after exit | `prefs.json` has the HUD on and both panel sides back on the right |
| after exit | `draft-history.jsonl` holds 42 picks, `model-cache` holds a DSK grade curve and `arena-logs` holds an archived log |
| after exit | the `MTGA_STATE_FILE` mirror shows the completed sealed pool of 90 cards at the Arena rect, with a saved 40-card deck |

## Running

```sh
cd electron
npm run build
npm run e2e

# Optional harness controls:
npm run e2e -- --keep-tmp --port 9333 --speed 8 --out /tmp/draftfm-e2e-shots
# Visual run, on screen:
npm run e2e:visual
# Visual run with the window placed outside the visible desktop:
npm run e2e:visual -- --offscreen
```

- `--keep-tmp` preserves the isolated home, log, fake Arena file and, in
  headless mode, the Electron clone, the stub app and `headless.jsonl`. The
  clone's LaunchServices records are removed anyway.
- `--port` selects the CDP port (default `9333`).
- `--speed` controls how often log streaming briefly yields (default `10`).
- `--out` selects the output directory (default `tests/e2e/shots`).
- `--visual` shows the overlay. `npm run e2e:visual` passes it.
- `--offscreen` places the fake Arena window outside the visible desktop in
  the visual run. Headless always does.

## Checkpoints

| shot | assertion / state |
| --- | --- |
| `00-idle.png` | overlay connected, waiting for a draft |
| `01-p1p1-pack.png` | 14 cells, full sidebar, model + Scryfall snapshot provenance, and no legacy card-stat attribution |
| `02-p1p1-scored.png` | scored chips plus recommendation art/WHY and the stable #1–#5 pick-probability table |
| `03-hover-detail.png` | cursor-driven card and art swap without sidebar reflow |
| `04-sheet.png` | opaque right-column shell from the Deck-header line to the bottom, with inset designed sidebar and fixed ranked block |
| `05-p1p7.png` | eight-card pack with a populated, persistent sidebar |
| `06-p2p6.png` | mid-draft pool with internal list scrolling and a pinned footer |
| `07-calibrate.png` | calibration panel opened from the sidebar footer |
| `08-complete.png` | compact completed-draft guide with Add/Cut progress and collapsed full pool |
| `09-sealed.png` | synthetic 90-card FRA sealed pool, live Add/Cut counts and compact guide geometry |
| `10-sealed-alternative.png` | selecting another color pair changes the displayed build |

Headless writes each checkpoint as `NN-name.json` and, while captures work,
`NN-name.png`. The visual run writes the PNGs. The output directory also
receives `console_main.log` and `console_renderer.log`, and headless adds
`headless.jsonl`, the preload's records. Renderer console errors make the run
fail.

The strict run uses the live-shaped 1512×949 fake Arena rectangle. Its
active-draft sidebar assertions pin the shell 74% through Arena's centred, height-scaled
content box and y=11.5%, through the right and bottom edges; verify the design
in `04-sheet.png` from either mode. The corresponding pure geometry test exercises the same
contract at three window sizes, including letterboxed aspect ratios. The
harness also proves that resting the pointer on the sidebar never yields it,
while an Arena preview leaves it opaque and lifts the covered badge. Ranked
rows and badge chips use the same rounded pack-softmax probability; the WHY
gap uses those probabilities rather than head-to-head dominance.

Completed deckbuilding uses a narrower shell occupying 21.5% of the window
width on either edge. The harness checks the sticky progress header, visible
action rows, duplicate quantities, and shrinking Add/Cut lists using native
observation-shaped input. Pure geometry tests also protect Arena's pool
paging arrow and rightmost card at the smaller live window size.

## Synthetic log

`gen-draft-log.mjs` emits Arena's two-line bot-draft response shape with
0-based raw pack/pick numbers. Its 14 valid DSK grpIds come from
`tests/fixtures/draftfm-reference-DSK.json`, so log generation does not depend
on the generated representation of `cards.json`. The seed controls pack order
and synthetic human choices:

```sh
node tests/e2e/gen-draft-log.mjs --set DSK --picks 42 --seed 11
```

The FRA fixture uses real bundled card IDs in a synthetic pool; it is not a
recording of a live sealed event. The harness feeds it through the log watcher
after completing and hiding the draft. Clipboard writes require a user
click and are not performed by this harness.
