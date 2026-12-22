# MTGA / DraftFM

## What this repository provides

1. **DraftFM research and papers.** A cross-set draft model that scores a
   Magic set from its public card records, the code that trains and
   evaluates it, and two manuscripts under `paper/`.
2. **MTGA Draft Assistant** (`electron/`). A macOS overlay for MTG Arena
   drafts that runs the bundled DraftFM model locally.
3. **MTG Registry** (`app/`). A card database browser and physical inventory
   tracker served as a local web app.

It also holds a legacy draft API (per-set models served over HTTP), which
the overlay no longer uses. See [Legacy: Draft API](#legacy-draft-api).

When a new set comes out, follow
[`docs/set_update_runbook.md`](docs/set_update_runbook.md): look up the set
code, add it to the overlay, evaluate the frozen model on it and update the
model.

## DraftFM Research

DraftFM scores the cards in the current pack given the drafted pool. Every
card enters as a frozen 775-dimensional function of its public card record,
with no card or set identities, so an unseen set is scored by the same
machinery as a familiar one.

- **Development result** (abstract of [`paper/draftfm.tex`](paper/draftfm.tex)):
  a 1.6-million-parameter network fitted on 149 million human picks from 29
  expansions reaches 50.8%, 60.4% and 56.7% top-1 agreement on three
  expansions withheld in their entirety. Uniform chance at the opening pick
  is about 7%.
- **Shipped model** `v20260809_final_d256`: the same architecture refitted
  on all 32 observed expansions. It produced the sealed forecast for The
  Hobbit (HOB) before that set was draftable on Arena.
- **Out of sample on HOB**
  ([`docs/results/hob_model_20260927/metrics.csv`](docs/results/hob_model_20260927/metrics.csv)):
  57.34% top-1 and 88.69% top-3 agreement over 1,833,289 picks from 43,650
  Premier Draft drafts, and 54.06% top-1 when forced picks are removed. No
  HOB data entered training.
- **Out of sample on the next two sets** (Premier Draft, same method):
  Reality Fracture (FRA) 53.22% top-1 and 86.16% top-3 over 3,430,369 picks
  ([`metrics.csv`](docs/results/fra_model_20261212/metrics.csv)), and Star
  Trek (TRK) 55.93% and 87.46% over 1,530,238 picks
  ([`metrics.csv`](docs/results/trk_model_20261212/metrics.csv)). Uniform
  chance is 23.2% on all three sets.

Start here:

- Main paper: [`paper/draftfm.pdf`](paper/draftfm.pdf)
- [Gollum or Lake-town Lookout?](paper/README_followup.md) updates the
  [Hobbit note](paper/draftfm_followup.pdf).
- [DraftFM Out of Sample](paper/draftfm_oos.pdf) scores both published
  rankings and gives [seven forecasts for Nauctis](paper/data/nauctis/).
- Protocols: [`docs/eval_protocol.md`](docs/eval_protocol.md) (the protocol
  was frozen at tag `eval-protocol-v1.1`, and the file adds a later chronology
  note and wording edits), [`docs/eval_protocol_rebuild.md`](docs/eval_protocol_rebuild.md)
  and [`docs/hob_model_protocol_20260927.md`](docs/hob_model_protocol_20260927.md)
- Results by set: [`docs/results/`](docs/results/)
- Experiment ledger: [`experiments/ledger.jsonl`](experiments/ledger.jsonl)

### Release (2026-08)

- Model weights, ONNX exports, and pinned manifests:
  [huggingface.co/brianward92/draftfm](https://huggingface.co/brianward92/draftfm)
- Per-pick prediction archive:
  [huggingface.co/datasets/brianward92/draftfm-frozen-eval](https://huggingface.co/datasets/brianward92/draftfm-frozen-eval)

The shipped model's ONNX export is tracked in
`electron/resources/draftfm/model/v20260809_final_d256/`. Its `meta.json`
records the training list and the checkpoint hash (`checkpoint_sha256`), so
verify a downloaded `best.pt` against that value.

The July 2026 working paper was replaced on 2026-08-09 (commit 560fe59). Its
`paper/companion.pdf`, `paper/data/run_manifest.json` and
`paper/data/anchors.json` are in git history only.
`scripts/make_paper_tables.py` reads the last two files, so it does not run
on the current tree. The follow-up paper's tables are rebuilt with
`scripts/build_followup_tables.py` (see `paper/README_followup.md`).

## Live Product: MTG Registry

MTG Registry is the card database browser and physical inventory tracker served
from `app/`.

- Local URL on the prod box: <http://localhost:8000>
- LAN URL currently observed on this box: <http://192.168.4.25:8000>
- Inventory counts are stored in each browser's `localStorage` under
  `mtg_registry_v1_<SETCODE>`.
- The server does not store inventory counts.

The app is intentionally local-first. Card data is loaded from generated JSON
files under `app/data/`, and inventory edits happen entirely in the browser.

## Card Database Pipeline

The card database comes from Scryfall bulk data:

1. `scripts/run_scryfall_download.py` downloads the latest Scryfall
   `all_cards` payload into `/opt/$USER/dat/mtga/scryfall/`.
2. `scripts/run_scryfall_processor.py` converts that raw JSON into parquet
   files under `/opt/$USER/dat/mtga/processed/`.
3. `scripts/build_app_data.py` converts those parquet files into the web app's
   lazy-load schema v4 JSON files:
   - `app/data/index.html`
   - `app/data/bootstrap.js`
   - `app/data/bootstrap.js.gz`
   - `app/data/manifest.json`
   - `app/data/manifest.json.gz`
   - `app/data/sets/<SETCODE>.json`
   - `app/data/sets/<SETCODE>.json.gz`

Set files use compact row arrays:

```json
{"schemaVersion":4,"setCode":"MSH","fields":["id","name"],"cards":[["...","..."]]}
```

The full v4 field list is `id`, `name`, `collectorNumber`, `colors`,
`manaCost`, `typeLine`, `rarity`, `priceUsd`, `priceUsdFoil`,
`priceUsdEtched`, `valueHint`, `imageSmallUrl`, and `imageNormalUrl`.
The processor writes both Scryfall `small` and `normal` image URLs; older
processed data with only `image_url` still builds by using it as the normal
fallback.

Default app builds use a strict union: the historical inventory baseline plus
released Scryfall `expansion` sets discovered from `sets.parquet`. That makes
new main sets appear automatically after the nightly Scryfall refresh without
adding commander decks, tokens, promos, or art-series sets to the normal
dropdown.

Generated app data is ignored by git and rebuilt by the runtime script. If
`app/data/images/` exists as a generated thumbnail directory or symlink, the
manifest advertises the set codes with enough local thumbnail coverage and the
browser tries those local thumbnails before falling back to Scryfall `small`
image URLs. The runtime script fills this cache for the default set so the first
viewport does not depend on a cold Scryfall image request.

## Prod Runtime

This box runs MTG Registry with cron plus a detached `screen` session.

Crontab entries:

- `00 00 * * * /Users/bward/src/mtga/scripts/daily_00_nyt.sh`
- `0 0 * * * /Users/bward/src/mtga/scripts/run_app.sh`

The app runtime is:

- `screen` session name: `mtga`
- server command: `scripts/serve_app.py`
- bind address: `0.0.0.0`
- port: `8000`

The server sends no-store headers for the app shell and manifest. Generated set
JSON is versioned by manifest `buildId`, served with immutable cache headers,
and sent from the precompressed `.json.gz` sidecar when the browser accepts
gzip. Startup serves generated `data/index.html` at `/`; it already contains
the default card metadata and local thumbnail before JavaScript runs. Hydration
then uses `data/bootstrap.js`, which contains the manifest plus the default set
payload, so the default set renders without fetching manifest or set JSON from
app code. The browser decodes only the current/recent sets in a small LRU cache
and delays other set prefetches until after startup. Card images load from local
thumbnails or Scryfall `small` URLs first, then only the current card is
upgraded to `normal` after startup idle time. The live image preload cache is
capped at the current card plus nearby cards.

Health checks:

```bash
screen -ls
lsof -nP -iTCP:8000 -sTCP:LISTEN
curl -fsS -I http://127.0.0.1:8000/
```

Healthy means:

- `screen -ls` shows a detached `mtga` session.
- `lsof` shows Python listening on `*:8000`.
- `curl` returns `200 OK`.

Restart:

```bash
/Users/bward/src/mtga/scripts/run_app.sh
```

## Secondary App: MTGA Draft Assistant

`electron/` contains a separate Electron desktop app named MTGA Draft
Assistant (version 0.2.0). It is a macOS menu-bar app that tails Arena's
`Player.log`, draws one overlay on the Arena window during a draft, and
recommends picks with DraftFM. The model runs locally through
`onnxruntime-node`: the ONNX export and 35 per-set bundles ship inside the
app under `electron/resources/draftfm/`, and the app has no server client.
It is not the web inventory app served on port `8000`.

- Features and usage: [`electron/README.md`](electron/README.md)
- Modules and data flow: [`electron/docs/ARCHITECTURE.md`](electron/docs/ARCHITECTURE.md)
- Tests: [`electron/docs/TESTING.md`](electron/docs/TESTING.md)
- Packaging and adding a set: [`electron/docs/RELEASE.md`](electron/docs/RELEASE.md)

## Legacy: Draft API

This is the earlier self-hosted design: a server box holds the 17Lands data,
trains one pick model per set, and serves an EV-per-card API that the overlay
called. The overlay no longer calls it (nothing under `electron/main`,
`electron/renderer` or `electron/shared` references the API). The code
remains for the box that runs it. Card stats come from 17Lands public data
(CC BY 4.0), so anything user-facing must display "Data from 17Lands.com".

Server pieces (all in `mtga/lands/`, `mtga/models/`, `mtga/draft_api.py`):

1. `scripts/run_17lands_download.py` — ETag-conditional sync of
   `draft_data`/`game_data` per tracked set/format (see
   `mtga/lands/config.py`), plus a strictly once-per-day cache of the site's
   `card_ratings`/`color_ratings` JSON (the new-set cold-start feed).
2. `scripts/build_card_store.py` — canonical grpId table joining 17Lands
   `cards.csv` with the nightly Scryfall parquet.
3. `scripts/run_17lands_etl.py` — duckdb: raw gz CSV -> typed zstd parquet +
   the per-set card vocabulary sidecar.
4. `scripts/run_17lands_metrics.py` — own GIH/OH/GD/GNS win rates, IWD, ALSA,
   ATA with empirical-Bayes shrinkage (`--report` prints a top-20 table).
5. `scripts/train_pick_model.py` — DraftNet-style MLP (pool vector -> per-card
   EV, torch 2.2.2 -> ONNX). Promotion to `latest` is gated on beating the
   incumbent's top-quartile pick agreement on held-out drafts.
   `scripts/replay_draft.py` replays a held-out draft, model vs human.
6. `scripts/serve_draft_api.py` — stdlib JSON API on `0.0.0.0:8100`
   (`/api/v1/{health,sets,cards,ratings,models,score}`), screen session
   `mtga-draft` via `scripts/run_draft_api.sh`.

Environments: `.venv` (web/pipeline) and `.venv-ml` (torch pins; disposable)
— both Python 3.12 built by `scripts/setup.sh` / `scripts/setup_ml.sh`
(Homebrew python if available, else a uv-managed CPython). `.venv-embed`
(`scripts/setup_embed.sh`) is the only one with sentence-transformers. The
nightly scripts default to `.venv-ml`. On a machine that does not have it,
set `MTGA_DRAFT_PYTHON` to an interpreter that can import `mtga`.
`scripts/setup.sh` installs `mtga_repo.pth` into `.venv` for that. A `.venv`
without that file also needs `PYTHONPATH` set to the repository root.

Nightly automation (add to crontab; offset from the midnight Scryfall jobs):

- `30 2 * * * /Users/bward/src/mtga/scripts/daily_17lands.sh >> /tmp/cron_17lands.log 2>&1`
- `15 4 * * * /Users/bward/src/mtga/scripts/run_draft_api.sh >> /tmp/cron_draft_api.log 2>&1`

Health checks:

```bash
screen -ls                                  # detached mtga-draft session
curl -fsS http://127.0.0.1:8100/api/v1/health
```

Data lives under `/opt/$USER/dat/mtga/17lands/` and models under
`/opt/$USER/dat/mtga/models/<SET>/<FORMAT>/<version>/` with a `latest`
symlink. New sets: site ratings serve a heuristic model from day 1; the bulk
draft dump appears ~2 weeks after release and the nightly job trains and
promotes the real model automatically.
