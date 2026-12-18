"""Contracts for the skill-input knockout of the frozen model (synthetic, offline)."""

import json
import shutil
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from mtga.foundation import evalproto
from scripts import eval_set_model as esm
from scripts import eval_skill_knockout as ek

HASH = "synthetic-manifest-hash"
CARDS = ["Alpha", "Beta", "Gamma", "Delta", "Epsilon"]
# Columns: base score, slope on wr_id / 50, slope on games_id / 8, unused.
FEATURES = np.array(
    [
        [3.0, 0.0, 0.0, 0.0],
        [2.45, 1.1, 0.35, 0.0],
        [2.05, 2.3, 0.05, 0.0],
        [1.1, 0.2, 0.9, 0.0],
        [0.55, -0.9, 0.0, 0.0],
    ],
    dtype=np.float16,
)
# (games bucket, win-rate bucket) of each synthetic draft. The first two are
# experienced. (10, 0.5) is the most common pair. The last has no win rate.
PAIRS = [(500, 0.6), (500, 0.6), (10, 0.5), (10, 0.5), (10, 0.5), (100, np.nan)]
LN2 = np.log(2.0)


def test_permutation_is_one_deterministic_cycle_over_all_drafts():
    for n in (2, 3, 10, 1000):
        donor = ek.donor_cycle(n)
        # Every row is used once and no draft keeps its own.
        assert sorted(donor.tolist()) == list(range(n))
        assert (donor != np.arange(n)).all()
        # Following the donors from draft 0 visits every draft before returning.
        seen, at = set(), 0
        for _ in range(n):
            seen.add(at)
            at = int(donor[at])
        assert at == 0 and len(seen) == n
        np.testing.assert_array_equal(donor, ek.donor_cycle(n))
        # Each draft takes the next draft of the shuffled order.
        order = np.random.default_rng(20260809).permutation(n)
        for k in range(n):
            assert donor[order[k]] == order[(k + 1) % n]
    assert ek.SEED == 20260809
    assert ek.donor_cycle(8).tolist() == [7, 2, 3, 5, 6, 0, 1, 4]
    assert not np.array_equal(ek.donor_cycle(1000), ek.donor_cycle(1000, seed=1))
    for n in (0, 1):
        with pytest.raises(ValueError, match="at least two drafts"):
            ek.donor_cycle(n)


def test_draft_pairs_follow_first_appearance_and_reject_a_mixed_draft(tmp_path):
    rows = pd.DataFrame(
        {
            "draft_id": ["b", "a", "b", "c", "a"],
            "pick": "Alpha",
            "user_n_games_bucket": [10, 500, 10, np.nan, 500],
            "user_game_win_rate_bucket": [0.5, np.nan, 0.5, 0.6, np.nan],
        }
    )
    path = tmp_path / "drafts.csv"
    rows.to_csv(path, index=False)
    table = ek.draft_pairs(path)
    assert table.draft_id.tolist() == ["b", "a", "c"]
    assert table.rows.tolist() == [2, 2, 1]
    np.testing.assert_array_equal(table.games_true, [10, 500, np.nan])
    np.testing.assert_array_equal(table.wr_true, [0.5, np.nan, 0.6])

    rows.loc[4, "user_n_games_bucket"] = 100
    rows.to_csv(path, index=False)
    with pytest.raises(ValueError, match="1 rows differ from the skill pair"):
        ek.draft_pairs(path)


def test_each_draft_takes_its_donors_whole_pair():
    table = pd.DataFrame(
        {
            "draft_id": [f"d{i}" for i in range(6)],
            "rows": 9,
            "games_true": [1.0, 5.0, 10.0, 50.0, np.nan, 500.0],
            "wr_true": [0.3, 0.4, np.nan, 0.5, 0.6, 0.7],
        }
    )
    out = ek.assign_pairs(table)
    assert out.draft_id.tolist() == table.draft_id.tolist()
    assert (out.donor_draft_id != out.draft_id).all()
    assert sorted(out.donor_draft_id) == sorted(table.draft_id)
    true = table.set_index("draft_id")
    # A missing bucket moves with its pair.
    np.testing.assert_array_equal(
        out.games_permuted, true.games_true[out.donor_draft_id]
    )
    np.testing.assert_array_equal(out.wr_permuted, true.wr_true[out.donor_draft_id])
    np.testing.assert_array_equal(out.games_true, table.games_true)


