# New set: look it up, bundle it, evaluate it, update the model

Run everything from the repository root. `XYZ` stands for the set code.
`<DATA_ROOT>` is `$MTGA_DATA_ROOT` (default `/opt/$USER/dat/mtga`, see
`mtga/lands/paths.py`). Steps (a) and (d) are offline. Step (c), `--fetch`
in (b) and the corpus download in (e) use the network.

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

TRK needs `--extra-assets` and `--alias`. Its draft files name 341 cards.
The 306-card TRK bundle lacks 30 of them, the Stardates bonus sheet
(Scryfall set `sds`), and spells one card `All Good Things...` where the
draft files say `All Good Things . . .`. The other five are basic lands,
which come from `--basic-assets` for every set. The TRK result was run as:

```bash
HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 PYTHONPATH=. .venv-embed/bin/python scripts/build_app_bundle.py --set SDS \
  --scryfall <DATA_ROOT>/scryfall/default_cards-2026-11-25.jsonl.gz --out <DATA_ROOT>/eval/TRK/bonus_sheet
PYTHONPATH=. .venv/bin/python scripts/eval_set_model.py --set TRK \
  --drafts <DATA_ROOT>/17lands/raw/draft_data_public.TRK.PremierDraftCombined.PremierDraft-rows.csv.gz \
  --extra-assets <DATA_ROOT>/eval/TRK/bonus_sheet/SDS/assets.npz \
  --alias 'All Good Things . . .=All Good Things...' --date 20261212 all
```

The Stardates bundle is under the data root and outside git, so the TRK
result needs that build step before it can be run again.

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
