# Frozen DraftFM on complete HOB drafts

This extension is recorded on September 27, 2026, before computing its
full-draft results. It is a retrospective evaluation protocol, continuing the
four measures in the introduction paper and `eval-protocol-rebuild-v1`.
The HOB first-pick results were already known. No model fitting, parameter
selection, temperature calibration, or changes to the original model are made.

Use the original final all-32-set d256 model (checkpoint SHA-256
`9442f1deb45bbe697270b016b73676fc38c31597756014728e3daa729afc7fc5`), through
its unchanged ONNX export. Verify all five export digests against the archived
FRA forecast manifest and the HOB asset feature-manifest hash against
`793b9db78f8049f6e3f28fdba0c9f73ab36251c78c3da212fc00e97c9d3a100f`.
Record the HOB asset digest and its source provenance. The app's August 16 HOB
asset differs from the sealed inputs on two cards. Recover the complete
193-card feature table by rebuilding every structured row from the processed
card, face, and set tables whose hashes appear in the public seal. Recover all
188 non-basic frozen text vectors from the historical asset at git revision
`489379668b24f8ebd2a65404a69df2a609e78864`, and the five basic vectors from the
same-manifest BRO bundle. Verify their source hashes and require all 193
P1P1 logits to reproduce the sealed CSV to 1e-4 with identical ordering before
any full-draft inference. No feature is selected by its performance on HOB.
The original export was validated
against PyTorch to maximum absolute logit error 1.91e-6. Also compare batched
evaluation with individual unpadded ONNX calls on observed picks.

Read the existing frozen HOB PremierDraft CSV, SHA-256
`e4388244f7b0678f45b6c665126e54d9ec3e2c465d11be5b20a8faefd3e4015f`.
Score every eligible pick, with the observed human pool, offered pack, draft
position, and observed player skill buckets. Use the original training bucket
encoding, 14 picks per pack, and a set-size scalar equal to the raw card
vocabulary size divided by 400, as in the original evaluation rail. Preserve
the exact raw draft identifiers; reject duplicate draft/pack/pick keys.
Resolve adventure front names to the unique full-name feature record. Retain
basic lands in both the offered candidates and observed pool. For a separate
comparison with static reviews, also save the contextual model's fractional
top-tie credit restricted to non-basic candidates; basic human choices are
ineligible for that ancillary comparison. These restricted predictions do not
enter the full-model metric suite.
Report every exclusion and missing asset explicitly; never silently remove an
unknown offered candidate, insert an absent target, or infer a missing pool.

The primary suite is top-1 agreement (inclusive exact logit ties), top-3
agreement, mean clipped log loss in nats, and top-label expected calibration
error in 15 equal-mass bins. Report all players and the original experienced
slice (win-rate bucket >= 0.55 and games-played bucket >= 100), each including
and excluding forced picks (one distinct candidate). Preserve original metric
implementations. Record argmax-versus-rank disagreements and fractional tie
credit separately. Compare uniform chance `mean(1/n)` on the same picks and
report chance-normalized agreement `(accuracy - chance)/(1 - chance)`.

Use 1,000 percentile bootstrap resamples of whole raw draft IDs, seed 20260809,
matching the introduction paper. Recompute normalized agreement inside each
resample. A resample with only forced choices has undefined normalization;
record its count and omit it from the normalized interval. ECE intervals use
full-sample equal-mass bin assignments, the same
documented approximation as the original evaluation rail. Point estimates
must agree with the original metric library. Player and pod dependence across
drafts remains unaccounted for, as in the introduction paper.

Save per-pick predictions privately; publish aggregate metrics and per-position
curves (all/expert, all/non-forced, with random reference and mean confidence).
Derive reports from cached predictions, recording their digest and the script
and protocol digests. Full-context human-mode results are a different evaluation
from the sealed fixed-skill static P1P1 ranking; retain both and label the
distinction. The deployment checkpoint is evaluated, not the development-width
selection experiment repeated. Outcomes remain behavioral agreement, not
claims about optimal play or wins.

Data from 17Lands.com (CC BY 4.0).

Reproduction, from the repository root (the prepare step requires the sealed
processed source tables under `MTGA_DATA_ROOT`, default `/opt/$USER/dat/mtga`):

```bash
PYTHONPATH=. .venv/bin/python scripts/eval_hob_model.py prepare
PYTHONPATH=. .venv/bin/python scripts/eval_hob_model.py predict
PYTHONPATH=. .venv/bin/python scripts/eval_hob_model.py report
```

The report phase only needs the cached predictions and their metadata. Raw
draft rows and predictions remain local under `data/forecast_20260919/`;
published aggregates go to `docs/results/hob_model_20260927/`.

The [bootstrap verification](results/hob_model_20260927/bootstrap_verification.json)
compares the original fast kernels with literal whole-draft resampling on the
first 100 drafts (4,200 picks). Top-1, top-3, and log-loss results agree exactly;
the ECE interval discrepancy is 0.001668, within the introduction paper's
0.002 tolerance. The result summary preserves the protocol digest recorded at
inference and the updated documentation digest recorded during reporting.

The exact [report-time protocol](results/hob_model_20260927/report_protocol.md)
is archived with its recorded digest. This post-run verification paragraph
and link were appended after reporting; they do not change the analysis.
