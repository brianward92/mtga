# DraftFM out-of-sample follow-up

`draftfm_followup.tex` continues the [introduction paper](draftfm.tex): the
original frozen model, its full-draft out-of-sample performance on The Hobbit
(HOB), and its next forecast for Reality Fracture (FRA). DraftFM has not been
updated or retrained. Creator comparisons support the model evaluation;
the separate HOB-fitted first-pick reference is an exploratory appendix.

The manuscript remains a local review copy. The exact FRA forecast was
[published on September 25, 2026](https://github.com/brianward92/draftfm/releases/tag/fra-p1p1-2026-09-25),
after tabletop prerelease began and before Arena release.

## Build the review and submission files

From the repository root:

```bash
python3 scripts/package_followup_submission.py
```

This rebuilds tables from saved aggregates, compiles the manuscript, and
regenerates the SSRN PDF, portable arXiv source archive, submission metadata,
handoff, and file hashes under `paper/submission/`. It does not evaluate,
train, submit, or publish anything. The explicit source dependency and model
lineage record is [followup_manifest.json](followup_manifest.json).

For just the tables and working PDF:

```bash
python3 scripts/build_followup_tables.py
latexmk -cd -pdf -interaction=nonstopmode -halt-on-error paper/draftfm_followup.tex
```

The table builder verifies the included FRA forecast against its manifest and
requires the complete HOB metric and creator-stage aggregates. It will not
silently fall back to the earlier first-pick-only results. Numerical abstract
fields and submission metadata derive from the same source as the tables.

## Analysis and provenance

Install `requirements-forecast-eval.txt` for the analysis commands. PDF
packaging also needs `latexmk`, `pdfinfo`, and `pdftotext`; the latter two
come from Poppler and check metadata and the portable archive's output.

The [full-draft protocol](../docs/hob_model_protocol_20260927.md) carries
forward top-1, top-3, log loss, 15-bin calibration, all/experienced players,
all/non-forced choices, and the original positional comparisons. The
[aggregate results](../docs/results/hob_model_20260927/) include draft-cluster
intervals and verified input/model provenance. Private per-pick caches stay
under `data/forecast_20260919/hob/`.

The [earlier first-pick analysis](../docs/hob_out_of_sample_20260920.md)
records the separate sealed-CSV evaluation and the HOB-fitted reference.
The [first-pick support discussion](../docs/first_pick_support_20260920.md)
retains the application integration material outside the research note.

The six FRA card images live under `paper/figs/cards/fra/`, with canonical
printing identities, source URLs, and digests in `sources.json`. Builds use
these saved images and need no downloads.

## Subsequent notes

The [recurring-note template](../docs/set_followup_template.md) fixes the
lineage and structure: evaluate the last forecast with the inherited metric
suite, then publish the unchanged model's next forecast with its actual
timestamp. A retrained model starts a new version. This change prepares the
repeatable analysis and packaging workflow; it does not activate scheduled
publication.
