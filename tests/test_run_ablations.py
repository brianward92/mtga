"""Tests for scripts/run_ablations.py: plan parsing, the trainer command,
the skip and resume logic, and the paired statistics.

Training, scoring and the sanity check are replaced by a fake that writes
the files the real children would write, so nothing here needs torch or
shards.
"""

import hashlib
import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from scripts import run_ablations as ra
from scripts import train_draftfm

PLAN = [
    {"name": "baseline", "switches": {}, "seed": 17, "width": 256},
    {"name": "no_skill", "switches": {"no_skill": True}, "seed": 17, "width": 256},
    {"name": "tag32", "switches": {"tag_embed_dim": 32}, "seed": 17, "width": 256},
    {"name": "baseline_s18", "switches": {}, "seed": 18, "width": 256},
]


# -- plan ----------------------------------------------------------------------


def test_plan_file_has_the_eight_arms_in_order():
    arms, sha = ra.load_plan(ra.DEFAULT_PLAN)
    # The arms that answer the review come first, with the second seed that
    # measures seed noise, then the rest.
    assert [a.name for a in arms] == [
        "baseline",
        "tag_embed_32",
        "no_skill",
        "baseline_seed18",
        "no_interaction",
        "no_text",
        "no_pool",
        "no_context",
    ]
    assert all(a.width == 256 for a in arms)
    assert [a.seed for a in arms] == [17, 17, 17, 18, 17, 17, 17, 17]
    assert arms[0].seed == ra.august_row()["config"]["seed"]
    assert arms[1].switch_dict() == {"tag_embed_dim": 32}
    assert arms[2].switch_dict() == {"no_skill": True}
    assert arms[0].is_baseline and arms[3].is_baseline
    assert len(sha) == 64
    compare = ra.comparisons(arms)
    assert compare["baseline"] is None
    assert compare["baseline_seed18"] == ("baseline", "seed")
    for arm in arms[1:3] + arms[4:]:
        assert compare[arm.name] == ("baseline", "ablation")


def test_parse_plan_accepts_an_arms_object_and_drops_switches_that_are_off():
    arms = ra.parse_plan(
        {
            "arms": [
                {
                    "name": "a",
                    "switches": {"no_pool": False, "tag_embed_dim": 0},
                    "seed": 1,
                    "width": 128,
                    "note": "a baseline in disguise",
                },
                {
                    "name": "b",
                    "switches": {"no_pool": True, "no_skill": True},
                    "seed": 1,
                    "width": 128,
                },
            ]
        }
    )
    assert arms[0].is_baseline
    assert arms[1].switches == (("no_pool", True), ("no_skill", True))
    assert arms[1].spec() == {
        "name": "b",
        "switches": {"no_pool": True, "no_skill": True},
        "seed": 1,
        "width": 128,
    }


def arm(**overrides):
    entry = {"name": "x", "switches": {}, "seed": 17, "width": 256}
    entry.update(overrides)
    return entry


@pytest.mark.parametrize(
    "plan, message",
    [
        ({}, "non-empty"),
        ([], "non-empty"),
        (["baseline"], "JSON object"),
        ([{"name": "x", "switches": {}, "seed": 17}], "missing"),
        ([arm(extra=1)], "unknown keys"),
        ([arm(name="Bad-Name")], "lowercase"),
        ([arm(), arm()], "repeat"),
        ([arm(switches={"no_magic": True})], "unknown switches"),
        ([arm(switches={"no_skill": 1})], "true or false"),
        ([arm(switches={"tag_embed_dim": -4})], "0 or more"),
        ([arm(switches={"tag_embed_dim": True})], "0 or more"),
        ([arm(seed=True)], "seed"),
        ([arm(seed=-1)], "seed"),
        ([arm(width=0)], "width"),
        ([arm(width=250)], "width"),
        ([arm(width="256")], "width"),
        ([arm(switches=[])], "JSON object"),
        ([arm(name="a"), arm(name="b", switches={"no_pool": False})], "same switches"),
    ],
)
def test_parse_plan_rejects(plan, message):
    with pytest.raises(ra.PlanError, match=message):
        ra.parse_plan(plan)


