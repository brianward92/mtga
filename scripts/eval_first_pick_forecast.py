#!/usr/bin/env python
"""Score a published first-pick forecast against one set's opening picks.

PYTHONPATH=. .venv/bin/python scripts/eval_first_pick_forecast.py --set CODE
    --forecast CSV --forecast-sha SHA256 --public-dir DIR
    [--format PremierDraft] [--drafts PATH] [--predictions PARQUET]
    [--without-card 'CARD NAME']... [--overwrite]

The forecast is a card ranking published before the set's drafts existed. The
CSV is scored as published: its sha256 must equal --forecast-sha. No model is
run and nothing is fitted.

The rule was published with the Reality Fracture forecast on 2026-09-25, in
FRA.md of github.com/brianward92/draftfm. Take the highest raw score among
every offered non-basic card. Exclude a pack if any offered non-basic card
lacks a score. Do not silently shrink the pack. Report coverage and tie
handling. Keep the original CSV fixed.

How the rule is applied here:
  An opening pick is the row with pack_number 0 and pick_number 0. The draft
  file must number both from zero, as 17Lands does.
  The candidates are the distinct offered cards other than the five basic
  lands. A double-faced card is matched by its front face.
  The forecast's choice is the candidate with the highest score. Exact ties
  split the credit evenly: 1/k when the drafter took one of k tied best
  cards. Top-3 credit is the chance that the drafter's card lands in the
  first three places when ties are ordered at random.
  A pack is excluded when a candidate has no score. This is the only
  exclusion. A drafter who took a basic land counts as a miss.
  Chance is the same credit for a uniform draw among the candidates. That is
  one over their number when the drafter took a candidate.
  The rarity-first baseline ranks candidates by rarity alone, with the same
  tie rule. It is reported when the forecast file has a rarity column.

Slices are all drafters and evalproto's expert slice. Intervals are 95%
percentile intervals from draft-level bootstrap resamples. There is one
opening pick per draft, so a resample of rows is a resample of drafts.

--predictions takes the per-pick predictions that scripts/eval_set_model.py
cached for the same draft file. That model saw each drafter's recorded skill
and the actual pack. Its opening picks are reported on the same packs.

--without-card adds rows for the scored packs that offer none of the named
cards. The September Hobbit tables used such a subset.

Outputs, aggregates only:
  metrics.csv   one row per pack subset, slice and source
  cards.csv     one row per slice and card: forecast rank, opening-pick rate,
                and the average pick number over every pick of the draft
                (the pick within its pack, 1 is first)
  summary.json  input digests, coverage, ties, card statistics, and this
                script's sha256
"""

import argparse
import json
import platform
import shutil
import tempfile
from pathlib import Path

import numpy as np
import pandas as pd
import scipy
from scipy.stats import spearmanr

from mtga.foundation import evalproto
from mtga.lands import paths
from mtga.lands.names import norm_17lands
from scripts import eval_hob_forecast as september
from scripts import eval_set_model as model_eval

hob = model_eval.hob

# Protocol constants shared with scripts/eval_set_model.py.
BOOTSTRAP = model_eval.BOOTSTRAP
SEED = model_eval.SEED
# A pick rate is ranked when the card was offered this often at the opening
# pick. An average pick number is ranked when the card was taken this often.
MIN_COUNT = 200
TOP_N = 10
CHUNK_ROWS = 100_000
# Scryfall's rarity order, lowest first.
RARITIES = ("common", "uncommon", "rare", "special", "mythic", "bonus")
TEXT_COLUMNS = ["expansion", "event_type", "draft_id", "draft_time", "pick", "pick_2"]
ROW_COLUMNS = [
    "expansion",
    "event_type",
    "draft_id",
    "draft_time",
    "pack_number",
    "pick_number",
    "pick",
    "user_n_games_bucket",
    "user_game_win_rate_bucket",
]
METRIC_COLUMNS = [
    "set",
    "format",
    "packs",
    "slice",
    "source",
    "packs_seen",
    "packs_scored",
    "packs_excluded",
    "top1",
    "top1_lo",
    "top1_hi",
    "top3",
    "top3_lo",
    "top3_hi",
    "tied_packs",
    "mean_top_tie",
    "forecast_minus_source",
    "forecast_minus_source_lo",
    "forecast_minus_source_hi",
]
CARD_COLUMNS = [
    "set",
    "slice",
    "name",
    "rarity",
    "forecast_rank",
    "forecast_score",
    "forecast_rank_in_rarity",
    "offered",
    "taken",
    "pick_rate",
    "observed_rank",
    "observed_rank_in_rarity",
    "taken_any_pick",
    "avg_pick",
    "avg_pick_rank",
    "avg_pick_rank_in_rarity",
]
RULE = [
    "An opening pick is the row with pack_number 0 and pick_number 0.",
    "The candidates are the distinct offered cards other than the five basic lands.",
    "The forecast's choice is the candidate with the highest raw score.",
    "Exact ties split the credit evenly.",
    "A pack is excluded when any candidate has no score. Nothing else is excluded.",
    "A drafter who took a card outside the candidates counts as a miss.",
    "Chance is the same credit for a uniform draw among the candidates.",
]


