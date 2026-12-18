#!/usr/bin/env python
"""Build the tables and quoted numbers of Sections 5.4 and 6.4 of DraftFM v2.

PYTHONPATH=. .venv/bin/python scripts/build_draftfm_v2.py
PYTHONPATH=. .venv/bin/python scripts/build_draftfm_v2.py [--out DIR]
    [--knockout DIR] [--scratch-knockout] [--set-results CODE=DIR]...
    [--first-pick DIR] [--by-week DIR] [--by-week-set CODE]
    [--ablations DIR] [--partial-ablations]

Reads only aggregate result files under docs/results and writes, in --out
(default paper/data/v2):

  skill_table.tex, skill_table.csv      Section 5.4, Table tab:skill
  ablation_table.tex, .csv              Section 5.4, Table tab:ablations
  outcome_table.tex, outcome_table.csv  Section 6.4, Table tab:outcome
  numbers.tex                           one \\newcommand per number the prose quotes
  sources.json                          sha256 of every input and output

Inputs:
  --knockout     results.csv, first_choice_changes.csv and summary.json of
                 scripts/eval_skill_knockout.py. --scratch-knockout accepts the
                 earlier layout of the same test, which has no summary.json and
                 names the condition in a "comparison" column.
  --set-results  metrics.csv and summary.json of the frozen model on every
                 PremierDraft pick of one set released after the freeze.
  --first-pick   headline.csv and shared_p1p1.csv of the realized first-pick
                 comparison of the sealed Hobbit ranking with the set reviews.
  --by-week      summary.json and top1_by_week.csv of scripts/eval_by_week.py.
  --ablations    metrics.csv, paired.csv and arms/*.json of
                 scripts/run_ablations.py. Every arm must have finished, unless
                 --partial-ablations, which is for drafting while the queue runs.

Every input must exist and pass its checks, or the run stops and writes
nothing. The output depends only on the input bytes: no clock, no host name
and no absolute path is written.
"""

import argparse
import hashlib
import io
import json
import shutil
import tempfile
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "docs/results"
OUT = ROOT / "paper/data/v2"
KNOCKOUT = RESULTS / "skill_knockout_20261213"
FIRST_PICK = RESULTS / "hob_oos_20260920"
BY_WEEK = RESULTS / "by_week_20261213"
# The frozen model on every PremierDraft pick of the sets released after it.
SET_RESULTS = {
    "HOB": RESULTS / "hob_model_20260927",
    "FRA": RESULTS / "fra_model_20261212",
    "TRK": RESULTS / "trk_model_20261212",
}
BY_WEEK_SET = "FRA"
# Top-1 agreement (%) of the d=256 model on all picks of the three development
# sets, v1 (arXiv, August 2026) Table tab:width-top1. The training data behind
# these numbers are no longer on this machine, so they are carried as constants.
V1_DEVELOPMENT_TOP1 = {"BRO": 50.83, "FDN": 60.37, "MSH": 56.67}
V1_DEVELOPMENT_SOURCE = "paper/draftfm.tex v1, Table tab:width-top1, column d=256"

# Knockout conditions shown in Table tab:skill, with their row labels. The
# summary macros of the prose (ranges, z-scores, first-choice changes) are over
# these two conditions only.
SKILL_CONDITIONS = {"B_permuted": "Permuted", "C_constant": "Most common"}
# Shown as a row of the table when the run scored it: both inputs set to the
# id of a missing value.
MISSING_CONDITION = "D_missing"
MISSING_LABEL = "Missing"
TRUE_CONDITION = "A_true"
# The pair the app feeds. The feed encodes a win rate as round(50 x rate) and a
# games bucket as its position in GAMES_BUCKETS (scripts/eval_hob_model.py).
SERVING_CONDITION = "E_serving"
WIN_RATE_IDS_PER_UNIT = 50
GAMES_BUCKETS = (1, 5, 10, 50, 100, 500, 1000)
# Forecasts of the realized first-pick comparison, by headline.csv source.
DRAFTFM = "draftfm"
FITTED = "hob_fitted"
UNIFORM = "random"
# The set reviews compared in v1 Section 4 that grade every card of an opening
# pack. Limited Resources graded commons and uncommons only, so no opening pack
# is fully graded and it has no first-pick score.
REVIEWS = {
    "limited_level_ups": "Limited Level-Ups",
    "nicolai_bola": "NicolaiBolas",
    "nizzahon": "Nizzahon Magic",
    "cardgamebase": "Card Game Base",
    "draftsim_review": "Draftsim",
}
MACRO_SET = {"HOB": "Hob", "FRA": "Fra", "TRK": "Trk"}
MACRO_CONDITION = {"B_permuted": "Perm", "C_constant": "Const", "D_missing": "Miss"}
ROW_LABELS = {**SKILL_CONDITIONS, MISSING_CONDITION: MISSING_LABEL}
MACRO_REVIEW = {
    "limited_level_ups": "Llu",
    "nicolai_bola": "Nicolai",
    "nizzahon": "Nizzahon",
    "cardgamebase": "Cgb",
    "draftsim_review": "Draftsim",
}
# Section 5.4, retrained ablations (scripts/run_ablations.py): each run is
# trained on the 29 development sets with the August recipe and scored on every
# pick of BRO, FDN and MSH. Rows of Table tab:ablations, in order: name ->
# (row label, macro tag, seed, switches, compared with). The full model of
# each seed is a level row. Every other row is the difference from the full
# model of the same seed, on the same picks.
ABLATIONS = RESULTS / "ablations_20261213"
ABLATION_BASELINE = "baseline"
ABLATION_ROWS = {
    "baseline": ("Full model", "Base", 17, {}, None),
    "baseline_seed18": ("Full model", "SeedTwo", 18, {}, None),
    "baseline_seed19": ("Full model", "SeedThree", 19, {}, None),
    "no_text": ("No text embedding", "NoText", 17, {"no_text": True}, "baseline"),
    "tag_embed_32": (
        "Subtype and keyword embedding",
        "TagEmbed",
        17,
        {"tag_embed_dim": 32},
        "baseline",
    ),
    "tag_embed_32_seed18": (
        "Subtype and keyword embedding",
        "TagEmbedTwo",
        18,
        {"tag_embed_dim": 32},
        "baseline_seed18",
    ),
    "no_pool": ("No pool path", "NoPool", 17, {"no_pool": True}, "baseline"),
    "no_interaction": (
        "No elementwise product",
        "NoProduct",
        17,
        {"no_interaction": True},
        "baseline",
    ),
    "no_skill": ("No skill inputs", "NoSkill", 17, {"no_skill": True}, "baseline"),
    "no_skill_seed18": (
        "No skill inputs",
        "NoSkillTwo",
        18,
        {"no_skill": True},
        "baseline_seed18",
    ),
    "no_context": (
        "No context path",
        "NoContext",
        17,
        {"no_context": True},
        "baseline",
    ),
}
# The plans the runs came from: the eight runs of December 13 and the same
# plan with three more seeds appended on December 14.
ABLATION_PLANS = {
    "ablation_plan_20261213.json": "3ef21429ec6a775e13458d10f19e209c6d31081a465e75335b2c926e2ec73a2e",
    "ablation_plan_20261214_seeds.json": "851d09bc5cd9a344d2058bc9fa9bce74ceaafb2548ce3eb31fcc4463c0062789",
}
ABLATION_SETS = ("BRO", "FDN", "MSH")
ABLATION_MEAN = "MEAN"
# Table columns: (column, metrics slice, set, value). Agreement columns hold
# top-1, the log loss column mean log loss, all on every pick.
ABLATION_COLUMNS = (
    *((code.lower(), "all", code, "top1") for code in ABLATION_SETS),
    ("mean", "all", ABLATION_MEAN, "top1"),
    ("log_loss", "all", ABLATION_MEAN, "log_loss"),
    ("experienced", "expert", ABLATION_MEAN, "top1"),
    ("first_pick", "first_pick", ABLATION_MEAN, "top1"),
    # Not in the table: first-pick agreement on each set, for its seed spread.
    *(
        (f"{code.lower()}_first_pick", "first_pick", code, "top1")
        for code in ABLATION_SETS
    ),
)
# Changes trained with two seeds: macro tag -> the tags of its two rows.
ABLATION_TWO_SEEDS = {
    "TagEmbed": ("TagEmbed", "TagEmbedTwo"),
    "NoSkill": ("NoSkill", "NoSkillTwo"),
}
MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
ORDINALS = "first second third fourth fifth sixth seventh eighth ninth tenth".split()


def sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def rel(path):
    """Repo-relative path, or folder and file name: never absolute."""
    path = Path(path).resolve()
    if path.is_relative_to(ROOT):
        return path.relative_to(ROOT).as_posix()
    return f"{path.parent.name}/{path.name}"


class Inputs:
    """Reads input files and records the sha256 of each one it reads."""

    def __init__(self):
        self.digests = {}

    def path(self, path):
        path = Path(path)
        if not path.is_file():
            raise FileNotFoundError(f"missing input {rel(path)}")
        name, digest = rel(path), sha(path)
        if self.digests.setdefault(name, digest) != digest:
            raise ValueError(f"two different inputs are both named {name}")
        return path

    def csv(self, path):
        return pd.read_csv(self.path(path))

    def json(self, path):
        return json.loads(self.path(path).read_text())


def pct(x, dp=1):
    return f"{100 * x:.{dp}f}"


def signed(x, dp):
    """A signed number in math mode, so that the minus sign is typeset."""
    return f"${x:+.{dp}f}$"


def signed_text(x, dp):
    """A number for prose: no plus sign, and a typeset minus when negative."""
    return f"{x:.{dp}f}".replace("-", "$-$")


def latex_number(n):
    return f"{n:,}"


def day_month(text):
    year, month, day = (int(x) for x in str(text)[:10].split("-"))
    return year, MONTHS[month - 1], day


def date_span(first, last):
    """'Aug 11--29' or 'Sep 29--Nov 1' for dates of one year."""
    y0, m0, d0 = day_month(first)
    y1, m1, d1 = day_month(last)
    if y0 != y1:
        raise ValueError(f"dates of play span two years: {first} to {last}")
    return f"{m0} {d0}--{d1}" if m0 == m1 else f"{m0} {d0}--{m1} {d1}"


def one(frame, what, **keys):
    """The single row of `frame` matching every key, or a loud failure."""
    mask = pd.Series(True, index=frame.index)
    for column, value in keys.items():
        mask &= frame[column] == value
    rows = frame[mask]
    if len(rows) != 1:
        raise ValueError(f"{what}: expected one row for {keys}, found {len(rows)}")
    return rows.iloc[0]


def check_digests(inputs, folder, recorded, names):
    """Each listed output must carry the digest its producer recorded."""
    for name in names:
        if name not in recorded:
            raise ValueError(f"{rel(folder)}/summary.json records no digest of {name}")
        if sha(inputs.path(folder / name)) != recorded[name]:
            raise ValueError(f"{rel(folder / name)} differs from its recorded digest")


# Section 6.4: the frozen model on the sets released after it.