def test_load_plan_rejects_bad_json(tmp_path):
    path = tmp_path / "plan.json"
    path.write_text("[{")
    with pytest.raises(ra.PlanError, match="not valid JSON"):
        ra.load_plan(path)


def test_an_ablation_without_a_baseline_of_its_seed_is_not_compared():
    arms = ra.parse_plan(
        [arm(name="base"), arm(name="lone", seed=19, switches={"no_pool": True})]
    )
    assert ra.comparisons(arms) == {"base": None, "lone": None}


# -- recipe and trainer command ------------------------------------------------


def test_recipe_is_the_august_d256_row():
    row = ra.august_row()
    config = row["config"]
    assert row["run_id"] == "20260809_010831_brian_rebuild_20260808_d256"
    assert row["featurizer_manifest_sha"].startswith("c3eb9af4f3be")
    expected = {
        "seed": 17,
        "batch_size": 8192,
        "lr": 0.001,
        "warmup_steps": 2000,
        "epochs": 4.0,
        "max_steps": 0,
        "d_model": 256,
        "dropout": 0.1,
        "set_ctx": False,
        "label_smoothing": 0.05,
        "sampling_alpha": 0.5,
        "val_every": 2000,
        "val_max_picks": 200000,
        "patience": 3,
        "device": "mps",
        "parity_check": True,
        "no_text": False,
        "skill_filter": False,
        "init_from": "",
    }
    assert {k: config[k] for k in expected} == expected
    assert len(config["sets"]) == 55
    assert not {"BRO", "FDN", "MSH"} & {s for s, _ in config["sets"]}


@pytest.mark.parametrize("entry", ra.json.loads(ra.DEFAULT_PLAN.read_text()))
def test_trainer_command_parses_to_the_recipe(entry):
    arms = ra.parse_plan([entry])
    recipe = ra.august_row()["config"]
    command = ra.trainer_command(arms[0], recipe, "q_" + entry["name"], python="py")
    assert command[0] == "py"
    assert command[1] == str(ra.TRAIN_SCRIPT)
    args = train_draftfm.create_parser().parse_args(command[2:])
    assert args.name == "q_" + entry["name"]
    assert args.holdout == "BRO,FDN,MSH"
    assert args.seed == entry["seed"]
    assert args.d_model == entry["width"]
    for key in (
        "batch_size",
        "lr",
        "epochs",
        "max_steps",
        "warmup_steps",
        "dropout",
        "set_ctx",
        "sampling_alpha",
        "val_every",
        "patience",
        "device",
        "parity_check",
        "skill_filter",
        "init_from",
    ):
        assert getattr(args, key) == recipe[key], key
    switches = entry["switches"]
    for key in ra.FLAG_SWITCHES:
        assert getattr(args, key) == bool(switches.get(key, False)), key
    assert args.tag_embed_dim == switches.get("tag_embed_dim", 0)


def test_trainer_command_smoke_steps_and_ledger_shim(tmp_path):
    arms = ra.parse_plan([arm(name="b")])
    recipe = ra.august_row()["config"]
    command = ra.trainer_command(
        arms[0], recipe, "q_b", max_steps=200, python="py", ledger=tmp_path / "l.jsonl"
    )
    assert command[:4] == ["py", "-c", ra.LEDGER_SHIM, str(tmp_path / "l.jsonl")]
    args = train_draftfm.create_parser().parse_args(command[5:])
    assert args.max_steps == 200