def is_basic(name):
    return norm_17lands(name) in september.BASICS


def load_forecast(path, digest):
    """The published CSV with a rank and a basic-land flag on every row.

    Refuses bytes other than the published ones, repeated names, scores that
    are not finite numbers, and a basic-land flag on any other card.
    """
    found = hob.sha(path)
    if found != digest.lower():
        raise ValueError(
            f"forecast sha256 is {found}, expected {digest}: the published "
            "CSV must be scored unchanged"
        )
    frame = pd.read_csv(path, keep_default_na=False)
    missing = [c for c in ("name", "score") if c not in frame]
    if missing:
        raise ValueError(f"forecast has no {' or '.join(missing)} column")
    try:
        frame["score"] = frame.score.astype(float)
    except ValueError:
        raise ValueError("forecast has a score that is not a number") from None
    if not np.isfinite(frame.score).all():
        raise ValueError("forecast has a score that is not a finite number")
    keys = pd.Series([norm_17lands(n) for n in frame.name])
    if keys.duplicated().any():
        repeated = sorted(frame.name[keys.duplicated().to_numpy()])
        raise ValueError(f"forecast lists a card twice: {repeated}")
    frame["basic"] = [is_basic(n) for n in frame.name]
    if "display_only_basic" in frame:
        flagged = frame.display_only_basic.astype(str).str.lower() == "true"
        wrong = sorted(frame.name[flagged & ~frame.basic])
        if wrong:
            raise ValueError(
                f"forecast flags {wrong} as basic lands: only the five basic "
                "lands are left out of a pack"
            )
    if "rank" not in frame:
        frame["rank"] = frame.score.rank(ascending=False, method="min").astype(int)
    frame["rarity"] = frame.rarity.str.lower() if "rarity" in frame else None
    frame["rank_in_rarity"] = pd.array([pd.NA] * len(frame), dtype="Int64")
    if frame.rarity.notna().all():
        cards = frame[~frame.basic]
        unknown = sorted(set(cards.rarity) - set(RARITIES))
        if unknown:
            raise ValueError(f"forecast has a rarity with no known order: {unknown}")
        ranks = cards.groupby("rarity").score.rank(ascending=False, method="min")
        frame.loc[~frame.basic, "rank_in_rarity"] = ranks.astype("Int64")
    columns = ["name", "score", "rank", "basic", "rarity", "rank_in_rarity"]
    return frame[columns].reset_index(drop=True)


def expert_mask(win_rate, games):
    """True where evalproto's expert slice keeps the row."""
    frame = pd.DataFrame(
        {
            "wr_bucket": np.asarray(win_rate, dtype=float),
            "n_games_bucket": np.nan_to_num(np.asarray(games, dtype=float)),
        }
    )
    mask = np.zeros(len(frame), dtype=bool)
    mask[evalproto.expert_slice(frame).index] = True
    return mask