def load_set_results(inputs, set_results):
    """One record per set from metrics.csv and summary.json, in order of play."""
    records, checkpoint = [], None
    for code, folder in set_results.items():
        summary = inputs.json(folder / "summary.json")
        metrics = inputs.csv(folder / "metrics.csv")
        if summary.get("set") != code or summary.get("format") != "PremierDraft":
            raise ValueError(f"{rel(folder)} is not the PremierDraft result of {code}")
        if summary.get("smoke_limit"):
            raise ValueError(f"{rel(folder)} is a smoke run")
        if summary["scored_rows"] != summary["input_rows"]:
            raise ValueError(f"{rel(folder)}: not every pick was scored")
        if checkpoint not in (None, summary["checkpoint_sha256"]):
            raise ValueError(f"{code} was scored with another checkpoint")
        checkpoint = summary["checkpoint_sha256"]
        cell = {
            (s, p): one(metrics, rel(folder / "metrics.csv"), slice=s, picks=p)
            for s in ("all", "expert")
            for p in ("all_picks", "non_forced")
        }
        everything = cell["all", "all_picks"]
        if (metrics["set"] != code).any():
            raise ValueError(f"{rel(folder / 'metrics.csv')} holds another set")
        if int(everything["n_picks"]) != summary["scored_rows"]:
            raise ValueError(f"{rel(folder)}: metrics.csv and summary.json disagree")
        if int(everything["n_drafts"]) != summary["drafts"]:
            raise ValueError(f"{rel(folder)}: draft counts disagree")
        records.append(
            {
                "set": code,
                "first_date": str(summary["date_min"])[:10],
                "last_date": str(summary["date_max"])[:10],
                "drafts": int(everything["n_drafts"]),
                "picks": int(everything["n_picks"]),
                "top1": float(everything["top1"]),
                "uniform_top1": float(everything["random_top1"]),
                "non_forced_picks": int(cell["all", "non_forced"]["n_picks"]),
                "non_forced_top1": float(cell["all", "non_forced"]["top1"]),
                "experienced_picks": int(cell["expert", "all_picks"]["n_picks"]),
                "experienced_top1": float(cell["expert", "all_picks"]["top1"]),
            }
        )
    records.sort(key=lambda r: r["first_date"])
    return pd.DataFrame(records), checkpoint


def outcome_table(frame):
    lines = [
        r"\begin{tabular}{llrrrrrr}",
        r"\toprule",
        r"& & & & \multicolumn{4}{c}{Agreement (\%)} \\",
        r"\cmidrule(lr){5-8}",
        r"Set & Dates of play & Drafts & Picks & All picks & Uniform "
        r"& Non-forced & Experienced \\",
        r"\midrule",
    ]
    for r in frame.itertuples():
        cells = [
            r.set,
            date_span(r.first_date, r.last_date),
            latex_number(r.drafts),
            latex_number(r.picks),
            pct(r.top1, 2),
            pct(r.uniform_top1, 2),
            pct(r.non_forced_top1, 2),
            pct(r.experienced_top1, 2),
        ]
        lines.append(" & ".join(cells) + r" \\")
    lines += [r"\bottomrule", r"\end{tabular}"]
    return "\n".join(lines) + "\n"


def outcome_macros(frame):
    m = {}
    for r in frame.itertuples():
        s = MACRO_SET.get(r.set, r.set.title())
        m[f"Out{s}TopOne"] = pct(r.top1)
        m[f"Out{s}Uniform"] = pct(r.uniform_top1)
        m[f"Out{s}NonForced"] = pct(r.non_forced_top1)
        m[f"Out{s}Experienced"] = pct(r.experienced_top1)
        m[f"Out{s}Picks"] = latex_number(r.picks)
    m["OutTopOneMin"] = pct(frame.top1.min())
    m["OutTopOneMax"] = pct(frame.top1.max())
    m["OutUniformMin"] = pct(frame.uniform_top1.min())
    m["OutUniformMax"] = pct(frame.uniform_top1.max())
    m["OutPicksTotal"] = latex_number(int(frame.picks.sum()))
    gap = 100 * (frame.top1 - frame.experienced_top1)
    m["OutExpGapMin"] = f"{gap.min():.1f}"
    m["OutExpGapMax"] = f"{gap.max():.1f}"
    dev = V1_DEVELOPMENT_TOP1.values()
    m["DevTopOneMin"] = f"{min(dev):.1f}"
    m["DevTopOneMax"] = f"{max(dev):.1f}"
    return m


# Section 6.4: the realized first-pick comparison of the sealed Hobbit ranking.


def load_first_pick(inputs, folder):
    headline = inputs.csv(folder / "headline.csv")
    shared = inputs.csv(folder / "shared_p1p1.csv")
    summary = inputs.json(folder / "forecast_summary.json")
    rows = {r.source: r for r in headline.itertuples()}
    needed = [DRAFTFM, FITTED, UNIFORM, *REVIEWS]
    missing = [s for s in needed if s not in rows]
    if missing or len(rows) != len(headline):
        raise ValueError(f"headline.csv lacks or repeats sources: {missing}")
    counts = summary["shared_eligible_drafts"]
    for population, column in (("expert", "expert"), ("all", "all_players")):
        for source in REVIEWS:
            row = one(shared, "shared_p1p1.csv", population=population, source=source)
            # Every forecast in headline.csv is scored on the same shared packs.
            if int(row.eligible_drafts) != counts[population]:
                raise ValueError(
                    f"shared_p1p1.csv: {source} is not on the shared packs"
                )
            if abs(row.draftfm_accuracy - getattr(rows[DRAFTFM], column)) > 1e-12:
                raise ValueError("shared_p1p1.csv and headline.csv disagree on DraftFM")
            if abs(row.creator_accuracy - getattr(rows[source], column)) > 1e-12:
                raise ValueError(f"shared_p1p1.csv and headline.csv disagree: {source}")
    return headline, shared, counts


