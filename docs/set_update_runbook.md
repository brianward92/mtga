# New set: look it up, bundle it, evaluate it, update the model

Run everything from the repository root. `XYZ` stands for the set code.
`<DATA_ROOT>` is `$MTGA_DATA_ROOT` (default `/opt/$USER/dat/mtga`, see
`mtga/lands/paths.py`). Steps (a) and (d) are offline. Step (c), `--fetch`
in (b), the corpus download in (e) and the card-list fetch in (g) use the
network.

## (a) Look up the set code

```bash
PYTHONPATH=. .venv/bin/python scripts/sets.py find "star trek"   # name or partial code -> codes
PYTHONPATH=. .venv/bin/python scripts/sets.py list               # one row per known set
PYTHONPATH=. .venv/bin/python scripts/sets.py show XYZ           # everything known + next commands
```

`show` says whether the shipped model trained on the set, lists the overlay
bundle, local 17Lands files and results, and prints the next commands that
apply, with the set filled in. Its bundle command is
`build_app_bundle.py --set XYZ`: add `--fetch` and `--min-date` as in (b)
when the local snapshot is too old. `list --out-of-sample` keeps only sets
the model did not train on. The tool is read-only, and `--online` adds one
request to `api.scryfall.com/sets`.

## (b) Add the set to the overlay

```bash
PYTHONPATH=. .venv-embed/bin/python scripts/build_app_bundle.py --set XYZ --fetch --min-date YYYY-MM-DD
.venv/bin/python scripts/build_arena_mapping.py --emit-app-cards
.venv/bin/python -m pytest tests/test_build_app_bundle.py -q
(cd electron && npm run typecheck && npm test)
```

- Use `.venv-embed` (`scripts/setup_embed.sh`): new card names need text
  embeddings, and the build fails in `.venv` when one is not in the cache.
- `--fetch` downloads the current Scryfall `default_cards` snapshot and
  `--min-date` refuses an older one. Without `--fetch` the newest snapshot
  in `<DATA_ROOT>/scryfall/` is used (`--scryfall PATH` overrides).
- `--arena-ids PATH` takes a JSON object of card name to grpId list, for a
  set whose Arena ids are not on Scryfall yet (TRK was built this way).
- A set the model did not train on has no curated vocab, so its bundle gets
  no basic lands. Add `--basic-lands electron/resources/draftfm/sets/BRO/assets.npz`
  to append BRO's five rows, the ones the evaluator adds in (d).
  `electron/tests/set-bundles.test.ts` fails for a set without them.
- `--emit-app-cards` rewrites `electron/resources/draftfm/arena-cards.json`
  from the installed Arena card database (`--arena-db PATH` to name one).
- The other sets stay in `sets/index.json`, and any dropped entry is printed.

Commit `electron/resources/draftfm/sets/XYZ/`, `sets/index.json` and
`arena-cards.json` together. The app version, tag and packaged build are a
separate release step: [`electron/docs/RELEASE.md`](../electron/docs/RELEASE.md).

## (c) Get the 17Lands draft data

```bash
PYTHONPATH=. .venv/bin/python scripts/run_17lands_download.py --sets XYZ --types draft --no-ratings
```

This writes `<DATA_ROOT>/17lands/raw/draft_data_public.XYZ.<Format>.csv.gz`
with a `.meta.json` sidecar. Without `--types draft --no-ratings` it also
syncs game data and the once-a-day site ratings. `--dry-run` lists the jobs.
`--formats A,B` names the files to ask for (default `PremierDraft,TradDraft`).

- The files are at `https://data.17landscapes.com/analysis_data`
  (`DATA_BASE` in `mtga/lands/config.py`). 17Lands moved them there from the
  `17lands-public` S3 bucket in November 2026 and kept the paths. The old
  bucket answered 403 for every file requested on 2026-12-12.
- The catalog of published files is
  `https://www.17lands.com/api/public_datasets`. Read it for the event types
  a set has before downloading.
- The downloader reports 404 as "not published" and stops with an error on
  403 (`mtga/lands/download.py`).