def read_drafts(path, set_code, fmt, chunk_rows=CHUNK_ROWS):
    """One pass over the draft file.

    Returns the pack-card names, the opening-pick rows, their pack counts, a
    whole-draft tally of how often and how early each card was taken, and
    file-level counts. The tally has one row per expert flag and pick name.
    Its `sum` adds the 1-based pick numbers.
    """
    names = model_eval.header_names(path)
    second = "pick_2" in pd.read_csv(path, nrows=0)
    pack_columns = ["pack_card_" + n for n in names]
    wanted = ROW_COLUMNS + (["pick_2"] if second else []) + pack_columns
    opening, counts, tallies, drafts, dates = [], [], [], set(), []
    info = {"input_rows": 0, "rows_with_second_pick": 0}
    low = {"pack_number": None, "pick_number": None}
    high = dict(low)
    reader = pd.read_csv(
        path,
        usecols=wanted,
        dtype={c: str for c in TEXT_COLUMNS},
        chunksize=chunk_rows,
        keep_default_na=False,
        na_values=[""],
    )
    for chunk in reader:
        model_eval.check_source(chunk, set_code, fmt)
        info["input_rows"] += len(chunk)
        for key in low:
            least, most = int(chunk[key].min()), int(chunk[key].max())
            low[key] = least if low[key] is None else min(low[key], least)
            high[key] = most if high[key] is None else max(high[key], most)
        drafts.update(chunk.draft_id.dropna().unique())
        dates += list(chunk.draft_time.dropna().agg(["min", "max"]))
        if second:
            info["rows_with_second_pick"] += int(chunk.pick_2.notna().sum())
        tally = pd.DataFrame(
            {
                "expert": expert_mask(
                    chunk.user_game_win_rate_bucket, chunk.user_n_games_bucket
                ),
                "pick": chunk.pick.to_numpy(),
                "position": chunk.pick_number.to_numpy() + 1,
            }
        )
        tallies.append(tally.groupby(["expert", "pick"]).position.agg(["size", "sum"]))
        first = chunk[(chunk.pack_number == 0) & (chunk.pick_number == 0)]
        opening.append(first.drop(columns=pack_columns))
        counts.append(first[pack_columns].to_numpy(dtype=np.int16))
    if not info["input_rows"]:
        raise ValueError("the draft file has no rows")
    if low["pack_number"] != 0 or low["pick_number"] != 0:
        raise ValueError(
            f"the draft file numbers packs from {low['pack_number']} and picks "
            f"from {low['pick_number']}: this script reads the opening pick at "
            "pack_number 0 and pick_number 0"
        )
    opening = pd.concat(opening, ignore_index=True)
    counts = np.concatenate(counts)
    if opening.draft_id.isna().any() or opening.draft_id.duplicated().any():
        raise ValueError("an opening pick has no draft id, or a draft has two")
    if (counts < 0).any():
        raise ValueError("negative pack counts")
    taken = pd.concat(tallies).groupby(level=["expert", "pick"]).sum().reset_index()
    info.update(
        drafts=len(drafts),
        packs=high["pack_number"] + 1,
        picks_per_pack=high["pick_number"] + 1,
        date_min=min(dates) if dates else None,
        date_max=max(dates) if dates else None,
        opening_picks_with_second_pick=(
            int(opening.pick_2.notna().sum()) if second else 0
        ),
    )
    return names, opening, counts, taken, info


def candidate_columns(names, forecast):
    """Draft-file columns of the non-basic cards, and each one's forecast row.

    A card the forecast does not list gets row -1. Names match after
    normalization, by full name or by front face.
    """
    keep = np.array([i for i, n in enumerate(names) if not is_basic(n)], dtype=int)
    rows = hob.asset_indices([names[i] for i in keep], forecast.name.tolist())
    rows = rows.astype(int)
    used = rows[rows >= 0]
    if len(set(used.tolist())) != len(used):
        raise ValueError("two draft-file cards match one forecast row")
    if forecast.basic.to_numpy()[used].any():
        raise ValueError("a non-basic draft-file card matches a basic forecast row")
    return keep, rows


def pick_columns(picks, card_names, offered):
    """Each drafter's pick as a candidate column, or -1 when it is not one.

    Also counts the picks outside the candidates: basic lands, and names the
    row does not show in its own pack.
    """
    lookup = {norm_17lands(n): i for i, n in enumerate(card_names)}
    named = [n if isinstance(n, str) else "" for n in picks]
    picked = np.array([lookup.get(norm_17lands(n), -1) for n in named], dtype=int)
    basic = np.array([is_basic(n) for n in named], dtype=bool)
    shown = offered[np.arange(len(picked)), np.maximum(picked, 0)] & (picked >= 0)
    outside = {
        "basic_land": int(basic.sum()),
        "not_in_pack": int((~shown & ~basic).sum()),
    }
    return np.where(shown, picked, -1), outside


def topk_credit(values, picked, k):
    """Chance that the drafter's card is in the first k places of a ranking.

    `values` has one row per pack, with -inf where a card is no candidate.
    Exact ties are ordered uniformly at random. With k = 1 this is 1/t when
    the drafter took one of t tied best cards. A pick of -1 earns nothing.
    """
    rows = np.arange(len(picked))
    own = values[rows, np.maximum(picked, 0)]
    valid = (picked >= 0) & np.isfinite(own)
    above = (values > own[:, None]).sum(1)
    tied = (values == own[:, None]).sum(1)
    places = np.clip(k - above, 0, tied)
    credit = np.divide(places, tied, out=np.zeros(len(picked)), where=tied > 0)
    return np.where(valid, credit, 0.0)


