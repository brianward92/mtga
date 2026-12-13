#!/usr/bin/env python
"""Compare archived static creator policies with HOB picks across draft stages.

The original paper promised separate P1P1 and later-pick comparisons. Creator
grades remain static at every position; the sealed P1P1 DraftFM ranking is used
only to resolve names here, never as a substitute for contextual predictions.
Pass --model-predictions to compare with actual frozen contextual model output.

All offered nonbasic names must have grades, and tied best names earn 1/k
agreement. Paired comparisons restrict the model's available alternatives to
the same nonbasic choices when those predictions are supplied. Otherwise they
exclude every pack offering a basic land. Draft-cluster bootstrap
intervals use shared resamples across all reported comparisons. This script fits
nothing. The per-pick cache belongs in the ignored local data directory.
"""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path

import numpy as np
import pandas as pd

from mtga.lands.names import norm_17lands

try:
    from scripts import eval_hob_forecast as ev
except ModuleNotFoundError:
    import eval_hob_forecast as ev


KEYS = ["draft_id", "pack_number", "pick_number"]
META = {*KEYS, "draft_time", "pick", "user_n_games_bucket", "user_game_win_rate_bucket"}


def atomic_json(path, value):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=2, allow_nan=False) + "\n")
    temporary.replace(path)


def score_static_picks(path, sources, aliases, chunksize=50000):
    """Read every raw pick without truncating draft IDs or altering candidate sets."""
    pieces = []
    date_min, date_max = None, None
    for chunk in pd.read_csv(
        path,
        usecols=lambda c: c in META or c.startswith("pack_card_"),
        dtype={"draft_id": str},
        chunksize=chunksize,
    ):
        if chunk[KEYS].isna().any().any():
            raise ValueError("missing draft ID or position in raw picks")
        if not chunk.pack_number.between(0, 2).all() or (chunk.pick_number < 0).any():
            raise ValueError("invalid zero-based draft position")
        names, offered, picked = ev.pack_arrays(chunk, aliases)
        count = offered.sum(axis=1)
        valid = (picked >= 0) & offered[np.arange(len(picked)), np.maximum(picked, 0)]
        output = chunk[KEYS + ["pick"]].copy()
        output["expert"] = ev.population_masks(chunk)["expert"]
        output["n_options"] = count.astype(np.int16)
        basic_columns = [
            c
            for c in chunk
            if c.startswith("pack_card_")
            and aliases[norm_17lands(c[len("pack_card_") :])] in ev.BASICS
        ]
        output["n_basic_options"] = (
            (chunk[basic_columns].to_numpy() > 0).sum(axis=1).astype(np.int16)
        )
        output["valid_pick"] = valid
        for source, values in sources.items():
            eligible, credit, inclusive, ties = ev.evaluate_pack_scores(
                offered, picked, np.array([values.get(n, np.nan) for n in names])
            )
            output[source + "_eligible"] = eligible
            output[source + "_credit"] = credit
            output[source + "_inclusive"] = inclusive.astype(bool)
            output[source + "_ties"] = ties.astype(np.int16)
        pieces.append(output)
        lo, hi = str(chunk.draft_time.min()), str(chunk.draft_time.max())
        date_min = min(date_min, lo) if date_min else lo
        date_max = max(date_max, hi) if date_max else hi
    if not pieces:
        raise ValueError("empty raw pick snapshot")
    scores = pd.concat(pieces, ignore_index=True)
    if scores.duplicated(KEYS).any():
        raise ValueError("duplicate draft ID/pack/pick keys in raw picks")
    return scores, {"draft_time_min": date_min, "draft_time_max": date_max}


