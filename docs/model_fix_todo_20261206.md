# Draft model fix: TODO (2026-12-06)

Brian has stopped playing; the goal is a correct, current model, not new features.
`TODO.md` is Git-ignored (commit f115545), so this tracked file holds the plan.

## Findings from the 2026 lookback

- Model in the app: `_foundation/v20260809_final_d256` (manifest 793b9db7...).
  Training/eval data stops at 2026-07: the newest 17lands file on this Mac is
  `draft_data_public.MSH.PremierDraft.csv.gz` (2026-07-07); the newest
  frozen-eval split and training runs are 2026-07-04 to 2026-07-09.
- Only one 2026 set has a measured out-of-sample result: HOB
  (`docs/results/hob_oos_20260920/headline.csv`). Expert-pick agreement:
  HOB-trained choice model 0.682, Limited Level-Ups 0.543, DraftFM sealed
  prerelease 0.473 (fifth of eight, behind human creators), random 0.074.
  FRA (2026-09-30 draft) and TRK have no eval at all.
- Degradation is unmeasured rather than shown, but the frozen model scores
  new sets zero-shot from card text, and HOB shows that is weaker than both a
  set-trained model and the best human pick orders.
- `mtga/foundation/evalproto.py` differs from tag `eval-protocol-v1.1` only by
  lint reformatting (commits 1863319, 81f07d7 after the byte restores
  b0bb079 and c737099). No metric logic changed, but the frozen bytes no
  longer match the tag.
- TRK set assets (`electron/resources/draftfm/sets/TRK/`, built 2026-11-25
  from Scryfall 2026-11-25) are untracked; `sets/index.json` is modified.
- n41 (`bward`) rejects key SSH, so its 17lands/Scryfall ingest state cannot
  be checked; this Mac's 17lands raw copy is stale since 2026-07-07.

## TODO

- [ ] Restore `evalproto.py` and `tests/test_evalproto.py` to the
  `eval-protocol-v1.1` bytes and exclude them from the formatter (black/ruff
  `extend-exclude`) so lint stops drifting the frozen protocol.
- [ ] Restore SSH access to n41 (or move ingest here), then pull 17lands public
  draft data for every 2026 set released since MSH (HOB, FRA, TRK, ...).
- [ ] Score each 2026 set with the frozen model under protocol v1.1 (top-1,
  top-3, log loss, ECE, cluster bootstrap CIs) and write one table, set by
  set, so degradation is measured, not inferred.
- [ ] Retrain or fine-tune on data through the latest set; compare against
  `v20260809_final_d256` with `paired_bootstrap_diff` on the same drafts.
- [ ] Decide on TRK: review the 2026-11-25 assets, rebuild against the new
  model, then commit `sets/TRK/` and `sets/index.json` together.
- [ ] Add a staleness check: warn in the app when a set's assets or the model
  predate the newest 17lands data by more than 30 days.
