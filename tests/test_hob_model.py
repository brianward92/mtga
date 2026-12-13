"""Scientific contracts for the frozen full-context continuation."""

import numpy as np
import pandas as pd
import pytest

from mtga.foundation import evalproto
from mtga.foundation.dataset import games_bucket_id, wr_bucket_id
from scripts import eval_hob_model as model


def test_observed_skill_encoding_matches_training_with_unknowns():
    wr = np.array([0.54, 0.55, 0.56, 0.66, np.nan])
    games = np.array([50, 100, 500, 1000, np.nan])
    ids, gids = model.skill_ids(wr, games)
    np.testing.assert_array_equal(ids, wr_bucket_id(wr))
    np.testing.assert_array_equal(gids, games_bucket_id(games))
    assert (ids[1], gids[1]) == (28, 4)
    assert (ids[-1], gids[-1]) == (255, 255)


def test_distinct_choices_preserve_basic_and_pool_multiplicity():
    table = np.arange(12, dtype=np.float32).reshape(3, 4)
    counts = np.array([[2, 0, 1], [0, 0, 0]])
    emb, copies, masked, slots, sizes = model.sparse_inputs(
        counts, table, np.full(4, -9)
    )
    # Two copies of one name are one choice, while its pool count is retained.
    np.testing.assert_array_equal(sizes, [2, 0])
    np.testing.assert_array_equal(slots[0], [0, 2])
    np.testing.assert_array_equal(copies[0], [2, 1])
    np.testing.assert_array_equal(emb[1, 0], np.full(4, -9))
    assert not masked[1, 0] and masked[1, 1]
    np.testing.assert_array_equal(
        model.asset_indices(
            ["Plains", "Bofur, Reliable Guardian", "unknown"],
            ["Bofur, Reliable Guardian // Concerted Care", "Plains"],
        ),
        [1, 0, -1],
    )


def test_context_feed_uses_observed_position_skill_and_full_vocabulary():
    frame = pd.DataFrame(
        {
            "pack_number": [0, 2],
            "pick_number": [0, 10],
            "user_game_win_rate_bucket": [0.56, 0.66],
            "user_n_games_bucket": [100, 1000],
        }
    )
    table = np.eye(3, dtype=np.float32)
    pack = np.array([[1, 2, 0], [0, 1, 1]])
    pool = np.array([[0, 0, 0], [2, 0, 10]])
    feed, slots, sizes = model.make_feed(frame, pack, pool, table, np.zeros(3), 193, 14)
    np.testing.assert_array_equal(feed["wr_id"], [28, 33])
    np.testing.assert_array_equal(feed["games_id"], [4, 6])
    np.testing.assert_allclose(feed["set_scalars"][:, 0], 193 / 400)
    np.testing.assert_array_equal(feed["pool_counts"][1], [2, 8])
    assert sizes.tolist() == [2, 2]
    np.testing.assert_allclose(feed["position"][1, 5], 38 / 45)


def test_original_metrics_and_fractional_ties_are_separate():
    metrics = model.logits_metrics(
        np.array(
            [[1.0, 1.0, -np.inf], [0.0, -np.inf, -np.inf], [0.0, 2.0, 1.0]],
            dtype=np.float32,
        ),
        np.array([1, 0, 0]),
    )
    assert metrics["top1"].tolist() == [True, True, False]
    assert metrics["top1_fractional"].tolist() == [0.5, 1.0, 0.0]
    assert metrics["argmax_hit"].tolist() == [False, True, False]
    frame = pd.DataFrame(metrics)
    frame["draft_id"] = ["a", "a", "b"]
    frame["n_options"] = [2, 1, 3]
    row = model.metric_row(frame, 50, 17)
    assert row["top1"] == evalproto.top1(frame)
    assert row["top3"] == evalproto.topk(frame)
    assert row["log_loss"] == pytest.approx(evalproto.log_loss(frame))
    assert row["ece"] == pytest.approx(evalproto.ece(frame))


def test_undefined_normalization_is_counted_and_not_silently_nan():
    frame = pd.DataFrame(
        {
            "draft_id": ["forced", "choice"],
            "target_rank": [1, 2],
            "n_options": [1, 2],
            "top_prob": [1.0, 0.75],
        }
    )
    result = model.chance_metrics(frame, 200, 17)
    assert result["chance_normalized"] == -1
    assert result["chance_normalized_undefined_resamples"] > 0
    assert np.isfinite(result["chance_normalized_lo"])
    forced = model.chance_metrics(frame.iloc[:1], 20, 17)
    assert forced["chance_normalized"] is None
    assert forced["chance_normalized_undefined_resamples"] == 20


def test_modified_sealed_forecast_is_refused_before_inference(tmp_path):
    from types import SimpleNamespace

    forecast = tmp_path / "forecast.csv"
    forecast.write_text("name,score\nPlains,0\n")
    with pytest.raises(ValueError, match="forecast digest mismatch"):
        model.verify_sealed_scores(
            SimpleNamespace(forecast=forecast), None, None, None, None
        )