TRK: the catalog lists its draft data under `PremierDraftCombined`,
`TradDraft` and `PickTwoDraft`, so download it with
`--formats PremierDraftCombined,TradDraft`. The Combined file (modified
2026-12-08) holds 1,530,238 PremierDraft rows and 50,484 ContenderDraft
rows, and the evaluator refuses a file with two event types. The TRK result
scores the PremierDraft rows, copied unchanged into
`draft_data_public.TRK.PremierDraftCombined.PremierDraft-rows.csv.gz`. Its
sidecar records the source file's sha256 and the filter under
`derived_from`. No script in the repository writes that file.

A plain `draft_data_public.TRK.PremierDraft.csv.gz` (modified 2026-11-26)
also downloaded on 2026-12-12. It is absent from the catalog and ends on
2026-11-22, 13 days before the Combined file. It is the evaluator's default
`--drafts` path, so pass `--drafts` for TRK.

## (d) Out-of-sample evaluation of the frozen model

```bash
PYTHONPATH=. .venv/bin/python scripts/eval_set_model.py --set XYZ all
```

`all` runs `assets`, `predict` and `report`. Options: `--format TradDraft`,
`--drafts PATH` (default: the raw file from (c)), `--date YYYYMMDD` (default:
the draft file's retrieval date), `--model DIR` (default: the last tag under
`electron/resources/draftfm/model/`).

- The draft file's `expansion` and `event_type` columns must equal `--set`
  and `--format` on every row, and `--format` must be one the model was
  trained with (the name is case-sensitive). Otherwise the script stops.
- `report` refuses to replace a different result already in the public
  directory: pass `--public-dir` to keep both, or `--overwrite` to replace it.
  The FRA and TRK TradDraft results are in a `traddraft/` folder inside the
  set's result folder, written with
  `--public-dir docs/results/xyz_model_<YYYYMMDD>/traddraft`.
- `--features PATH` scores with a sealed features file in place of the set
  bundle, and checks it against a `features_manifest.json` beside it.
  `--forecast CSV --forecast-sha SHA` reproduces a sealed first-pick forecast
  before scoring. The FRA result used all three.
- Every `pack_card_` name in the draft file needs a feature row. Otherwise
  the script stops with "N draft-file cards have no features" and lists them.
  `--extra-assets NPZ` (repeatable) fills the missing names from another
  bundle's `assets.npz` with the same manifest hash, such as a bonus sheet
  built with `build_app_bundle.py --set CODE --out DIR`.
  `--alias 'DRAFT NAME=ASSET NAME'` (repeatable) gives the set's own row the
  draft file's spelling. The summary records both under `feature_assembly`.
- The model export is checked against a JSON file recording
  `checkpoint_sha256` and `export_sha256`. `--export-manifest PATH` names
  one. The default is `paper/data/followup_20260920/forecast_manifest.json`
  when it names the model's checkpoint. With no such record the summary
  says `export_verified: false`.
- Private, in `<DATA_ROOT>/eval/XYZ/<Format>/`: `features.npz`,
  `predictions.parquet`, `prediction_summary.json`. These stay out of git.
- Public, in `docs/results/xyz_model_<YYYYMMDD>/`: `metrics.csv`,
  `by_position.csv`, `summary.json`, `model_by_position.png`. Commit it.

"Out of sample" means the set is not in the shipped model's training list
(`config.sets` in its `meta.json`). The script refuses a set that is in the
list unless `--allow-in-sample` is passed, and then labels every output
in-sample. The method is [`hob_model_protocol_20260927.md`](hob_model_protocol_20260927.md)
with the set as a parameter. The results so far are
[`results/hob_model_20260927/`](results/hob_model_20260927/),
[`results/fra_model_20261212/`](results/fra_model_20261212/) and
[`results/trk_model_20261212/`](results/trk_model_20261212/).

TRK's draft files name 341 cards. The TRK bundle has a row for each of them
(since 2026-12-13): the 306 cards of the set, the 30 cards of the Stardates
bonus sheet (Scryfall set `sds`), and the five basic lands. One row is named
`All Good Things . . .`, the way the draft files and Arena spell it. So TRK
needs no `--extra-assets` and no `--alias`:

```bash
PYTHONPATH=. .venv/bin/python scripts/eval_set_model.py --set TRK \
  --drafts <DATA_ROOT>/17lands/raw/draft_data_public.TRK.PremierDraftCombined.PremierDraft-rows.csv.gz all
```

