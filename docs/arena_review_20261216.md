# Arena and DraftFM review, December 16–17, 2026

## The panel was telling the truth about TRK

Two separate failures produced missing badges. The event parser can read TRK
and Arena can supply card names even if the installed model has no TRK assets.
The old application in Applications identified 14 cards on the opening pack
and produced zero scored chips. Checking the checkout alone missed this.
The replacement installation verified the model and all 35 sets, then scored
14 of 14. Run `npm run verify:installed` from `electron` after updating data.

The second failure happened with scores already available. At pack 3 pick 4
only one of eleven chips appeared initially. Seven were visible roughly 1.5
seconds later even though the score state was ready within 13 ms. A stale
card preview hid new badges. Clearing the old obstruction on a new pack and
using only occupied card rows restored all ten chips at the next reveal.
A separate ordering bug put lands in the wrong place within a rarity tier.
Hovering Hoshi Sato had shown Subspace Anomaly. The regression checks use
Arena's visual order independently of DraftFM's rank order.

## What a full draft exposed

The live test picked up at pack 2 pick 3. The final 26 picks included
consecutive picks, hover changes and independent badge and overlay toggles.
In the builder, Arena's initial 59 cards became a blue-red deck with 23
spells, nine Islands and eight Mountains. The two most useful checks were
whether the saved deck agreed with the displayed quantities and whether a
suggestion survived a fast sequence of cuts. A simple 40-card counter missed
wrong copies. The guide now shows per-card differences, updates the curve
after a preview and asks for a better view when the scan is incomplete.
Restoring Arena to a 480 × 327 window also exposed clipped controls and a
hidden first quantity. Both the small and normal layouts have regression
checks.

Arena recorded **7 wins and 2 losses in 166 turns** across nine games.
The submitted deck at connection time confirmed all three lists.

| Games | Change before the first game in this group | Results |
| --- | --- | --- |
| 1–2 | Initial list | W L |
| 3–4 | Replaced Tal Shiar Analyst with Marooned | W L |
| 5–9 | Replaced one of three Cloistered Telepaths with Perils of the Past | W W W W W |

Oberth-Class Starship dealt 13 damage in game two and 20 in game four.
Those losses prompted a test of flexible artifact removal. Perils of the
Past destroyed Cybernetic Specialist in game five and saved Enterprise
NX-01 in combat in game nine. This sample cannot isolate a swap's effect on
win rate. The useful result is that the review makes the reason for a change
and the subsequent plays inspectable.

The postgame checks included a canceled cast in game seven, an Island
played from exile and a ship returned and replayed in game eight, and a
removal spell cast twice with different targets in game nine. Six separate
hits in game eight added to 17 damage. In game nine the opponent conceded
at 10 life while we had 5. The review uses Arena's explicit game result and
concession reason.

**Review Limited Games…** reads up to 12 completed games from the current
and previous logs. Pool matching uses set, format and the combined main and
sideboard printing counts, excluding free basics. Two identical pools can
therefore group together. Missing connection evidence leaves a game ungrouped.
Partial timelines contribute to the recorded results and are excluded from
repeated damage totals. A local HTML export preserves the visible games
after log rotation. It contains the submitted main decks, public actions
and the local player's cards. Keep personal exports out of version control.

## Where the time went

Samples from this Mac with the same TRK pack and a scoring-capable bundle.
The original installation missing TRK is excluded from latency comparisons.
The last column uses medians across five fresh processes on the final code.

| Operation | Earlier sample | Intermediate sample | Final |
| --- | ---: | ---: | ---: |
| Synchronous pack setup | 56.58 ms | 58.99 ms | 50.31 ms |
| First result | 114.50 ms | 81.76 ms | 73.13 ms |
| Warm median, 100 scores | 0.809 ms | 0.620 ms | 0.587 ms |
| Warm p95 | 1.085 ms | 0.813 ms | 0.698 ms |
| Infer a set from printing IDs, first call | 113.74 ms | 30.69 ms | 27.47 ms |
| Separate day-zero Arena database lookup sample | 47.7 ms | 6.3 ms | — |

These are spot checks. Synchronous setup remains a cost. Repeat with
`npm run bench:overlay` and the target resource directory. During pack three,
the next pack in the log reached the scored state mirror in about 7–15 ms
with 4 ms polling. This excludes the time until a human can see the badges.
Measure fresh pack to first complete frame separately before changing inference
runtimes. Tag each sample with pack identity, set, model tag, cache state,
expected count, mapped count, rendered count and any intentional occlusion.
Keep raw log lines and account identifiers out of those measurements.

## A card master for the live and offline paths

1. Treat Arena group ID as the printing key. Use event set plus the exact
   feature row for inference. Preserve distinct copies and the visual slot
   separately from card identity. Display order and recommendation order
   answer different questions.
2. Keep `scripts/build_app_bundle.py` as the build boundary. Ship the dated
   source, aliases, ordered names, feature and model hashes together.
   `electron/main/data/card-index.ts` now builds one lookup for both display
   and scoring. Exact Arena names can correct a shifted alias. Preserve
   split and meld aliases when a single face has no feature row.
3. Keep display evidence separate from scores. The local Arena database
   supplies names for new printings. Missing features must remain unrated.
   OCR can reconcile deck copies against an event pool. It cannot establish
   model identity. Tokens without a printing can use their public subtypes
   in combat review.