def test_constant_pair_is_the_most_common_by_rows_and_a_tie_is_refused():
    table = pd.DataFrame(
        {
            "draft_id": list("abcdef"),
            "rows": [42, 42, 40, 30, 30, 30],
            "games_true": [100.0, 100.0, 10.0, 500.0, 500.0, 500.0],
            "wr_true": [0.52, 0.52, 0.5, 0.6, 0.6, 0.6],
        }
    )
    big = {"user_n_games_bucket": 500, "user_game_win_rate_bucket": 0.6}
    assert ek.modal_pair(table) == {**big, "rows": 90, "drafts": 3}
    # Rows decide, even against more drafts.
    table.loc[5, "rows"] = 20
    small = {"user_n_games_bucket": 100, "user_game_win_rate_bucket": 0.52}
    assert ek.modal_pair(table) == {**small, "rows": 84, "drafts": 2}
    wr_id, games_id = ek.pair_ids(ek.modal_pair(table), 3)
    assert wr_id.tolist() == [26] * 3 and games_id.tolist() == [4] * 3
    table.loc[5, "rows"] = 24
    with pytest.raises(ValueError, match="most common skill pair is tied"):
        ek.modal_pair(table)

    # A pair with a missing bucket can be the most common one.
    table["wr_true"] = [np.nan, np.nan, 0.5, 0.6, 0.6, 0.6]
    table.loc[5, "rows"] = 20
    pair = ek.modal_pair(table)
    missing = {"user_n_games_bucket": 100, "user_game_win_rate_bucket": None}
    assert pair == {**missing, "rows": 84, "drafts": 2}
    wr_id, games_id = ek.pair_ids(pair, 2)
    assert wr_id.tolist() == [255] * 2 and games_id.tolist() == [4] * 2


def test_conditions_replace_only_the_two_skill_ids():
    feed = {"wr_id": np.array([28, 255, 15]), "games_id": np.array([4, 6, 255])}
    constant = {"user_n_games_bucket": 100, "user_game_win_rate_bucket": 0.52}
    ids = ek.condition_ids(
        feed,
        np.array([0.66, np.nan, 0.1]),
        np.array([1000, 5, np.nan]),
        constant,
        {"wr_id": 33, "games_id": 6},
    )
    assert list(ids) == list(ek.CONDITIONS) == list("ABCDE")
    expected = {
        "A": ([28, 255, 15], [4, 6, 255]),
        "B": ([33, 255, 15], [6, 1, 255]),
        "C": ([26, 26, 26], [4, 4, 4]),
        "D": ([255, 255, 255], [255, 255, 255]),
        "E": ([33, 33, 33], [6, 6, 6]),
    }
    for name, (wr_id, games_id) in expected.items():
        assert ids[name][0].tolist() == wr_id and ids[name][1].tolist() == games_id
        assert ids[name][0].dtype == ids[name][1].dtype == np.int64
    assert ids["A"][0] is feed["wr_id"] and ids["A"][1] is feed["games_id"]
    # The missing id is the one the evaluator's encoding gives a missing bucket.
    wr_id, games_id = esm.hob.skill_ids([np.nan], [np.nan])
    assert (int(wr_id[0]), int(games_id[0])) == (ek.MISSING_ID, ek.MISSING_ID)
    with pytest.raises(ValueError, match="records no serving pair"):
        ek.serving_pair({"model_id": "m"})