On 2026-12-13 the `assets` step of this command gave 341 rows, each equal to
the same card's row in the published TRK features. Only the row order
differs. The published TRK result (`--date 20261212`) predates this bundle.
It was run on the 306-card bundle of that date. The Stardates rows came from
a bundle built with `build_app_bundle.py --set SDS --out
<DATA_ROOT>/eval/TRK/bonus_sheet`, passed as `--extra-assets`, and
`--alias 'All Good Things . . .=All Good Things...'` matched the old
spelling. The basic lands came from `--basic-assets`, as for every set.

## (e) Update the model (retrain through the newest sets)

Run these as `PYTHONPATH=. .venv/bin/python scripts/...` unless shown otherwise.

1. Register each new set: add a `SetSpec` after `"SOS"` in
   `mtga/lands/corpus.py` (`sets.py show XYZ` prints a stub) and raise the
   31-set and 59-shard counts in `tests/test_corpus.py`. TRK has no
   `PremierDraft` file in the 17Lands catalog (see (c)), so decide how its
   PremierDraft rows enter the corpus before step 2.
2. Download and curate: `run_17lands_download.py --corpus`, then
   `run_17lands_etl.py --corpus`. Both refuse MSH (`corpus.EVAL_ONLY`).
3. Refit card features: `.venv-embed/bin/python scripts/build_card_features.py --embed`.
   It will not fit on MSH without `--allow-eval-only` (or pass `--holdout MSH`).
   The featurizer manifest gets a new content hash.
4. Build shards and pin the data: `build_foundation_data.py`, then
   `build_data_manifest.py` (`--check` re-verifies it later). The manifest
   step refuses while an MSH raw file is in `<DATA_ROOT>/17lands/raw`,
   unless `--allow-eval-only` is passed.
5. Train: `train_draftfm.py --name NAME --no-set-ctx`. The shipped model also
   used `--include-eval-only MSH`. Its other settings are the script defaults
   (`config` in its `meta.json`). `--include-eval-only MSH` needs an MSH
   shard directory under `<DATA_ROOT>/foundation/shards/`, and step 4 does
   not build one: `build_foundation_data.py` refuses MSH, and its
   `--features-only --eval-sets MSH` only refreshes the features of a shard
   that exists. `scripts/run_frozen_eval.py` is what builds the MSH shard.
6. Export: `export_draftfm.py --run RUN_DIR --tag TAG --promote`, where
   `RUN_DIR` is `<DATA_ROOT>/foundation/runs/<run_id>`. This writes
   `<DATA_ROOT>/models/_foundation/TAG/` and repoints `latest`. Before
   replacing anything, score the comparison set with the old model (step 8).
   Then copy that folder plus the featurizer manifest from step 3
   (`<DATA_ROOT>/17lands/features/featurizer_manifest.json`) to
   `electron/resources/draftfm/model/TAG/`, remove the old tag folder, and
   update the tag in `electron/renderer/overlay/model-tag.ts` and the
   Electron tests.
7. Rebuild every set bundle against the new manifest hash:
   `.venv-embed/bin/python scripts/build_app_bundle.py --all --model-tag TAG`.
   `--all` covers the sets with a curated vocab plus HOB. FRA and TRK are
   outside it and do not rebuild with a plain `--set`: FRA has its own
   builder, which refuses a model whose manifest differs from the saved
   forecast's, and TRK needed `--arena-ids` (see
   [`RELEASE.md`](../electron/docs/RELEASE.md)). Entries with the old hash
   are dropped from `index.json`, so check that the set count is unchanged
   (35 today) and rerun the tests in (b).