def first_pick_macros(headline, shared, counts):
    rows = {r.source: r for r in headline.itertuples()}
    m = {
        "FpDrafts": latex_number(counts["all"]),
        "FpExpDrafts": latex_number(counts["expert"]),
    }
    for source, name in (
        (DRAFTFM, "Draftfm"),
        (FITTED, "Fitted"),
        (UNIFORM, "Uniform"),
        *((s, MACRO_REVIEW[s]) for s in REVIEWS),
    ):
        m[f"FpExp{name}"] = pct(rows[source].expert)
        m[f"FpAll{name}"] = pct(rows[source].all_players)
    # Rank of the sealed ranking among itself and the reviews, best first.
    for population, column in (("Exp", "expert"), ("All", "all_players")):
        scores = sorted(
            ((getattr(rows[s], column), s) for s in [DRAFTFM, *REVIEWS]), reverse=True
        )
        place = [s for _, s in scores].index(DRAFTFM)
        m[f"Fp{population}DraftfmPlace"] = ORDINALS[place]
    llu = one(
        shared, "shared_p1p1.csv", population="expert", source="limited_level_ups"
    )
    m["FpExpLluLead"] = f"{-100 * llu.delta:.1f}"
    m["FpExpLluLeadLo"] = f"{-100 * llu.delta_ci_high:.1f}"
    m["FpExpLluLeadHi"] = f"{-100 * llu.delta_ci_low:.1f}"
    # DraftFM minus each review on the shared packs, with its 95% interval.
    for population, tag in (("expert", "Exp"), ("all", "All")):
        for source in REVIEWS:
            row = one(shared, "shared_p1p1.csv", population=population, source=source)
            name = f"Fp{tag}{MACRO_REVIEW[source]}Delta"
            m[name] = signed_text(100 * row.delta, 1)
            m[f"{name}Lo"] = signed_text(100 * row.delta_ci_low, 1)
            m[f"{name}Hi"] = signed_text(100 * row.delta_ci_high, 1)
    return m


def first_pick_order(headline, column):
    """The reviews and the sealed ranking, best first, for the notes and tests."""
    rows = headline[headline.source.isin([DRAFTFM, *REVIEWS])]
    return rows.sort_values(column, ascending=False).source.tolist()


# Section 6.4: agreement by week since release.


def load_by_week(inputs, folder, code, checkpoint):
    summary = inputs.json(folder / "summary.json")
    check_digests(inputs, folder, summary["outputs_sha256"], ["top1_by_week.csv"])
    if summary["checkpoint_sha256"] != checkpoint:
        raise ValueError("the by-week tables were scored with another checkpoint")
    entries = [e for e in summary["sets"] if e["set"] == code]
    if len(entries) != 1 or entries[0]["sample"] != "out":
        raise ValueError(f"by-week summary.json has no single out-of-sample {code}")
    full = sorted(entries[0]["full_weeks"])
    if len(full) < 2:
        raise ValueError(f"{code} has fewer than two full weeks")
    weeks = inputs.csv(folder / "top1_by_week.csv")
    weeks = weeks[weeks.set == code]
    flagged = sorted(weeks[~weeks.partial.astype(bool)].week.astype(int).tolist())
    if flagged != full:
        raise ValueError(f"{code}: full weeks of summary.json and the table differ")
    first = one(weeks, "top1_by_week.csv", week=full[0])
    last = one(weeks, "top1_by_week.csv", week=full[-1])
    return {
        "set": code,
        "first_full_week": full[0],
        "first_full_top1": float(first.top1),
        "last_full_week": full[-1],
        "last_full_top1": float(last.top1),
        "partial_weeks": sorted(
            weeks[weeks.partial.astype(bool)].week.astype(int).tolist()
        ),
    }


def by_week_macros(week):
    return {
        "WeekSet": week["set"],
        "WeekFirstFull": ORDINALS[week["first_full_week"] - 1],
        "WeekFirstFullTopOne": pct(week["first_full_top1"]),
        "WeekLastFull": ORDINALS[week["last_full_week"] - 1],
        "WeekLastFullTopOne": pct(week["last_full_top1"]),
    }


# Section 5.4: the skill-input knockout.


def load_knockout(inputs, folder, scratch, checkpoint):
    results = inputs.csv(folder / "results.csv")
    changes = inputs.csv(folder / "first_choice_changes.csv")
    if scratch:
        # The earlier layout: "A_true vs B_permuted" in a comparison column.
        if "comparison" not in changes.columns:
            raise ValueError(
                "--scratch-knockout given, but the layout is the current one"
            )
        changes = changes.assign(
            condition=changes.comparison.str.split(" vs ").str[-1]
        ).drop(columns="comparison")
    else:
        summary = inputs.json(folder / "summary.json")
        if summary.get("experiment") != "skill_knockout":
            raise ValueError(f"{rel(folder)} is not a skill_knockout result")
        if summary["checkpoint_sha256"] != checkpoint:
            raise ValueError("the knockout scored another checkpoint")
        check_digests(
            inputs,
            folder,
            summary["outputs_sha256"],
            ["results.csv", "first_choice_changes.csv"],
        )
    serving = None if scratch else summary.get("serving_pair")
    return results, changes, serving


def skill_records(results, changes, outcome):
    """One row per set and condition of Table tab:skill, unrounded."""
    sets = [s for s in outcome.set if s in set(results.set)]
    sets += sorted(set(results.set) - set(sets))
    records = []
    for code in sets:
        base = one(
            results, "results.csv", set=code, population="all", condition=TRUE_CONDITION
        )
        known = outcome[outcome.set == code]
        # Condition A must reproduce the published evaluation of the set.
        if len(known) and abs(base.top1 - known.top1.iloc[0]) > 1e-9:
            raise ValueError(f"{code}: condition A differs from metrics.csv")
        conditions = list(SKILL_CONDITIONS)
        scored = (results.set == code) & (results.condition == MISSING_CONDITION)
        if scored.any():
            conditions.append(MISSING_CONDITION)
        for condition in conditions:
            row = {"set": code, "condition": condition}
            for population, tag in (("all", ""), ("experienced", "experienced_")):
                r = one(
                    results,
                    "results.csv",
                    set=code,
                    population=population,
                    condition=condition,
                )
                a = one(
                    results,
                    "results.csv",
                    set=code,
                    population=population,
                    condition=TRUE_CONDITION,
                )
                if r.n_picks != a.n_picks:
                    raise ValueError(f"{code} {condition}: populations differ from A")
                row[f"{tag}picks"] = int(r.n_picks)
                row[f"{tag}top1_true"] = float(a.top1)
                row[f"{tag}d_top1"] = float(r.d_top1)
                row[f"{tag}d_top1_se"] = float(r.d_top1_se)
                row[f"{tag}d_log_loss"] = float(r.d_log_loss)
                row[f"{tag}d_log_loss_se"] = float(r.d_log_loss_se)
            for population, tag in (("all", ""), ("p1p1", "p1p1_")):
                c = one(
                    changes,
                    "first_choice_changes.csv",
                    set=code,
                    population=population,
                    condition=condition,
                )
                row[f"{tag}first_choice_changed"] = float(c.first_choice_changed)
                row[f"{tag}first_choice_changed_se"] = float(c.first_choice_changed_se)
                row[f"{tag}share_inputs_changed"] = float(c.share_inputs_changed)
            records.append(row)
    if not records:
        raise ValueError("the knockout results hold no set")
    return pd.DataFrame(records)