def test_config_problems_finds_a_changed_value():
    recipe = ra.august_row()["config"]
    arms = ra.parse_plan([arm(name="t", switches={"tag_embed_dim": 32})])
    saved = ra.expected_config(arms[0], recipe, "q_t")
    saved["tag_columns"] = [[45, 173], [188, 354]]
    assert ra.config_problems(saved, arms[0], recipe, "q_t") == []
    changed = dict(saved, lr=0.002)
    assert ra.config_problems(changed, arms[0], recipe, "q_t") == [
        "lr: saved 0.002, expected 0.001"
    ]
    assert ra.config_problems(dict(saved, tag_columns=[]), arms[0], recipe, "q_t") == [
        "tag_embed_dim is on but tag_columns is empty"
    ]
    assert ra.config_problems(
        dict(saved, sets=saved["sets"][:-1]), arms[0], recipe, "q_t"
    ) == ["sets differ from the August run"]
    # The August row itself has no switch keys. Absent means off.
    base = ra.parse_plan([arm(name="b")])[0]
    august = dict(recipe, name="q_b")
    assert ra.config_problems(august, base, recipe, "q_b") == []


# -- synthetic predictions -----------------------------------------------------


def synthetic_frame(n_drafts, picks, key_seed, outcome_seed, skill=0.5):
    """A prediction frame in the eval_rebuild_dev.py contract.

    The picks (draft, position, pack size, buckets) depend on key_seed only,
    so two arms with the same key_seed hold the same picks. Ranks and
    probabilities depend on outcome_seed.
    """
    keys = np.random.default_rng(key_seed)
    draft = np.repeat(np.arange(n_drafts), picks)
    position = np.tile(np.arange(picks), n_drafts)
    pack = position // 14
    pick = position % 14
    n_options = np.clip(14 - pick, 1, 14)
    wr_draft = keys.choice([np.nan, 0.48, 0.56, 0.62], size=n_drafts)
    games_draft = keys.choice([0, 10, 100, 500], size=n_drafts)
    outcome = np.random.default_rng(outcome_seed)
    correct = outcome.random(len(draft)) < skill
    correct |= n_options == 1
    rank = np.where(correct, 1, outcome.integers(2, 6, size=len(draft)))
    prob = np.where(correct, outcome.uniform(0.3, 0.9, len(draft)), 0.1)
    prob = np.where(n_options == 1, 1.0, prob).astype(np.float32)
    return pd.DataFrame(
        {
            "draft_id": draft.astype(np.int32),
            "pack_number": pack.astype(np.int8),
            "pick_number": pick.astype(np.int8),
            "n_options": n_options.astype(np.int8),
            "pack_size": n_options.astype(np.int8),
            "target_rank": rank.astype(np.int8),
            "top1": rank == 1,
            "top3": rank <= 3,
            "pick_prob": prob,
            "top_prob": prob,
            "log_loss": -np.log(np.clip(prob, 1e-12, 1.0)).astype(np.float32),
            "wr_bucket": np.repeat(wr_draft, picks).astype(np.float32),
            "n_games_bucket": np.repeat(games_draft, picks).astype(np.int16),
        }
    )


# -- statistics ------------------------------------------------------------------


def test_cluster_se_with_one_value_per_cluster_is_the_ordinary_se():
    values = np.random.default_rng(1).normal(size=500)
    mean, se = ra.cluster_mean_se(values, np.arange(500))
    assert mean == pytest.approx(values.mean())
    assert se == pytest.approx(values.std(ddof=1) / np.sqrt(500))


def test_cluster_se_with_identical_values_inside_a_cluster_uses_cluster_means():
    rng = np.random.default_rng(2)
    means = rng.normal(size=200)
    values = np.repeat(means, 7)
    clusters = np.repeat(np.arange(200), 7)
    mean, se = ra.cluster_mean_se(values, clusters)
    assert mean == pytest.approx(means.mean())
    assert se == pytest.approx(means.std(ddof=1) / np.sqrt(200))
    # Treating the 1,400 copies as independent would understate the SE.
    assert se > values.std(ddof=1) / np.sqrt(1400) * 2


def test_cluster_se_edge_cases():
    assert np.isnan(ra.cluster_mean_se([], [])[0])
    mean, se = ra.cluster_mean_se([1.0, 0.0, 1.0], [5, 5, 5])
    assert mean == pytest.approx(2 / 3) and np.isnan(se)