8. Compare old and new on the same drafts of a set `XYZ` that neither model
   trained on. The model from step 5 trained on every set, so the new side
   is a second run of step 5 with `--holdout XYZ`, exported under its own
   tag without `--promote`. (To keep `XYZ` out of the feature vocabulary as
   well, refit step 3 with `--holdout XYZ` for that run. Its manifest hash
   then differs from `TAG`'s. That refit overwrites the data root's
   manifest and feature table, so do it after step 6 has copied `TAG`'s
   manifest, and rerun step 4 before training.) `eval_set_model.py` stops with
   "feature manifest mismatch" when the features were built against another
   model's manifest, so each model needs `XYZ` features built against its
   own manifest, and the order matters:
   - Old model first, before steps 6 and 7 replace its folder and the
     bundles (or later from a checkout of the previous commit), while the
     tracked `sets/XYZ/assets.npz` still carries its hash:
     `eval_set_model.py --set XYZ --model electron/resources/draftfm/model/OLDTAG --private-dir <DATA_ROOT>/eval/compare/XYZ/old --public-dir <scratch>/old all`.
   - Holdout model next, with `--model` naming its export folder (which
     needs its `featurizer_manifest.json` beside `meta.json`) and its own
     `--private-dir` and `--public-dir`. After step 7 the tracked bundle
     serves if this model has the same manifest hash as `TAG`. Otherwise put the
     folder at `electron/resources/draftfm/model/NEWTAG/`, build features
     outside the tracked bundle with
     `.venv-embed/bin/python scripts/build_app_bundle.py --set XYZ --set BRO --model-tag NEWTAG --out <scratch>/sets`,
     and add `--features <scratch>/sets/XYZ/assets.npz --basic-assets <scratch>/sets/BRO/assets.npz`.
     While `NEWTAG` is in the repository the default model is the last tag
     by name, so pass `--model` or `--model-tag` on every command, and
     remove the folder afterwards.
   - Read the two `predictions.parquet` files with pandas and call
     `evalproto.paired_bootstrap_diff(new, old, evalproto.top1)`. It returns
     the difference in top-1 agreement and a 95% interval over the drafts
     both files share.

Blockers on this Mac as of 2026-12-12:

- The training corpus is not here: `<DATA_ROOT>/17lands/raw` holds draft
  files for MSH, FRA and TRK only, and `<DATA_ROOT>/foundation/shards` does
  not exist. Step 2 downloads the corpus again from the host in (c). That
  download has not been run.
- The shipped checkpoint `best.pt` (sha256 `9442f1de...`) is not here. The
  README points to the weights at `huggingface.co/brianward92/draftfm`.
- `<DATA_ROOT>/models/_foundation/latest` points at the July
  `f-full-20260705` export. The shipped model is `v20260809_final_d256`.

## (f) A model version is frozen

Any change to weights, features, vocabulary, text encoder or scoring is a
new version with its own tag. Keep the previous version's forecast and
results, and never overwrite a forecast after the set has been observed:
see [`set_followup_template.md`](set_followup_template.md).

## (g) Seal a forecast before release

A first-pick forecast for a new set is sealed on the day Scryfall lists the
whole set, before prerelease play. The frozen model scores the card list.
No 17Lands data is read. The rules for a public forecast are in
[`set_followup_template.md`](set_followup_template.md), section "The next
public prediction". The steps below are the ones that sealed the FRA
forecast in `data/forecast_20260919/`, with the set as a parameter.
`<DAY>` is the retrieval date as `YYYYMMDD`, and `<REL>` is the set's
tabletop release date as `YYYY-MM-DD`.

1. Watch the card list. This makes one request and writes nothing:

   ```bash
   PYTHONPATH=. .venv/bin/python scripts/fetch_set_cards.py --set XYZ --count
   ```

   On 2026-12-13 Scryfall listed 24 English NAU printings. A full set has
   several hundred.

2. Fetch the card list into a new folder. A folder that already holds a
   card list is never overwritten, so a later snapshot needs a new folder.

   ```bash
   PYTHONPATH=. .venv/bin/python scripts/fetch_set_cards.py --set XYZ \
     --out-dir data/forecast_<DAY>/inputs --extra 'spg=set:spg date:<REL>'
   ```

   The main query is `set:xyz lang:en` with `unique=prints` and
   `order=set`. Each `--extra 'LABEL=QUERY'` adds one search for bonus-sheet
   or guest cards. FRA used `spg=set:spg date:2026-10-02` for its 10 Special
   Guests. The script writes each page as received with a sidecar (url,
   fetched_at, sha256), the merged `xyz_cards.json`, the count table
   `xyz_card_counts.csv` and `xyz_fetch_summary.json`. Requests are at
   least 100 ms apart and carry a generic client name.

