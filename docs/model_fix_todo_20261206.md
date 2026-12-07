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

## Done

- 2026 lookback written (findings above): the app model, data cutoff, the HOB
  out-of-sample result, the `evalproto.py` drift and the TRK asset state.

## Next action

Restore the frozen protocol bytes and stop the formatter from touching them:

```
cd ~/src/mtga
git checkout eval-protocol-v1.1 -- mtga/foundation/evalproto.py tests/test_evalproto.py
git diff --stat eval-protocol-v1.1 -- mtga/foundation/evalproto.py tests/test_evalproto.py  # expect empty
pytest tests/test_evalproto.py
```

The repo has no `pyproject.toml` or other lint config; the "style: lint."
commits (1863319, 81f07d7) came from a formatter run outside the repo. To
guard the bytes, create `pyproject.toml` with
`[tool.black] extend-exclude = "mtga/foundation/evalproto.py|tests/test_evalproto.py"`
and `[tool.ruff] extend-exclude = ["mtga/foundation/evalproto.py", "tests/test_evalproto.py"]`,
then commit the restore and the config together on this branch.

Then, in order:

- [ ] Pull 17lands public draft data for every 2026 set since MSH (HOB, FRA,
  TRK, ...) once ingest works (see Blockers).
- [ ] Score each 2026 set with the frozen model under protocol v1.1 (top-1,
  top-3, log loss, ECE, cluster bootstrap CIs) into one set-by-set table.
- [ ] Retrain or fine-tune through the latest set; compare against
  `v20260809_final_d256` with `paired_bootstrap_diff` on the same drafts.
- [ ] Review the 2026-11-25 TRK assets, rebuild against the new model, then
  commit `sets/TRK/` and `sets/index.json` together.
- [ ] Add a staleness warning in the app when set assets or the model predate
  the newest 17lands data by more than 30 days.

## Blockers

- n41 (`bward`) rejects key SSH (since 2026-09-22), so fresh 17lands data
  needs either Brian restoring the key on n41 or moving ingest to this Mac.
  The first next action (protocol restore) is not blocked.
