# DraftFM follow-up submission handoff

Local review copy; manuscript not submitted by this build. These files reflect the manuscript dated
**September 27, 2026 — Working draft**. The FRA forecast already has its separate
[September 25 public release](https://github.com/brianward92/draftfm/releases/tag/fra-p1p1-2026-09-25).

Regenerate this handoff, its metadata, all tables, the PDF, and the portable
source archive after any manuscript change:

```bash
python3 scripts/package_followup_submission.py
```

## Submission metadata

- Title: DraftFM Out of Sample: The Hobbit and a Forecast for Reality Fracture
- Author: Brian Ward
- Affiliation: Independent Researcher
- Contact: brian.ward.92@gmail.com
- Original paper: arXiv:2608.19568
- Keywords: machine learning; draft recommendation; prerelease forecasting; Magic: The Gathering; out-of-sample evaluation
- Suggested arXiv categories: cs.LG primary, cs.AI cross-list, as in the original paper.
- arXiv comments: `10 pages, 2 figures, 6 tables. Follow-up to arXiv:2608.19568. Out-of-sample evaluation of the unchanged DraftFM model on The Hobbit and its published Reality Fracture forecast. Code and artifacts: https://github.com/brianward92/mtga`

Abstract generated from the current manuscript:

> The original DraftFM paper asked whether a model trained on earlier Magic: The Gathering expansions could draft a new set from its cards alone. It ended with a sealed forecast for The Hobbit (HOB) and a commitment to evaluate it once human drafts became available. This note follows through. We evaluate the same frozen 1.6-million-parameter model on 1,833,289 HOB picks from 17Lands, carrying forward the original paper's top-1 and top-3 agreement, log loss, calibration, and analysis by draft position. Top-1 agreement is 57.34% over all picks and 54.06% when forced choices are removed. No HOB observations have entered training, checkpoint selection, or calibration. Archived creator reviews provide a separate comparison at the opening pick and later in the draft. We then put the unchanged model's next prediction on the table: a ranking for Reality Fracture (FRA), published before its Arena release. The aim is a continuing sequence of out-of-sample tests of one model. Each new set supplies both an evaluation of the last forecast and a reason to look forward to the next.

## Files

- `draftfm_followup_ssrn.pdf`: 10-page review PDF.
- `draftfm_followup_arxiv_source.tar.gz`: portable LaTeX source, generated
  tables, figures, forecast CSVs, and provenance manifests.
- `metadata.json`: title, abstract, date, and counts generated from this manuscript.
- `sha256.json`: source and submission-file hashes.
- `verification.json`: independent source-archive compilation and PDF-text check.

The source dependency list is in `../followup_manifest.json`. Building the
package consumes saved evaluation aggregates; it does not score, train, or
publish a model. Inspect the submission service's rendered PDF before
finalizing a submission. The six card images retain their Wizards of the
Coast attribution and source records in the archive.