def diff_cell(d, se, scale, dp):
    return f"{signed(scale * d, dp)} ({scale * se:.{dp}f})"


def skill_table(frame):
    lines = [
        r"\begin{tabular}{llrrrrr}",
        r"\toprule",
        r"& & \multicolumn{3}{c}{All picks} & \multicolumn{2}{c}{Experienced} \\",
        r"\cmidrule(lr){3-5}\cmidrule(lr){6-7}",
        r"Set & Inputs & Agreement (pp) & Log loss & First choice (\%) "
        r"& Agreement (pp) & Log loss \\",
        r"\midrule",
    ]
    previous = None
    for r in frame.itertuples():
        if previous is not None and r.set != previous:
            lines.append(r"\addlinespace")
        cells = [
            r.set if r.set != previous else "",
            ROW_LABELS[r.condition],
            diff_cell(r.d_top1, r.d_top1_se, 100, 2),
            diff_cell(r.d_log_loss, r.d_log_loss_se, 1, 4),
            f"{100 * r.first_choice_changed:.1f}",
            diff_cell(r.experienced_d_top1, r.experienced_d_top1_se, 100, 2),
            diff_cell(r.experienced_d_log_loss, r.experienced_d_log_loss_se, 1, 4),
        ]
        lines.append(" & ".join(cells) + r" \\")
        previous = r.set
    lines += [r"\bottomrule", r"\end{tabular}"]
    return "\n".join(lines) + "\n"


def skill_macros(table):
    m = {}
    # The ranges the prose quotes are over the permuted and most-common
    # conditions. The missing condition has its own macros below.
    frame = table[table.condition.isin(list(SKILL_CONDITIONS))]
    d = 100 * frame.d_top1.abs()
    m["SkillSets"] = ", ".join(frame.set.drop_duplicates())
    m["SkillTopOneDiffMin"] = f"{d.min():.2f}"
    m["SkillTopOneDiffMax"] = f"{d.max():.2f}"
    for condition, tag in MACRO_CONDITION.items():
        rows = table[table.condition == condition]
        if rows.empty:
            continue
        drop = -100 * rows.d_top1
        m[f"Skill{tag}TopOneDropMin"] = f"{drop.min():.2f}"
        m[f"Skill{tag}TopOneDropMax"] = f"{drop.max():.2f}"
    z = frame.d_top1.abs() / frame.d_top1_se
    m["SkillTopOneZMin"] = f"{z.min():.0f}"
    m["SkillTopOneZMax"] = f"{z.max():.0f}"
    m["SkillTopOneSEMax"] = f"{100 * frame.d_top1_se.max():.3f}"
    m["SkillLogLossDiffMin"] = f"{frame.d_log_loss.min():.3f}"
    m["SkillLogLossDiffMax"] = f"{frame.d_log_loss.max():.3f}"
    m["SkillAllWorse"] = (
        "yes" if ((frame.d_top1 < 0) & (frame.d_log_loss > 0)).all() else "no"
    )
    m["SkillFirstChangeMin"] = f"{100 * frame.first_choice_changed.min():.1f}"
    m["SkillFirstChangeMax"] = f"{100 * frame.first_choice_changed.max():.1f}"
    m["SkillFirstChangePOneMin"] = f"{100 * frame.p1p1_first_choice_changed.min():.1f}"
    m["SkillFirstChangePOneMax"] = f"{100 * frame.p1p1_first_choice_changed.max():.1f}"
    perm = frame[frame.condition == "B_permuted"]
    m["SkillPermInputsChangedMin"] = f"{100 * perm.share_inputs_changed.min():.1f}"
    m["SkillPermInputsChangedMax"] = f"{100 * perm.share_inputs_changed.max():.1f}"
    for r in table.itertuples():
        s = MACRO_SET.get(r.set, r.set.title())
        c = MACRO_CONDITION[r.condition]
        m[f"Skill{s}{c}TopOneDrop"] = f"{-100 * r.d_top1:.2f}"
        m[f"Skill{s}{c}TopOne"] = f"{100 * r.d_top1:+.2f}".replace("-", "$-$")
        m[f"Skill{s}{c}TopOneSE"] = f"{100 * r.d_top1_se:.2f}"
        m[f"Skill{s}{c}ExpTopOne"] = f"{100 * r.experienced_d_top1:+.2f}".replace(
            "-", "$-$"
        )
        m[f"Skill{s}{c}ExpTopOneSE"] = f"{100 * r.experienced_d_top1_se:.2f}"
        m[f"Skill{s}{c}ExpLogLoss"] = f"{r.experienced_d_log_loss:+.4f}".replace(
            "-", "$-$"
        )
    exp = 100 * frame.experienced_d_top1
    m["SkillExpTopOneMin"] = f"{exp.min():+.2f}".replace("-", "$-$")
    m["SkillExpTopOneMax"] = f"{exp.max():+.2f}".replace("-", "$-$")
    for code, rows in frame.groupby("set", sort=False):
        s = MACRO_SET.get(code, code.title())
        m[f"Skill{s}ExpTopOneTrue"] = pct(rows.experienced_top1_true.iloc[0])
        m[f"Skill{s}TopOneTrue"] = pct(rows.top1_true.iloc[0])
    return m


