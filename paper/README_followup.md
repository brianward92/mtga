# Gollum or Lake-town Lookout?

*December 21, 2026*

In [August](https://github.com/brianward92/draftfm/blob/draftfm-v1.0/hob_p1p1_forecast.csv)
we ranked Lake-town Lookout 43 places ahead of Gollum, Silent Slinker.
In the first nineteen days of *The Hobbit* on Arena we saw
[793 opening packs](../docs/results/hob_example_20261218/offers.csv)
with both cards.

Forty-one times the drafter took Gollum. How many times did the
drafter take Lake-town Lookout?

None. The other 752 times the drafter took something else.

Suppose we throw out all 793 packs. Could we still have figured
out that we had the two cards in the wrong order?

Of the [remaining opening packs](../docs/results/first_pick_forecast_20261213/hob/cards.csv),
5,248 contained Gollum and 5,207 contained the Lookout. Drafters
took Gollum 286 times. They took the Lookout three times.

In [September](https://github.com/brianward92/mtga/blob/a79b88efd9e720f1a8ecef0413303486e1e42300/paper/draftfm_followup.pdf)
we reported how we did on *The Hobbit* and tried our luck again
on *Reality Fracture*. We had Ajani Unrelenting second and Ajani
Resolute fourth. In 449 opening packs containing both, drafters
took the first 438 times, the second nine times and something
else twice. We had them in the right order. But if we use our
September scores to put odds on the choice between them, we
get about three to one.

*Reality Fracture* gave us 43 such pairs. For each pair we set
aside every opening pack containing both cards. We used the
remaining opening packs from the first week to estimate a
ranking. On days eight through nineteen, when both cards were
in the pack and the drafter took one, we got the choice right
83% of the time. The September ranking got 73% of the same
choices right.

Section 4 of [DraftFM Out of Sample](draftfm_oos.pdf) gives
the calculation. We also scored the two published rankings and
tried updating DraftFM after a week of each of *The Hobbit*,
*Reality Fracture* and *Star Trek*. We have [seven forecasts
for Nauctis](data/nauctis/). We have yet to rank the cards for
that one.

Data from [17Lands.com](https://www.17lands.com/public_datasets)
([CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)).
Card records from [Scryfall](https://scryfall.com/).

## The two notes

The [September 25 note](https://github.com/brianward92/mtga/blob/a79b88efd9e720f1a8ecef0413303486e1e42300/paper/draftfm_followup.pdf)
and the [September 27 revision](draftfm_followup.pdf) give the same
[295-card ranking](data/followup_20260920/fra_p1p1_forecast.csv).
We [published the ranking on September 25](https://github.com/brianward92/draftfm/releases/tag/fra-p1p1-2026-09-25),
after tabletop prerelease began and before play on Arena.

The [December 17 draft](https://github.com/brianward92/mtga/blob/478506df47720b46d74776013a2fd3180ff9399e/paper/draftfm_oos.pdf)
gave six forecasts. [Table 13 of the December 21 note](https://github.com/brianward92/mtga/blob/05599721dd17857cf613c0c340069896767f657d/paper/draftfm_oos.pdf)
keeps those six and adds a seventh. We expect to get about ten more
picks right in a hundred if we can use the first week's drafts.
We [recorded the numbers and the scoring rules](https://github.com/brianward92/mtga/tree/bdf0a72c6ae9cd0c5417c8a586ed44f34cb22748/paper/data/nauctis)
together.

To build the December note from the supplied tables and plots, run
the following from the repository root.

```sh
cd paper
latexmk -pdf -bibtex -halt-on-error draftfm_oos.tex
```

## Rebuilding the September 27 note

The commands below reproduce the ten-page September manuscript.
The files in [submission/](submission/) belong to that version.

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
packaging also needs `latexmk` and two programs from Poppler,
`pdfinfo` and `pdftotext`, to check the metadata and the compiled PDF.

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

The [recurring-note template](../docs/set_followup_template.md) gives the
rules for evaluating a forecast and dating the next one. When we
retrain the model we start a new series.