def test_cluster_se_matches_a_draft_bootstrap():
    rng = np.random.default_rng(3)
    sizes = rng.integers(5, 45, size=400)
    clusters = np.repeat(np.arange(400), sizes)
    effect = np.repeat(rng.normal(0, 0.3, 400), sizes)
    values = (rng.random(len(clusters)) < 0.5 + effect.clip(-0.4, 0.4)).astype(float)
    _, se = ra.cluster_mean_se(values, clusters)
    sums = np.bincount(clusters, weights=values)
    reps = []
    for _ in range(4000):
        chosen = rng.integers(0, 400, size=400)
        reps.append(sums[chosen].sum() / sizes[chosen].sum())
    assert se == pytest.approx(np.std(reps), rel=0.08)


def test_paired_rows_of_identical_arms_are_zero():
    frame = synthetic_frame(60, 42, key_seed=4, outcome_seed=5)
    rows = ra.paired_rows(frame, frame.copy(), "BRO")
    assert {(r["slice"], r["picks"]) for r in rows} == {
        (s, p) for s in ra.SLICES for p in ra.POLICIES
    }
    for row in rows:
        assert row["top1_diff"] == 0 and row["top1_diff_se"] == 0
        assert row["log_loss_diff"] == 0 and row["log_loss_diff_se"] == 0


def test_paired_rows_match_direct_differences_and_slices():
    a = synthetic_frame(80, 42, key_seed=6, outcome_seed=7, skill=0.6)
    b = synthetic_frame(80, 42, key_seed=6, outcome_seed=8, skill=0.4)
    rows = {(r["slice"], r["picks"]): r for r in ra.paired_rows(a, b, "FDN")}
    top1 = (a["target_rank"] == 1).astype(float) - (b["target_rank"] == 1).astype(float)
    loss = -np.log(a["pick_prob"].astype(float)) + np.log(b["pick_prob"].astype(float))
    row = rows[("all", "all_picks")]
    assert row["n_picks"] == len(a) and row["n_drafts"] == 80
    assert row["top1_diff"] == pytest.approx(top1.mean())
    assert row["log_loss_diff"] == pytest.approx(loss.mean())
    expected_se = ra.cluster_mean_se(top1.to_numpy(), a["draft_id"].to_numpy())[1]
    assert row["top1_diff_se"] == pytest.approx(expected_se)
    expert = (a["wr_bucket"] >= 0.55) & (a["n_games_bucket"] >= 100)
    assert rows[("expert", "all_picks")]["n_picks"] == int(expert.sum())
    assert rows[("expert", "all_picks")]["top1_diff"] == pytest.approx(
        top1[expert].mean()
    )
    forced = a["n_options"] == 1
    assert rows[("all", "non_forced")]["n_picks"] == int((~forced).sum())
    first = (a["pack_number"] == 0) & (a["pick_number"] == 0)
    assert rows[("first_pick", "all_picks")]["n_picks"] == 80 == int(first.sum())
    assert rows[("expert_first_pick", "all_picks")]["n_picks"] == int(
        (first & expert).sum()
    )
    # The difference equals the difference of the two arms' levels.
    level_a = {(r["slice"], r["picks"]): r for r in ra.level_rows(a, "FDN")}
    level_b = {(r["slice"], r["picks"]): r for r in ra.level_rows(b, "FDN")}
    for key, row in rows.items():
        assert row["top1_diff"] == pytest.approx(
            level_a[key]["top1"] - level_b[key]["top1"]
        )
        assert row["log_loss_diff"] == pytest.approx(
            level_a[key]["log_loss"] - level_b[key]["log_loss"]
        )


def test_paired_rows_refuse_frames_with_different_picks():
    a = synthetic_frame(20, 42, key_seed=9, outcome_seed=1)
    b = synthetic_frame(20, 42, key_seed=10, outcome_seed=1)
    with pytest.raises(ValueError, match="differs"):
        ra.paired_rows(a, b, "MSH")
    with pytest.raises(ValueError, match="row counts"):
        ra.paired_rows(a, a.iloc[:-1], "MSH")