def score_packs(offered, picked, scores):
    """Per-pack credits of one ranking, NaN where the pack is excluded.

    `scores` has NaN for a card without a score. A pack that offers such a
    card is excluded whole.
    """
    known = np.isfinite(scores)
    n = offered.sum(1)
    scored = ~(offered & ~known[None, :]).any(1) & (n > 0)
    values = np.where(offered & known[None, :], scores[None, :], -np.inf)
    best = values.max(1)
    ties = (values == best[:, None]).sum(1)
    blank = np.where(scored, 1.0, np.nan)
    return {
        "scored": scored,
        "candidates": n,
        "top1": topk_credit(values, picked, 1) * blank,
        "top3": topk_credit(values, picked, 3) * blank,
        "ties": np.where(scored, ties, 0),
    }


def chance_credit(candidates, picked, k):
    """Credit of a uniform draw of k candidates, zero for a pick outside them."""
    n = np.maximum(candidates, 1)
    return np.where(picked >= 0, np.minimum(k, n) / n, 0.0)


def contextual_credits(path, opening):
    """The contextual model's opening-pick credits, in `opening`'s row order.

    Top-1 is the non-basic fractional credit that eval_set_model.py caches,
    else target_rank == 1. Top-3 is target_rank <= 3 over all offered cards.
    """
    import pyarrow.parquet as pq

    have = set(pq.read_schema(path).names)
    missing = [c for c in evalproto.REQUIRED_COLUMNS if c not in have]
    if missing:
        raise ValueError(f"predictions file lacks columns: {missing}")
    extras = ["pick", "nonbasic_top1_fractional", "nonbasic_top_tie_count"]
    extras = [c for c in extras if c in have]
    frame = pd.read_parquet(
        path,
        columns=["draft_id", "pack_number", "pick_number", "target_rank", *extras],
        filters=[("pack_number", "==", 0), ("pick_number", "==", 0)],
    )
    if frame.draft_id.duplicated().any():
        raise ValueError("predictions file has two opening picks for one draft")
    frame = frame.set_index("draft_id").reindex(opening.draft_id.to_numpy())
    rank = frame.target_rank.to_numpy(dtype=float)
    fractional = "nonbasic_top1_fractional" in frame
    if fractional:
        top1 = np.nan_to_num(frame.nonbasic_top1_fractional.to_numpy(dtype=float))
    else:
        top1 = (rank == 1).astype(float)
    ties = same_pick = None
    if "nonbasic_top_tie_count" in frame:
        ties = frame.nonbasic_top_tie_count.to_numpy(dtype=float)
        ties = np.nan_to_num(ties, nan=1.0)
    if "pick" in frame:
        theirs = frame.pick.to_numpy(dtype=object)
        same_pick = theirs == opening.pick.to_numpy(dtype=object)
    return {
        "present": np.isfinite(rank),
        "top1": top1,
        "top3": (rank <= 3).astype(float),
        "ties": ties,
        "same_pick": same_pick,
        "top1_column": "nonbasic_top1_fractional" if fractional else "target_rank == 1",
    }


def prediction_record(path, drafts_sha):
    """Digest of the predictions file, checked against its summary when present."""
    record = {"path": model_eval.public_path(path), "sha256": hob.sha(path)}
    sidecar = Path(path).with_name("prediction_summary.json")
    if sidecar.exists():
        side = json.loads(sidecar.read_text())
        if side.get("predictions_sha256") != record["sha256"]:
            raise ValueError(
                "predictions file differs from the digest in prediction_summary.json"
            )
        if side.get("drafts_sha256") != drafts_sha:
            raise ValueError("the predictions were made from another draft file")
        keys = ("model_tag", "model_label", "checkpoint_sha256", "conditioning")
        record.update({k: side[k] for k in keys if k in side})
    return record


def bootstrap_means(matrix, b, seed):
    """Column means of `matrix` under `b` resamples of its rows.

    A row is one draft's opening pick, so rows are the bootstrap unit. The
    draws repeat those of evalproto.cluster_bootstrap for the same seed.
    """
    n = len(matrix)
    rng = np.random.default_rng(seed)
    reps = np.empty((b, matrix.shape[1]))
    for i in range(b):
        reps[i] = matrix[rng.integers(0, n, size=n)].mean(0)
    return reps


def interval(samples):
    low, high = np.percentile(samples, [2.5, 97.5])
    return float(low), float(high)