def test_clustered_standard_error_and_draft_bootstrap():
    # Three drafts of 2, 2 and 4 picks. The ratio is 3/8 and the residuals
    # are 0.25, -0.75 and 0.5.
    total, n = np.array([1.0, 0.0, 2.0]), np.array([2.0, 2.0, 4.0])
    assert ek.ratio_se(total, n) == pytest.approx(np.sqrt(1.5 * 0.875) / 8)
    assert np.isnan(ek.ratio_se(total[:1], n[:1]))
    # With equal draft sizes it is the standard error of the mean draft mean.
    rng = np.random.default_rng(0)
    means, size = rng.normal(size=50), np.full(50, 7.0)
    expected = means.std(ddof=1) / np.sqrt(50)
    assert ek.ratio_se(means * size, size) == pytest.approx(expected)

    n = rng.integers(1, 40, size=200).astype(float)
    total = 0.3 * n + rng.normal(size=200)
    lo, hi = ek.draft_bootstrap(total, n, 300, 7)
    assert (lo, hi) == ek.draft_bootstrap(total, n, 300, 7)
    assert (lo, hi) != ek.draft_bootstrap(total, n, 300, 8)
    # The same resamples, written as a count of how often each draft is drawn.
    check, reps = np.random.default_rng(7), []
    for _ in range(300):
        drawn = np.bincount(check.integers(0, 200, size=200), minlength=200)
        reps.append((drawn * total).sum() / (drawn * n).sum())
    assert (lo, hi) == pytest.approx(tuple(np.percentile(reps, [2.5, 97.5])))
    assert lo < total.sum() / n.sum() < hi
    assert hi - lo == pytest.approx(2 * 1.96 * ek.ratio_se(total, n), rel=0.25)
    # Every draft at the same ratio leaves nothing to resample.
    assert ek.draft_bootstrap(0.25 * n, n, 50, 7) == pytest.approx((0.25, 0.25))
    assert ek.ratio_se(0.25 * n, n) == pytest.approx(0.0, abs=1e-12)

    # Per-draft sums keep first-appearance order and drop unmasked drafts.
    codes = np.array([0, 0, 1, 1, 2, 2, 2, 2])
    values = np.array([1.0, 0.0, 0.0, 0.0, 1.0, 1.0, -1.0, 0.0])
    mask = np.array([True, True, False, False, True, True, True, False])
    total, n = ek.by_draft(codes, 3, mask, values)
    assert total.tolist() == [1.0, 1.0] and n.tolist() == [2.0, 3.0]
    stats = ek.paired_difference(codes, 3, mask, values, 50, 7)
    assert stats[""] == pytest.approx(2 / 5)
    assert stats["_se"] == pytest.approx(ek.ratio_se(total, n))
    assert (stats["_lo"], stats["_hi"]) == ek.draft_bootstrap(total, n, 50, 7)
    empty = ek.paired_difference(codes, 3, np.zeros(8, dtype=bool), values, 50, 7)
    assert all(np.isnan(v) for v in empty.values())


def knockout_frame():
    """Three drafts of 2, 2 and 4 picks, as the score phase would cache them.

    Drafts x and z are experienced. The last pick of z is forced. B changes
    the inputs of x and z and moves some of their picks. C keeps the true
    inputs. D and E change the inputs and move nothing.
    """
    frame = pd.DataFrame(
        {
            "draft_id": list("xxyyzzzz"),
            "pack_number": 0,
            "pick_number": [0, 1, 0, 1, 0, 1, 2, 3],
            "pack_size": np.array([3, 2, 3, 2, 3, 3, 2, 1], dtype=np.int8),
            "wr_bucket": [0.6, 0.6, 0.5, 0.5, 0.56, 0.56, 0.56, 0.56],
            "n_games_bucket": np.array([500, 500, 500, 500, 100, 100, 100, 100]),
        }
    )
    true_wr = (frame.wr_bucket * 50).round().astype(int).to_numpy()
    true_games = np.where(frame.n_games_bucket == 500, 5, 4)
    rank = np.array([1, 2, 1, 1, 2, 3, 1, 1], dtype=np.int8)
    prob = np.array([0.5, 0.25, 0.5, 0.5, 0.25, 0.125, 0.5, 1.0], dtype=np.float32)
    first = np.array([0, 1, 0, 1, 2, 1, 0, 3], dtype=np.int16)
    inputs = {
        "A": (true_wr, true_games),
        "B": (np.where(frame.draft_id == "y", true_wr, true_wr + 2), true_games),
        "C": (true_wr, true_games),
        "D": (np.full(8, 255), np.full(8, 255)),
        "E": (np.full(8, 33), np.full(8, 6)),
    }
    for name, (wr_id, games_id) in inputs.items():
        frame[f"wr_id_{name}"], frame[f"games_id_{name}"] = wr_id, games_id
        frame[f"first_{name}"], frame[f"rank_{name}"] = first, rank
        frame[f"prob_{name}"] = prob
        frame[f"top_prob_{name}"] = np.maximum(prob, np.float32(0.5))
        frame[f"ties_{name}"] = np.int8(1)
    # B gains a hit in x and two in z, and loses one in z.
    frame["rank_B"] = np.array([1, 1, 1, 1, 1, 1, 2, 1], dtype=np.int8)
    frame["prob_B"] = np.array(
        [0.5, 0.5, 0.5, 0.5, 0.5, 0.5, 0.25, 1.0], dtype=np.float32
    )
    frame["first_B"] = np.array([0, 2, 0, 1, 0, 2, 1, 3], dtype=np.int16)
    return frame