def test_mean_rows_average_the_three_sets():
    rows = [
        {
            "set": s,
            "slice": "all",
            "picks": "all_picks",
            "n_picks": 10,
            "n_drafts": 1,
            "top1_diff": v,
            "top1_diff_se": e,
        }
        for s, v, e in (
            ("BRO", 0.01, 0.003),
            ("FDN", 0.02, 0.004),
            ("MSH", 0.03, 0.012),
        )
    ]
    mean = ra.add_mean_rows(rows, ("top1_diff",))[-1]
    assert mean["set"] == "MEAN" and mean["n_picks"] == 30
    assert mean["top1_diff"] == pytest.approx(0.02)
    assert mean["top1_diff_se"] == pytest.approx(
        np.sqrt(0.003**2 + 0.004**2 + 0.012**2) / 3
    )
    assert ra.add_mean_rows(rows[:2], ("top1_diff",)) == rows[:2]


def test_load_set_predictions_offsets_drafts_across_formats(tmp_path):
    synthetic_frame(5, 42, 1, 1).to_parquet(tmp_path / "BRO.PremierDraft.parquet")
    synthetic_frame(3, 42, 2, 2).to_parquet(tmp_path / "BRO.TradDraft.parquet")
    frame, names = ra.load_set_predictions(tmp_path, "BRO")
    assert names == ["BRO.PremierDraft.parquet", "BRO.TradDraft.parquet"]
    assert frame["draft_id"].nunique() == 8
    assert frame["draft_id"].max() == 7
    assert ra.load_set_predictions(tmp_path, "FDN") == (None, [])


# -- the runner, with fake children --------------------------------------------


class FakeRunner(ra.Runner):
    """Runner whose children are replaced by functions that write files."""

    fail_stage = None

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.calls = []
        self.stamp = 0

    def preflight(self):
        pass

    def execute(self, command, log_path, stage):
        def value(flag):
            return command[command.index(flag) + 1]

        if stage == "train":
            name = value("--name")
        elif stage == "predict":
            name = value("--model-ids")
        elif stage == "sanity":
            name = value("--model-id")
        else:
            name = "*"
        self.calls.append((stage, name))
        if self.fail_stage == (stage, name):
            return 1, 0.0, 0
        getattr(self, f"fake_{stage}")(command, value)
        Path(log_path).parent.mkdir(parents=True, exist_ok=True)
        with open(log_path, "a") as handle:
            handle.write("\n# start train:\n[val] step 2000 top1 0.5 (1 min)\n")
        return 0, 1.0, 0

    def fake_train(self, command, value):
        name = value("--name")
        arm = next(a for a in self.arms if ra.run_name(self.name, a) == name)
        self.stamp += 1
        run_dir = self.runs_root / f"20261213_{self.stamp:06d}_{name}"
        run_dir.mkdir(parents=True)
        best = run_dir / "best.pt"
        best.write_bytes(f"weights of {name}".encode())
        config = ra.expected_config(arm, self.recipe, name, self.max_steps)
        if arm.switch_dict().get("tag_embed_dim"):
            config["tag_columns"] = [[45, 173], [188, 354]]
        record = {
            "run_id": run_dir.name,
            "config": config,
            "featurizer_manifest_sha": self.manifest_sha,
            "n_params": 1000,
            "planned_steps": self.max_steps or 72989,
            "best_step": 2000,
            "best_val_top1": 0.5,
            "wall_clock_s": 1.0,
            "artifacts": {"best": str(best), "best_sha256": ra.file_sha256(best)},
        }
        (run_dir / "record.json").write_text(json.dumps(record))

    def fake_predict(self, command, value):
        name = value("--model-ids")
        run_dir = Path(value("--runs"))
        out = Path(value("--out")) / name
        out.mkdir(parents=True, exist_ok=True)
        outcome = int(hashlib.sha256(name.encode()).hexdigest()[:6], 16)
        for index, (set_code, limited_type) in enumerate(ra.DEV_SHARDS):
            frame = synthetic_frame(
                30, 42, key_seed=index, outcome_seed=outcome + index
            )
            path = out / f"{set_code}.{limited_type}.parquet"
            frame.to_parquet(path, index=False)
            meta = {
                "picks": len(frame),
                "elapsed_s": 0.5,
                "set": set_code,
                "format": limited_type,
                "run_id": run_dir.name,
                "limit_rows": self.eval_limit or None,
                "git_sha": "abc",
                "device": "cpu",
                "parquet_sha256": ra.file_sha256(path),
            }
            path.with_suffix(".json").write_text(json.dumps(meta))

    def fake_sanity(self, command, value):
        name = value("--model-id")
        out = Path(value("--out"))
        out.mkdir(parents=True, exist_ok=True)
        run_id = Path(value("--run")).name
        self.sanity_seeds = getattr(self, "sanity_seeds", {})
        self.sanity_seeds[name] = int(value("--seed"))
        (out / f"sanity_{name}.json").write_text(
            json.dumps({"run_id": run_id, "harness_top1": 0.5, "delta_pp": 0.0})
        )

    def fake_report(self, command, value):
        out = Path(value("--out"))
        out.mkdir(parents=True, exist_ok=True)
        (out / "summary.csv").write_text("model\n")