def metric_rows(base, seen, use, sources, b, seed):
    """One row per source for the packs in `use`, a subset of `seen`.

    `sources` maps a label to its per-pack top1 and top3 credits, and to its
    tie counts when it has them. The first source is the forecast. Every
    other row also carries the forecast's top-1 lead over that source, from
    the same resamples.
    """
    counts = {
        "packs_seen": int(seen.sum()),
        "packs_scored": int(use.sum()),
        "packs_excluded": int(seen.sum() - use.sum()),
    }
    labels = list(sources)
    if not use.any():
        return [{**base, "source": label, **counts} for label in labels]
    matrix = np.column_stack(
        [sources[label][key][use] for label in labels for key in ("top1", "top3")]
    )
    point, reps = matrix.mean(0), bootstrap_means(matrix, b, seed)
    rows = []
    for i, label in enumerate(labels):
        row = {**base, "source": label, **counts}
        for j, key in ((2 * i, "top1"), (2 * i + 1, "top3")):
            low, high = interval(reps[:, j])
            row.update({key: float(point[j]), f"{key}_lo": low, f"{key}_hi": high})
        ties = sources[label].get("ties")
        if ties is not None:
            row["tied_packs"] = int((ties[use] > 1).sum())
            row["mean_top_tie"] = float(ties[use].mean())
        if i:
            low, high = interval(reps[:, 0] - reps[:, 2 * i])
            row.update(
                forecast_minus_source=float(point[0] - point[2 * i]),
                forecast_minus_source_lo=low,
                forecast_minus_source_hi=high,
            )
        rows.append(row)
    return rows


def card_frame(card_names, rows, forecast):
    """Forecast fields of each candidate column.

    Forecast cards that the draft file does not list follow, so that every
    non-basic forecast row is in the table. Returns the frame and how many
    rows were added that way.
    """
    has_score = rows >= 0
    matched = forecast.iloc[np.maximum(rows, 0)].reset_index(drop=True)
    listed = pd.DataFrame(
        {
            "draft_name": card_names,
            "name": np.where(has_score, matched.name, card_names),
            "rarity": matched.rarity.where(has_score, None),
            "forecast_rank": matched["rank"].astype("Int64").where(has_score),
            "forecast_score": matched.score.where(has_score),
            "forecast_rank_in_rarity": matched.rank_in_rarity.where(has_score),
        }
    )
    unseen = forecast[~forecast.basic & ~forecast.index.isin(rows[has_score])]
    if not len(unseen):
        return listed, 0
    added = pd.DataFrame(
        {
            "draft_name": unseen.name,
            "name": unseen.name,
            "rarity": unseen.rarity,
            "forecast_rank": unseen["rank"].astype("Int64"),
            "forecast_score": unseen.score,
            "forecast_rank_in_rarity": unseen.rank_in_rarity,
        }
    )
    return pd.concat([listed, added], ignore_index=True), len(added)


def ranked(values, eligible, ascending):
    """1-based rank among the eligible entries. Ties share the better rank."""
    ranks = values[eligible].rank(ascending=ascending, method="min")
    return ranks.reindex(values.index).astype("Int64")


def card_table(cards, offered, picked, taken, minimum=MIN_COUNT):
    """Observed outcomes of each card for one slice of drafters.

    `cards` has one row per column of `offered`. `taken` is the slice's part
    of the whole-draft tally from `read_drafts`.
    """
    table = cards.reset_index(drop=True).copy()
    table["offered"] = offered.sum(0).astype(int)
    table["taken"] = np.bincount(picked[picked >= 0], minlength=len(table))
    table["pick_rate"] = (table.taken / table.offered).where(table.offered > 0)
    by_name = taken.groupby(taken.pick.map(norm_17lands))[["size", "sum"]].sum()
    keys = [norm_17lands(n) for n in table.draft_name]
    count = by_name["size"].reindex(keys).fillna(0).to_numpy(float)
    total = by_name["sum"].reindex(keys).fillna(0).to_numpy(float)
    table["taken_any_pick"] = count.astype(int)
    table["avg_pick"] = np.divide(
        total, count, out=np.full(len(table), np.nan), where=count > 0
    )
    often_offered = table.offered >= minimum
    often_taken = table.taken_any_pick >= minimum
    table["observed_rank"] = ranked(table.pick_rate, often_offered, False)
    table["avg_pick_rank"] = ranked(table.avg_pick, often_taken, True)
    for column in ("observed_rank_in_rarity", "avg_pick_rank_in_rarity"):
        table[column] = pd.array([pd.NA] * len(table), dtype="Int64")
    for _, group in table[table.rarity.notna()].groupby("rarity"):
        rows = group.index
        table.loc[rows, "observed_rank_in_rarity"] = ranked(
            group.pick_rate, often_offered[rows], False
        )
        table.loc[rows, "avg_pick_rank_in_rarity"] = ranked(
            group.avg_pick, often_taken[rows], True
        )
    return table