def test_tables_pair_each_condition_with_the_true_inputs_pick_by_pick():
    picks = knockout_frame()
    results, changes = ek.tables(picks, "TST", 200, 7)
    assert list(results.columns) == [
        "set",
        "population",
        "condition",
        "n_picks",
        "n_drafts",
        "top1",
        "top3",
        "log_loss",
        "mean_top_prob",
        "d_top1",
        "d_top1_se",
        "d_top1_lo",
        "d_top1_hi",
        "d_log_loss",
        "d_log_loss_se",
        "d_log_loss_lo",
        "d_log_loss_hi",
    ]
    conditions = ["A_true", "B_permuted", "C_constant", "D_missing", "E_serving"]
    populations = ["all", "experienced", "other", "non_forced"]
    assert results.condition.tolist() == conditions * 4
    assert results.population.tolist() == np.repeat(populations, 5).tolist()
    assert set(results.set) == {"TST"}
    cell = results.set_index(["population", "condition"])
    counts = cell[["n_picks", "n_drafts"]].xs("B_permuted", level="condition")
    assert counts.to_numpy().tolist() == [[8, 3], [6, 2], [2, 1], [7, 3]]

    # Condition A has levels and no differences.
    a = cell.loc[("all", "A_true")]
    assert (a.top1, a.top3, a.mean_top_prob) == (5 / 8, 1.0, 4.5 / 8)
    assert a.log_loss == pytest.approx(11 * LN2 / 8)
    assert cell.xs("A_true", level="condition").filter(like="d_").isna().all(axis=None)

    # All picks: per-draft changes in hits are 1, 0, 1 over 2, 2, 4 picks.
    b = cell.loc[("all", "B_permuted")]
    assert (b.top1, b.d_top1) == (7 / 8, 0.25)
    assert b.d_top1_se == pytest.approx(np.sqrt(1.5 * 0.5) / 8)
    hits, n = np.array([1.0, 0.0, 1.0]), np.array([2.0, 2.0, 4.0])
    assert (b.d_top1_lo, b.d_top1_hi) == ek.draft_bootstrap(hits, n, 200, 7)
    # Per-draft changes in log loss are -1, 0, -2 times ln 2.
    assert b.log_loss == pytest.approx(LN2)
    assert b.d_log_loss == pytest.approx(-3 * LN2 / 8)
    assert b.d_log_loss_se == pytest.approx(np.sqrt(1.5 * 0.875) * LN2 / 8)
    loss = np.array([-LN2, 0.0, -2 * LN2])
    interval = ek.draft_bootstrap(loss, n, 200, 7)
    assert (b.d_log_loss_lo, b.d_log_loss_hi) == pytest.approx(interval)

    # The populations come from the true buckets and the pack size.
    experienced = cell.loc[("experienced", "B_permuted")]
    assert experienced.d_top1 == pytest.approx(1 / 3)
    assert experienced.d_top1_se == pytest.approx(1 / 9)
    other = cell.loc[("other", "B_permuted")]
    assert (other.top1, other.d_top1, other.d_log_loss) == (1.0, 0.0, 0.0)
    assert np.isnan(other.d_top1_se)
    assert (other.d_top1_lo, other.d_top1_hi) == (0.0, 0.0)
    non_forced = cell.loc[("non_forced", "B_permuted")]
    assert non_forced.d_top1 == pytest.approx(2 / 7)
    for population, sub in (
        ("experienced", evalproto.expert_slice(picks)),
        ("non_forced", evalproto.non_forced(picks)),
    ):
        assert cell.loc[(population, "A_true")].top1 == (sub.rank_A == 1).mean()
        assert cell.loc[(population, "B_permuted")].top1 == (sub.rank_B == 1).mean()

    # Conditions that move nothing differ from A by exactly zero.
    for name in conditions[2:]:
        zero = cell.loc[("all", name)].filter(like="d_")
        assert (zero == 0).all()

    assert list(changes.columns) == [
        "set",
        "population",
        "condition",
        "n_picks",
        "n_drafts",
        "share_inputs_changed",
        "first_choice_changed",
        "first_choice_changed_se",
    ]
    assert changes.condition.tolist() == conditions[1:] * 3
    assert (
        changes.population.tolist()
        == np.repeat(["all", "non_forced", "p1p1"], 4).tolist()
    )
    moved = changes.set_index(["population", "condition"])
    b = moved.loc[("all", "B_permuted")]
    assert (b.n_picks, b.n_drafts, b.share_inputs_changed) == (8, 3, 0.75)
    assert b.first_choice_changed == 0.5
    assert b.first_choice_changed_se == pytest.approx(np.sqrt(1.5 * 2) / 8)
    b = moved.loc[("non_forced", "B_permuted")]
    assert (b.n_picks, b.first_choice_changed) == (7, 4 / 7)
    assert b.share_inputs_changed == pytest.approx(5 / 7)
    b = moved.loc[("p1p1", "B_permuted")]
    assert (b.n_picks, b.n_drafts) == (3, 3)
    assert b.first_choice_changed == pytest.approx(1 / 3)
    assert b.first_choice_changed_se == pytest.approx(1 / 3)
    assert b.share_inputs_changed == pytest.approx(2 / 3)
    rest = moved.xs("all", level="population").loc[conditions[2:]]
    assert rest.share_inputs_changed.tolist() == [0.0, 1.0, 1.0]
    assert (rest.first_choice_changed == 0).all()

    # With unchanged inputs the scores are the same, so a move is an error.
    picks.loc[0, "first_C"] = 4
    with pytest.raises(ValueError, match="moved on a pick with unchanged inputs"):
        ek.tables(picks, "TST", 20, 7)