def join_model(scores, path, aliases):
    """Pair by exact raw identifiers; reject candidate or skill-slice mismatches."""
    predictions = pd.read_parquet(path)
    required = {*KEYS, "n_options", "pick", "top1_fractional", "top_tie_count"}
    if missing := required - set(predictions):
        raise ValueError(f"model predictions lack columns: {sorted(missing)}")
    if predictions[KEYS].isna().any().any() or predictions.duplicated(KEYS).any():
        raise ValueError("missing or duplicate model prediction keys")
    for key in ["top1_fractional", "top_tie_count"]:
        if not np.isfinite(predictions[key]).all():
            raise ValueError(f"nonfinite contextual model {key}")
    if not predictions.top1_fractional.between(0, 1).all():
        raise ValueError("invalid contextual model fractional agreement")
    if (predictions.top_tie_count < 1).any():
        raise ValueError("invalid contextual model top-tie size")
    nonbasic_columns = {
        "nonbasic_top1_fractional",
        "nonbasic_top_tie_count",
        "n_nonbasic_options",
    }
    restricted = nonbasic_columns <= set(predictions)
    if nonbasic_columns & set(predictions) and not restricted:
        raise ValueError("incomplete contextual model nonbasic comparison columns")
    predictions = predictions.rename(
        columns={
            column: "model_" + column for column in predictions if column not in KEYS
        }
    )
    joined = scores.merge(predictions, on=KEYS, how="left", validate="one_to_one")
    matched = joined.model_top1_fractional.notna().to_numpy()
    if not matched.any():
        raise ValueError("no exact draft/pack/pick matches with model output")
    all_options = joined.n_options + joined.n_basic_options
    if not (all_options[matched] == joined.loc[matched, "model_n_options"]).all():
        raise ValueError(
            "contextual model and creator policies have different candidate counts"
        )
    left = joined.loc[matched, "pick"].map(lambda n: aliases.get(norm_17lands(n)))
    right = joined.loc[matched, "model_pick"].map(
        lambda n: aliases.get(norm_17lands(n))
    )
    if left.isna().any() or right.isna().any() or not left.equals(right):
        raise ValueError("contextual model and raw human picks disagree")
    skill_disagreements = None
    if {"model_wr_bucket", "model_n_games_bucket"} <= set(joined):
        win_rate = joined.get("model_raw_wr_bucket", joined.model_wr_bucket)
        model_expert = (win_rate >= 0.55) & (joined.model_n_games_bucket >= 100)
        if not (joined.loc[matched, "expert"] == model_expert[matched]).all():
            raise ValueError("contextual model and raw expert masks disagree")
        encoded_expert = (joined.model_wr_bucket >= 0.55) & (
            joined.model_n_games_bucket >= 100
        )
        skill_disagreements = int(
            (model_expert[matched] != encoded_expert[matched]).sum()
        )
    no_basic_options = joined.n_basic_options.eq(0).to_numpy()
    if restricted:
        if not (
            joined.loc[matched, "n_options"]
            == joined.loc[matched, "model_n_nonbasic_options"]
        ).all():
            raise ValueError(
                "contextual model and creators have different nonbasic candidate counts"
            )
        eligible = matched & joined.valid_pick.to_numpy()
        credit = joined.loc[eligible, "model_nonbasic_top1_fractional"]
        ties = joined.loc[eligible, "model_nonbasic_top_tie_count"]
        if not credit.between(0, 1).all() or not np.isfinite(credit).all():
            raise ValueError("invalid contextual model nonbasic fractional agreement")
        if not np.isfinite(ties).all() or (ties < 1).any():
            raise ValueError("invalid contextual model nonbasic top-tie size")
        joined["model_comparison_credit"] = joined.model_nonbasic_top1_fractional
        joined["model_comparison_ties"] = joined.model_nonbasic_top_tie_count
        universe = "All distinct offered nonbasic names; contextual model alternatives restricted identically; basic human picks excluded"
    else:
        # With only full-choice predictions, removing a basic from one policy
        # would change its choice set. Exclude that entire pack instead.
        eligible = matched & joined.valid_pick.to_numpy() & no_basic_options
        joined["model_comparison_credit"] = joined.model_top1_fractional
        joined["model_comparison_ties"] = joined.model_top_tie_count
        universe = "Observed packs offering no basic lands; no candidate is removed from either policy"
    joined["model_eligible"] = eligible
    return joined, {
        "model_prediction_rows": len(predictions),
        "matched_model_rows": int(matched.sum()),
        "raw_rows_without_model": int((~matched).sum()),
        "model_rows_without_raw": int(len(predictions) - matched.sum()),
        "raw_vs_encoded_expert_membership_disagreements": skill_disagreements,
        "matched_packs_offering_basic_lands": int((matched & ~no_basic_options).sum()),
        "model_candidate_universe": "All distinct offered names, including basic lands",
        "paired_candidate_universe": universe,
    }