def agreement(cards, minimum=MIN_COUNT, top=TOP_N):
    """Rank agreement between forecast score and observed pick rate.

    Covers the cards with a score that were offered at least `minimum`
    times. The top lists break exact ties by name.
    """
    cards = cards[cards.forecast_score.notna() & (cards.offered >= minimum)]
    result = {"cards": int(len(cards)), "spearman_score_vs_pick_rate": None}
    if len(cards) >= 3 and cards.pick_rate.nunique() > 1:
        result["spearman_score_vs_pick_rate"] = float(
            spearmanr(cards.forecast_score, cards.pick_rate).statistic
        )
    often = cards[cards.taken_any_pick >= minimum]
    result["cards_with_avg_pick"] = int(len(often))
    result["spearman_score_vs_negative_avg_pick"] = None
    if len(often) >= 3 and often.avg_pick.nunique() > 1:
        result["spearman_score_vs_negative_avg_pick"] = float(
            spearmanr(often.forecast_score, -often.avg_pick).statistic
        )
    size = min(top, len(cards))
    forecast_top = cards.sort_values(
        ["forecast_score", "name"], ascending=[False, True]
    ).name.head(size)
    observed_top = cards.sort_values(
        ["pick_rate", "name"], ascending=[False, True]
    ).name.head(size)
    result.update(
        top_n=int(size),
        top_n_overlap=len(set(forecast_top) & set(observed_top)),
        forecast_top=list(forecast_top),
        observed_top=list(observed_top),
    )
    return result


def card_statistics(table, minimum=MIN_COUNT, top=TOP_N):
    """`agreement` over all cards, then within each rarity the forecast names."""
    result = agreement(table, minimum, top)
    present = set(table.rarity.dropna())
    result["by_rarity"] = {
        rarity: agreement(table[table.rarity == rarity], minimum, top)
        for rarity in RARITIES
        if rarity in present
    }
    return result


def subset_columns(wanted, card_names):
    """Candidate columns of the cards named by --without-card."""
    lookup = {norm_17lands(n): i for i, n in enumerate(card_names)}
    for name in wanted:
        if norm_17lands(name) not in lookup:
            raise ValueError(
                f"--without-card {name!r} is not a non-basic card of the draft file"
            )
    return [lookup[norm_17lands(name)] for name in wanted]