def test_condition_a_must_equal_the_baseline_value_for_value():
    picks = knockout_frame()
    picks.loc[2:3, "wr_bucket"] = np.nan
    base = picks[list(ek.BASELINE_COLUMNS)].rename(columns=ek.BASELINE_COLUMNS)
    ek.check_baseline(picks, base, 0)
    ek.check_baseline(picks.iloc[2:5], base, 2)
    with pytest.raises(ValueError, match="more rows than the baseline holds"):
        ek.check_baseline(picks, base, 2)
    for column, value in (("prob_A", 0.75), ("rank_A", 2), ("draft_id", "q")):
        changed = picks.copy()
        changed.loc[3, column] = value
        theirs = ek.BASELINE_COLUMNS[column]
        with pytest.raises(ValueError, match=f"in {theirs} within rows 2..4"):
            ek.check_baseline(changed.iloc[2:5], base, 2)


class SkillStub:
    """card_encoder is the identity. The scorer adds two skill slopes to a base."""

    feeds = []

    def __init__(self, path, *args, **kwargs):
        self.path = str(path)

    def run(self, outputs, feed):
        if self.path.endswith("card_encoder.onnx"):
            return [feed["features"].astype(np.float32)]
        SkillStub.feeds.append(feed)
        emb = feed["pack_emb"]
        wr = feed["wr_id"][:, None] / 50.0
        games = feed["games_id"][:, None] / 8.0
        logits = emb[..., 0] + emb[..., 1] * wr + emb[..., 2] * games
        logits = logits.astype(np.float32)
        logits[feed["pack_mask"]] = -np.inf
        return [logits]


@pytest.fixture
def model_dir(tmp_path):
    model = tmp_path / "model" / "v20260101_tiny_d4"
    model.mkdir(parents=True)
    meta = {
        "model_id": "_foundation/v20260101_tiny_d4",
        "manifest_hash": HASH,
        "feat_dim": 4,
        "set_ctx": False,
        "checkpoint_sha256": "c" * 64,
        "config": {"sets": [["OLD", "PremierDraft"]]},
        "serving": {"wr_id": 33, "games_id": 6},
    }
    (model / "meta.json").write_text(json.dumps(meta))
    for graph in ("card_encoder.onnx", "scorer.onnx"):
        (model / graph).write_bytes(b"stub-onnx")
    np.savez(model / "constants.npz", pool_null_input=np.zeros(4, dtype=np.float32))
    return model


