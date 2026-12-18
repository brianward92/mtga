"""Contracts for scoring a published first-pick forecast (synthetic, offline)."""

import json

import numpy as np
import pandas as pd
import pytest

from mtga.foundation import evalproto
from scripts import eval_first_pick_forecast as fp
from scripts import eval_hob_model as hob

HEADER = ["Alpha", "Bravo", "Charlie", "Delta", "Zed", "Plains"]
# Alpha and Bravo share the best score. Zed has no score. Plains is a basic.
FORECAST = pd.DataFrame(
    {
        "rank": [1, 2, 3, 4, 5],
        "name": ["Alpha", "Bravo", "Delta", "Charlie", "Plains"],
        "rarity": ["mythic", "rare", "uncommon", "common", "common"],
        "display_only_basic": [False, False, False, False, True],
        "score": [3.0, 3.0, 2.0, 1.0, 0.0],
    }
)
EXPERT = {"user_n_games_bucket": 500, "user_game_win_rate_bucket": 0.6}
NOVICE = {"user_n_games_bucket": 10, "user_game_win_rate_bucket": 0.5}
# Each row: draft, buckets, pack, pick, offered cards, the card taken.
PICKS = [
    # d0, expert: Alpha and Bravo tie for best. Top-1 credit 1/2.
    ("d0", EXPERT, 0, 0, ["Alpha", "Bravo", "Charlie", "Plains"], "Alpha"),
    ("d0", EXPERT, 0, 1, ["Bravo", "Charlie"], "Charlie"),
    ("d0", EXPERT, 1, 0, ["Delta", "Charlie"], "Delta"),
    # d1: the drafter takes a basic land, which counts as a miss.
    ("d1", NOVICE, 0, 0, ["Charlie", "Delta", "Plains"], "Plains"),
    ("d1", NOVICE, 0, 1, ["Charlie", "Delta"], "Delta"),
    # d2: Zed has no score, so the whole pack is excluded.
    ("d2", NOVICE, 0, 0, ["Alpha", "Zed"], "Alpha"),
    ("d2", NOVICE, 0, 1, ["Zed"], "Zed"),
    # d3, expert: Delta is the forecast's choice, the drafter takes Charlie.
    ("d3", EXPERT, 0, 0, ["Charlie", "Delta"], "Charlie"),
    ("d3", EXPERT, 0, 1, ["Delta"], "Delta"),
]


def write_drafts(path, picks=PICKS, expansion="TST", shift=0):
    rows = []
    for draft, buckets, pack, pick, offered, taken in picks:
        rows.append(
            {
                "expansion": expansion,
                "event_type": "PremierDraft",
                "draft_id": draft,
                "draft_time": "2026-01-01 00:00:00",
                "pack_number": pack + shift,
                "pick_number": pick + shift,
                "pick": taken,
                **buckets,
                **{f"pack_card_{n}": int(n in offered) for n in HEADER},
                **{f"pool_{n}": 0 for n in HEADER},
            }
        )
    pd.DataFrame(rows).to_csv(path, index=False)
    return path


def write_forecast(path, frame=FORECAST):
    frame.to_csv(path, index=False)
    return path, hob.sha(path)


def write_predictions(path, drafts, top1, ranks):
    frame = pd.DataFrame(
        {
            "draft_id": drafts,
            "pack_number": 0,
            "pick_number": 0,
            "pack_size": 3,
            "wr_bucket": 0.5,
            "n_games_bucket": 10,
            "target_rank": ranks,
            "pick_prob": 0.5,
            "top_prob": 0.5,
            "nonbasic_top1_fractional": top1,
        }
    )
    frame.to_parquet(path, index=False)
    return path


@pytest.fixture
def inputs(tmp_path):
    drafts = write_drafts(tmp_path / "draft_data_public.TST.PremierDraft.csv")
    forecast, digest = write_forecast(tmp_path / "forecast.csv")
    return tmp_path, drafts, forecast, digest


def run(tmp_path, drafts, forecast, digest, *extra):
    out = tmp_path / "public"
    fp.main(
        [
            "--set",
            "tst",
            "--forecast",
            str(forecast),
            "--forecast-sha",
            digest,
            "--drafts",
            str(drafts),
            "--public-dir",
            str(out),
            "--nonstandard",
            "--bootstrap",
            "50",
            "--min-count",
            "1",
            *extra,
        ]
    )
    metrics = pd.read_csv(out / "metrics.csv")
    cards = pd.read_csv(out / "cards.csv")
    summary = json.loads((out / "summary.json").read_text())
    return metrics, cards, summary