def evaluate(args):
    """Metric rows, card rows and the summary for one forecast and draft file."""
    forecast = load_forecast(args.forecast, args.forecast_sha)
    with tempfile.TemporaryDirectory() as tmp:
        record = model_eval.verify_drafts(args.drafts, Path(tmp))
    names, opening, counts, taken, info = read_drafts(
        args.drafts, args.set, args.format, args.chunk_rows
    )
    keep, rows = candidate_columns(names, forecast)
    card_names = [names[i] for i in keep]
    offered = counts[:, keep] > 0
    picked, outside = pick_columns(opening.pick, card_names, offered)
    cards, added = card_frame(card_names, rows, forecast)
    listed = cards.iloc[: len(card_names)]

    # Per-pack credits of the forecast and of each comparison.
    scores = listed.forecast_score.to_numpy(float)
    result = score_packs(offered, picked, scores)
    scored, candidates = result["scored"], result["candidates"]
    reference = september.evaluate_pack_scores(offered, picked, scores)[1]
    kernel_gap = float(np.abs(result["top1"] - reference)[scored].max(initial=0.0))
    if kernel_gap > 1e-12:
        raise ValueError(
            f"top-1 credit differs from the September kernel: {kernel_gap}"
        )
    sources = {"forecast": result}
    predictions = None
    if args.predictions:
        predictions = prediction_record(args.predictions, record["sha256"])
        contextual = contextual_credits(args.predictions, opening)
        absent = int((scored & ~contextual["present"]).sum())
        if absent:
            raise ValueError(
                f"{absent} scored opening picks have no row in the predictions "
                "file: the two models would be compared on different packs"
            )
        if contextual["same_pick"] is not None:
            differ = int((scored & ~contextual["same_pick"]).sum())
            if differ:
                raise ValueError(
                    f"{differ} opening picks differ between the predictions "
                    "file and the draft file"
                )
        predictions["top1_column"] = contextual["top1_column"]
        predictions["top3_column"] = "target_rank <= 3"
        sources["contextual_model"] = contextual
    has_rarity = bool(forecast.rarity.notna().all())
    if has_rarity:
        order = listed.rarity.map({r: i for i, r in enumerate(RARITIES)})
        baseline = score_packs(offered, picked, order.to_numpy(float))
        if not np.array_equal(baseline["scored"], scored):
            raise ValueError("the rarity baseline covers different packs")
        sources["rarity_first"] = baseline
    sources["uniform_chance"] = {
        "top1": chance_credit(candidates, picked, 1),
        "top3": chance_credit(candidates, picked, 3),
    }

    everyone = np.ones(len(opening), dtype=bool)
    slices = {
        "all": everyone,
        "expert": expert_mask(
            opening.user_game_win_rate_bucket, opening.user_n_games_bucket
        ),
    }
    subsets, subset_notes = {"all": everyone}, []
    if args.without_card:
        columns = subset_columns(args.without_card, card_names)
        offers = offered[:, columns].any(1)
        label = "without " + " and ".join(card_names[c] for c in columns)
        subsets[label] = ~offers
        subset_notes.append(
            {
                "packs": label,
                "cards": [card_names[c] for c in columns],
                "opening_picks_offering_them": int(offers.sum()),
            }
        )
    metrics = []
    for packs, subset in subsets.items():
        for name, mask in slices.items():
            base = {
                "set": args.set,
                "format": args.format,
                "packs": packs,
                "slice": name,
            }
            seen = subset & mask
            metrics += metric_rows(
                base, seen, seen & scored, sources, args.bootstrap, args.seed
            )

    # Card-level outcomes over every opening pick seen.
    padded = np.concatenate(
        [offered, np.zeros((len(offered), added), dtype=bool)], axis=1
    )
    statistics, tables = {}, []
    for name, mask in slices.items():
        tally = taken if name == "all" else taken[taken.expert]
        table = card_table(cards, padded[mask], picked[mask], tally, args.min_count)
        statistics[name] = card_statistics(table, args.min_count)
        table = table.assign(set=args.set, slice=name)
        tables.append(table.sort_values(["forecast_rank", "name"], na_position="last"))
    cards_out = pd.concat(tables, ignore_index=True)[CARD_COLUMNS]

    unscored = np.flatnonzero(rows < 0)
    excluded_by_card = {
        card_names[i]: int(offered[:, i].sum()) for i in unscored if offered[:, i].any()
    }
    basics = [i for i, n in enumerate(names) if is_basic(n)]
    summary = {
        "set": args.set,
        "format": args.format,
        "rule": RULE,
        "forecast_sha256": args.forecast_sha.lower(),
        "forecast": {
            "path": model_eval.public_path(args.forecast),
            "rows": int(len(forecast)),
            "basic_lands": int(forecast.basic.sum()),
            "scored_cards": int((~forecast.basic).sum()),
            "cards_sharing_a_score": int(
                forecast.score[~forecast.basic].duplicated(keep=False).sum()
            ),
            "has_rarity": has_rarity,
            "cards_absent_from_draft_file": sorted(cards.name.iloc[len(card_names) :]),
        },
        "input": record,
        "drafts_sha256": record["sha256"],
        "predictions": predictions,
        **info,
        "slices": {
            "all": "every drafter",
            "expert": "evalproto.expert_slice: user_game_win_rate_bucket >= "
            f"{evalproto.EXPERT_WR_BUCKET} and user_n_games_bucket >= "
            f"{evalproto.EXPERT_GAMES_BUCKET}",
        },
        "opening_picks": {
            "seen": int(len(opening)),
            "seen_expert": int(slices["expert"].sum()),
            "scored": int(scored.sum()),
            "excluded": int((~scored).sum()),
            "coverage": float(scored.mean()),
            "excluded_by_card": dict(
                sorted(excluded_by_card.items(), key=lambda item: (-item[1], item[0]))
            ),
            "draft_file_cards_without_a_score": sorted(card_names[i] for i in unscored),
            "without_candidates": int((candidates == 0).sum()),
            "drafts_without_an_opening_pick": info["drafts"] - int(len(opening)),
            "picks_outside_candidates": outside,
            "offering_a_basic_land": int((counts[:, basics] > 0).any(1).sum()),
            "candidates_per_pack": {
                str(k): int(v)
                for k, v in zip(*np.unique(candidates, return_counts=True))
            },
        },
        "ties": {
            "rule": "1/k credit when the drafter took one of k tied cards",
            "packs_with_tied_best_score": int((result["ties"][scored] > 1).sum()),
        },
        "september_kernel_max_abs_difference": kernel_gap,
        "pack_subsets": subset_notes,
        "card_table": {
            "population": "every opening pick seen, scored or excluded",
            "minimum_count": args.min_count,
            "observed_rank": "by pick rate, among cards offered at least "
            "minimum_count times at the opening pick",
            "avg_pick": "mean pick number within the pack, counted from 1, over "
            "every pick of all packs of the draft (17Lands' average taken at)",
            "avg_pick_rank": "among cards taken at least minimum_count times",
            "top_n": TOP_N,
        },
        "card_statistics": statistics,
        "bootstrap_replicates": args.bootstrap,
        "bootstrap_seed": args.seed,
        "nonstandard": args.nonstandard_run,
        "bootstrap_unit": "draft (one opening pick each)",
        "interval": "95% percentile",
        "metrics": metrics,
        "script_sha256": hob.sha(Path(__file__)),
        "evalproto_sha256": hob.sha(Path(evalproto.__file__)),
        "september_kernel_script_sha256": hob.sha(Path(september.__file__)),
        "set_eval_script_sha256": hob.sha(Path(model_eval.__file__)),
        "python": platform.python_version(),
        "numpy": np.__version__,
        "pandas": pd.__version__,
        "scipy": scipy.__version__,
        "attribution": "Data from 17Lands.com (CC BY 4.0)",
    }
    frame = pd.DataFrame(metrics, columns=METRIC_COLUMNS)
    frame["tied_packs"] = frame.tied_packs.astype("Int64")
    return frame, cards_out, summary