@pytest.fixture
def stubbed(data_root, tmp_path, monkeypatch):
    """Stub inference, and keep every default location under tmp_path."""
    import onnxruntime

    monkeypatch.setattr(onnxruntime, "InferenceSession", SkillStub)
    monkeypatch.setattr(esm, "EXPORT_MANIFEST", tmp_path / "export_manifest.json")
    monkeypatch.setattr(ek, "PUBLIC", tmp_path / "default_public")
    SkillStub.feeds = []


def write_drafts(path, expansion="TST"):
    """Six drafts of three packs of three picks. The last pick is forced."""
    offered = (CARDS, CARDS[1:4], CARDS[4:])
    rows = []
    for draft, (games, wr) in enumerate(PAIRS):
        pool = dict.fromkeys(CARDS, 0)
        for pack in range(3):
            for pick, names in enumerate(offered):
                chosen = names[(draft + pack) % len(names)]
                rows.append(
                    {
                        "expansion": expansion,
                        "event_type": "PremierDraft",
                        "draft_id": f"d{draft}",
                        "draft_time": f"2026-01-0{draft + 1} 00:00:00",
                        "pack_number": pack,
                        "pick_number": pick,
                        "pick": chosen,
                        **{f"pack_card_{n}": int(n in names) for n in CARDS},
                        **{f"pool_{n}": c for n, c in pool.items()},
                        "user_n_games_bucket": games,
                        "user_game_win_rate_bucket": wr,
                    }
                )
                pool[chosen] += 1
    path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(rows).to_csv(path, index=False)
    return path


def evaluate(model_dir, drafts, private):
    """The evaluator's predict phase on one draft file, with the test's features."""
    private.mkdir(parents=True)
    np.savez(
        private / "features.npz",
        features=FEATURES,
        rarity_ids=np.zeros(len(CARDS), dtype=np.uint8),
        names=np.array(CARDS),
        grp_ids=np.array("{}"),
        manifest_hash=np.array(HASH),
        picks_per_pack=np.array(3),
        set=np.array("TST"),
    )
    digest = esm.hob.sha(private / "features.npz")
    (private / "features.json").write_text(json.dumps({"features_sha256": digest}))
    where = ("--drafts", str(drafts), "--private-dir", str(private))
    esm.main(["--model", str(model_dir), "--set", "TST", *where, "predict"])
    return pd.read_parquet(private / "predictions.parquet")