def make_runner(tmp_path, plan=PLAN, **kwargs):
    arms = ra.parse_plan(plan)
    kwargs.setdefault("name", "q")
    return FakeRunner(
        arms,
        tmp_path / "plan.json",
        "0" * 64,
        tmp_path / "root",
        tmp_path / "results",
        python="py",
        recipe_row=ra.august_row(),
        **kwargs,
    )


def status_of(runner):
    return json.loads(runner.status_path.read_text())


def test_full_queue_writes_metrics_paired_results_and_status(tmp_path):
    runner = make_runner(tmp_path)
    assert runner.run() == 0
    stages = [stage for stage, _ in runner.calls]
    assert stages == ["train", "predict", "sanity"] * 4 + ["report"]
    status = status_of(runner)
    assert status["state"] == "finished"
    assert {a["state"] for a in status["arms"].values()} == {"done"}
    results = tmp_path / "results"
    names = [a["name"] for a in PLAN]
    assert sorted(p.stem for p in (results / "arms").glob("*.json")) == sorted(names)
    paired = {
        p.stem: json.loads(p.read_text()) for p in (results / "paired").glob("*.json")
    }
    assert sorted(paired) == ["baseline_s18", "no_skill", "tag32"]
    assert paired["no_skill"]["against"] == "baseline"
    assert paired["no_skill"]["kind"] == "ablation"
    assert paired["baseline_s18"]["kind"] == "seed"
    metrics = pd.read_csv(results / "metrics.csv")
    assert set(metrics["set"]) == {"BRO", "FDN", "MSH", "MEAN"}
    assert len(metrics) == 4 * 4 * len(ra.SLICES) * len(ra.POLICIES)
    table = pd.read_csv(results / "paired.csv")
    assert set(table["arm"]) == {"no_skill", "tag32", "baseline_s18"}
    summary = (results / "summary.md").read_text()
    assert "| no_skill | 17 |" in summary and "SMOKE" not in summary
    # The arm file holds aggregates only, no per-pick rows.
    arm_file = json.loads((results / "arms" / "no_skill.json").read_text())
    assert arm_file["arm"]["switches"] == {"no_skill": True}
    assert len(arm_file["metrics"]) == 3 * len(ra.SLICES) * len(ra.POLICIES)
    assert arm_file["timings_s"]["steps_run"] == 2000
    # Sanity samples the trainer's own validation rows: seed + 1.
    assert runner.sanity_seeds == {
        "baseline": 18,
        "no_skill": 18,
        "tag32": 18,
        "baseline_s18": 19,
    }


def test_second_start_skips_every_finished_arm(tmp_path):
    assert make_runner(tmp_path).run() == 0
    again = make_runner(tmp_path)
    assert again.run() == 0
    assert again.calls == []
    assert {a["state"] for a in status_of(again)["arms"].values()} == {"skipped"}