def row(metrics, source, slice_="all", packs="all"):
    found = metrics[
        (metrics.source == source)
        & (metrics.slice == slice_)
        & (metrics.packs == packs)
    ]
    assert len(found) == 1
    return found.iloc[0]


def test_exclusion_ties_basics_and_slices(inputs):
    metrics, _, summary = run(*inputs)
    forecast = row(metrics, "forecast")
    # d2 is excluded. d0 earns 1/2 (tie), d1 a basic-land miss, d3 a miss.
    assert (forecast.packs_seen, forecast.packs_scored, forecast.packs_excluded) == (
        4,
        3,
        1,
    )
    assert forecast.top1 == pytest.approx(0.5 / 3)
    # Top-3: d0 is in the first three places for sure, d3 has two candidates.
    assert forecast.top3 == pytest.approx(2 / 3)
    assert forecast.tied_packs == 1
    assert forecast.top1_lo <= forecast.top1 <= forecast.top1_hi

    expert = row(metrics, "forecast", "expert")
    assert (expert.packs_seen, expert.packs_scored) == (2, 2)
    assert expert.top1 == pytest.approx(0.25)
    assert expert.top3 == pytest.approx(1.0)

    # Chance is 1/3 for d0, 0 for the basic-land pick, 1/2 for d3.
    chance = row(metrics, "uniform_chance")
    assert chance.top1 == pytest.approx((1 / 3 + 0 + 1 / 2) / 3)
    assert chance.forecast_minus_source == pytest.approx(forecast.top1 - chance.top1)
    # Rarity first: d0 picks the mythic, d1 and d3 miss.
    assert row(metrics, "rarity_first").top1 == pytest.approx(1 / 3)

    opening = summary["opening_picks"]
    assert opening["excluded_by_card"] == {"Zed": 1}
    assert opening["draft_file_cards_without_a_score"] == ["Zed"]
    assert opening["picks_outside_candidates"] == {"basic_land": 1, "not_in_pack": 0}
    assert opening["candidates_per_pack"] == {"2": 3, "3": 1}
    assert summary["ties"]["packs_with_tied_best_score"] == 1
    assert summary["september_kernel_max_abs_difference"] == 0.0
    assert summary["forecast_sha256"] == inputs[3]
    assert summary["script_sha256"] == hob.sha(fp.__file__)
    assert summary["nonstandard"] is True
    assert "/" not in summary["forecast"]["path"]


def test_card_table_counts_opening_picks_and_average_pick(inputs):
    _, cards, summary = run(*inputs)
    every = cards[cards.slice == "all"].set_index("name")
    assert every.loc["Alpha", "offered"] == 2
    assert every.loc["Alpha", "taken"] == 2
    assert every.loc["Charlie", "offered"] == 3
    assert every.loc["Charlie", "taken"] == 1
    # Charlie is taken at pick 2 of d0 and pick 1 of d3.
    assert every.loc["Charlie", "taken_any_pick"] == 2
    assert every.loc["Charlie", "avg_pick"] == pytest.approx(1.5)
    # Delta is taken at picks 1, 2 and 2.
    assert every.loc["Delta", "avg_pick"] == pytest.approx(5 / 3)
    assert every.loc["Alpha", "observed_rank"] == 1
    assert pd.isna(every.loc["Zed", "forecast_rank"])
    assert "Plains" not in every.index
    assert every.loc["Delta", "forecast_rank_in_rarity"] == 1

    expert = cards[cards.slice == "expert"].set_index("name")
    assert expert.loc["Alpha", "offered"] == 1
    assert expert.loc["Charlie", "avg_pick"] == pytest.approx(1.5)
    assert summary["card_statistics"]["all"]["top_n"] == 4


def test_contextual_model_is_scored_on_the_same_packs(inputs):
    tmp_path, drafts, forecast, digest = inputs
    predictions = write_predictions(
        tmp_path / "predictions.parquet",
        ["d0", "d1", "d2", "d3"],
        top1=[1.0, 0.0, 1.0, 1.0],
        ranks=[1, 4, 1, 1],
    )
    metrics, _, summary = run(*inputs, "--predictions", str(predictions))
    model = row(metrics, "contextual_model")
    # d2 is excluded for the forecast, so it is left out for the model too.
    assert model.packs_scored == 3
    assert model.top1 == pytest.approx(2 / 3)
    assert model.forecast_minus_source == pytest.approx(0.5 / 3 - 2 / 3)
    assert summary["predictions"]["top1_column"] == "nonbasic_top1_fractional"

    write_predictions(predictions, ["d0", "d1"], top1=[1.0, 0.0], ranks=[1, 2])
    with pytest.raises(ValueError, match="no row in the predictions"):
        run(*inputs, "--predictions", str(predictions), "--overwrite")


