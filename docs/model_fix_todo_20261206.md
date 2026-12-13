# Draft model fix: TODO (2026-12-06, revised 2026-12-12)

Brian has stopped playing; the goal is a correct, current model, not new features.
`TODO.md` is Git-ignored (commit f115545), so this tracked file holds the plan.
The commands for every step are in
[`set_update_runbook.md`](set_update_runbook.md).

## Findings from the 2026 lookback

- Model in the app: `_foundation/v20260809_final_d256` (manifest 793b9db7...).
  The newest set in its training list (`config.sets` in its `meta.json`) is
  MSH, released 2026-06-26. The only raw 17Lands file in this Mac's data
  root is `draft_data_public.MSH.PremierDraft.csv.gz` (2026-07-07).
- For the shipped model, HOB is the only 2026 set with a measured
  out-of-sample result, and it has two:
  - Full draft, frozen model (`docs/results/hob_model_20260927/metrics.csv`):
    top-1 57.34% over all 1,833,289 picks, 54.06% with forced picks removed,
    56.11% for experienced players.
  - First pick, sealed prerelease ranking
    (`docs/results/hob_oos_20260920/headline.csv`), experienced players:
    HOB-trained choice model 0.682, Limited Level-Ups 0.543, DraftFM 0.473,
    then five other prerelease sources from 0.470 down to 0.431, random 0.074.
    DraftFM is third of eight predictors, and second of the seven prerelease
    forecasts. On all players it scores 0.506: second of eight, behind only
    the HOB-trained model.
- FRA and TRK have overlay bundles but no evaluation: neither has a draft
  file on this Mac.
- Degradation on later sets is unmeasured rather than shown. On HOB first
  picks the frozen model was weaker than a set-trained model and, for
  experienced players, than one human review.
- From this Mac the 17Lands public S3 bucket answered 403 for every object
  tried on 2026-12-12 (observed directly), including the MSH file that
  downloaded in July. The downloader reports 403 as "not published", so a
  missing file does not show that a set has no data.
- The remote ingest box cannot be checked, so its 17Lands and Scryfall
  ingest state is unknown. Two observations: the 2026-12-06 version of this
  file recorded the box rejecting key SSH since 2026-09-22, and on
  2026-12-12 its host name did not resolve from this Mac.
- The nightly `scripts/daily_17lands.sh` does not run on this Mac as written:
  it defaults to `.venv-ml`, which is absent here, and `.venv` here lacks the
  `mtga_repo.pth` that `scripts/setup.sh` installs, so the scripts cannot
  import `mtga` without `PYTHONPATH`.

## Done

- 2026 lookback written (findings above).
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
- Tools for the remaining steps: `scripts/sets.py` (look up a set and its
  next commands), `scripts/eval_set_model.py` (the HOB evaluation with the
  set as a parameter), and a one-set `scripts/build_app_bundle.py` build that
  keeps the other sets in `sets/index.json`.

## Next action

See what is outstanding, then evaluate FRA and TRK once their draft files
are reachable (see Blockers):

```
cd ~/src/mtga
PYTHONPATH=. .venv/bin/python scripts/sets.py list --out-of-sample
PYTHONPATH=. .venv/bin/python scripts/sets.py show FRA
PYTHONPATH=. .venv/bin/python scripts/run_17lands_download.py --sets FRA,TRK --types draft --no-ratings
PYTHONPATH=. .venv/bin/python scripts/eval_set_model.py --set FRA all
PYTHONPATH=. .venv/bin/python scripts/eval_set_model.py --set TRK all
```

Then, in order:

- [ ] Commit `docs/results/fra_model_<date>/` and `trk_model_<date>/` and
  put HOB, FRA and TRK in one set-by-set table (top-1, top-3, log loss, ECE,
  cluster bootstrap intervals).
- [ ] Retrain through the latest set (runbook section (e)) under a new
  version tag, then compare against `v20260809_final_d256` with
  `paired_bootstrap_diff` on the same drafts.
- [ ] Rebuild every set bundle against the new model and commit the model
  folder, the bundles and `sets/index.json` together.
- [ ] Add a staleness warning in the app when set assets or the model predate
  the newest 17Lands data by more than 30 days.

## Blockers

- Data access is the real blocker, so there is no FRA or TRK draft file to
  evaluate. The 17Lands bucket answered 403 for every object tried from
  this Mac on 2026-12-12. The remote ingest box is unreachable: the earlier
  note recorded it rejecting key SSH since 2026-09-22, and on 2026-12-12 its
  host name did not resolve from this Mac. How to regain access is Brian's
  call.
- Retraining is also blocked on this Mac: the training corpus (raw 17Lands
  files and shards) is not here, the shipped checkpoint `best.pt`
  (sha256 9442f1de...) is not here, and the data root's `latest` model points
  at the July `f-full-20260705` export rather than `v20260809_final_d256`.