def test_cut_off_training_run_is_deleted_and_trained_again(tmp_path):
    first = make_runner(tmp_path)
    first.fail_stage = ("train", "q_no_skill")
    assert first.run() == 1
    status = status_of(first)
    assert status["state"] == "failed"
    assert status["arms"]["baseline"]["state"] == "done"
    assert status["arms"]["no_skill"]["state"] == "failed"
    assert status["arms"]["tag32"]["state"] == "pending"
    # A power cut left a run folder without record.json for no_skill.
    runs = tmp_path / "root" / "foundation" / "runs"
    cut = runs / "20261213_235959_q_no_skill"
    cut.mkdir()
    (cut / "last.pt").write_bytes(b"half")
    other = runs / "20261213_235959_q_no_skill_extra"
    other.mkdir()
    foreign = runs / "20261213_235959_p_no_skill"  # another queue's run
    foreign.mkdir()
    baseline_runs = sorted(p.name for p in runs.glob("*_q_baseline"))
    second = make_runner(tmp_path)
    assert second.run() == 0
    assert not cut.exists()
    assert other.exists() and foreign.exists()
    assert sorted(p.name for p in runs.glob("*_q_baseline")) == baseline_runs
    assert ("train", "q_baseline") not in second.calls
    assert second.calls[0] == ("train", "q_no_skill")


def test_finished_training_is_kept_and_scoring_resumes(tmp_path):
    runner = make_runner(tmp_path, plan=PLAN[:1])
    runner.fail_stage = ("predict", "baseline")
    assert runner.run() == 1
    again = make_runner(tmp_path, plan=PLAN[:1])
    assert again.run() == 0
    assert [s for s, _ in again.calls] == ["predict", "sanity", "report"]


def test_incomplete_predictions_are_deleted_and_scored_again(tmp_path):
    runner = make_runner(tmp_path, plan=PLAN[:1])
    assert runner.run() == 0
    result = tmp_path / "results" / "arms" / "baseline.json"
    result.unlink()
    preds = tmp_path / "root" / "ablations" / "q" / "preds" / "baseline"
    (preds / "MSH.PremierDraft.json").unlink()
    again = make_runner(tmp_path, plan=PLAN[:1])
    assert again.run() == 0
    assert [s for s, _ in again.calls] == ["predict", "report"]
    assert (preds / "MSH.PremierDraft.json").exists()
    assert result.exists()


def test_predictions_problem_names_what_is_wrong(tmp_path):
    runner = make_runner(tmp_path, plan=PLAN[:1])
    assert runner.run() == 0
    preds = tmp_path / "root" / "ablations" / "q" / "preds" / "baseline"
    run_id = json.loads((preds / "BRO.TradDraft.json").read_text())["run_id"]
    assert ra.predictions_problem(preds, run_id, 0) == ""
    assert "comes from run" in ra.predictions_problem(preds, "other", 0)
    assert "limit" in ra.predictions_problem(preds, run_id, 500)
    with open(preds / "FDN.TradDraft.parquet", "ab") as handle:
        handle.write(b"x")
    assert "sha256" in ra.predictions_problem(preds, run_id, 0)


def test_stop_file_stops_before_the_next_arm(tmp_path):
    runner = make_runner(tmp_path)
    original = runner.run_arm

    def run_then_stop(arm):
        original(arm)
        runner.stop_path.write_text("")

    runner.run_arm = run_then_stop
    assert runner.run() == 0
    status = status_of(runner)
    assert status["state"] == "stopped"
    assert status["arms"]["baseline"]["state"] == "done"
    assert status["arms"]["no_skill"]["state"] == "pending"
    with pytest.raises(SystemExit, match="Remove it"):
        make_runner(tmp_path).run()