def test_without_card_subset(inputs):
    metrics, _, summary = run(*inputs, "--without-card", "alpha")
    subset = row(metrics, "forecast", packs="without Alpha")
    assert (subset.packs_seen, subset.packs_scored) == (2, 2)
    assert subset.top1 == 0.0
    assert summary["pack_subsets"][0]["opening_picks_offering_them"] == 2
    with pytest.raises(ValueError, match="not a non-basic card"):
        run(*inputs, "--without-card", "Plains", "--overwrite")


def test_forecast_bytes_and_contents_are_checked(tmp_path):
    path, digest = write_forecast(tmp_path / "forecast.csv")
    with pytest.raises(ValueError, match="must be scored unchanged"):
        fp.load_forecast(path, "0" * 64)
    frame = fp.load_forecast(path, digest.upper())
    assert frame.basic.tolist() == [False, False, False, False, True]

    twice = pd.concat([FORECAST, FORECAST.iloc[[0]]], ignore_index=True)
    path, digest = write_forecast(tmp_path / "twice.csv", twice)
    with pytest.raises(ValueError, match="lists a card twice"):
        fp.load_forecast(path, digest)

    flagged = FORECAST.assign(display_only_basic=[True, False, False, False, True])
    path, digest = write_forecast(tmp_path / "flagged.csv", flagged)
    with pytest.raises(ValueError, match="as basic lands"):
        fp.load_forecast(path, digest)

    blank = FORECAST.astype({"score": object})
    blank.loc[1, "score"] = ""
    path, digest = write_forecast(tmp_path / "blank.csv", blank)
    with pytest.raises(ValueError, match="not a number"):
        fp.load_forecast(path, digest)


def test_files_that_number_from_one_or_hold_another_set_are_refused(tmp_path):
    forecast, digest = write_forecast(tmp_path / "forecast.csv")
    shifted = write_drafts(tmp_path / "shifted.csv", shift=1)
    with pytest.raises(ValueError, match="numbers packs from 1"):
        run(tmp_path, shifted, forecast, digest)
    other = write_drafts(tmp_path / "other.csv", expansion="OLD")
    with pytest.raises(ValueError, match="expansion"):
        run(tmp_path, other, forecast, digest)


def test_topk_credit_orders_ties_at_random():
    values = np.array([[3.0, 3.0, 3.0, 1.0], [2.0, 1.0, -np.inf, 1.0]])
    picked = np.array([0, 3])
    # Three tied best cards: 1/3 for top 1, 1 for top 3.
    # One card above and two tied: places 2 and 3 of a top-3 are shared.
    assert fp.topk_credit(values, picked, 1).tolist() == pytest.approx([1 / 3, 0.0])
    assert fp.topk_credit(values, picked, 2).tolist() == pytest.approx([2 / 3, 0.5])
    assert fp.topk_credit(values, picked, 3).tolist() == pytest.approx([1.0, 1.0])
    assert fp.topk_credit(values, np.array([-1, 2]), 1).tolist() == [0.0, 0.0]


def test_expert_mask_is_evalprotos_slice():
    rates = [0.6, 0.55, 0.5, 0.7, np.nan]
    games = [100, 500, 500, 99, 500]
    assert fp.expert_mask(rates, games).tolist() == [True, True, False, False, False]
    assert evalproto.EXPERT_WR_BUCKET == 0.55
    assert evalproto.EXPERT_GAMES_BUCKET == 100


def test_bootstrap_repeats_evalproto_draws_for_one_row_per_draft():
    values = np.random.default_rng(1).random(30)
    frame = pd.DataFrame({"draft_id": [f"d{i}" for i in range(30)], "v": values})
    _, low, high = evalproto.cluster_bootstrap(
        frame, lambda f: f.v.mean(), b=200, seed=7
    )
    reps = fp.bootstrap_means(values[:, None], 200, 7)[:, 0]
    assert fp.interval(reps) == pytest.approx((low, high))