3. Check that the list is complete. Read the report the script prints:
   - `listed` equals `fetched` for every query.
   - The main set has no missing collector numbers up to its highest one,
     and the highest one matches the set size Wizards announced.
   - The rarity counts look like a full set. FRA had 86 common, 109
     uncommon, 65 rare and 29 mythic names in the main set, plus 10 guests.
   - No line says `incomplete record`.
   - The booster flag may still be unset. FRA had 0 of 471 printings
     marked at its seal, so this flag alone does not show an incomplete list.

   If anything is missing, wait and fetch again into a new folder.

4. Prepare the features. The text encoder runs offline from the copy of
   `BAAI/bge-small-en-v1.5` kept with the FRA forecast. Point `HF_HOME` at
   a working copy so the archive is never written to.

   ```bash
   mkdir -p <scratch>/hf_home && cp -R data/forecast_20260919/hf_cache/hub <scratch>/hf_home/
   M=electron/resources/draftfm/model/v20260809_final_d256
   ARGS=(--set XYZ --cards data/forecast_<DAY>/inputs/xyz_cards.json
     --manifest $M/featurizer_manifest.json --version-dir $M
     --reference-seal data/forecast_20260919/inputs/seal_manifest.json
     --out-dir data/forecast_<DAY>/xyz)
   HF_HOME=<scratch>/hf_home HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 \
     PYTHONPATH=. .venv-embed/bin/python scripts/score_set_forecast.py prepare "${ARGS[@]}"
   ```

   `--checkpoint` is optional. The checkpoint `best.pt` is not on this Mac,
   so the script verifies the export instead: its `meta.json` must name the
   seal's checkpoint digest (`9442f1de...`), the export must match the seal's
   description of it, and its five `.onnx`, `.onnx.data` and `.npz` files
   must match the digests recorded in
   `paper/data/followup_20260920/forecast_manifest.json`
   (`--export-manifest` names another record). Any difference stops the run.
   The manifests then say that the checkpoint file was not present and the
   export was verified. With `--checkpoint`, its sha256 must equal the seal's
   and nothing else changes.

5. Score:

   ```bash
   PYTHONPATH=. .venv/bin/python scripts/score_set_forecast.py score "${ARGS[@]}"
   ```

   This writes `xyz_p1p1_forecast.csv`, the same table as parquet and
   `forecast_manifest.json` with every input and output digest. Its status
   reads "local candidate; not publicly sealed".

6. Verify. Run steps 4 and 5 again into a second folder and check that
   both CSV and parquet files have the same sha256. Check that the CSV has
   one row per name and that this count equals the sum of `scored_names` in
   the count table. To check the tooling itself, rerun the FRA forecast
   from `data/forecast_20260919/inputs/fra_cards.json` into a scratch
   folder. On 2026-12-13, without the checkpoint, it gave a CSV with sha256
   `116fc528...`, byte-identical to the sealed one, and the parquet,
   `features.npz` and `cards.csv` were byte-identical too. Replaying the
   saved FRA pages with `fetch_set_cards.py --replay
   data/forecast_20260919/inputs --extra 'spg=set:spg date:2026-10-02'`
   rebuilds `fra_cards.json` byte for byte.

7. Package and publish. The public forecast holds the complete scored card
   list with canonical card identities, raw scores, ranks and letter
   grades, the conditioning settings, the input digests, the model version
   and the output digests: the CSV, `forecast_manifest.json`,
   `features_manifest.json`, `xyz_fetch_summary.json` and
   `xyz_card_counts.csv`. Publication is a separate step that someone does
   and records.

Record five timestamps, each on its own:

| Timestamp | Where it comes from |
|---|---|
| Card data retrieval | `last_fetched_at` in `xyz_fetch_summary.json` |
| Forecast generation | `generated_at_utc` in `forecast_manifest.json` |
| First public publication | The public artifact itself. Link it. |
| Prerelease play | The first day of tabletop prerelease events |
| Digital release | The set's release on Arena |

A local file or hash proves neither public availability nor a prerelease
commitment. The forecast counts from the moment it is public. If it went
public after prerelease play began, say exactly that. Until it is public,
call it a local candidate.