def serving_macros(results, serving):
    """The app's serving pair and its cost on all picks, when the run scored it."""
    rows = results[
        (results.condition == SERVING_CONDITION) & (results.population == "all")
    ]
    if serving is None or rows.empty:
        return {}
    worst = rows.loc[rows.d_top1.idxmin()]
    m = {
        "SkillServingWinRate": f"{serving['wr_id'] / WIN_RATE_IDS_PER_UNIT:.2f}",
        "SkillServingGames": latex_number(GAMES_BUCKETS[serving["games_id"]]),
        "SkillServingTopOneMax": f"{-100 * worst.d_top1:.2f}",
        "SkillServingTopOneMaxSet": worst.set,
        "SkillServingLogLossMin": f"{rows.d_log_loss.min():.3f}",
        "SkillServingLogLossMax": f"{rows.d_log_loss.max():.3f}",
    }
    for r in rows.itertuples():
        s = MACRO_SET.get(r.set, r.set.title())
        m[f"Skill{s}ServingTopOneDrop"] = f"{-100 * r.d_top1:.2f}"
    return m


# Section 5.4: retrained ablations.

LEVEL_KEYS = ("TopOne", "Steps", "BestStep")
DIFFERENCE_KEYS = (
    "Level",
    "Steps",
    "BestStep",
    "TopOne",
    "TopOneDrop",
    "TopOneDropMin",
    "TopOneDropMax",
    "TopOneAbsMax",
    "LogLoss",
    "Exp",
    "FirstPick",
    "FirstPickDrop",
    "Params",
    "ParamsSaved",
    "ParamsSavedPct",
)


def load_ablations(inputs, folder, partial=False):
    """The finished runs' records, and the metrics and paired differences.

    The full model of seed 17 must have finished. Every other row must have
    finished too, unless `partial`, which marks the runs still training. Each
    run must come from one of ABLATION_PLANS with the seed and switches of its
    row, all runs must share one feature manifest, one training set and one
    step limit, and none may be a smoke run. Each difference must be against
    the run that its row names.
    """
    metrics = inputs.csv(folder / "metrics.csv")
    # The queue writes an empty paired.csv until the first comparison exists.
    paired_path = inputs.path(folder / "paired.csv")
    paired = pd.read_csv(paired_path) if paired_path.read_text().strip() else None
    runs, missing = {}, []
    for name, (_, _, seed, switches, _) in ABLATION_ROWS.items():
        path = folder / "arms" / f"{name}.json"
        if not path.is_file():
            missing.append(name)
            continue
        record = inputs.json(path)
        arm = record["arm"]
        if arm["name"] != name:
            raise ValueError(f"{rel(path)} holds the run {arm['name']}")
        if record["smoke"] or record["max_steps"] or record["eval_limit"]:
            raise ValueError(f"{rel(path)} is a smoke run")
        if ABLATION_PLANS.get(record["plan"]) != record["plan_sha256"]:
            raise ValueError(f"{rel(path)} comes from an unknown plan")
        if arm["seed"] != seed or arm["switches"] != switches:
            raise ValueError(
                f"{name} has seed {arm['seed']} and switches {arm['switches']}, "
                f"its row expects seed {seed} and {switches}"
            )
        runs[name] = record
    if ABLATION_BASELINE in missing:
        raise ValueError(f"{rel(folder)} has no finished full model")
    if missing and not partial:
        raise ValueError(f"ablation runs not finished: {', '.join(missing)}")
    for what, key in (
        ("feature manifest", lambda r: r["run"]["featurizer_manifest_sha"]),
        ("training picks", lambda r: r["run"]["n_train_picks"]),
        ("planned steps", lambda r: r["run"]["planned_steps"]),
    ):
        if len({key(r) for r in runs.values()}) != 1:
            raise ValueError(f"the ablation runs differ in their {what}")
    for name in runs:
        against = ABLATION_ROWS[name][4]
        if against is None:
            continue
        rows = None if paired is None else paired[paired.arm == name]
        if against not in runs or rows is None or set(rows.against) != {against}:
            raise ValueError(f"{name} must be compared with a finished {against}")
    return metrics, paired, runs, missing


def ablation_records(metrics, paired, runs):
    """One row per run: levels for the full models, differences for the rest."""
    base_rows = metrics[metrics.arm == ABLATION_BASELINE]
    rows = []
    for name, (label, tag, seed, _, against) in ABLATION_ROWS.items():
        row = {
            "arm": name,
            "label": label,
            "tag": tag,
            "seed": seed,
            "kind": "level" if against is None else "difference",
            "against": against or "",
            "finished": name in runs,
        }
        if name not in runs:
            rows.append(row)
            continue
        run = runs[name]["run"]
        row.update(
            params=run["n_params"],
            steps_run=run["steps_run"],
            best_step=run["best_step"],
        )
        for column, slice_, code, value in ABLATION_COLUMNS:
            keys = {"set": code, "slice": slice_, "picks": "all_picks"}
            base = one(base_rows, "ablation metrics", **keys)
            if against is None:
                cell = one(metrics[metrics.arm == name], f"metrics of {name}", **keys)
                row[column], row[f"{column}_se"] = cell[value], cell[f"{value}_se"]
            else:
                cell = one(paired[paired.arm == name], f"paired {name}", **keys)
                row[column] = cell[f"{value}_diff"]
                row[f"{column}_se"] = cell[f"{value}_diff_se"]
            if cell.n_picks != base.n_picks:
                raise ValueError(f"{name} is scored on other {code} picks")
        rows.append(row)
    return pd.DataFrame(rows)


