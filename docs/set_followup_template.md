# DraftFM set follow-up notes

Each note answers the question left open by the previous one: how did the
published model perform when a new expansion became observable? It then puts
the same model in front of the next expansion. The series follows the
[original paper](../paper/draftfm.tex), with the model's out-of-sample
performance as its main result and prerelease card reviews as an optional
comparison.

This document describes the recurring analysis and publication package. It
does not schedule or activate publication to an external service.

## The experiment carried forward

Record the exact model version before evaluating a set. For the first
follow-up, this is the original final 32-set, width-256 model that produced
the HOB forecast. It is a different checkpoint from the three 29-set width
comparison runs in the introduction paper. Their BRO, FDN, and MSH results
are development evidence: those sets helped select the width.

An unchanged-model follow-up keeps the weights, architecture, feature
vocabulary, text encoder, and scoring conventions fixed. New public card
records are transformed using that existing machinery. Adding cards to the
input table does not itself retrain the model. Record the new input table
and its hash as well as the frozen transformation's hash.

The feature-manifest digest identifies the transformation, not every card
record supplied to it. A later revision of a card's text can change its
representation with the weights and manifest unchanged. Preserve the
forecast's original card snapshot and feature inputs; reproduce its scores
and ordering when those inputs are available. Describe any later input
revision explicitly rather than treating a matching model hash as proof
that the complete forecast inputs are identical.

A change to weights, feature definitions, vocabulary, text encoder,
calibration, or scoring behavior creates a new version. Give it an explicit
version identifier and fitting cutoff, describe what changed, and preserve
the previous version's forecast and evaluation. Do not replace a forecast
after observing the set. A separately fitted set-specific reference can be
reported as an additional experiment without changing DraftFM, provided its
access to target-set data is clear.

## Manuscript structure

**Title:** DraftFM Out of Sample: *[Evaluated Set]* and a Forecast for
*[Next Set]*.

**Abstract.** Identify the model and whether it changed. Give the completed
set's main full-draft results, the scope of the observed data, and the next
set's forecast. An optional reviewer comparison should not displace these
points.

**Introduction.** Connect directly to the previous note's prediction and
the original day-zero question. Explain what is now observed and what
remains prospective. State plainly whether the model has been updated or
retrained.

**Model and evaluation.** Briefly identify the inherited model, frozen
inputs, conditioning, available draft formats, observation period, and
metric definitions. Cite the original protocol and list any departures.
The first-pick ranking and the full contextual policy are separate objects:
the former can be checked from its archived CSV; the latter requires
inference on each observed pack and pool.

**Out-of-sample results.** Lead with the full metric table, then explain
agreement across the draft, the contribution of shrinking packs, and
calibration. Report useful results and failures on the same terms. Include
the original development results only as context, with their different
training corpus and role in model selection visible.

**Optional comparisons.** Put archived creator reviews, card-outcome
associations, or post-release fitted references after the main model
results, or in an appendix. Each answers a narrower or different question.
Do not make the recurring evaluation depend on finding creator coverage.

**The next forecast.** Describe the next set's public card snapshot and
draftable card universe. Show a few leading predictions and a distinctive
prediction worth revisiting. Preserve the original ordering even when a
card looks surprising. Presentation grades are set-relative bands, not
measured outcomes or calibrated probabilities.

**Conclusion.** Explain what the completed evaluation adds to the evidence
for transfer. End with the next forecast and the commitment to evaluate it
under the same definitions when data arrive, whatever the result.

**Reproduction appendix.** Link input and output hashes, aggregate results,
protocols, code revision, and executable commands. Keep implementation
details that do not affect interpretation here.

## Evaluation checklist

The [original evaluation protocol](eval_protocol_rebuild.md) supplies the
definitions. Reuse its metric implementation where possible, and document
any necessary difference before computing new results.

- Freeze the 17Lands source file by retrieval timestamp and SHA-256. Report
  the actual start and end of observed play separately from the download
  date, along with raw rows, scored rows, drafts, and exclusions.
- Verify the model checkpoint and frozen feature transformation against
  their recorded hashes. Preserve the public forecast bytes and verify
  their digest separately from new full-draft inference.
- Score every eligible pick, using the player's observed pack and drafted
  pool. Use evaluation mode and the same forward path as the original
  model. Human-mode evaluation uses each player's observed skill buckets;
  a fixed deployment skill condition is a separately labeled analysis.
  These are predictions on observed contexts, not a simulation that rolls
  forward the model's own picks.
- Report top-1 agreement, top-3 agreement, mean log loss in nats, and
  top-label expected calibration error with 15 equal-mass bins. Preserve
  the original rank-based agreement definition and report exact ties with
  the argmax as a diagnostic.