def shared_cluster_intervals(sums, counts, replicates, seed):
    """Percentile intervals for pick-weighted differences, resampling whole drafts."""
    if not sums:
        return []
    delta_sums = np.column_stack(sums)
    sample_counts = np.column_stack(counts)
    n_drafts, n_comparisons = delta_sums.shape
    if replicates < 1:
        return [[None, None] for _ in sums]
    rng = np.random.default_rng(seed)
    estimates = np.full((replicates, n_comparisons), np.nan)
    # Aggregate each comparison to one numerator and denominator per draft first.
    # Every column receives precisely the same sampled collection of whole drafts.
    for start in range(0, replicates, 16):
        size = min(16, replicates - start)
        draws = rng.integers(0, n_drafts, size=(size, n_drafts))
        weights = np.zeros((size, n_drafts), dtype=np.float64)
        for index, draw in enumerate(draws):
            weights[index] = np.bincount(draw, minlength=n_drafts)
        denominator = weights @ sample_counts
        numerator = weights @ delta_sums
        np.divide(
            numerator,
            denominator,
            out=estimates[start : start + size],
            where=denominator > 0,
        )
    return [
        (
            np.quantile(
                estimates[np.isfinite(estimates[:, i]), i], [0.025, 0.975]
            ).tolist()
            if np.isfinite(estimates[:, i]).any()
            else [None, None]
        )
        for i in range(n_comparisons)
    ]