def ablation_table(frame):
    lines = [
        r"\begin{tabular}{lrrrrrrrrr}",
        r"\toprule",
        r"& & & \multicolumn{4}{c}{Agreement, all picks} & & & \\",
        r"\cmidrule(lr){4-7}",
        r"Model & Seed & Parameters & BRO & FDN & MSH & Mean & Log loss "
        r"& Experienced & First pick \\",
        r"\midrule",
    ]
    previous_label = previous_kind = None
    for r in frame.itertuples():
        if previous_kind == "level" and r.kind == "difference":
            lines.append(r"\midrule")
        label = "" if r.label == previous_label else r.label
        previous_label, previous_kind = r.label, r.kind
        if not r.finished:
            lines.append(
                rf"{label} & {r.seed} & \multicolumn{{8}}{{c}}{{still training}} \\"
            )
            continue
        values = [r.bro, r.fdn, r.msh, r.mean, None, r.experienced, r.first_pick]
        if r.kind == "level":
            cells = [
                f"{100 * v:.2f}" if v is not None else f"{r.log_loss:.3f}"
                for v in values
            ]
        else:
            cells = [
                signed(100 * v, 2) if v is not None else signed(r.log_loss, 3)
                for v in values
            ]
        row = [label, str(r.seed), latex_number(int(r.params)), *cells]
        lines.append(" & ".join(row) + r" \\")
    lines += [r"\bottomrule", r"\end{tabular}"]
    return "\n".join(lines) + "\n"


def ablation_macros(frame, runs):
    """Numbers the prose quotes. Runs still training give '??' in partial builds."""
    m = {}
    base = frame[frame.arm == ABLATION_BASELINE].iloc[0]
    columns = [code.lower() for code in ABLATION_SETS]
    gaps = []
    for code, column in zip(ABLATION_SETS, columns):
        m[f"Abl{code.title()}TopOne"] = f"{100 * base[column]:.2f}"
        gaps.append(100 * base[column] - V1_DEVELOPMENT_TOP1[code])
    m["AblMeanTopOne"] = f"{100 * base['mean']:.2f}"
    m["AblVOneGapMax"] = f"{max(abs(g) for g in gaps):.2f}"
    m["AblVOneGapMean"] = signed_text(sum(gaps) / len(gaps), 2)
    m["AblParams"] = latex_number(int(base.params))
    done = frame[frame.finished]
    m["AblRuns"] = str(len(done))
    m["AblStepsMin"] = latex_number(int(done.steps_run.min()))
    m["AblStepsMax"] = latex_number(int(done.steps_run.max()))
    m["AblPlannedSteps"] = latex_number(runs[ABLATION_BASELINE]["run"]["planned_steps"])
    m["AblTrainPicks"] = f"{runs[ABLATION_BASELINE]['run']['n_train_picks'] / 1e6:.1f}"
    m["AblBaseSteps"] = latex_number(int(base.steps_run))
    m["AblBaseBestStep"] = latex_number(int(base.best_step))
    differences = done[done.kind == "difference"]
    if not differences.empty:
        se = differences[[f"{c}_se" for c in columns]].max().max()
        m["AblPairedSEMax"] = f"{100 * se:.2f}"
    else:
        m["AblPairedSEMax"] = "??"
    # The full model across seeds: the spread of its agreement.
    levels = frame[frame.kind == "level"]
    spread_keys = ("Mean", "SetMin", "SetMax", "FirstPickSetMin", "FirstPickSetMax")
    if levels.finished.all():
        spread = {
            c: 100 * (levels[c].max() - levels[c].min())
            for c in [*columns, "mean", *(f"{c}_first_pick" for c in columns)]
        }
        first = [spread[f"{c}_first_pick"] for c in columns]
        m["AblSeedSpreadMean"] = f"{spread['mean']:.2f}"
        m["AblSeedSpreadSetMin"] = f"{min(spread[c] for c in columns):.2f}"
        m["AblSeedSpreadSetMax"] = f"{max(spread[c] for c in columns):.2f}"
        m["AblSeedSpreadFirstPickSetMin"] = f"{min(first):.2f}"
        m["AblSeedSpreadFirstPickSetMax"] = f"{max(first):.2f}"
    else:
        for key in spread_keys:
            m[f"AblSeedSpread{key}"] = "??"
    level_of = frame.set_index("arm")["mean"]
    for r in frame[frame.arm != ABLATION_BASELINE].itertuples():
        keys = LEVEL_KEYS if r.kind == "level" else DIFFERENCE_KEYS
        if not r.finished:
            m.update({f"Abl{r.tag}{key}": "??" for key in keys})
            continue
        if r.kind == "level":
            m[f"Abl{r.tag}TopOne"] = f"{100 * r.mean:.2f}"
            m[f"Abl{r.tag}Steps"] = latex_number(int(r.steps_run))
            m[f"Abl{r.tag}BestStep"] = latex_number(int(r.best_step))
            continue
        drops = [-100 * getattr(r, c) for c in columns]
        saved = int(base.params) - int(r.params)
        m.update(
            {
                # Mean agreement of the changed model itself.
                f"Abl{r.tag}Level": f"{100 * (level_of[r.against] + r.mean):.2f}",
                f"Abl{r.tag}Steps": latex_number(int(r.steps_run)),
                f"Abl{r.tag}BestStep": latex_number(int(r.best_step)),
                f"Abl{r.tag}TopOne": signed_text(100 * r.mean, 2),
                f"Abl{r.tag}TopOneDrop": f"{-100 * r.mean:.2f}",
                f"Abl{r.tag}TopOneDropMin": f"{min(drops):.2f}",
                f"Abl{r.tag}TopOneDropMax": f"{max(drops):.2f}",
                f"Abl{r.tag}TopOneAbsMax": f"{max(abs(d) for d in drops):.2f}",
                f"Abl{r.tag}LogLoss": signed_text(r.log_loss, 3),
                f"Abl{r.tag}Exp": signed_text(100 * r.experienced, 2),
                f"Abl{r.tag}FirstPick": signed_text(100 * r.first_pick, 2),
                f"Abl{r.tag}FirstPickDrop": f"{-100 * r.first_pick:.2f}",
                f"Abl{r.tag}Params": latex_number(int(r.params)),
                f"Abl{r.tag}ParamsSaved": latex_number(saved),
                f"Abl{r.tag}ParamsSavedPct": f"{100 * saved / base.params:.1f}",
            }
        )
    # Changes trained with two seeds: the mean of their two differences, and
    # how far apart the two are.
    by_tag = frame.set_index("tag")
    for tag, pair in ABLATION_TWO_SEEDS.items():
        if by_tag.loc[list(pair), "finished"].all():
            both = 100 * by_tag.loc[list(pair), "mean"]
            m[f"Abl{tag}SeedMean"] = signed_text(both.mean(), 2)
            m[f"Abl{tag}SeedMeanDrop"] = f"{-both.mean():.2f}"
            m[f"Abl{tag}SeedGap"] = f"{abs(both.iloc[0] - both.iloc[1]):.2f}"
        else:
            for key in ("SeedMean", "SeedMeanDrop", "SeedGap"):
                m[f"Abl{tag}{key}"] = "??"
    tag_run = runs.get("tag_embed_32")
    if tag_run:
        ablation = tag_run["run"]["ablation"]
        m["AblTagEmbedDim"] = str(ablation["tag_embed_dim"])
        m["AblTagEmbedColumns"] = str(sum(b - a for a, b in ablation["tag_columns"]))
    else:
        m["AblTagEmbedDim"] = m["AblTagEmbedColumns"] = "??"
    return m


