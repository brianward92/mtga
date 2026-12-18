# Draft model fix: TODO (2026-12-06, revised 2026-12-13)

Brian has stopped playing. The goal is a correct, current model, and new
features are out of scope. `TODO.md` is Git-ignored (commit f115545), so this
tracked file holds the plan. The commands for every step are in
[`set_update_runbook.md`](set_update_runbook.md).

## Out-of-sample results of the shipped model

Model `_foundation/v20260809_final_d256`, PremierDraft, all drafters, all
picks. The evaluator excluded no row of any scored file.

| Set | Play dates | Picks | Top-1 | Top-3 | Uniform-chance top-1 | Results folder |
|---|---|---|---|---|---|---|
| HOB | 2026-08-11 to 2026-08-29 | 1,833,289 | 57.34% | 88.69% | 23.22% | [`results/hob_model_20260927/`](results/hob_model_20260927/) |
| FRA | 2026-09-29 to 2026-11-01 | 3,430,369 | 53.22% | 86.16% | 23.23% | [`results/fra_model_20261212/`](results/fra_model_20261212/) |
| TRK | 2026-11-10 to 2026-12-05 | 1,530,238 | 55.93% | 87.46% | 23.22% | [`results/trk_model_20261212/`](results/trk_model_20261212/) |

- The numbers are the `all`, `all_picks` row of each folder's `metrics.csv`.
  Play dates are the first and last `draft_time` in its `summary.json`.
- The FRA and TRK rows were recomputed independently from the private
  prediction files and match `metrics.csv` to six decimals. The HOB row is
  the September result (commit 4e4a186).
- FRA TradDraft: 54.12% top-1 over 318,019 picks
  ([`results/fra_model_20261212/traddraft/`](results/fra_model_20261212/traddraft/)),
  recomputed the same way.
- TRK TradDraft is not yet measured to the same standard:
  `results/trk_model_20261212/traddraft/` holds a result, and its numbers
  have not been recomputed independently.

## Findings

- Model in the app: `_foundation/v20260809_final_d256` (manifest 793b9db7...).
  The newest set in its training list (`config.sets` in its `meta.json`) is
  MSH, released 2026-06-26. HOB, FRA and TRK are out of sample.
- Top-1 agreement is lower on both later sets than on HOB: 4.1 points
  lower on FRA and 1.4 points lower on TRK. Uniform chance is 23.2% on all
  three.
- First pick on HOB, sealed prerelease ranking
  (`docs/results/hob_oos_20260920/headline.csv`), experienced players:
  HOB-trained choice model 0.682, Limited Level-Ups 0.543, DraftFM 0.473,
  then five other prerelease sources from 0.470 down to 0.431, random 0.074.
  DraftFM is third of eight predictors, and second of the seven prerelease
  forecasts. On all players it scores 0.506: second of eight, behind only
  the HOB-trained model.