def test_a_second_runner_cannot_take_the_lock(tmp_path):
    runner = make_runner(tmp_path)
    runner.acquire_lock()
    try:
        with pytest.raises(SystemExit, match="held"):
            make_runner(tmp_path).acquire_lock()
    finally:
        ra.os.close(runner.lock_fd)


def test_runner_deletes_only_files_of_the_arm_in_progress(tmp_path):
    runner = make_runner(tmp_path)
    arms = {a.name: a for a in runner.arms}
    runner.runs_root.mkdir(parents=True)
    mine = runner.runs_root / "20261213_000000_q_no_skill"
    mine.mkdir()
    runner.remove_arm_path(mine, arms["no_skill"])
    assert not mine.exists()
    for path in (
        runner.runs_root / "20261213_000000_q_baseline",
        runner.runs_root / "q_no_skill",
        runner.preds_root / "baseline",
        tmp_path / "results" / "arms" / "no_skill.json",
        runner.data_root / "foundation" / "shards",
    ):
        with pytest.raises(RuntimeError, match="refusing"):
            runner.remove_arm_path(path, arms["no_skill"])


def test_results_made_for_another_spec_are_not_reused(tmp_path):
    assert make_runner(tmp_path, plan=PLAN[:1]).run() == 0
    changed = [dict(PLAN[0], seed=19)]
    with pytest.raises(SystemExit, match="another spec"):
        make_runner(tmp_path, plan=changed).run()


def test_smoke_results_are_marked_and_need_their_own_folder(tmp_path):
    runner = make_runner(tmp_path, plan=PLAN[:2], max_steps=200, eval_limit=1000)
    assert runner.run() == 0
    summary = (tmp_path / "results" / "summary.md").read_text()
    assert "SMOKE TEST" in summary
    record = json.loads((tmp_path / "results" / "arms" / "no_skill.json").read_text())
    assert record["smoke"] and record["max_steps"] == 200
    # The log says "[val] step 2000", but the run stopped at 200 steps.
    assert record["timings_s"]["steps_run"] == 200
    run_dir = next((tmp_path / "root" / "foundation" / "runs").glob("*_q_no_skill"))
    saved = json.loads((run_dir / "record.json").read_text())["config"]
    assert saved["max_steps"] == 200
    with pytest.raises(SystemExit, match="outside the tracked folder"):
        ra.main(
            [
                "--max-steps",
                "200",
                "--plan",
                str(ra.DEFAULT_PLAN),
                "--data-root",
                str(tmp_path / "root"),
            ]
        )


def test_smoke_cli_isolates_predictions_and_ledger(tmp_path, monkeypatch):
    monkeypatch.setenv("MTGA_DATA_ROOT", str(tmp_path))
    monkeypatch.setattr(ra.Runner, "run", lambda self: self)
    args = ["--data-root", str(tmp_path), "--results", str(tmp_path / "out")]
    full = ra.main(args)
    smoke = ra.main([*args, "--eval-limit", "100"])
    assert smoke.preds_root != full.preds_root
    assert smoke.name != full.name
    assert smoke.ledger == smoke.log_dir / "ledger.jsonl"


def test_check_prints_the_plan_and_writes_nothing(tmp_path, capsys):
    runner = make_runner(tmp_path)
    assert runner.check() == 0
    out = capsys.readouterr().out
    assert "no_skill: switches {'no_skill': True}, seed 17" in out
    assert "compared with baseline, to run" in out
    assert "--name q_tag32" in out and "--tag-embed-dim 32" in out
    assert not (tmp_path / "root").exists() and not (tmp_path / "results").exists()


def test_last_val_step_reads_the_latest_attempt(tmp_path):
    log = tmp_path / "a.train.log"
    log.write_text(
        "# start train: x\n[val] step 2000 top1 0.1 (1 min)\n"
        "[val] step 4000 top1 0.2 (2 min)\n# exit -15\n"
        "# start train: x\nstep 0/72989 loss 2.0\n[val] step 2000 top1 0.1 (1 min)\n"
    )
    assert ra.last_val_step(log) == 2000
    assert ra.last_val_step(tmp_path / "missing.log") is None
