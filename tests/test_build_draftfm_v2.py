"""Contracts for the v2 paper's Section 5.4 and 6.4 tables (synthetic, offline)."""

import hashlib
import json
from pathlib import Path

import pandas as pd
import pytest

from scripts import build_draftfm_v2 as b

CHECKPOINT = "c" * 64
SETS = {
    # code: (date_min, date_max, drafts, picks, top1, experienced top1)
    "FRA": ("2026-09-29 16:22:24", "2026-11-01 23:58:32", 100, 4200, 0.53, 0.52),
    "HOB": ("2026-08-11 15:43:42", "2026-08-29 23:59:58", 50, 2100, 0.57, 0.56),
}


def sha_bytes(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def write_set(folder, code, checkpoint=CHECKPOINT):
    first, last, drafts, picks, top1, expert = SETS[code]
    folder.mkdir(parents=True)
    summary = {
        "set": code,
        "format": "PremierDraft",
        "checkpoint_sha256": checkpoint,
        "input_rows": picks,
        "scored_rows": picks,
        "drafts": drafts,
        "date_min": first,
        "date_max": last,
        "smoke_limit": 0,
    }
    (folder / "summary.json").write_text(json.dumps(summary))
    rows = []
    for slice_, n, t in (("all", picks, top1), ("expert", picks // 5, expert)):
        for kind, share, shift in (
            ("all_picks", 1.0, 0.0),
            ("non_forced", 0.93, -0.03),
        ):
            rows.append(
                {
                    "set": code,
                    "slice": slice_,
                    "picks": kind,
                    "n_picks": int(n * share),
                    "n_drafts": drafts if slice_ == "all" else drafts // 5,
                    "top1": t + shift,
                    "random_top1": 0.2322 if kind == "all_picks" else 0.1732,
                }
            )
    pd.DataFrame(rows).to_csv(folder / "metrics.csv", index=False)


def write_first_pick(folder):
    folder.mkdir(parents=True)
    scores = {
        "hob_fitted": (0.68, 0.62),
        "limited_level_ups": (0.54, 0.49),
        "draftfm": (0.47, 0.51),
        "nicolai_bola": (0.469, 0.458),
        "nizzahon": (0.467, 0.470),
        "cardgamebase": (0.456, 0.435),
        "draftsim_pickorder": (0.453, 0.454),
        "draftsim_review": (0.431, 0.427),
        "random": (0.074, 0.074),
    }
    pd.DataFrame(
        [
            {"source": s, "expert": e, "all_players": a, "label": s}
            for s, (e, a) in scores.items()
        ]
    ).to_csv(folder / "headline.csv", index=False)
    rows = []
    for population, column, n in (("expert", 0, 600), ("all", 1, 4000)):
        for source in [*b.REVIEWS, "draftsim_pickorder"]:
            delta = scores["draftfm"][column] - scores[source][column]
            rows.append(
                {
                    "population": population,
                    "source": source,
                    "eligible_drafts": n,
                    "draftfm_accuracy": scores["draftfm"][column],
                    "creator_accuracy": scores[source][column],
                    "delta": delta,
                    "delta_ci_low": delta - 0.01,
                    "delta_ci_high": delta + 0.01,
                }
            )
    pd.DataFrame(rows).to_csv(folder / "shared_p1p1.csv", index=False)
    summary = {"shared_eligible_drafts": {"all": 4000, "expert": 600}}
    (folder / "forecast_summary.json").write_text(json.dumps(summary))


def write_by_week(folder, checkpoint=CHECKPOINT):
    folder.mkdir(parents=True)
    weeks = pd.DataFrame(
        {
            "set": ["FRA"] * 5,
            "sample": ["out"] * 5,
            "week": [1, 2, 3, 4, 5],
            "partial": [True, False, False, False, True],
            "top1": [0.556, 0.532, 0.517, 0.510, 0.508],
        }
    )
    weeks.to_csv(folder / "top1_by_week.csv", index=False)
    summary = {
        "checkpoint_sha256": checkpoint,
        "sets": [{"set": "FRA", "sample": "out", "full_weeks": [2, 3, 4]}],
        "outputs_sha256": {"top1_by_week.csv": sha_bytes(folder / "top1_by_week.csv")},
    }
    (folder / "summary.json").write_text(json.dumps(summary))


def write_knockout(folder, scratch=False, checkpoint=CHECKPOINT, serving=False):
    folder.mkdir(parents=True)
    rows, changes = [], []
    for code in ("HOB", "FRA"):
        top1 = SETS[code][4]
        expert = SETS[code][5]
        for population, n, t in (("all", 2100, top1), ("experienced", 420, expert)):
            for condition, d in (
                ("A_true", None),
                ("B_permuted", -0.0013),
                ("C_constant", -0.0014),
                *((("E_serving", -0.013 if code == "HOB" else -0.0003),) * serving),
            ):
                rows.append(
                    {
                        "set": code,
                        "population": population,
                        "condition": condition,
                        "n_picks": n,
                        "top1": t if d is None else t + d,
                        "d_top1": d,
                        "d_top1_se": None if d is None else 0.0001,
                        "d_log_loss": None if d is None else 0.004,
                        "d_log_loss_se": None if d is None else 0.0001,
                    }
                )
        for population in ("all", "p1p1"):
            for condition, moved in (("B_permuted", 0.044), ("C_constant", 0.035)):
                changes.append(
                    {
                        "set": code,
                        "population": population,
                        "condition": condition,
                        "share_inputs_changed": 0.97,
                        "first_choice_changed": moved
                        * (2 if population == "p1p1" else 1),
                        "first_choice_changed_se": 0.001,
                    }
                )
    results = pd.DataFrame(rows)
    changes = pd.DataFrame(changes)
    if scratch:
        changes.insert(1, "comparison", "A_true vs " + changes.pop("condition"))
    results.to_csv(folder / "results.csv", index=False)
    changes.to_csv(folder / "first_choice_changes.csv", index=False)
    if not scratch:
        summary = {
            "experiment": "skill_knockout",
            "checkpoint_sha256": checkpoint,
            **({"serving_pair": {"wr_id": 33, "games_id": 6}} if serving else {}),
            "outputs_sha256": {
                name: sha_bytes(folder / name)
                for name in ("results.csv", "first_choice_changes.csv")
            },
        }
        (folder / "summary.json").write_text(json.dumps(summary))


ABLATION_RUNS = {
    # name: (parameters, change of top-1 on BRO, FDN and MSH). Full models of
    # other seeds change from seed 17. Every other run changes from the full
    # model of its own seed.
    "baseline": (1637999, (0.0, 0.0, 0.0)),
    "baseline_seed18": (1637999, (-0.0070, -0.0070, -0.0010)),
    "baseline_seed19": (1637999, (0.0010, -0.0030, 0.0020)),
    "no_text": (1440000, (-0.0200, -0.0150, -0.0250)),
    "tag_embed_32": (1512739, (-0.0048, -0.0036, -0.0098)),
    "tag_embed_32_seed18": (1512739, (-0.0010, -0.0020, -0.0030)),
    "no_pool": (1100000, (-0.0600, -0.0500, -0.0700)),
    "no_interaction": (1506927, (-0.0030, -0.0020, -0.0040)),
    "no_skill": (1637999, (-0.0013, -0.0018, -0.0046)),
    "no_skill_seed18": (1637999, (0.0010, 0.0000, -0.0010)),
    "no_context": (1600000, (-0.0100, -0.0080, -0.0120)),
}
ABLATION_TOP1 = {"BRO": 0.5050, "FDN": 0.6044, "MSH": 0.5720}
FIRST_PLAN_RUNS = 8


def ablation_top1(name):
    """Top-1 of a run on each set, from the full model of seed 17."""
    against = b.ABLATION_ROWS[name][4]
    start = ablation_top1(against) if against else dict(ABLATION_TOP1)
    return {code: start[code] + d for code, d in zip(start, ABLATION_RUNS[name][1])}


def write_ablations(folder, runs=tuple(ABLATION_RUNS)):
    """The layout of scripts/run_ablations.py, with every slice of every set."""
    (folder / "arms").mkdir(parents=True)
    plans = list(b.ABLATION_PLANS.items())
    metrics, paired = [], []
    for name in runs:
        label, tag, seed, switches, against = b.ABLATION_ROWS[name]
        params, diffs = ABLATION_RUNS[name]
        plan, plan_sha = plans[
            0 if list(ABLATION_RUNS).index(name) < FIRST_PLAN_RUNS else 1
        ]
        tag_run = name.startswith("tag_embed_32")
        record = {
            "arm": {"name": name, "switches": switches, "seed": seed, "width": 256},
            "plan": plan,
            "plan_sha256": plan_sha,
            "max_steps": 0,
            "eval_limit": 0,
            "smoke": False,
            "run": {
                "checkpoint_sha256": hashlib.sha256(name.encode()).hexdigest(),
                "featurizer_manifest_sha": "f" * 64,
                "n_params": params,
                "n_train_picks": 149483436,
                "planned_steps": 72989,
                "steps_run": 22000 if name == "baseline_seed18" else 36000,
                "best_step": 16000 if name == "baseline_seed18" else 30000,
                "ablation": {
                    "tag_embed_dim": 32 if tag_run else 0,
                    "tag_columns": [[45, 173], [188, 354]] if tag_run else [],
                },
            },
        }
        (folder / "arms" / f"{name}.json").write_text(json.dumps(record))
        top1 = ablation_top1(name)
        # The runner compares a full model of another seed with seed 17.
        compared = against or ("baseline" if name != "baseline" else None)
        start = ablation_top1(compared) if compared else None
        for slice_, n in (("all", 1000), ("expert", 300), ("first_pick", 20)):
            rows = [(code, n, top1[code]) for code in ABLATION_TOP1]
            rows.append(("MEAN", 3 * n, sum(top1.values()) / 3))
            for code, picks, value in rows:
                keys = {"set": code, "slice": slice_, "picks": "all_picks"}
                metrics.append(
                    {
                        "arm": name,
                        **keys,
                        "n_picks": picks,
                        "n_drafts": picks // 40,
                        "top1": value,
                        "top1_se": 0.0003,
                        "log_loss": 2.3 - 2 * value,
                        "log_loss_se": 0.0004,
                    }
                )
                if start is None:
                    continue
                base = start[code] if code != "MEAN" else sum(start.values()) / 3
                paired.append(
                    {
                        "arm": name,
                        "against": compared,
                        "kind": "ablation" if against else "seed",
                        **keys,
                        "n_picks": picks,
                        "n_drafts": picks // 40,
                        "top1_diff": value - base,
                        "top1_diff_se": 0.0002,
                        "log_loss_diff": -2 * (value - base),
                        "log_loss_diff_se": 0.0002,
                    }
                )
    pd.DataFrame(metrics).to_csv(folder / "metrics.csv", index=False)
    if paired:
        pd.DataFrame(paired).to_csv(folder / "paired.csv", index=False)
    else:
        (folder / "paired.csv").write_text("\n")


@pytest.fixture
def tree(tmp_path):
    for code in SETS:
        write_set(tmp_path / code, code)
    write_first_pick(tmp_path / "first_pick")
    write_by_week(tmp_path / "by_week")
    write_knockout(tmp_path / "knockout")
    write_ablations(tmp_path / "ablations")
    return tmp_path


def argv(tree, out="out", knockout="knockout", *extra, ablations="ablations"):
    args = ["--out", str(tree / out), "--knockout", str(tree / knockout)]
    for code in SETS:
        args += ["--set-results", f"{code}={tree / code}"]
    args += [
        "--first-pick",
        str(tree / "first_pick"),
        "--by-week",
        str(tree / "by_week"),
        "--ablations",
        str(tree / ablations),
    ]
    return args + list(extra)


def macros(path):
    out = {}
    for line in Path(path).read_text().splitlines():
        if line.startswith(r"\newcommand"):
            name, value = line[len(r"\newcommand{\\") - 1 :].split("}{", 1)
            out[name] = value[:-1]
    return out


def test_writes_every_output_and_is_deterministic(tree):
    b.main(argv(tree, "one"))
    b.main(argv(tree, "two"))
    names = sorted(p.name for p in (tree / "one").iterdir())
    assert names == [
        "ablation_table.csv",
        "ablation_table.tex",
        "numbers.tex",
        "outcome_table.csv",
        "outcome_table.tex",
        "skill_table.csv",
        "skill_table.tex",
        "sources.json",
    ]
    for name in names:
        assert (tree / "one" / name).read_bytes() == (tree / "two" / name).read_bytes()
    sources = json.loads((tree / "one/sources.json").read_text())
    # Every input is hashed, and no absolute path is written.
    assert len(sources["inputs_sha256"]) == 2 * len(SETS) + 3 + 2 + 3 + 2 + len(
        ABLATION_RUNS
    )
    assert sources["ablations"]["still_training"] == []
    assert str(tree) not in (tree / "one/sources.json").read_text()
    for name, digest in sources["outputs_sha256"].items():
        assert sha_bytes(tree / "one" / name) == digest


def test_outcome_rows_follow_dates_of_play_and_quote_metrics(tree):
    b.main(argv(tree))
    table = pd.read_csv(tree / "out/outcome_table.csv")
    assert table.set.tolist() == ["HOB", "FRA"]
    tex = (tree / "out/outcome_table.tex").read_text()
    assert "HOB & Aug 11--29 & 50 & 2,100 & 57.00 & 23.22 & 54.00 & 56.00" in tex
    assert "FRA & Sep 29--Nov 1 & 100 & 4,200 & 53.00" in tex
    m = macros(tree / "out/numbers.tex")
    assert m["OutHobTopOne"] == "57.0"
    assert m["OutTopOneMin"] == "53.0" and m["OutTopOneMax"] == "57.0"
    assert m["DevTopOneMin"] == "50.8" and m["DevTopOneMax"] == "60.4"


def test_first_pick_ranking_and_by_week_use_full_weeks(tree):
    b.main(argv(tree))
    m = macros(tree / "out/numbers.tex")
    assert m["FpExpDraftfmPlace"] == "second"
    assert m["FpAllDraftfmPlace"] == "first"
    assert m["FpExpLlu"] == "54.0"
    assert m["FpExpLluLead"] == "7.0"
    assert (m["FpExpLluLeadLo"], m["FpExpLluLeadHi"]) == ("6.0", "8.0")
    # Weeks 1 and 5 are partial, so the sentence quotes weeks 2 and 4.
    assert (m["WeekFirstFull"], m["WeekFirstFullTopOne"]) == ("second", "53.2")
    assert (m["WeekLastFull"], m["WeekLastFullTopOne"]) == ("fourth", "51.0")


def test_skill_table_and_macros(tree):
    b.main(argv(tree))
    tex = (tree / "out/skill_table.tex").read_text()
    assert "HOB & Permuted & $-0.13$ (0.01) & $+0.0040$ (0.0001) & 4.4" in tex
    m = macros(tree / "out/numbers.tex")
    assert (m["SkillTopOneDiffMin"], m["SkillTopOneDiffMax"]) == ("0.13", "0.14")
    assert m["SkillFirstChangePOneMax"] == "8.8"
    assert m["SkillFraPermTopOne"] == "$-$0.13"


def test_scratch_layout_gives_the_same_tables(tree):
    write_knockout(tree / "scratch", scratch=True)
    b.main(argv(tree, "a"))
    b.main(argv(tree, "s", "scratch", "--scratch-knockout"))
    for name in ("skill_table.tex", "skill_table.csv", "numbers.tex"):
        assert (tree / "a" / name).read_bytes() == (tree / "s" / name).read_bytes()
    with pytest.raises(FileNotFoundError):
        b.main(argv(tree, "x", "scratch"))


def test_missing_input_fails_and_writes_nothing(tree):
    (tree / "first_pick/headline.csv").unlink()
    with pytest.raises(FileNotFoundError, match="headline.csv"):
        b.main(argv(tree))
    assert not (tree / "out").exists()


def test_refuses_another_checkpoint(tree):
    (tree / "knockout").rename(tree / "old")
    write_knockout(tree / "knockout", checkpoint="d" * 64)
    with pytest.raises(ValueError, match="another checkpoint"):
        b.main(argv(tree))


def test_refuses_a_knockout_whose_baseline_differs_from_metrics(tree):
    results = pd.read_csv(tree / "knockout/results.csv")
    results.loc[results.condition == "A_true", "top1"] += 0.01
    results.to_csv(tree / "knockout/results.csv", index=False)
    summary = json.loads((tree / "knockout/summary.json").read_text())
    summary["outputs_sha256"]["results.csv"] = sha_bytes(tree / "knockout/results.csv")
    (tree / "knockout/summary.json").write_text(json.dumps(summary))
    with pytest.raises(ValueError, match="condition A differs"):
        b.main(argv(tree))


def test_refuses_an_edited_by_week_table(tree):
    with (tree / "by_week/top1_by_week.csv").open("a") as stream:
        stream.write("TRK,out,1,False,0.5\n")
    with pytest.raises(ValueError, match="recorded digest"):
        b.main(argv(tree))


def test_serving_pair_macros_only_when_scored(tree):
    b.main(argv(tree))
    assert "SkillServingTopOneMax" not in macros(tree / "out/numbers.tex")
    write_knockout(tree / "served", serving=True)
    b.main(argv(tree, "s", "served"))
    m = macros(tree / "s/numbers.tex")
    assert (m["SkillServingWinRate"], m["SkillServingGames"]) == ("0.66", "1,000")
    assert (m["SkillServingTopOneMax"], m["SkillServingTopOneMaxSet"]) == (
        "1.30",
        "HOB",
    )
    # The serving condition is not a row of the table.
    assert "Serving" not in (tree / "s/skill_table.tex").read_text()


def test_ablation_table_and_macros(tree):
    b.main(argv(tree))
    tex = (tree / "out/ablation_table.tex").read_text()
    # The full model of each seed gives levels, every other run a difference.
    assert (
        r"Full model & 17 & 1,637,999 & 50.50 & 60.44 & 57.20 & 56.05 & 1.179 & 56.05 & 56.05 \\"
        in tex
    )
    assert (
        r" & 18 & 1,637,999 & 49.80 & 59.74 & 57.10 & 55.55 & 1.189 & 55.55 & 55.55 \\"
        in tex
    )
    assert (
        r"No skill inputs & 17 & 1,637,999 & $-0.13$ & $-0.18$ & $-0.46$ & $-0.26$ "
        r"& $+0.005$ & $-0.26$ & $-0.26$ \\" in tex
    )
    # A second seed of a change is compared with the full model of seed 18.
    assert r" & 18 & 1,637,999 & $+0.10$ & $+0.00$ & $-0.10$ & $+0.00$" in tex
    rows = [line.split(" & ")[:2] for line in tex.splitlines() if " & 1," in line]
    assert [seed for _, seed in rows] == [str(v[2]) for v in b.ABLATION_ROWS.values()]
    assert tex.count(r"\midrule") == 2
    m = macros(tree / "out/numbers.tex")
    assert (m["AblBroTopOne"], m["AblMeanTopOne"]) == ("50.50", "56.05")
    # The rerun against the August numbers: -0.33, +0.07 and +0.53 points.
    assert (m["AblVOneGapMax"], m["AblVOneGapMean"]) == ("0.53", "0.09")
    # Three seeds of the full model: spreads of 0.80, 0.70 and 0.30 points.
    assert (m["AblSeedSpreadSetMin"], m["AblSeedSpreadSetMax"]) == ("0.30", "0.80")
    assert m["AblSeedSpreadMean"] == "0.50"
    assert (m["AblSeedTwoSteps"], m["AblSeedTwoBestStep"]) == ("22,000", "16,000")
    assert (m["AblNoSkillTopOneDropMin"], m["AblNoSkillTopOneDropMax"]) == (
        "0.13",
        "0.46",
    )
    assert m["AblNoSkillTopOne"] == "$-$0.26"
    assert (m["AblTagEmbedSeedMean"], m["AblNoSkillSeedMean"]) == ("$-$0.40", "$-$0.13")
    assert (m["AblTagEmbedDim"], m["AblTagEmbedColumns"]) == ("32", "294")
    assert (m["AblTagEmbedParamsSaved"], m["AblTagEmbedParamsSavedPct"]) == (
        "125,260",
        "7.6",
    )
    assert (m["AblPairedSEMax"], m["AblRuns"]) == ("0.02", "11")
    # First picks: the fixture repeats each set's agreement in every slice.
    assert (m["AblSeedSpreadFirstPickSetMin"], m["AblSeedSpreadFirstPickSetMax"]) == (
        "0.30",
        "0.80",
    )
    # A changed model's own level is its full model's level plus the change.
    assert (m["AblNoSkillLevel"], m["AblNoSkillTwoLevel"]) == ("55.79", "55.55")
    assert (
        m["AblNoSkillSteps"],
        m["AblNoSkillBestStep"],
        m["AblNoSkillFirstPickDrop"],
    ) == (
        "36,000",
        "30,000",
        "0.26",
    )
    # Two seeds of a change: -0.61 and -0.20 points, and -0.26 and 0.00.
    assert (m["AblTagEmbedSeedGap"], m["AblNoSkillSeedGap"]) == ("0.41", "0.26")


def test_ablations_stop_on_unfinished_runs_unless_partial(tree):
    (tree / "ablations/arms/no_pool.json").unlink()
    (tree / "ablations/arms/baseline_seed19.json").unlink()
    with pytest.raises(ValueError, match="not finished: baseline_seed19, no_pool"):
        b.main(argv(tree))
    b.main(argv(tree, "out", "knockout", "--partial-ablations"))
    tex = (tree / "out/ablation_table.tex").read_text()
    assert r"No pool path & 17 & \multicolumn{8}{c}{still training}" in tex
    assert r" & 19 & \multicolumn{8}{c}{still training}" in tex
    m = macros(tree / "out/numbers.tex")
    assert m["AblNoPoolTopOne"] == "??" and m["AblNoSkillTopOne"] == "$-$0.26"
    assert m["AblSeedSpreadMean"] == "??" and m["AblSeedThreeTopOne"] == "??"
    assert m["AblNoPoolLevel"] == "??" and m["AblSeedSpreadFirstPickSetMax"] == "??"
    sources = json.loads((tree / "out/sources.json").read_text())
    assert sources["ablations"]["still_training"] == ["baseline_seed19", "no_pool"]
    # With the full model alone, paired.csv is empty and the table still builds.
    write_ablations(tree / "only", runs=("baseline",))
    b.main(argv(tree, "o", "knockout", "--partial-ablations", ablations="only"))
    m = macros(tree / "o/numbers.tex")
    assert m["AblPairedSEMax"] == m["AblTagEmbedDim"] == m["AblTagEmbedColumns"] == "??"
    (tree / "only/arms/baseline.json").unlink()
    with pytest.raises(ValueError, match="no finished full model"):
        b.main(argv(tree, "x", "knockout", "--partial-ablations", ablations="only"))


def rewrite_run(tree, name, change):
    path = tree / "ablations/arms" / f"{name}.json"
    record = json.loads(path.read_text())
    change(record)
    path.write_text(json.dumps(record))


@pytest.mark.parametrize(
    "name, change, message",
    [
        ("no_text", lambda r: r.update(smoke=True), "smoke run"),
        ("no_text", lambda r: r["arm"].update(seed=18), "has seed 18"),
        ("no_skill_seed18", lambda r: r["arm"].update(seed=17), "has seed 17"),
        ("no_text", lambda r: r["arm"].update(switches={}), "expects seed 17"),
        ("no_text", lambda r: r.update(plan_sha256="q" * 64), "unknown plan"),
        ("no_text", lambda r: r["arm"].update(name="no_pool"), "holds the run"),
        ("no_text", lambda r: r["run"].update(n_train_picks=1), "training picks"),
    ],
)
def test_ablations_refuse_inconsistent_runs(tree, name, change, message):
    rewrite_run(tree, name, change)
    with pytest.raises(ValueError, match=message):
        b.main(argv(tree))
    assert not (tree / "out").exists()


def test_ablations_refuse_a_difference_against_the_wrong_run(tree):
    paired = pd.read_csv(tree / "ablations/paired.csv")
    paired.loc[paired.arm == "tag_embed_32_seed18", "against"] = "baseline"
    paired.to_csv(tree / "ablations/paired.csv", index=False)
    with pytest.raises(ValueError, match="tag_embed_32_seed18 must be compared"):
        b.main(argv(tree))


def test_ablations_refuse_differences_on_other_picks(tree):
    paired = pd.read_csv(tree / "ablations/paired.csv")
    paired.loc[(paired.arm == "no_text") & (paired.set == "FDN"), "n_picks"] += 1
    paired.to_csv(tree / "ablations/paired.csv", index=False)
    with pytest.raises(ValueError, match="other FDN picks"):
        b.main(argv(tree))