4. Run `npm run -s audit:cards` to trace corrections by set. The installed
   export had 10,600 feature rows with at least one printing across all 35
   sets. The index had 58,501 set and printing pairs, including 11,560
   added by Arena. A shared reprint can count once in each set. Eight
   distinct basic-land aliases changed destination, with no competing
   raw aliases. TRK had 341 rows and 1,710 IDs. This measures reachability
   of the bundled rows. It cannot measure future printings.
5. Package verification checks coverage, types and row counts as well as
   comparing the shipped bytes. Grades are cached by both the model files
   and set assets. A different export under the same tag gets a new key.
   Next, version the correction policy and compare each release's audit
   with the previous one.

## How much to trust DraftFM

Replaying all 42 pick screens of this Quick Draft compared 315 card appearances
against the existing separate scoring path. All mapped and the ranks and
probabilities agreed exactly. Three picks were forced. Of 39 decisions, 35
matched the first choice and 39 were in the top three. The assistant influenced
the decisions, so agreement here checks integration only.

The existing [TRK evaluation](results/trk_model_20261212/metrics.csv) covers
1,420,964 non-forced Premier Draft picks from 36,435 drafts. Top-one agreement
was 52.54%, top-three 86.49%, and expected calibration error 0.05055. These
numbers measure pick prediction. Quick Draft needs its own evaluation. Preserve
the frozen protocol in `mtga/foundation/evalproto.py`. Report confidence
intervals by draft and break out early vs late packs, user skill and time
since release. Report non-forced choices separately and show missing-ID rates.
Avoid training on assistant-influenced picks without recording exposure.

Deck suggestions use first-pick ratings, curve and mana heuristics. The swap
preview recomputes the displayed deck. It does not run an outcome model.
The next useful comparison is a held-out evaluation of complete pool-to-deck
choices, land counts and castability against simple baselines. Keep observed
outcomes separate from predicted card quality and account for pilot strength.

## What to keep and what to change next

| Area | Keep | Cut or rework |
| --- | --- | --- |
| Data and training | The streaming DuckDB curation in `mtga/lands` and `mtga/replay`, dated snapshots, frozen evaluation and Python reference fixtures | Report unmapped cards per stage and per release. Eliminate name matching where a printing key exists. |
| Scoring | Local ONNX inference and a single scored state for badges, inspection and history | This pass removed duplicate computation and reads just identity data when inferring a set. Profile cold deserialization before introducing workers. Keep the Python draft API out of the live path. |
| Log and UI | The coordinator, explicit replay boundary and deterministic test harness | Keep parser side effects out of replay. Move the remaining HTML construction out of the large sheet module feature by feature. Update a card row in place when only the quantity changes. Preserve focus and scroll positions. |
| Deck builder | The saved Arena deck as the strongest evidence, with two agreeing reads for live OCR | Avoid manual tick boxes and optimistic arithmetic after a rapid edit. Surface which rows still need a scan. Test alternate languages and displays with different scale factors. |
| Game review | On-demand reading, submitted lists, per-pool comparisons and portable local summaries | Join a revision to a model version only if the log establishes which recommendation was displayed. Preserve unknowns, especially after sideboarding. |
| Collection registry | The independent browser app in `app/` and its local storage tests | Keep failed reads recoverable. Never write an empty collection over unparseable data. Avoid coupling the registry's availability to Arena or model downloads. |

## Connecting review to the research code

Keep the local turn timeline factual. Arena counts alternating player turns.
`mtga/replay/etl.py` and `mtga/winprob/data.py` use one row per user turn.
A direct join on turn number will silently shift the game. Build a separate
adapter with play/draw, active player, own-turn index, end-of-turn snapshot
and an explicit flag for missing state. Test both seats, log rotation,
concessions and a partial first turn. A tutor, a surveil, a returned card
and a draw have different meanings. A cast from exile is evidence of a
play. Keep it out of draw counts. Capture opening candidates and London
bottoming separately before comparing with `mtga/mulligan`.

Prefer practical questions in the next version. How often was the second
color missing by the first turn that needed it? How many draws were lands
after the sixth land drop? Which spells never became castable? The last
question requires reliable mana
and hand snapshots, including alternative costs. Leave it unanswered when
those inputs are incomplete. Only add estimated win swings after matching
features against held-out replay states and checking calibration by format.

## Checks to repeat on a release candidate

Run the commands below from `electron/` on the target Mac. Use a clean
checkout so local diagnostics cannot leak into a packaged release.

```sh
npm run typecheck
npm test
npm run package:dir
npm run verify:package
npm run e2e
# After installation
npm run verify:installed
npm run -s audit:cards -- "/Applications/MTGA Draft Assistant.app/Contents/Resources/draftfm"
npm run -s bench:overlay -- "/Applications/MTGA Draft Assistant.app/Contents/Resources/draftfm"
npm run -s review:games > /tmp/limited-review.json
npm run -s review:games -- --html > /tmp/limited-review.html
```

Inspect the opening pack, hover across cells to the rail, reveal a late pack
with fewer occupied rows, and toggle badges independently of the sidebar.
Confirm that the deck guide distinguishes a partial scan, the intended 40
plus one extra copy, and a verified exact list. Preview two changes, undo
one, then compare the result after Arena saves. Repeat at 480 × 327 and
960 × 568. Verify a canceled cast is absent, a spell recast from the
graveyard has the right source and target, and a concession with positive
life shows the correct result. The [testing guide](../electron/docs/TESTING.md)
covers the full regression run.