def blank_nan(value):
    """NaN becomes null, so that summary.json is strict JSON."""
    if isinstance(value, dict):
        return {k: blank_nan(v) for k, v in value.items()}
    if isinstance(value, list):
        return [blank_nan(v) for v in value]
    if isinstance(value, float) and not np.isfinite(value):
        return None
    return value


def write(args, metrics, cards, summary):
    """Stage the three files, then copy them.

    A refusal leaves the public directory as it was.
    """
    out = args.public_dir
    keys = ("set", "format", "forecast_sha256", "drafts_sha256")
    identity = {key: summary[key] for key in keys}
    identity.update(bootstrap_replicates=args.bootstrap, bootstrap_seed=args.seed)
    model_eval.check_public_dir(out, identity, args.overwrite)
    files = ("metrics.csv", "cards.csv")
    with tempfile.TemporaryDirectory() as tmp:
        stage = Path(tmp)
        metrics.to_csv(stage / "metrics.csv", index=False)
        cards.to_csv(stage / "cards.csv", index=False)
        summary = {
            **summary,
            "outputs_sha256": {name: hob.sha(stage / name) for name in files},
        }
        text = json.dumps(blank_nan(summary), indent=2, allow_nan=False) + "\n"
        for private in {str(model_eval.ROOT), str(Path.home()), str(paths.DATA_ROOT)}:
            if private in text:
                raise ValueError("summary.json would contain an absolute local path")
        out.mkdir(parents=True, exist_ok=True)
        for name in files:
            shutil.copyfile(stage / name, out / name)
        (out / "summary.json").write_text(text)
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--set", required=True, type=str.upper)
    parser.add_argument("--format", default="PremierDraft")
    parser.add_argument(
        "--forecast", required=True, type=Path, help="published forecast csv"
    )
    parser.add_argument("--forecast-sha", required=True, help="its published sha256")
    parser.add_argument("--drafts", type=Path, help="default: the raw 17Lands dump")
    parser.add_argument(
        "--public-dir", required=True, type=Path, help="results folder, aggregates only"
    )
    parser.add_argument(
        "--predictions",
        type=Path,
        help="predictions.parquet of the contextual model for the same draft file",
    )
    parser.add_argument(
        "--without-card",
        action="append",
        default=[],
        metavar="'CARD NAME'",
        help="also report the scored packs that offer none of the named cards "
        "(repeatable)",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="replace a different result already in the public directory",
    )
    parser.add_argument(
        "--nonstandard",
        action="store_true",
        help="allow a non-protocol --bootstrap, --seed or --min-count",
    )
    parser.add_argument("--bootstrap", type=int, default=BOOTSTRAP)
    parser.add_argument("--seed", type=int, default=SEED)
    parser.add_argument("--min-count", type=int, default=MIN_COUNT)
    parser.add_argument("--chunk-rows", type=int, default=CHUNK_ROWS)
    args = parser.parse_args(argv)
    args.nonstandard_run = model_eval.check_bootstrap(args)
    if args.min_count != MIN_COUNT:
        if not args.nonstandard:
            raise ValueError(
                f"--min-count {args.min_count} differs from the protocol's "
                f"{MIN_COUNT}: pass --nonstandard"
            )
        args.nonstandard_run = True
    args.drafts = args.drafts or paths.raw_dataset_path("draft", args.set, args.format)
    for label, path in (
        ("forecast", args.forecast),
        ("draft file", args.drafts),
        ("predictions file", args.predictions),
    ):
        if path and not path.exists():
            raise FileNotFoundError(f"no {label} at {model_eval.public_path(path)}")
    metrics, cards, summary = evaluate(args)
    summary = write(args, metrics, cards, summary)
    shown = ["packs", "slice", "source", "packs_scored", "top1", "top1_lo", "top1_hi"]
    print(metrics.filter(shown + ["top3"]).to_string(index=False), flush=True)
    print(json.dumps(summary["opening_picks"], indent=2), flush=True)
    print(f"wrote {model_eval.public_path(args.public_dir)}", flush=True)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, FileNotFoundError) as error:
        raise SystemExit(f"error: {error}")