- Report all four metrics for all players and the experienced-player
  slice, each with all picks and non-forced picks. Experienced means a
  win-rate bucket of at least 0.55 and a games-played bucket of at least
  100. A forced pick has one distinct candidate card name.
- Report each available draft format separately before pooling. An absent
  format is a coverage limit, not evidence about that format's performance.
- Report agreement by pack and pick beside the uniform baseline, the mean
  of each row's `1 / n_options`. Report chance-normalized agreement,
  `(agreement - baseline) / (1 - baseline)`, excluding forced rows where
  the denominator is zero. Include positional calibration and the
  experienced-player comparison so aggregate agreement does not obscure
  the behavior studied in the original paper.
- Use draft-cluster percentile bootstrap intervals for the original
  metrics and positional summaries, retaining the original 1,000
  resamples and recorded seed. Reuse resamples for paired comparisons.
  Preserve the original equal-mass ECE point estimate and document the
  fixed-bin approximation used for its intervals. Prefer exact source
  draft identifiers when available; record any grouping approximation.
- Cache predictions once, then derive tables and figures from them. Record
  prediction-file hashes, counts, source revision, runtime environment,
  inference settings, and report settings. Do not fit models or rerun
  inference as a side effect of compiling the manuscript.

An implementation that omits a metric or population must mark it as missing
and explain why. It cannot describe a first-pick-only evaluation as the full
original benchmark suite. Earlier literature numbers also remain literature
comparisons unless those agents have actually been evaluated on the same
new data.

## Optional creator and fitted-reference analyses

At P1P1, an archived card ranking can be restricted to the observed pack
without inventing pool preferences. Preserve the source snapshot, native
ordering, coverage rules, and the recorded treatment of special grades.
Require complete offered-card coverage for a shared-pack comparison. If
`k` cards tie for highest grade, uniform tie-breaking gives `1/k` agreement
credit when the chosen card is among them. This differs from the original
neural metric's exact-logit rank convention; label the two clearly.

Static reviews can also be evaluated later in a draft, but their lack of
pool conditioning defines that comparison. Report the draft positions and
policy explicitly. Do not describe a static grade policy as the reviewer's
full drafting behavior. If cards or packs are excluded for shared coverage,
keep those populations separate from the main DraftFM evaluation.

Any reference fitted on the new set must state what data it observes, its
training/test split, selection procedure, and whether its recipe preceded
inspection of results. Keep its predictions held out from its own fit.
Its performance measures the benefit of a different information set; it
does not turn the frozen model into a retrained one.

## The next public prediction

Record card-data retrieval, forecast generation, first public publication,
prerelease play, and digital release as separate timestamps. Link the
public artifact that establishes publication. A locally generated file or
hash proves neither public availability nor a prerelease commitment.

If the forecast was published after prerelease began but before Arena
release, say precisely that. If it has not yet been published, describe it
as a local candidate. A new manuscript date does not change an existing
forecast's publication date. Record whether the next set has contributed
any observed picks to fitting or analysis, and distinguish a prospective
forecast from retrospective analysis choices.

The public forecast should contain the complete scored card universe,
canonical card identities, raw scores, ranks, presentation grades,
conditioning settings, input hashes, model version, and output hashes.
Freeze the next set's evaluation recipe before its relevant outcomes are
examined. Carry any unexpected card prediction into the next note instead
of replacing it with a more conventional choice.

## Recurring package

Use a versioned manifest for each note. It should supply these fields to
the analysis and rendering tools:

| Record | Required contents |
|---|---|
| Lineage | Original paper; preceding note; model version; unchanged or new version; fitting cutoff and training sets |
| Frozen model | Checkpoint digest; feature transformation digest; text encoder version; architecture and scoring settings |
| Evaluated set | Set code; format coverage; source location and digest; retrieval and observation dates; population counts |
| Evaluation | Protocol revision; prediction and aggregate paths and digests; metric, slice, bootstrap, and conditioning settings |
| Next forecast | Set code; card snapshot and digest; card universe; forecast digest; generation and publication timestamps; public artifact link |
| Manuscript | Title; author; date; abstract; tables and figures; source dependencies |
| Package | Built PDF; portable source archive; reproduction instructions; checksums |

Generate the manuscript's numerical tables and figure data from the saved
aggregates. Generate submission metadata from the same manuscript metadata
so titles, abstracts, dates, and page counts do not drift across copies.
Build the PDF and a source archive with an explicit dependency list, then
verify that the extracted archive compiles independently. Keep the forecast
and result manifests alongside the package.

The repeatable sequence is: verify the previous public forecast, freeze the
newly available observations, run the inherited evaluation, prepare the
next forecast, write the result and preview, and build the publication
package. Publication is a separate recorded action. The next cycle begins
from the artifacts that were actually made public.