- Agreement by week since release moves in opposite directions in and out
  of sample ([`results/by_week_20261213/`](results/by_week_20261213/),
  PremierDraft, all picks through each set's last full week, including
  FRA's six-day first week). On the two later sets the
  model never saw, top-1 falls: FRA 55.6%, 53.2%, 51.7%, 51.0% and TRK
  56.6%, 55.8%, 55.1%. On four sets in its training list it rises by about
  two points after week 1 and then stays flat: TLA 66.5% to 68.9%, ECL
  67.8% to 70.3%, TMT 68.3% to 70.3%, SOS 67.9% to 69.9%. Each weekly
  figure has a standard error of about 0.1 points with drafts as the
  sampling unit. A second implementation reproduced every cell.
- The sets do not get harder to predict. On first picks, a pick-rate table
  refitted on each week's own drafts and scored on held-out drafts of the
  same week holds or improves (FRA 60.3% to 66.2%), while the frozen model
  falls (FRA 48.7% to 45.0%). Out of sample that table beats the model by
  9 to 21 points at the first pick. On SOS, a training set, the two are
  within 1.5 points. So drafters open a new set close to the model's
  ordering and move to a consensus the model has not seen.
- Only SOS has multiple full weeks of in-sample first picks. MSH has one
  full week, and the public TLA, TMT and ECL files carry no first-pick rows.
- `sets/index.json` lists ECL at 14 picks per pack. The ECL draft file has
  13.
- 17Lands moved its public files from the `17lands-public` S3 bucket to
  `https://data.17landscapes.com/analysis_data` in November 2026 and kept
  the paths. The old bucket answered 403 for every file requested on
  2026-12-12. The catalog of published files is
  `https://www.17lands.com/api/public_datasets`.
- The data root's raw directory holds draft files for MSH (2026-07-07) and,
  downloaded on 2026-12-12, FRA and TRK.
- TRK draft packs include the 30-card Stardates bonus sheet (Scryfall set
  `sds`). The TRK overlay bundle has 306 cards and no row for any of the 30.
  A Stardates card is in the pack on 0.98% of TRK PremierDraft picks.
- The remote ingest box cannot be checked, so its 17Lands and Scryfall
  ingest state is unknown. Two observations: the 2026-12-06 version of this
  file recorded the box rejecting key SSH since 2026-09-22, and on
  2026-12-12 its host name did not resolve from this Mac.
- The nightly `scripts/daily_17lands.sh` does not run on this Mac as written:
  it defaults to `.venv-ml`, which is absent here, and `.venv` here lacks the
  `mtga_repo.pth` that `scripts/setup.sh` installs, so the scripts cannot
  import `mtga` without `PYTHONPATH`.

## Done

- 2026 lookback written.
- `mtga/foundation/evalproto.py` restored to the bytes of tag
  `eval-protocol-v1.1`, and `pyproject.toml` now force-excludes it from black
  and ruff (commit 2554c56). The guard is
  `tests/test_run_frozen_eval.py`, which compares the file with the tag.
  `tests/test_evalproto.py` is not byte-checked and was not part of the
  drift: it differs from the tag by formatting only (commit 08a0f29).
- Full-draft HOB evaluation of the frozen model
  (`docs/results/hob_model_20260927/`, commit 4e4a186), and the follow-up
  paper rewritten around it (commit 43ce1c9).
- TRK overlay assets are tracked (commit e2b75ce).
- Tools: `scripts/sets.py` (look up a set and its next commands),
  `scripts/eval_set_model.py` (the HOB evaluation with the set as a
  parameter), and a one-set `scripts/build_app_bundle.py` build that keeps
  the other sets in `sets/index.json`.
- 17Lands data access restored. `DATA_BASE` in `mtga/lands/config.py` names
  the new host. The downloader reports 404 as "not published" and stops with
  an error on 403 (`mtga/lands/download.py`).
- FRA scored in both formats (`docs/results/fra_model_20261212/`) with the
  sealed features `data/forecast_20260919/fra/features.npz`. The run
  reproduced the first-pick forecast committed on 2026-09-25 on all 295
  cards, with the same ordering and a largest logit error of 4.9e-7.
- TRK scored in both formats (`docs/results/trk_model_20261212/`). The
  PremierDraft result scores the 1,530,238 PremierDraft rows of the
  `PremierDraftCombined` file. The evaluator gained `--extra-assets` and
  `--alias` for the 30 Stardates cards and one card name that the draft
  files spell differently (runbook sections (c) and (d)).

## Next actions, in order

- [x] 1. Restore data access.
- [x] 2. Score FRA and TRK.
- [x] 3. Decide on a retrain. Decision (Brian, 2026-12-13): no retrain.
  Agreement does not fall with time since the training cutoff (TRK scores
  above FRA), and the gap to the in-sample level is knowledge of the new
  set's own consensus, which a refit on older sets cannot supply. Using a
  new set's first picks to close that gap is follow-on research and is not
  scheduled here.
- [ ] 4. Write the next follow-up note with the FRA result
  ([`set_followup_template.md`](set_followup_template.md)), and seal a
  forecast for the next set before its release.
- [ ] 5. Release the overlay with TRK and the commits since tag
  `overlay-v0.2.0` ([`RELEASE.md`](../electron/docs/RELEASE.md)). Decide
  first whether the TRK bundle gets rows for the Stardates cards.

Not scheduled:

- [ ] Add a staleness warning in the app when set assets or the model predate
  the newest 17Lands data by more than 30 days.

## Blockers

No retrain is planned (see action 3). For the record, one would be blocked
on this Mac:

- The training corpus is not here. The raw directory holds draft files for
  MSH, FRA and TRK only, and there are no shards. The corpus download from
  the new host has not been run.
- The shipped checkpoint `best.pt` (sha256 9442f1de...) is not here.
- The data root's `latest` model points at the July `f-full-20260705`
  export. The shipped model is `v20260809_final_d256`.
- TRK has no `PremierDraft` file in the 17Lands catalog. Its
  `PremierDraftCombined` file also holds ContenderDraft rows, and
  `mtga/lands/corpus.py` names only `PremierDraft` and `TradDraft` files.