def test_score_and_report_agree_with_the_evaluator_on_rewritten_draft_files(
    data_root, tmp_path, model_dir, stubbed
):
    drafts = write_drafts(tmp_path / "raw" / "tst.csv")
    baseline = evaluate(model_dir, drafts, tmp_path / "base")
    cache = tmp_path / "cache"
    inputs = [
        *("--model", str(model_dir), "--set", "tst", "--drafts", str(drafts)),
        *("--baseline", str(tmp_path / "base" / "predictions.parquet")),
    ]
    argv = [*inputs, "--features", str(tmp_path / "base"), "--private-dir", str(cache)]
    SkillStub.feeds = []
    ek.main(["score", *argv])

    private = cache / "TST"
    picks = pd.read_parquet(private / "picks.parquet")
    assert (
        len(picks) == 54 and json.loads((private / "names.json").read_text()) == CARDS
    )
    np.testing.assert_array_equal(picks.rank_A, baseline.target_rank)
    np.testing.assert_array_equal(picks.prob_A, baseline.pick_prob)
    # One batch, scored once per condition. Only the two ids differ.
    assert len(SkillStub.feeds) == 5
    for feed in SkillStub.feeds[1:]:
        for key, value in SkillStub.feeds[0].items():
            assert (feed[key] is value) == (key not in ("wr_id", "games_id"))
    assert (picks.wr_id_D == 255).all() and (picks.games_id_D == 255).all()
    assert (picks.wr_id_E == 33).all() and (picks.games_id_E == 6).all()
    assert (picks.wr_id_C == 25).all() and (picks.games_id_C == 2).all()

    cached = json.loads((private / "score_summary.json").read_text())
    constant = cached["constant_pair"]
    wanted = {"user_n_games_bucket": 10, "user_game_win_rate_bucket": 0.5}
    assert {**wanted, "rows": 27, "drafts": 3, "wr_id": 25, "games_id": 2}.items() <= (
        constant.items()
    )
    assert constant["share_of_rows"] == 0.5
    assert cached["scored_picks"] == cached["draft_file_rows"] == 54
    assert cached["condition_a_equals_baseline"] is True
    assign = pd.read_csv(private / "assignment.csv").set_index("draft_id")
    assert assign.index.tolist() == [f"d{i}" for i in range(6)]
    donors = assign.donor_draft_id.tolist()
    assert donors == [f"d{i}" for i in ek.donor_cycle(6)]
    np.testing.assert_array_equal(assign.wr_permuted, assign.wr_true[donors])
    np.testing.assert_array_equal(assign.games_permuted, assign.games_true[donors])

    # Each condition equals the evaluator's own run on a draft file whose two
    # skill columns were rewritten. Empty fields encode as id 255, and
    # (1000, 0.66) encodes as the serving pair.
    frame = pd.read_csv(drafts)
    rewrites = {
        "B": (
            frame.draft_id.map(assign.games_permuted),
            frame.draft_id.map(assign.wr_permuted),
        ),
        "C": (constant["user_n_games_bucket"], constant["user_game_win_rate_bucket"]),
        "D": (np.nan, np.nan),
        "E": (1000, 0.66),
    }
    for name, (games, wr) in rewrites.items():
        path = tmp_path / "raw" / f"{name}.csv"
        frame.assign(user_n_games_bucket=games, user_game_win_rate_bucket=wr).to_csv(
            path, index=False
        )
        rerun = evaluate(model_dir, path, tmp_path / name)
        np.testing.assert_array_equal(picks[f"rank_{name}"], rerun.target_rank)
        np.testing.assert_array_equal(picks[f"prob_{name}"], rerun.pick_prob)
        np.testing.assert_array_equal(picks[f"top_prob_{name}"], rerun.top_prob)
        assert not np.array_equal(picks[f"prob_{name}"], picks.prob_A)

    # One npz file with its json beside it serves as --features, as for HOB.
    single = tmp_path / "inputs" / "frozen.npz"
    single.parent.mkdir()
    for suffix in (".npz", ".json"):
        shutil.copyfile(
            tmp_path / "base" / f"features{suffix}", single.with_suffix(suffix)
        )
    other = tmp_path / "cache2"
    ek.main(["score", *inputs, "--features", str(single), "--private-dir", str(other)])
    pd.testing.assert_frame_equal(
        pd.read_parquet(other / "TST" / "picks.parquet"), picks
    )

    out = tmp_path / "public"
    where = ["--set", "TST", "--private-dir", str(cache), "--public-dir", str(out)]
    with pytest.raises(ValueError, match="pass --nonstandard"):
        ek.main(["report", *where, "--bootstrap", "20"])
    assert not out.exists()
    ek.main(["report", *where, "--bootstrap", "20", "--nonstandard"])
    assert sorted(p.name for p in out.iterdir()) == [
        "first_choice_changes.csv",
        "results.csv",
        "summary.json",
    ]
    results = pd.read_csv(out / "results.csv")
    cell = results.set_index(["population", "condition"])
    for population, sub in (
        ("all", baseline),
        ("experienced", evalproto.expert_slice(baseline)),
        ("non_forced", evalproto.non_forced(baseline)),
    ):
        row = cell.loc[(population, "A_true")]
        assert row.n_picks == len(sub) and row.n_drafts == sub.draft_id.nunique()
        assert row.top1 == pytest.approx(evalproto.top1(sub), abs=1e-12)
        assert row.top3 == pytest.approx(evalproto.topk(sub), abs=1e-12)
        assert row.log_loss == pytest.approx(evalproto.log_loss(sub), abs=1e-12)
        mean_top_prob = sub.top_prob.astype(float).mean()
        assert row.mean_top_prob == pytest.approx(mean_top_prob, abs=1e-12)
    assert cell.loc[("experienced", "A_true")].n_picks == 18
    assert cell.loc[("other", "A_true")].n_picks == 36
    assert cell.loc[("non_forced", "A_true")].n_picks == 36
    changes = pd.read_csv(out / "first_choice_changes.csv")
    assert changes.first_choice_changed.max() > 0
    assert changes[changes.population == "p1p1"].n_picks.tolist() == [6] * 4

    text = (out / "summary.json").read_text()
    for private_text in (str(tmp_path), str(Path.home())):
        assert private_text not in text
    summary = json.loads(text)
    assert summary["experiment"] == "skill_knockout"
    assert summary["note"] == ek.NOTE and "relies on" in summary["note"]
    assert set(summary["definitions"]["conditions"]) == set(results.condition)
    assert summary["serving_pair"] == {"wr_id": 33, "games_id": 6}
    assert (summary["bootstrap_replicates"], summary["nonstandard"]) == (20, True)
    assert summary["checkpoint_sha256"] == "c" * 64
    scorer = esm.hob.sha(model_dir / "scorer.onnx")
    assert summary["export_sha256"]["scorer.onnx"] == scorer
    script = esm.hob.sha(Path(ek.__file__))
    recorded = summary["sets"]["TST"]
    assert summary["report_script_sha256"] == recorded["script_sha256"] == script
    assert recorded["constant_pair"] == constant
    assert recorded["drafts_sha256"] == esm.hob.sha(drafts)
    assert recorded["features_sha256"] == esm.hob.sha(tmp_path / "base/features.npz")
    assert recorded["picks_with_missing_true_win_rate"] == 9
    for name in ("results.csv", "first_choice_changes.csv"):
        assert summary["outputs_sha256"][name] == esm.hob.sha(out / name)
    first = {p.name: p.read_bytes() for p in out.iterdir()}
    ek.main(["report", *where, "--bootstrap", "20", "--nonstandard"])
    assert {p.name: p.read_bytes() for p in out.iterdir()} == first

    # Refusals: another script's folder, a smoke run, other inputs, a training set.
    held = tmp_path / "held"
    held.mkdir()
    (held / "metrics.csv").write_text("model\n")
    report = ["report", *where, "--bootstrap", "20", "--nonstandard"]
    with pytest.raises(ValueError, match="cached format PremierDraft differs from TradDraft"):
        ek.main([*report, "--format", "TradDraft"])
    with pytest.raises(ValueError, match="not a skill_knockout result"):
        ek.main([*report, "--public-dir", str(held)])
    assert sorted(p.name for p in held.iterdir()) == ["metrics.csv"]
    ek.main([*report, "--public-dir", str(held), "--overwrite"])
    assert (held / "summary.json").exists()
    smoke = ["--private-dir", str(tmp_path / "smoke")]
    ek.main(["score", *argv, *smoke, "--limit", "9"])
    assert len(pd.read_parquet(tmp_path / "smoke" / "TST" / "picks.parquet")) == 9
    with pytest.raises(ValueError, match="refusing a public report from a smoke run"):
        ek.main([*report, *smoke])
    with pytest.raises(ValueError, match="--set names a set twice"):
        ek.main([*report, "--set", "TST", "TST"])
    with pytest.raises(ValueError, match="score takes one --set"):
        ek.main(["score", *argv, "--set", "TST", "NEW"])
    with pytest.raises(ValueError, match="score needs --baseline"):
        ek.main(["score", "--set", "TST", "--drafts", str(drafts), *argv[-4:]])
    with pytest.raises(ValueError, match="OLD is in the training corpus"):
        ek.main(["score", *argv, "--set", "OLD"])
    with pytest.raises(ValueError, match="the baseline is for TST PremierDraft"):
        ek.main(["score", *argv, "--set", "NEW"])
    changed = tmp_path / "raw" / "B.csv"
    with pytest.raises(ValueError, match="not the one the baseline scored"):
        ek.main(["score", *argv, "--drafts", str(changed)])
    np.savez(single, set=np.array("TST"))
    with pytest.raises(ValueError, match="not the ones the baseline used"):
        ek.main(["score", *argv, "--features", str(single)])
    (model_dir / "scorer.onnx").write_bytes(b"re-exported")
    with pytest.raises(ValueError, match="export differs from the one the baseline"):
        ek.main(["score", *argv])