def summarize(scores, sources, paired, replicates, seed):
    draft_index, draft_names = pd.factorize(scores.draft_id, sort=True)
    n_drafts = len(draft_names)
    rows, sums, counts = [], [], []
    first = ((scores.pack_number == 0) & (scores.pick_number == 0)).to_numpy()
    populations = {
        "all": np.ones(len(scores), bool),
        "expert": scores.expert.to_numpy(),
    }
    full_reviews = [s for s in sources if s != "limited_resources"]
    shared = np.logical_and.reduce(
        [scores[s + "_eligible"].to_numpy() for s in full_reviews]
    )
    groups = {
        "source_covered": np.ones(len(scores), bool),
        "shared_full_reviews": shared,
    }
    random = np.divide(
        1.0, scores.n_options, out=np.zeros(len(scores)), where=scores.n_options > 0
    )
    for coverage, coverage_mask in groups.items():
        for source in sources:
            if coverage == "shared_full_reviews" and source == "limited_resources":
                continue
            for population, population_mask in populations.items():
                for stage, stage_mask in [("p1p1", first), ("later", ~first)]:
                    for decision, decision_mask in [
                        ("all", np.ones(len(scores), bool)),
                        ("non_forced", (scores.n_options > 1).to_numpy()),
                    ]:
                        base = population_mask & stage_mask & decision_mask
                        eligible = (
                            base
                            & coverage_mask
                            & scores[source + "_eligible"].to_numpy()
                        )
                        if paired:
                            eligible &= scores.model_eligible.to_numpy()
                        n = int(eligible.sum())
                        ids = draft_index[eligible]
                        credit = scores.loc[eligible, source + "_credit"].to_numpy(
                            dtype=float
                        )
                        row = {
                            "coverage": coverage,
                            "source": source,
                            "population": population,
                            "stage": stage,
                            "decisions": decision,
                            "population_picks": int(base.sum()),
                            "eligible_picks": n,
                            "eligible_drafts": int(len(np.unique(ids))),
                            "excluded_picks": int(base.sum()) - n,
                            "creator_accuracy": float(credit.mean()) if n else None,
                            "creator_inclusive_accuracy": (
                                float(
                                    scores.loc[eligible, source + "_inclusive"].mean()
                                )
                                if n
                                else None
                            ),
                            "creator_mean_top_tie": (
                                float(scores.loc[eligible, source + "_ties"].mean())
                                if n
                                else None
                            ),
                            "random_accuracy": (
                                float(random[eligible].mean()) if n else None
                            ),
                        }
                        if paired:
                            model_credit = scores.loc[
                                eligible, "model_comparison_credit"
                            ].to_numpy()
                            delta = model_credit - credit
                            row.update(
                                {
                                    "draftfm_accuracy": (
                                        float(model_credit.mean()) if n else None
                                    ),
                                    "draftfm_mean_top_tie": (
                                        float(
                                            scores.loc[
                                                eligible, "model_comparison_ties"
                                            ].mean()
                                        )
                                        if n
                                        else None
                                    ),
                                    "delta": float(delta.mean()) if n else None,
                                }
                            )
                            sums.append(
                                np.bincount(ids, weights=delta, minlength=n_drafts)
                            )
                            counts.append(np.bincount(ids, minlength=n_drafts))
                        rows.append(row)
    if paired:
        intervals = shared_cluster_intervals(sums, counts, replicates, seed)
        for row, (lo, hi) in zip(rows, intervals):
            row.update(delta_ci_low=lo, delta_ci_high=hi)
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ["forecast", "grades", "drafts", "out-dir"]:
        parser.add_argument("--" + key, type=Path, required=True)
    parser.add_argument("--nicolai", type=Path)
    parser.add_argument("--model-predictions", type=Path)
    parser.add_argument("--bootstrap-replicates", type=int, default=1000)
    parser.add_argument("--seed", type=int, default=17)
    args = parser.parse_args()
    args.out_dir.mkdir(parents=True, exist_ok=True)
    inputs = {
        key: {"path": str(path), "sha256": ev.sha256(path)}
        for key in ["forecast", "grades", "nicolai", "drafts"]
        if (path := getattr(args, key)) is not None
    }
    snapshot = json.loads(Path(str(args.drafts) + ".meta.json").read_text())
    if inputs["drafts"]["sha256"] != snapshot["sha256"]:
        raise ValueError("draft bytes differ from the downloaded snapshot")
    sources, aliases, exclusions = ev.load_forecasts(
        args.forecast, args.grades, args.nicolai
    )
    del sources["draftfm"]  # A static empty-pool score is not contextual DraftFM.
    signature = {"inputs": inputs, "script_sha256": ev.sha256(Path(__file__))}
    cache_path = args.out_dir / "creator_pick_scores.parquet"
    cache_meta_path = args.out_dir / "creator_pick_scores.meta.json"
    cached = json.loads(cache_meta_path.read_text()) if cache_meta_path.exists() else {}
    if (
        cache_path.exists()
        and cached.get("signature") == signature
        and cached.get("sha256") == ev.sha256(cache_path)
    ):
        scores = pd.read_parquet(cache_path)
        dates = cached["dates"]
    else:
        scores, dates = score_static_picks(args.drafts, sources, aliases)
        temporary = cache_path.with_suffix(".parquet.tmp")
        scores.to_parquet(temporary, index=False)
        temporary.replace(cache_path)
        atomic_json(
            cache_meta_path,
            {"signature": signature, "dates": dates, "sha256": ev.sha256(cache_path)},
        )
    raw_counts = {
        "raw_pick_rows": len(scores),
        "raw_drafts": int(scores.draft_id.nunique()),
        "invalid_or_basic_human_picks": int((~scores.valid_pick).sum()),
        "raw_packs_offering_basic_lands": int((scores.n_basic_options > 0).sum()),
        "expert_pick_rows": int(scores.expert.sum()),
        **dates,
    }
    static_rows = summarize(scores, sources, False, 0, args.seed)
    pd.DataFrame(static_rows).to_csv(
        args.out_dir / "static_creator_stages.csv", index=False
    )
    paired_rows, matching = [], {}
    if args.model_predictions:
        inputs["model_predictions"] = {
            "path": str(args.model_predictions),
            "sha256": ev.sha256(args.model_predictions),
        }
        scores, matching = join_model(scores, args.model_predictions, aliases)
        paired_rows = summarize(
            scores, sources, True, args.bootstrap_replicates, args.seed
        )
        pd.DataFrame(paired_rows).to_csv(
            args.out_dir / "paired_creator_stages.csv", index=False
        )
    summary = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "inputs": inputs,
        "script_sha256": signature["script_sha256"],
        "software": ev.software_versions(),
        "download": snapshot,
        **raw_counts,
        "forecast_coverage": {s: len(v) for s, v in sources.items()},
        "grade_exclusions": exclusions,
        "matching": matching,
        "policy": "Highest static archived grade; 1/k for k tied-best distinct offered nonbasic names; every offered nonbasic name must be covered. Model-paired summaries use the same restricted nonbasic alternatives when supplied; otherwise packs offering any basic land are excluded. See matching.paired_candidate_universe for this run.",
        "draftfm_policy": "Frozen contextual predictions on identical raw draft/pack/pick rows; sealed static P1P1 scores are never extended to later picks.",
        "bootstrap": {
            "replicates": args.bootstrap_replicates,
            "seed": args.seed,
            "unit": "whole draft",
            "sampling_population": "all raw drafts, with the reported slice and coverage recomputed inside each draw",
            "interval": "95% marginal percentile",
            "shared_resamples": True,
        },
        "static": static_rows,
        "paired": paired_rows,
        "attribution": "Data from 17Lands.com (CC BY 4.0)",
        "outputs": {
            p.name: ev.sha256(p)
            for p in [cache_path, args.out_dir / "static_creator_stages.csv"]
            + (
                [args.out_dir / "paired_creator_stages.csv"]
                if args.model_predictions
                else []
            )
        },
    }
    atomic_json(args.out_dir / "creator_stages_summary.json", summary)
    shown = pd.DataFrame(paired_rows or static_rows)
    print(
        shown[
            (shown.coverage == "shared_full_reviews")
            & (shown.decisions == "non_forced")
        ].to_string(index=False)
    )


if __name__ == "__main__":
    main()