# Output.


def macro_file(macros):
    lines = [
        "% Generated by scripts/build_draftfm_v2.py. Do not edit by hand.",
        "% Inputs and their sha256 are in sources.json beside this file.",
    ]
    for name, value in macros.items():
        if not name.isalpha():
            raise ValueError(f"macro name {name!r} must be letters only")
        lines.append(rf"\newcommand{{\{name}}}{{{value}}}")
    return "\n".join(lines) + "\n"


def csv_text(frame):
    buffer = io.StringIO()
    frame.to_csv(buffer, index=False, float_format="%.12g", lineterminator="\n")
    return buffer.getvalue()


def build(args):
    inputs = Inputs()
    outcome, checkpoint = load_set_results(inputs, args.set_results)
    headline, shared, counts = load_first_pick(inputs, args.first_pick)
    week = load_by_week(inputs, args.by_week, args.by_week_set, checkpoint)
    results, changes, serving = load_knockout(
        inputs, args.knockout, args.scratch_knockout, checkpoint
    )
    skill = skill_records(results, changes, outcome)
    metrics, paired, runs, missing = load_ablations(
        inputs, args.ablations, args.partial_ablations
    )
    ablations = ablation_records(metrics, paired, runs)

    macros = {}
    for part in (
        skill_macros(skill),
        serving_macros(results, serving),
        outcome_macros(outcome),
        first_pick_macros(headline, shared, counts),
        by_week_macros(week),
        ablation_macros(ablations, runs),
    ):
        clash = set(macros) & set(part)
        if clash:
            raise ValueError(f"macro defined twice: {sorted(clash)}")
        macros.update(part)

    files = {
        "skill_table.tex": skill_table(skill),
        "skill_table.csv": csv_text(skill),
        "outcome_table.tex": outcome_table(outcome),
        "outcome_table.csv": csv_text(outcome),
        "ablation_table.tex": ablation_table(ablations),
        "ablation_table.csv": csv_text(ablations),
        "numbers.tex": macro_file(macros),
    }
    sources = {
        "script": rel(Path(__file__)),
        "script_sha256": sha(Path(__file__)),
        "inputs_sha256": dict(sorted(inputs.digests.items())),
        "knockout_layout": (
            "scratch" if args.scratch_knockout else "eval_skill_knockout"
        ),
        "checkpoint_sha256": checkpoint,
        "constants": {
            "development_top1": {
                "values": V1_DEVELOPMENT_TOP1,
                "source": V1_DEVELOPMENT_SOURCE,
            },
        },
        "first_pick_order": {
            "experienced": first_pick_order(headline, "expert"),
            "all_players": first_pick_order(headline, "all_players"),
        },
        "by_week": week,
        "ablations": {
            "checkpoint_sha256": {
                name: record["run"]["checkpoint_sha256"]
                for name, record in runs.items()
            },
            "still_training": missing,
        },
        "outputs_sha256": {
            name: hashlib.sha256(text.encode()).hexdigest()
            for name, text in sorted(files.items())
        },
    }
    files["sources.json"] = json.dumps(sources, indent=2) + "\n"
    # Stage everything, so that a failure leaves the output folder untouched.
    with tempfile.TemporaryDirectory() as tmp:
        stage = Path(tmp)
        for name, text in files.items():
            (stage / name).write_text(text)
        args.out.mkdir(parents=True, exist_ok=True)
        for name in files:
            shutil.copyfile(stage / name, args.out / name)
    print(f"wrote {len(files)} files to {rel(args.out)}")
    return files


def parse_set_result(text):
    code, sep, folder = text.partition("=")
    if not sep or not code.isalpha():
        raise argparse.ArgumentTypeError(f"expected CODE=DIR, got {text!r}")
    return code.upper(), Path(folder)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--out", type=Path, default=OUT)
    parser.add_argument("--knockout", type=Path, default=KNOCKOUT)
    parser.add_argument(
        "--scratch-knockout",
        action="store_true",
        help="read the earlier knockout layout (no summary.json)",
    )
    parser.add_argument(
        "--set-results",
        type=parse_set_result,
        action="append",
        metavar="CODE=DIR",
        help="replaces the default HOB, FRA and TRK result folders",
    )
    parser.add_argument("--first-pick", type=Path, default=FIRST_PICK)
    parser.add_argument("--by-week", type=Path, default=BY_WEEK)
    parser.add_argument("--by-week-set", default=BY_WEEK_SET, type=str.upper)
    parser.add_argument("--ablations", type=Path, default=ABLATIONS)
    parser.add_argument(
        "--partial-ablations",
        action="store_true",
        help="draft only: mark the arms still training instead of failing",
    )
    args = parser.parse_args(argv)
    args.set_results = dict(args.set_results) if args.set_results else dict(SET_RESULTS)
    return build(args)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, FileNotFoundError) as error:
        raise SystemExit(f"error: {error}")
