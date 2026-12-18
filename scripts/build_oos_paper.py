#!/usr/bin/env python
"""Build every table, figure and quoted number of the paper "DraftFM Out of Sample".

PYTHONPATH=. .venv/bin/python scripts/build_oos_paper.py
    [--out-data paper/data/oos] [--out-figs paper/figs/oos]
    [--predictions SET=PATH]... [--png-dir DIR]

The paper scores one frozen model (v20260809_final_d256, trained on 32 sets
through MSH) on every PremierDraft pick of HOB, FRA and TRK, and then gives a
forecast for the next set, NAU.

Inputs are the aggregate result folders under docs/results, the model's
meta.json and, for the calibration figure only, the three private per-pick
prediction files. Each private file must match the digest recorded when its set
was scored. The script runs offline and stops on any missing or mismatched
input.

Outputs:
  paper/data/oos/tN_*.tex       booktabs tabular bodies (toprule to bottomrule)
  paper/data/oos/tN_*_note.tex  the table note
  paper/data/oos/tN_*.csv       the same rows with unrounded values
  paper/data/oos/fN_*.csv       the data behind each figure
  paper/data/oos/numbers.tex    one newcommand per number the prose quotes
  paper/data/oos/sources.json   sha256 of every input and of this script
  paper/figs/oos/fN_*.pdf       vector figures

Two runs give identical bytes. Percentages carry two decimals in headline
tables and one decimal in by-week tables. Differences of percentages are in
percentage points. Log loss is in nats per pick.
"""

import argparse
import datetime
import email.utils
import hashlib
import json
import math
import re
from pathlib import Path

import numpy as np
import pandas as pd

from mtga.foundation import evalproto
from mtga.lands import paths

ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "docs/results"
MODEL_DIR = ROOT / "electron/resources/draftfm/model/v20260809_final_d256"
OUT_DATA = ROOT / "paper/data/oos"
OUT_FIGS = ROOT / "paper/figs/oos"

UNSEEN = ("HOB", "FRA", "TRK")
SET_NAMES = {"HOB": "The Hobbit", "FRA": "Reality Fracture", "TRK": "Star Trek"}
MODEL_RESULTS = {
    "HOB": RESULTS / "hob_model_20260927",
    "FRA": RESULTS / "fra_model_20261212",
    "TRK": RESULTS / "trk_model_20261212",
}
TRAD_SETS = ("FRA", "TRK")
BY_WEEK = RESULTS / "by_week_20261213"
FIRST_PICK = RESULTS / "first_pick_forecast_20261213"
SEALED_SETS = ("HOB", "FRA")
HOB_OOS = RESULTS / "hob_oos_20260920"
KNOCKOUT = RESULTS / "skill_knockout_20261213"
# Wizards of the Coast's dates for NAU: MTG Arena release and tabletop release.
NEXT_SET = {
    "code": "NAU",
    "name": "Nauctis: The Sunken Realm",
    "arena": "2027-02-02",
    "release": "2027-02-05",
}
HOB_MANIFEST = ROOT / "data/forecast_20260919/inputs/seal_manifest.json"
FRA_MANIFEST = ROOT / "paper/data/followup_20260920/forecast_manifest.json"

# The first paper's figures for the 29-set model (d=256) on its three development
# sets: top-1 over all picks and ECE over non-forced picks, from its width table.
# They are constants because those prediction files are not in this repository.
DEVELOPMENT = {
    "top1": {"BRO": 0.5083, "FDN": 0.6037, "MSH": 0.5667},
    "non_forced_ece": {"BRO": 0.0585, "FDN": 0.0479, "MSH": 0.0631},
}
# Where each ranking was made public, and when. No local file holds either time.
# Both are GitHub's records, read from its API on 2026-12-14: the creation time of
# tag draftfm-v1.0 (tagger date) and the publication time of release
# fra-p1p1-2026-09-25 (named for its US Eastern date, the evening of September 25).
PUBLIC_RANKINGS = {
    "HOB": {"where": "tag draftfm-v1.0", "public": "2026-08-09 23:56:16 UTC"},
    "FRA": {
        "where": "release fra-p1p1-2026-09-25",
        "public": "2026-09-26 00:48:15 UTC",
    },
}
# The FRA manifest as published with that release, and the digest GitHub reports
# for it. FRA_MANIFEST is the same file, committed with the earlier note.
FRA_MANIFEST_PUBLIC = {
    "name": "fra_forecast_manifest.json",
    "sha256": "0394f8c62a98573d048f2d1283e192dbe05217466129d1625af8c935a235f6b0",
}
RANKING_REPOSITORY = "github.com/brianward92/draftfm"
# The five expert set reviews among the September HOB sources. The Draftsim app's
# pick order is a ranking but not a review.
REVIEWS = (
    "limited_level_ups",
    "nizzahon",
    "nicolai_bola",
    "cardgamebase",
    "draftsim_review",
)
APP_ORDER = "draftsim_pickorder"

WINDOW_DAYS = 19
MAX_WEEK = 6
MIN_FIRST_PICK_DATES = 2
INTERVAL_LEVEL = 0.80
CAL_BINS = evalproto.ECE_BINS
CARD_TOP_N = 10
LABELS = {"DraftFM, sealed prerelease": "DraftFM ranking"}
CARD_EXTRA = ("Terminal Criticism", "uncommon")
KNOCKOUT_CONDITIONS = {
    "A_true": "True",
    "B_permuted": "Permuted",
    "C_constant": "Constant",
}
WEEK_WORDS = ("One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight")
MINUS = "$-$"
MIDRULE = object()

# One hue, three lightness steps, one marker each: readable in grayscale.
SET_COLORS = {"HOB": "#0e3d7e", "FRA": "#257de0", "TRK": "#6aabf1"}
SET_MARKERS = {"HOB": "o", "FRA": "s", "TRK": "^"}
GRAY = "#8c8c8c"
DARK = "#333333"


# -- small pure helpers ------------------------------------------------------


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def public_path(path):
    """Repo-relative, data-root-relative, or bare file name: never absolute."""
    path = Path(path).resolve()
    for base, prefix in ((ROOT, ""), (paths.DATA_ROOT.resolve(), "$MTGA_DATA_ROOT/")):
        if path.is_relative_to(base):
            return prefix + path.relative_to(base).as_posix()
    return path.name


def fmt_fixed(x, digits, sign=False, tex=True):
    """Fixed decimals, a typeset minus, and no negative zero. None or NaN is --."""
    if x is None or not math.isfinite(float(x)):
        return "--"
    text = f"{float(x):.{digits}f}"
    negative = text.startswith("-") and float(text) != 0.0
    body = text.lstrip("-")
    if negative:
        return (MINUS if tex else "-") + body
    return ("+" + body) if sign and float(text) != 0.0 else body


def fmt_pct(x, digits=2, sign=False):
    """A share as a percentage without the % sign: 0.57339 -> 57.34."""
    return "--" if x is None else fmt_fixed(100.0 * float(x), digits, sign)


def fmt_int(n):
    """A count with thousands separators: 1833289 -> 1,833,289."""
    if isinstance(n, float) and not n.is_integer():
        raise ValueError(f"not a count: {n}")
    return f"{int(n):,}"


def fmt_ci(point, lo, hi, digits=2):
    """57.34 [57.26, 57.42] from shares."""
    return f"{fmt_pct(point, digits)} [{fmt_pct(lo, digits)}, {fmt_pct(hi, digits)}]"


def tex_escape(text):
    replace = {
        "\\": r"\textbackslash{}",
        "&": r"\&",
        "%": r"\%",
        "$": r"\$",
        "#": r"\#",
        "_": r"\_",
        "{": r"\{",
        "}": r"\}",
        "~": r"\textasciitilde{}",
        "^": r"\textasciicircum{}",
    }
    return "".join(replace.get(ch, ch) for ch in str(text))


def http_date(text):
    """'Sun, 22 Nov 2026 18:50:11 GMT' -> '2026-11-22'."""
    return email.utils.parsedate_to_datetime(text).date().isoformat()


def camel(text):
    """'limited_level_ups' -> 'LimitedLevelUps'. Letters only, for macro names."""
    words = re.split(r"[^A-Za-z]+", text)
    return "".join(w[:1].upper() + w[1:] for w in words if w)


def join_words(words):
    """['A', 'B', 'C'] -> 'A, B and C'."""
    words = list(words)
    if len(words) < 2:
        return "".join(words)
    return ", ".join(words[:-1]) + " and " + words[-1]


def value_range(shares, digits=1):
    """'7.1' when every share rounds alike, else '7.1 to 7.4'."""
    lo, hi = fmt_pct(min(shares), digits), fmt_pct(max(shares), digits)
    return lo if lo == hi else f"{lo} to {hi}"


def dodge(values, gap):
    """Label positions at least gap apart, each as close to its value as it can be.

    Returned in the input order. Labels are sorted, pushed up where they crowd,
    and the whole stack is then centered on the values' mean shift.
    """
    order = sorted(range(len(values)), key=lambda i: values[i])
    placed = []
    for i in order:
        y = values[i]
        if placed and y < placed[-1] + gap:
            y = placed[-1] + gap
        placed.append(y)
    shift = (
        float(np.mean([placed[k] - values[i] for k, i in enumerate(order)]))
        if placed
        else 0.0
    )
    out = [0.0] * len(values)
    for k, i in enumerate(order):
        out[i] = placed[k] - shift
    return out


def week_word(week):
    return WEEK_WORDS[int(week) - 1]


def long_date(text):
    """'2026-08-09' or '2026-08-09T19:09:49' -> 'August 9, 2026'."""
    day = datetime.date.fromisoformat(str(text)[:10])
    return f"{day:%B} {day.day}, {day.year}"


def or_words(words):
    """['2', '3'] -> '2 or 3'."""
    words = list(words)
    if len(words) < 2:
        return "".join(words)
    return ", ".join(words[:-1]) + " or " + words[-1]


def tex_digest(hexdigest):
    """A sha256 in typewriter type that may break after every 16 characters."""
    if not re.fullmatch(r"[0-9a-f]{64}", str(hexdigest)):
        raise ValueError(f"not a sha256: {hexdigest!r}")
    groups = [hexdigest[i : i + 16] for i in range(0, 64, 16)]
    return r"\texttt{" + r"\allowbreak ".join(groups) + "}"


def prediction_interval(values, level=INTERVAL_LEVEL):
    """Prediction interval for one new draw from n observed values, normal model.

    mean +- t(1/2 + level/2, n - 1) * s * sqrt(1 + 1/n), with s the sample
    standard deviation (ddof 1). With level 0.80 the quantile is t(0.90, n - 1).
    """
    from scipy import stats

    values = np.asarray([float(v) for v in values], dtype=np.float64)
    n = len(values)
    if n < 2 or not np.all(np.isfinite(values)):
        raise ValueError("a prediction interval needs at least two finite values")
    mean = float(values.mean())
    sd = float(values.std(ddof=1))
    quantile = 0.5 + level / 2.0
    t = float(stats.t.ppf(quantile, n - 1))
    half = t * sd * math.sqrt(1.0 + 1.0 / n)
    return {
        "n": n,
        "level": level,
        "t_quantile": quantile,
        "t": t,
        "mean": mean,
        "sd": sd,
        "inflation": math.sqrt(1.0 + 1.0 / n),
        "half_width": half,
        "lo": mean - half,
        "hi": mean + half,
    }


def sign_pattern(values):
    """'positive', 'negative' or 'mixed' (a zero counts as mixed)."""
    values = [float(v) for v in values]
    if all(v > 0 for v in values):
        return "positive"
    if all(v < 0 for v in values):
        return "negative"
    return "mixed"


def tabular(colspec, header, rows):
    """A booktabs tabular body. The column spec is given as a comment."""
    lines = [
        f"% colspec: {colspec}",
        r"\toprule",
        " & ".join(header) + r" \\",
        r"\midrule",
    ]
    for row in rows:
        if row is MIDRULE:
            lines.append(r"\midrule")
        else:
            if len(row) != len(header):
                raise ValueError(f"row has {len(row)} cells, header has {len(header)}")
            lines.append(" & ".join(row) + r" \\")
    lines.append(r"\bottomrule")
    return "\n".join(lines) + "\n"


def calibration_bins(confidence, correct, bins=CAL_BINS):
    """Equal-mass bins exactly as evalproto.ece cuts them.

    Rows are sorted by confidence (stable) and cut at linspace(0, n, bins + 1).
    Returns a frame with picks, mean confidence and agreement per bin, and the
    ECE that the bins imply.
    """
    confidence = np.asarray(confidence, dtype=np.float64)
    correct = np.asarray(correct, dtype=np.float64)
    order = np.argsort(confidence, kind="stable")
    confidence, correct = confidence[order], correct[order]
    edges = np.linspace(0, len(confidence), bins + 1).astype(int)
    rows = []
    for index, (lo, hi) in enumerate(zip(edges[:-1], edges[1:]), start=1):
        if hi <= lo:
            continue
        rows.append(
            {
                "bin": index,
                "picks": int(hi - lo),
                "mean_confidence": float(confidence[lo:hi].mean()),
                "agreement": float(correct[lo:hi].mean()),
            }
        )
    frame = pd.DataFrame(rows)
    gaps = (frame["mean_confidence"] - frame["agreement"]).abs()
    ece = float((frame["picks"] * gaps).sum() / len(confidence))
    return frame, ece


# -- inputs, macros and writers ----------------------------------------------


class Sources:
    """Every input passes through here: it must exist, and its digest is kept."""

    def __init__(self):
        self.files = {}

    def path(self, path, role, expect_sha256=None):
        path = Path(path)
        if not path.is_file():
            raise FileNotFoundError(f"missing input ({role}): {public_path(path)}")
        digest = sha256_file(path)
        if expect_sha256 is not None and digest != expect_sha256:
            raise ValueError(
                f"{public_path(path)} has sha256 {digest}, the record says {expect_sha256}"
            )
        self.files[public_path(path)] = {
            "role": role,
            "bytes": path.stat().st_size,
            "sha256": digest,
        }
        return path

    def csv(self, path, role):
        return pd.read_csv(self.path(path, role))

    def json(self, path, role):
        return json.loads(self.path(path, role).read_text())


class Macros:
    def __init__(self):
        self.items = {}

    def add(self, name, value, comment):
        if not re.fullmatch(r"oos[A-Za-z]+", name):
            raise ValueError(f"bad macro name {name!r}: letters only, prefix oos")
        if name in self.items:
            raise ValueError(f"macro {name} defined twice")
        self.items[name] = (str(value), comment)

    def render(self):
        lines = [
            "% Generated by scripts/build_oos_paper.py. Do not edit by hand.",
            "% Shares are in percent without the % sign. Differences of shares are",
            "% in percentage points. Counts carry thousands separators.",
        ]
        for name, (value, comment) in self.items.items():
            lines.append(f"\\newcommand{{\\{name}}}{{{value}}} % {comment}")
        return "\n".join(lines) + "\n"


def write_text(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


def write_csv(path, frame):
    path.parent.mkdir(parents=True, exist_ok=True)
    frame.to_csv(path, index=False, lineterminator="\n")


class Table:
    def __init__(self, key, colspec, header, rows, frame, note):
        self.key, self.colspec, self.header = key, colspec, header
        self.rows, self.frame, self.note = rows, frame, note

    def write(self, out):
        write_text(
            out / f"{self.key}.tex", tabular(self.colspec, self.header, self.rows)
        )
        write_text(out / f"{self.key}_note.tex", self.note.strip() + "\n")
        write_csv(out / f"{self.key}.csv", self.frame)


# -- loading and cross-checks ------------------------------------------------


def one_row(frame, **where):
    mask = np.ones(len(frame), dtype=bool)
    for column, value in where.items():
        mask &= (frame[column] == value).to_numpy()
    rows = frame[mask]
    if len(rows) != 1:
        raise ValueError(f"expected one row for {where}, found {len(rows)}")
    return rows.iloc[0]


def check_close(label, a, b, tol=1e-12):
    if not (math.isfinite(a) and math.isfinite(b)) or abs(a - b) > tol:
        raise ValueError(f"{label}: {a!r} does not match {b!r}")


def load_model_results(src):
    """metrics.csv, by_position.csv and summary.json of each unseen set."""
    out = {}
    for code in UNSEEN:
        folder = MODEL_RESULTS[code]
        summary = src.json(folder / "summary.json", f"{code} scoring record")
        metrics = src.csv(folder / "metrics.csv", f"{code} headline metrics")
        by_position = src.csv(folder / "by_position.csv", f"{code} top-1 by position")
        if summary["set"] != code or summary["scored_rows"] != summary["input_rows"]:
            raise ValueError(f"{code}: summary.json is not a full scoring of {code}")
        for record in summary["metrics"]:
            row = one_row(metrics, slice=record["slice"], picks=record["picks"])
            for column in ("n_picks", "top1", "top3", "log_loss", "ece", "random_top1"):
                check_close(
                    f"{code} {record['slice']} {record['picks']} {column}",
                    float(row[column]),
                    float(record[column]),
                )
        out[code] = {"summary": summary, "metrics": metrics, "by_position": by_position}
    return out


def load_trad(src):
    out = {}
    for code in TRAD_SETS:
        folder = MODEL_RESULTS[code] / "traddraft"
        summary = src.json(folder / "summary.json", f"{code} TradDraft scoring record")
        metrics = src.csv(folder / "metrics.csv", f"{code} TradDraft metrics")
        if summary["format"] != "TradDraft" or summary["set"] != code:
            raise ValueError(f"{code}: traddraft/summary.json is not TradDraft {code}")
        out[code] = {"summary": summary, "metrics": metrics}
    return out


def load_by_week(src, model):
    summary = src.json(BY_WEEK / "summary.json", "by-week record")
    tables = {
        name: src.csv(BY_WEEK / f"{name}.csv", f"by-week {name}")
        for name in ("top1_by_week", "first_pick_by_week", "same_window")
    }
    for name, digest in summary["outputs_sha256"].items():
        if (
            name.removesuffix(".csv") in tables
            and sha256_file(BY_WEEK / name) != digest
        ):
            raise ValueError(f"by-week {name} differs from its recorded digest")
    sets = {entry["set"]: entry for entry in summary["sets"]}
    for code in UNSEEN:
        entry = sets[code]
        metrics_path = MODEL_RESULTS[code] / "metrics.csv"
        if entry["published_metrics_sha256"] != sha256_file(metrics_path):
            raise ValueError(f"by-week {code} was checked against another metrics.csv")
        record = model[code]["summary"]
        if entry["predictions_sha256"] != record["predictions_sha256"]:
            raise ValueError(f"by-week {code} used other predictions")
        if (
            entry["n_picks"] != record["scored_rows"]
            or entry["n_drafts"] != record["drafts"]
        ):
            raise ValueError(f"by-week {code} counts differ from the scoring record")
        if (
            entry["first_date"] != record["date_min"][:10]
            or entry["last_date"] != record["date_max"][:10]
        ):
            raise ValueError(f"by-week {code} dates differ from the scoring record")
    return summary, sets, tables


def training_sets(src):
    meta = src.json(MODEL_DIR / "meta.json", "model meta")
    sets = [s for s, _ in meta["config"]["sets"]]
    distinct = list(dict.fromkeys(sets))
    for code in UNSEEN:
        if code in distinct:
            raise ValueError(f"{code} is in the training list: not out of sample")
    return meta, distinct


def source_last_modified(src, code, record):
    """The Last-Modified date the source server gave for the scored file."""
    if code == "HOB":
        forecast = src.json(HOB_OOS / "forecast_summary.json", "HOB September record")
        drafts = forecast["inputs"]["drafts"]
        if drafts["sha256"] != record["drafts_sha256"]:
            raise ValueError("HOB September record names another draft file")
        return http_date(drafts["download"]["last_modified"])
    source = record["input"]
    if "derived_from" in source:
        return http_date(source["derived_from"]["last_modified"])
    return http_date(source["last_modified"])


# -- tables ------------------------------------------------------------------


def table_data(src, model, week_sets, macros, n_train, last_train):
    rows, records = [], []
    for code in UNSEEN:
        record = model[code]["summary"]
        week = week_sets[code]
        updated = source_last_modified(src, code, record)
        records.append(
            {
                "set": code,
                "name": SET_NAMES[code],
                "first_date": week["first_date"],
                "last_date": week["last_date"],
                "days": week["day_span"],
                "dates_with_data": week["n_dates"],
                "dates_without_rows": " ".join(week["dates_without_rows"]),
                "drafts": record["drafts"],
                "picks": record["scored_rows"],
                "forced_picks": record["forced_picks"],
                "source_last_modified": updated,
            }
        )
        rows.append(
            [
                code,
                tex_escape(SET_NAMES[code]),
                week["first_date"],
                week["last_date"],
                fmt_int(week["day_span"]),
                fmt_int(record["drafts"]),
                fmt_int(record["scored_rows"]),
                fmt_int(record["forced_picks"]),
            ]
        )
        macros.add(f"oos{code}Name", tex_escape(SET_NAMES[code]), f"{code} set name")
        macros.add(
            f"oos{code}FirstDate", week["first_date"], f"{code} first draft date"
        )
        macros.add(f"oos{code}LastDate", week["last_date"], f"{code} last draft date")
        macros.add(
            f"oos{code}Days", fmt_int(week["day_span"]), f"{code} calendar days of play"
        )
        macros.add(
            f"oos{code}DatesWithData",
            fmt_int(week["n_dates"]),
            f"{code} calendar dates with drafts",
        )
        macros.add(f"oos{code}Drafts", fmt_int(record["drafts"]), f"{code} drafts")
        macros.add(
            f"oos{code}Picks", fmt_int(record["scored_rows"]), f"{code} picks scored"
        )
        macros.add(
            f"oos{code}ForcedPicks",
            fmt_int(record["forced_picks"]),
            f"{code} forced picks (one card left)",
        )
        macros.add(
            f"oos{code}ForcedShare",
            fmt_pct(record["forced_picks"] / record["scored_rows"]),
            f"{code} forced picks as a share of picks, percent",
        )
        macros.add(
            f"oos{code}FileUpdated", updated, f"{code} source Last-Modified date"
        )
    frame = pd.DataFrame(records)
    total_picks = int(frame["picks"].sum())
    total_drafts = int(frame["drafts"].sum())
    macros.add(
        "oosTotalPicks", fmt_int(total_picks), "picks over the three unseen sets"
    )
    macros.add(
        "oosTotalDrafts", fmt_int(total_drafts), "drafts over the three unseen sets"
    )
    macros.add(
        "oosTrainingSets", fmt_int(n_train), "distinct sets in the training list"
    )
    macros.add("oosLastTrainingSet", last_train, "last set in the training list")
    gaps = [
        f"{r['set']} has no drafts on {r['dates_without_rows'].replace(' ', ', ')}"
        for r in records
        if r["dates_without_rows"]
    ]
    note = (
        "Premier Draft drafts from the 17Lands public draft files. Days counts calendar "
        "days from the first to the last draft date. "
        + (". ".join(gaps) + ". " if gaps else "")
        + "Forced picks are picks with one card left in the pack. TRK picks are the "
        "Premier Draft rows of the combined Premier and Contender file. Appendix A "
        "lists each file with its date and digest."
    )
    return Table(
        "t1_data",
        "llllrrrr",
        [
            "Set",
            "Name",
            "First draft",
            "Last draft",
            "Days",
            "Drafts",
            "Picks",
            "Forced picks",
        ],
        rows,
        frame,
        note,
    )


def table_headline(model, macros):
    rows, records = [], []
    for code in UNSEEN:
        metrics = model[code]["metrics"]
        for slice_, label, tag in (
            ("all", "All", "All"),
            ("expert", "Experienced", "Exp"),
        ):
            row = one_row(metrics, slice=slice_, picks="all_picks")
            nf = one_row(metrics, slice=slice_, picks="non_forced")
            records.append(
                {
                    "set": code,
                    "slice": slice_,
                    "picks": int(row["n_picks"]),
                    "drafts": int(row["n_drafts"]),
                    "top1": row["top1"],
                    "top1_lo": row["top1_lo"],
                    "top1_hi": row["top1_hi"],
                    "top1_non_forced": nf["top1"],
                    "top3": row["top3"],
                    "log_loss": row["log_loss"],
                    "ece": row["ece"],
                    "random_top1": row["random_top1"],
                    "chance_normalized": row["chance_normalized"],
                    "mean_top_prob": row["mean_top_prob"],
                    "non_forced_picks": int(nf["n_picks"]),
                    "non_forced_mean_top_prob": nf["mean_top_prob"],
                    "non_forced_ece": nf["ece"],
                    "non_forced_log_loss": nf["log_loss"],
                }
            )
            rows.append(
                [
                    code if slice_ == "all" else "",
                    label,
                    fmt_int(row["n_picks"]),
                    fmt_ci(row["top1"], row["top1_lo"], row["top1_hi"]),
                    fmt_pct(nf["top1"]),
                    fmt_pct(row["top3"]),
                    fmt_fixed(row["log_loss"], 3),
                    fmt_pct(row["ece"]),
                    fmt_pct(row["random_top1"]),
                    fmt_pct(row["chance_normalized"]),
                ]
            )
            p = f"oos{code}{tag}"
            what = f"{code} {label.lower()} drafters, all picks"
            macros.add(p + "PicksScored", fmt_int(row["n_picks"]), what + ", picks")
            macros.add(p + "DraftsScored", fmt_int(row["n_drafts"]), what + ", drafts")
            macros.add(p + "TopOne", fmt_pct(row["top1"]), what + ", top-1 percent")
            macros.add(
                p + "TopOneLo", fmt_pct(row["top1_lo"]), what + ", top-1 95% low"
            )
            macros.add(
                p + "TopOneHi", fmt_pct(row["top1_hi"]), what + ", top-1 95% high"
            )
            macros.add(
                p + "NonForcedTopOne",
                fmt_pct(nf["top1"]),
                f"{code} {label.lower()} drafters, non-forced top-1 percent",
            )
            macros.add(p + "TopThree", fmt_pct(row["top3"]), what + ", top-3 percent")
            macros.add(
                p + "LogLoss", fmt_fixed(row["log_loss"], 3), what + ", log loss nats"
            )
            macros.add(p + "ECE", fmt_pct(row["ece"]), what + ", ECE in points")
            macros.add(
                p + "Chance",
                fmt_pct(row["random_top1"]),
                what + ", uniform chance top-1",
            )
            macros.add(
                p + "ChanceNorm",
                fmt_pct(row["chance_normalized"]),
                what + ", chance-normalized agreement percent",
            )
            if slice_ == "all":
                macros.add(
                    p + "NonForcedECE",
                    fmt_pct(nf["ece"]),
                    f"{code} all drafters, non-forced ECE in points",
                )
                macros.add(
                    p + "NonForcedMeanTopProb",
                    fmt_pct(nf["mean_top_prob"]),
                    f"{code} all drafters, non-forced mean top probability percent",
                )
        rows.append(MIDRULE)
    rows.pop()
    note = (
        "Top-1 is the share of picks where the model's first choice is the card the "
        "drafter took. Forced picks count, except in the non-forced column. Brackets "
        "hold 95\\% percentile intervals from 1,000 bootstrap resamples of whole drafts. "
        "Top-3 is the share where the pick is among the model's three most likely cards. "
        "Log loss is minus the mean natural log of the probability given to the pick. "
        "ECE (expected calibration error) is the pick-weighted mean gap between the "
        "model's top probability and its top-1 over 15 equal-mass bins. Chance is the "
        "top-1 of a uniform random pick. Chance-normalized agreement is (top-1 minus "
        "chance) divided by (1 minus chance). Experienced drafters have a win-rate "
        "bucket of at least 0.55 and at least 100 games. All columns except picks and "
        "log loss are percentages."
    )
    return Table(
        "t2_headline",
        "llrlrrrrrr",
        [
            "Set",
            "Drafters",
            "Picks",
            "Top-1 [95\\% CI]",
            "Non-forced",
            "Top-3",
            "Log loss",
            "ECE",
            "Chance",
            "Chance-norm.",
        ],
        rows,
        pd.DataFrame(records),
        note,
    )


def table_same_window(tables, week_sets, macros):
    frame = tables["same_window"]
    rows, records = [], []
    for code in UNSEEN:
        row = one_row(frame, set=code)
        if int(row["days"]) != WINDOW_DAYS:
            raise ValueError(f"same window for {code} is {row['days']} days")
        records.append(row.to_dict())
        rows.append(
            [
                code,
                fmt_int(row["n_dates"]),
                fmt_int(row["picks"]),
                f"{fmt_pct(row['top1'])} ({fmt_pct(row['top1_se'])})",
                fmt_pct(row["nonforced_top1"]),
                fmt_int(row["experienced_picks"]),
                fmt_pct(row["experienced_top1"]),
            ]
        )
        p = f"oos{code}Window"
        macros.add(
            p + "Dates",
            fmt_int(row["n_dates"]),
            f"{code} first 19 days, dates with data",
        )
        macros.add(p + "Picks", fmt_int(row["picks"]), f"{code} first 19 days, picks")
        macros.add(
            p + "TopOne", fmt_pct(row["top1"]), f"{code} first 19 days, top-1 percent"
        )
        macros.add(
            p + "TopOneSE", fmt_pct(row["top1_se"]), f"{code} first 19 days, top-1 SE"
        )
        macros.add(
            p + "NonForcedTopOne",
            fmt_pct(row["nonforced_top1"]),
            f"{code} first 19 days, non-forced top-1 percent",
        )
        macros.add(
            p + "ExpTopOne",
            fmt_pct(row["experienced_top1"]),
            f"{code} first 19 days, experienced top-1 percent",
        )
    gaps = [
        f"{r['set']} has data on {int(r['n_dates'])} of them. "
        for r in records
        if int(r["n_dates"]) < WINDOW_DAYS
    ]
    note = (
        f"Day indices 0 to {WINDOW_DAYS - 1}, the first {WINDOW_DAYS} calendar days from "
        "each set's first draft date. "
        + "".join(gaps)
        + "Top-1 is over all picks, forced picks included, with its standard error in "
        "parentheses (drafts as the sampling unit). Shares are percentages. "
        + "".join(
            f"{c}'s file covers no more than these days, so its row equals Table 2. "
            for c in UNSEEN
            if week_sets[c]["day_span"] <= WINDOW_DAYS
        )
    ).strip()
    return Table(
        "t3_same_window",
        "lrrlrrr",
        [
            "Set",
            "Dates",
            "Picks",
            "Top-1 (SE)",
            "Non-forced",
            "Exp.\\ picks",
            "Exp.\\ top-1",
        ],
        rows,
        pd.DataFrame(records),
        note,
    )


def table_trad(trad, model, macros):
    rows, records = [], []
    for code in TRAD_SETS:
        for slice_, label, tag in (
            ("all", "All", "All"),
            ("expert", "Experienced", "Exp"),
        ):
            row = one_row(trad[code]["metrics"], slice=slice_, picks="all_picks")
            premier = one_row(model[code]["metrics"], slice=slice_, picks="all_picks")
            records.append(
                {
                    "set": code,
                    "format": "TradDraft",
                    "slice": slice_,
                    "drafts": int(row["n_drafts"]),
                    "picks": int(row["n_picks"]),
                    "top1": row["top1"],
                    "top1_lo": row["top1_lo"],
                    "top1_hi": row["top1_hi"],
                    "premier_top1": premier["top1"],
                }
            )
            rows.append(
                [
                    code if slice_ == "all" else "",
                    label,
                    fmt_int(row["n_drafts"]),
                    fmt_int(row["n_picks"]),
                    fmt_ci(row["top1"], row["top1_lo"], row["top1_hi"]),
                    fmt_pct(premier["top1"]),
                ]
            )
            p = f"oos{code}Trad{tag}"
            macros.add(
                p + "Picks", fmt_int(row["n_picks"]), f"{code} TradDraft {slice_} picks"
            )
            macros.add(
                p + "Drafts",
                fmt_int(row["n_drafts"]),
                f"{code} TradDraft {slice_} drafts",
            )
            macros.add(
                p + "TopOne", fmt_pct(row["top1"]), f"{code} TradDraft {slice_} top-1"
            )
            macros.add(
                p + "TopOneLo",
                fmt_pct(row["top1_lo"]),
                f"{code} TradDraft {slice_} 95% low",
            )
            macros.add(
                p + "TopOneHi",
                fmt_pct(row["top1_hi"]),
                f"{code} TradDraft {slice_} 95% high",
            )
        rows.append(MIDRULE)
    rows.pop()
    note = (
        "Traditional Draft is best-of-three play. Top-1 is over all picks with a 95\\% "
        "percentile interval from 1,000 bootstrap resamples of whole drafts. The last "
        "column repeats the Premier Draft top-1 of Table 2 for the same drafters. "
        "Shares are percentages."
    )
    return Table(
        "t4_traddraft",
        "llrrlr",
        ["Set", "Drafters", "Drafts", "Picks", "Top-1 [95\\% CI]", "Premier top-1"],
        rows,
        pd.DataFrame(records),
        note,
    )


def week_order(week_sets):
    trained = [s for s, e in week_sets.items() if e["sample"] == "in"]
    unseen = [s for s in UNSEEN if s in week_sets]
    if unseen != list(UNSEEN):
        raise ValueError("by-week tables lack an unseen set")
    return unseen + trained


def table_by_week(tables, week_sets, macros):
    frame = tables["top1_by_week"]
    shown = frame[frame["week"].le(MAX_WEEK)]
    rows, records = [], []
    order = week_order(week_sets)
    for index, code in enumerate(order):
        sample = "Unseen" if week_sets[code]["sample"] == "out" else "Trained"
        cells = [code, sample]
        record = {"set": code, "sample": sample.lower()}
        for week in range(1, MAX_WEEK + 1):
            hit = shown[(shown["set"] == code) & (shown["week"] == week)]
            value = float(hit.iloc[0]["top1"]) if len(hit) == 1 else None
            partial = bool(hit.iloc[0]["partial"]) if len(hit) == 1 else False
            record[f"week{week}"] = value
            record[f"week{week}_partial"] = partial
            if value is None:
                cells.append("--")
            else:
                cells.append(fmt_pct(value, 1) + ("$^\\dagger$" if partial else ""))
                kind = "partial" if partial else "full"
                macros.add(
                    f"oos{code}Week{week_word(week)}TopOne",
                    fmt_pct(value, 1),
                    f"{code} top-1 in {kind} week {week}, percent",
                )
        records.append(record)
        rows.append(cells)
        if index == len(UNSEEN) - 1:
            rows.append(MIDRULE)
    partial = shown[shown["partial"].astype(bool)]
    marked = ", ".join(
        f"{r.set} week {r.week} ({r.n_dates} dates)" for r in partial.itertuples()
    )
    note = (
        "Top-1 over all picks in percent, by week since the set's first draft date. Week "
        "$k$ holds day indices $7(k-1)$ to $7k-1$. A dagger marks a partial week, with "
        "fewer than 7 dates of data or fewer than 20,000 picks: " + marked + ". "
        "Unseen sets were released after the training data ends. Trained sets are in the "
        "training data."
    )
    header = ["Set", "Sample"] + [f"Week {w}" for w in range(1, MAX_WEEK + 1)]
    return Table(
        "t5_by_week", "ll" + "r" * MAX_WEEK, header, rows, pd.DataFrame(records), note
    )


def table_first_pick_week(tables, week_sets, macros):
    frame = tables["first_pick_by_week"]
    stubs = frame[frame["n_dates"] < MIN_FIRST_PICK_DATES]
    frame = frame[frame["n_dates"] >= MIN_FIRST_PICK_DATES]
    sets = [s for s in week_order(week_sets) if s in set(frame["set"])]
    rows, keep = [], []
    for code in sets:
        part = frame[frame["set"] == code].sort_values("week")
        for index, row in enumerate(part.itertuples()):
            mark = "$^\\dagger$" if row.partial else ""
            sample = "Unseen" if row.sample == "out" else "Trained"
            equal = (
                fmt_pct(row.own_week_equal_n_top1, 1)
                if math.isfinite(row.own_week_equal_n_top1)
                else "--"
            )
            rows.append(
                [
                    code if index == 0 else "",
                    sample if index == 0 else "",
                    f"{row.week}{mark}",
                    f"{row.first_date[5:]} to {row.last_date[5:]}",
                    fmt_int(row.score_picks),
                    fmt_pct(row.draftfm_top1_score_half, 1),
                    fmt_pct(row.own_week_top1, 1),
                    equal,
                    fmt_pct(row.week1_frozen_top1, 1),
                ]
            )
            keep.append(row.Index)
            p = f"oos{code}FirstPickWeek{week_word(row.week)}"
            macros.add(
                p + "Model",
                fmt_pct(row.draftfm_top1_score_half, 1),
                f"{code} first pick week {row.week}, DraftFM top-1 on score half",
            )
            macros.add(
                p + "Own",
                fmt_pct(row.own_week_top1, 1),
                f"{code} first pick week {row.week}, own-week pick-rate table",
            )
            macros.add(
                p + "Frozen",
                fmt_pct(row.week1_frozen_top1, 1),
                f"{code} first pick week {row.week}, week-1 pick-rate table",
            )
        rows.append(MIDRULE)
    rows.pop()
    out = frame.loc[
        keep,
        [
            "set",
            "sample",
            "week",
            "first_date",
            "last_date",
            "n_dates",
            "partial",
            "fit_picks",
            "score_picks",
            "draftfm_top1_score_half",
            "draftfm_se",
            "own_week_top1",
            "own_week_se",
            "own_week_equal_n_top1",
            "equal_n_fit_picks",
            "week1_frozen_top1",
            "week1_frozen_se",
            "uniform_chance_score_half",
            "cards_with_20_fit_appearances",
        ],
    ]
    if set(out["first_date"].str[:4]) | set(out["last_date"].str[:4]) != {"2026"}:
        raise ValueError(
            "first-pick weeks outside 2026: the dates column drops the year"
        )
    trained = [s for s, e in week_sets.items() if e["sample"] == "in"]
    with_rows = [s for s in trained if s in sets]
    without_rows = [s for s in trained if s not in sets]
    sparse = out[
        out["partial"].astype(bool)
        & (out["own_week_top1"] < 0.5 * out["week1_frozen_top1"])
    ]
    sparse_note = "".join(
        f"In {r.set} week {r.week} the fit half has {r.fit_picks:,} drafts and only "
        f"{r.cards_with_20_fit_appearances} cards reach 20 appearances. The rest get rate 0 "
        "and tie, which is why its own-week table scores low. "
        for r in sparse.itertuples()
    )
    note = (
        "The first pick of the draft (pack 1, pick 1), scored on the score half of each "
        "week's drafts. The halves split drafts by a hash of the draft ID. Own week ranks "
        "the pack by pick rates fit on the fit half of the same week. Equal drafts does "
        "the same with an equal number of fit-half drafts in every week, the smallest fit "
        "half among the set's full weeks, and has no value in a week with fewer. Week-1 "
        "table uses pick rates fit on the fit half of week 1. Ties in a pick-rate table "
        "split the credit. A dagger marks a partial week, with fewer than 7 dates of data "
        "or fewer than 20,000 picks. Dates are in 2026. Shares are percentages. Uniform "
        f"chance on these packs is {value_range(out['uniform_chance_score_half'])}\\%. "
        f"Among the trained sets only {join_words(with_rows)} have first-pick rows in "
        f"their draft files. {join_words(without_rows)} have rows for fewer than half "
        "of their drafts. "
        + sparse_note
        + "".join(
            f"{r.set} week {r.week} holds a single date of data and is left out. "
            for r in stubs.itertuples()
        )
    ).strip()
    return Table(
        "t6_first_pick_by_week",
        "llllrrrrr",
        [
            "Set",
            "Sample",
            "Week",
            "Dates",
            "Packs",
            "DraftFM",
            "Own week",
            "Equal drafts",
            "Week-1 table",
        ],
        rows,
        out,
        note,
    )


def table_sealed(src, macros):
    rows, records, summaries = [], [], {}
    for code in SEALED_SETS:
        folder = FIRST_PICK / code.lower()
        summary = src.json(folder / "summary.json", f"{code} sealed first-pick record")
        metrics = src.csv(folder / "metrics.csv", f"{code} sealed first-pick metrics")
        for name, digest in summary["outputs_sha256"].items():
            if sha256_file(folder / name) != digest:
                raise ValueError(f"{code} first-pick {name} differs from its digest")
        summaries[code] = summary
        everything = metrics[metrics["packs"] == "all"]
        get = lambda slice_, source: one_row(everything, slice=slice_, source=source)
        fa, fe = get("all", "forecast"), get("expert", "forecast")
        ma, me = get("all", "contextual_model"), get("expert", "contextual_model")
        ca = get("all", "uniform_chance")
        coverage = float(summary["opening_picks"]["coverage"])
        records.append(
            {
                "set": code,
                "packs_seen": int(fa["packs_seen"]),
                "packs_scored": int(fa["packs_scored"]),
                "coverage": coverage,
                "forecast_top1_all": fa["top1"],
                "forecast_top1_all_lo": fa["top1_lo"],
                "forecast_top1_all_hi": fa["top1_hi"],
                "packs_scored_expert": int(fe["packs_scored"]),
                "forecast_top1_expert": fe["top1"],
                "forecast_top1_expert_lo": fe["top1_lo"],
                "forecast_top1_expert_hi": fe["top1_hi"],
                "uniform_chance": ca["top1"],
                "model_top1_all": ma["top1"],
                "model_top1_expert": me["top1"],
                "forecast_minus_model_all": ma["forecast_minus_source"],
                "forecast_minus_model_all_lo": ma["forecast_minus_source_lo"],
                "forecast_minus_model_all_hi": ma["forecast_minus_source_hi"],
                "forecast_minus_model_expert": me["forecast_minus_source"],
                "forecast_minus_model_expert_lo": me["forecast_minus_source_lo"],
                "forecast_minus_model_expert_hi": me["forecast_minus_source_hi"],
            }
        )
        rows.append(
            [
                code,
                fmt_int(fa["packs_scored"]),
                fmt_pct(coverage, 1),
                fmt_ci(fa["top1"], fa["top1_lo"], fa["top1_hi"]),
                fmt_ci(fe["top1"], fe["top1_lo"], fe["top1_hi"]),
                fmt_pct(ca["top1"]),
                fmt_pct(ma["top1"]),
                fmt_pct(me["top1"]),
            ]
        )
        p = f"oos{code}Sealed"
        macros.add(
            p + "Packs", fmt_int(fa["packs_scored"]), f"{code} opening picks scored"
        )
        macros.add(
            p + "ExpPacks",
            fmt_int(fe["packs_scored"]),
            f"{code} experienced opening picks scored",
        )
        macros.add(
            p + "Coverage",
            fmt_pct(coverage, 1),
            f"{code} opening picks scored, percent",
        )
        for tag, row in (("All", fa), ("Exp", fe)):
            macros.add(
                p + tag + "TopOne",
                fmt_pct(row["top1"]),
                f"{code} sealed ranking top-1 {tag}",
            )
            macros.add(
                p + tag + "TopOneLo",
                fmt_pct(row["top1_lo"]),
                f"{code} sealed {tag} 95% low",
            )
            macros.add(
                p + tag + "TopOneHi",
                fmt_pct(row["top1_hi"]),
                f"{code} sealed {tag} 95% high",
            )
        for tag, row in (("All", ma), ("Exp", me)):
            macros.add(
                p + tag + "ModelTopOne",
                fmt_pct(row["top1"]),
                f"{code} contextual model top-1 on the same opening picks, {tag}",
            )
            macros.add(
                p + tag + "MinusModel",
                fmt_pct(row["forecast_minus_source"], 2, True),
                f"{code} sealed minus contextual model, {tag}, points",
            )
            macros.add(
                p + tag + "MinusModelLo",
                fmt_pct(row["forecast_minus_source_lo"], 2, True),
                f"{code} sealed minus model, {tag}, 95% low, points",
            )
            macros.add(
                p + tag + "MinusModelHi",
                fmt_pct(row["forecast_minus_source_hi"], 2, True),
                f"{code} sealed minus model, {tag}, 95% high, points",
            )
        macros.add(
            p + "Chance", fmt_pct(ca["top1"]), f"{code} uniform chance on opening picks"
        )
        stats_all = summary["card_statistics"]["all"]
        macros.add(
            p + "Cards",
            fmt_int(stats_all["cards"]),
            f"{code} cards offered at least 200 times at the opening pick",
        )
        macros.add(
            p + "Spearman",
            fmt_fixed(stats_all["spearman_score_vs_pick_rate"], 3),
            f"{code} Spearman of sealed score and opening pick rate",
        )
        macros.add(
            p + "TopTenOverlap",
            fmt_int(stats_all["top_n_overlap"]),
            f"{code} cards in both top tens",
        )
        rarity = everything[(everything["source"] == "rarity_first")]
        for _, row in rarity.iterrows():
            tag = "All" if row["slice"] == "all" else "Exp"
            macros.add(
                p + tag + "RarityFirst",
                fmt_pct(row["top1"]),
                f"{code} rarity-first baseline top-1, {tag}",
            )
            macros.add(
                p + tag + "MinusRarityFirst",
                fmt_pct(row["forecast_minus_source"], 2, True),
                f"{code} sealed minus rarity-first, {tag}, points",
            )
        for rarity_name, block in sorted(
            summary["card_statistics"]["all"]["by_rarity"].items()
        ):
            tag = camel(rarity_name)
            macros.add(
                p + tag + "Cards",
                fmt_int(block["cards"]),
                f"{code} {rarity_name} cards",
            )
            macros.add(
                p + tag + "Spearman",
                fmt_fixed(block["spearman_score_vs_pick_rate"], 3),
                f"{code} Spearman within {rarity_name}s",
            )
            macros.add(
                p + tag + "TopTenOverlap",
                fmt_int(block["top_n_overlap"]),
                f"{code} {rarity_name} cards in both top tens",
            )
    note = (
        "The sealed ranking is the model's first-pick card ranking for the set, published "
        "before release. Each opening pick (pack 1, pick 1) is scored by whether the "
        "drafter took the ranking's highest card among the offered cards other than basic "
        "lands. Coverage is the share of opening picks with a score for every offered card. "
        "Brackets hold 95\\% percentile intervals from 1,000 bootstrap resamples of drafts. "
        "The last two columns give the contextual model, which also sees the drafter's "
        "skill inputs, on the same packs. Shares are percentages."
    )
    table = Table(
        "t7_sealed_first_pick",
        "lrrllrrr",
        [
            "Set",
            "Packs",
            "Coverage",
            "All [95\\% CI]",
            "Experienced [95\\% CI]",
            "Chance",
            "Model, all",
            "Model, exp.",
        ],
        rows,
        pd.DataFrame(records),
        note,
    )
    return table, summaries


def table_creators(src, macros):
    headline = src.csv(HOB_OOS / "headline.csv", "HOB September headline")
    fitted = src.json(HOB_OOS / "fitted_summary.json", "HOB September fitted record")
    shared = src.csv(HOB_OOS / "shared_p1p1.csv", "HOB September shared packs")
    packs_exp = int(fitted["populations"]["expert"]["shared_drafts"])
    packs_all = int(fitted["populations"]["all"]["shared_drafts"])
    if set(shared.loc[shared["population"] == "expert", "eligible_drafts"]) != {
        packs_exp
    }:
        raise ValueError("HOB September shared packs disagree between files")
    frame = headline.sort_values("expert", ascending=False, kind="stable").reset_index(
        drop=True
    )
    frame["label"] = frame["label"].replace(LABELS)
    rows = []
    for row in frame.itertuples():
        rows.append(
            [tex_escape(row.label), fmt_pct(row.expert), fmt_pct(row.all_players)]
        )
        macros.add(
            f"oosCreator{camel(row.source)}Exp",
            fmt_pct(row.expert),
            f"HOB opening-pick agreement of {row.source}, experienced, shared packs",
        )
        macros.add(
            f"oosCreator{camel(row.source)}All",
            fmt_pct(row.all_players),
            f"HOB opening-pick agreement of {row.source}, all drafters, shared packs",
        )
    macros.add(
        "oosCreatorPacksExp",
        fmt_int(packs_exp),
        "HOB shared opening picks, experienced",
    )
    macros.add(
        "oosCreatorPacksAll",
        fmt_int(packs_all),
        "HOB shared opening picks, all drafters",
    )
    out = frame.assign(shared_packs_expert=packs_exp, shared_packs_all=packs_all)
    note = (
        "The September 2026 comparison on HOB opening picks. Agreement is the share of "
        "opening picks where the source's highest-ranked offered card is the card taken. "
        f"Shared packs are the opening picks every source can rank: {packs_exp:,} for "
        f"experienced drafters and {packs_all:,} for all drafters. The HOB-trained choice "
        "model was fit after release on HOB experienced drafters and scored out of fold, "
        "so it is a ceiling and not a forecast. Shares are percentages."
    )
    return Table(
        "t7b_creators",
        "lrr",
        ["Source", "Experienced", "All drafters"],
        rows,
        out,
        note,
    )


def table_cards(src, macros):
    cards = src.csv(
        FIRST_PICK / "fra" / "cards.csv", "FRA sealed first-pick card table"
    )
    cards = cards[cards["slice"] == "all"]
    top = cards.sort_values("forecast_rank", kind="stable").head(CARD_TOP_N)
    name, rarity = CARD_EXTRA
    extra = one_row(cards, name=name)
    if extra["rarity"] != rarity:
        raise ValueError(f"{name} is {extra['rarity']}, not {rarity}")
    columns = [
        "name",
        "rarity",
        "forecast_rank",
        "forecast_rank_in_rarity",
        "offered",
        "pick_rate",
        "observed_rank",
        "observed_rank_in_rarity",
    ]
    out = pd.concat([top[columns], extra[columns].to_frame().T], ignore_index=True)
    rows = []

    def cells(row):
        return [
            tex_escape(row["name"]),
            str(row["rarity"]).capitalize(),
            fmt_int(row["forecast_rank"]),
            fmt_int(row["forecast_rank_in_rarity"]),
            fmt_int(row["offered"]),
            fmt_pct(row["pick_rate"], 1),
            fmt_int(row["observed_rank"]),
            fmt_int(row["observed_rank_in_rarity"]),
        ]

    for _, row in top.iterrows():
        rows.append(cells(row))
    rows.append(MIDRULE)
    rows.append(cells(extra))
    macros.add(
        "oosTCForecastRank",
        fmt_int(extra["forecast_rank"]),
        "Terminal Criticism, sealed rank among all FRA cards",
    )
    macros.add(
        "oosTCForecastRankUncommon",
        fmt_int(extra["forecast_rank_in_rarity"]),
        "Terminal Criticism, sealed rank among uncommons",
    )
    macros.add(
        "oosTCOffered",
        fmt_int(extra["offered"]),
        "Terminal Criticism, opening packs offering it",
    )
    macros.add(
        "oosTCTaken",
        fmt_int(extra["taken"]),
        "Terminal Criticism, times taken at the opening pick",
    )
    macros.add(
        "oosTCPickRate",
        fmt_pct(extra["pick_rate"], 1),
        "Terminal Criticism, opening pick rate percent",
    )
    macros.add(
        "oosTCObservedRank",
        fmt_int(extra["observed_rank"]),
        "Terminal Criticism, observed rank",
    )
    macros.add(
        "oosTCObservedRankUncommon",
        fmt_int(extra["observed_rank_in_rarity"]),
        "Terminal Criticism, observed rank among uncommons",
    )
    macros.add(
        "oosFRACardsRanked",
        fmt_int(cards["observed_rank"].notna().sum()),
        "FRA cards with an observed rank",
    )
    n_sealed = int(cards["forecast_rank"].max())
    n_observed = int(cards["observed_rank"].notna().sum())
    note = (
        "The ten FRA cards the sealed ranking put highest, and its highest uncommon. "
        f"Rank is the card's place in the sealed ranking of all {n_sealed} FRA cards. "
        "Offered counts opening packs (pack 1, pick 1) holding the card. Pick rate is the "
        "share of those packs in which the drafter took it, in percent. Observed rank "
        f"orders the {n_observed} cards offered at least 200 times by pick rate. Ranks in "
        "rarity count only cards of the same rarity."
    )
    return Table(
        "t8_fra_cards",
        "llrrrrrr",
        [
            "Card",
            "Rarity",
            "Rank",
            "In rarity",
            "Offered",
            "Pick rate",
            "Obs.\\ rank",
            "Obs.\\ in rarity",
        ],
        rows,
        out,
        note,
    )


def forecast_quantities(model, tables, sealed):
    """The observed values behind the NAU forecast, one dict per quantity."""
    window = tables["same_window"]
    weeks = tables["top1_by_week"]
    quantities = []

    def week_row(code, week):
        return one_row(weeks, set=code, week=week)

    values, notes = {}, []
    for code in UNSEEN:
        values[code] = float(one_row(window, set=code)["top1"])
    quantities.append(
        (
            "a",
            "Window",
            f"Top-1, all picks, first {WINDOW_DAYS} days",
            "pct",
            values,
            [],
        )
    )

    values, notes = {}, []
    for code in UNSEEN:
        row = week_row(code, 1)
        values[code] = float(row["top1"])
        if bool(row["partial"]):
            notes.append(f"{code} week 1 has {row['n_dates']} of 7 dates")
    quantities.append(("b", "WeekOne", "Top-1, week 1", "pct", values, notes))

    values, notes = {}, []
    for code in UNSEEN:
        one, three = week_row(code, 1), week_row(code, 3)
        values[code] = float(three["top1"]) - float(one["top1"])
        for row in (one, three):
            if bool(row["partial"]):
                notes.append(
                    f"{code} week {row['week']} has {row['n_dates']} of 7 dates"
                )
    quantities.append(
        ("c", "WeekDrop", "Change in top-1, week 1 to week 3", "pts", values, notes)
    )

    values = {}
    for code in UNSEEN:
        row = one_row(window, set=code)
        values[code] = float(row["experienced_top1"]) - float(row["top1"])
    quantities.append(
        (
            "d",
            "ExpGap",
            f"Experienced minus all, top-1, first {WINDOW_DAYS} days",
            "pts",
            values,
            [],
        )
    )

    values = {}
    for code in UNSEEN:
        row = one_row(model[code]["metrics"], slice="all", picks="non_forced")
        values[code] = float(row["mean_top_prob"]) - float(row["top1"])
    quantities.append(
        (
            "e",
            "Overconf",
            "Mean top probability minus top-1, non-forced picks",
            "pts",
            values,
            ["Whole files, not the first 19 days"],
        )
    )

    values = {}
    for code in SEALED_SETS:
        row = one_row(sealed[code], packs="all", slice="all", source="forecast")
        values[code] = float(row["top1"])
    quantities.append(
        ("f", "Sealed", "Ranking, opening-pick top-1, all drafters", "pct", values, [])
    )
    return quantities


def table_forecast(model, tables, sealed, macros):
    rows, records = [], []
    code = NEXT_SET["code"]
    for letter, tag, label, unit, values, notes in forecast_quantities(
        model, tables, sealed
    ):
        fmt = (
            (lambda x: fmt_pct(x)) if unit == "pct" else (lambda x: fmt_pct(x, 2, True))
        )
        observed = [values[c] for c in UNSEEN if c in values]
        mean = float(np.mean(observed))
        record = {
            "quantity": letter,
            "label": label,
            "unit": unit,
            **{c.lower(): values.get(c) for c in UNSEEN},
            "n": len(observed),
            "mean": mean,
            "notes": ". ".join(notes),
        }
        cells = [f"({letter}) {label}"] + [
            fmt(values[c]) if c in values else "--" for c in UNSEEN
        ]
        cells.append(fmt(mean))
        for c in UNSEEN:
            if c in values:
                macros.add(
                    f"oos{code}{tag}{c}",
                    fmt(values[c]),
                    f"NAU forecast input ({letter}), {c}",
                )
        macros.add(
            f"oos{code}{tag}Mean",
            fmt(mean),
            f"NAU forecast ({letter}), mean of observed",
        )
        if len(observed) == len(UNSEEN):
            interval = prediction_interval(observed)
            signs = sign_pattern(observed)
            record.update(
                {
                    k: interval[k]
                    for k in ("sd", "t", "inflation", "half_width", "lo", "hi")
                }
            )
            record["signs"] = signs
            cells += [
                fmt_pct(interval["sd"]),
                f"[{fmt(interval['lo'])}, {fmt(interval['hi'])}]",
                "agree" if signs != "mixed" else "disagree",
            ]
            macros.add(
                f"oos{code}{tag}SD",
                fmt_pct(interval["sd"]),
                f"NAU forecast ({letter}), sample SD, points",
            )
            macros.add(
                f"oos{code}{tag}Lo",
                fmt(interval["lo"]),
                f"NAU forecast ({letter}), 80% low",
            )
            macros.add(
                f"oos{code}{tag}Hi",
                fmt(interval["hi"]),
                f"NAU forecast ({letter}), 80% high",
            )
            macros.add(
                f"oos{code}{tag}HalfWidth",
                fmt_pct(interval["half_width"]),
                f"NAU forecast ({letter}), interval half width, points",
            )
        else:
            record["signs"] = sign_pattern(observed)
            cells += ["--", "no interval", "--"]
        records.append(record)
        rows.append(cells)
    t = prediction_interval([0.0, 1.0, 2.0])["t"]
    macros.add(
        f"oos{code}TQuantile", fmt_fixed(t, 3), "t(0.90, 2), the interval multiplier"
    )
    macros.add(f"oos{code}Name", tex_escape(NEXT_SET["name"]), "next set name")
    macros.add(
        f"oos{code}Release", NEXT_SET["release"], "next set tabletop release date"
    )
    frame = pd.DataFrame(records)
    notes = [f"({r['quantity']}) {r['notes']}." for r in records if r["notes"]]
    mixed = [f"({r['quantity']})" for r in records if r["signs"] == "mixed"]
    note = (
        "Observed values for the three unseen sets and an 80\\% prediction interval for "
        f"one new set ({code}). With $n$ observed values, mean $\\bar x$ and sample "
        "standard deviation $s$, the interval is $\\bar x \\pm t_{0.90,\\,n-1}\\, s "
        f"\\sqrt{{1 + 1/n}}$ under a normal model. Here $n = 3$ and $t_{{0.90,\\,2}} = {t:.3f}$. "
        "Rows (a), (b) and (f) are percentages. Rows (c), (d) and (e) are differences in "
        "percentage points. Row (f) has two values (HOB and FRA), so it gives their mean "
        "and no interval. The last column says whether the three values share a sign. "
        + (
            "Values disagree in sign in " + ", ".join(mixed) + ". "
            if mixed
            else "All rows with three values share a sign. "
        )
        + ("Caveats: " + " ".join(notes) if notes else "")
    )
    return Table(
        "t9_nau_forecast",
        "lrrrrrll",
        ["Quantity", "HOB", "FRA", "TRK", "Mean", "SD", "80\\% interval", "Signs"],
        rows,
        frame,
        note,
    )


def table_knockout(src, model, macros):
    summary = src.json(KNOCKOUT / "summary.json", "skill knockout record")
    results = src.csv(KNOCKOUT / "results.csv", "skill knockout results")
    changes = src.csv(
        KNOCKOUT / "first_choice_changes.csv", "skill knockout first-choice changes"
    )
    for name, digest in summary["outputs_sha256"].items():
        if sha256_file(KNOCKOUT / name) != digest:
            raise ValueError(f"knockout {name} differs from its recorded digest")
    rows, records = [], []
    for code in UNSEEN:
        if (
            summary["sets"][code]["baseline_predictions_sha256"]
            != model[code]["summary"]["predictions_sha256"]
        ):
            raise ValueError(f"knockout {code} started from other predictions")
        base = one_row(model[code]["metrics"], slice="all", picks="all_picks")
        for index, (condition, label) in enumerate(KNOCKOUT_CONDITIONS.items()):
            row = one_row(results, set=code, population="all", condition=condition)
            if condition == "A_true":
                check_close(
                    f"knockout {code} A top-1", float(row["top1"]), float(base["top1"])
                )
            diff = condition != "A_true"
            records.append(
                {
                    k: row[k]
                    for k in (
                        "set",
                        "condition",
                        "n_picks",
                        "n_drafts",
                        "top1",
                        "log_loss",
                        "d_top1",
                        "d_top1_se",
                        "d_top1_lo",
                        "d_top1_hi",
                        "d_log_loss",
                        "d_log_loss_se",
                        "d_log_loss_lo",
                        "d_log_loss_hi",
                    )
                }
            )
            rows.append(
                [
                    code if index == 0 else "",
                    label,
                    fmt_pct(row["top1"]),
                    fmt_pct(row["d_top1"], 3, True) if diff else "--",
                    fmt_pct(row["d_top1_se"], 3) if diff else "--",
                    fmt_fixed(row["log_loss"], 4),
                    fmt_fixed(row["d_log_loss"], 4, True) if diff else "--",
                    fmt_fixed(row["d_log_loss_se"], 5) if diff else "--",
                ]
            )
            p = f"oos{code}Skill{label}"
            macros.add(
                p + "TopOne",
                fmt_pct(row["top1"]),
                f"{code} all picks, {label} inputs, top-1",
            )
            macros.add(
                p + "LogLoss",
                fmt_fixed(row["log_loss"], 4),
                f"{code} all picks, {label} inputs, log loss",
            )
            if diff:
                macros.add(
                    p + "DTopOne",
                    fmt_pct(row["d_top1"], 3, True),
                    f"{code} {label} minus true, top-1 points",
                )
                macros.add(
                    p + "DTopOneSE",
                    fmt_pct(row["d_top1_se"], 3),
                    f"{code} {label} minus true, top-1 SE points",
                )
                macros.add(
                    p + "DLogLoss",
                    fmt_fixed(row["d_log_loss"], 4, True),
                    f"{code} {label} minus true, log loss",
                )
                macros.add(
                    p + "DLogLossSE",
                    fmt_fixed(row["d_log_loss_se"], 5),
                    f"{code} {label} minus true, log loss SE",
                )
                change = one_row(
                    changes, set=code, population="all", condition=condition
                )
                macros.add(
                    p + "FirstChoiceChanged",
                    fmt_pct(change["first_choice_changed"], 1),
                    f"{code} {label} inputs, share of picks whose first choice changes",
                )
        rows.append(MIDRULE)
    rows.pop()
    note = (
        "All picks of each set. True gives every pick its own drafter's win-rate and "
        "games buckets. Permuted gives each draft the pair of another draft of the same "
        "set, drawn by a fixed shuffle. Constant gives every pick the most common pair of "
        "the set. Differences are condition minus true on the same picks, with standard "
        "errors from 1,000 bootstrap resamples of whole drafts. Top-1 columns are in "
        "percent and percentage points, log loss in nats per pick. The test measures "
        "how much the trained model relies on its two skill inputs. It does not show how "
        "a model trained without them would score."
    )
    return Table(
        "t10_skill_inputs",
        "llrrrrrr",
        ["Set", "Inputs", "Top-1", "Diff.", "SE", "Log loss", "Diff.", "SE"],
        rows,
        pd.DataFrame(records),
        note,
    )


# -- the public record -------------------------------------------------------


def tex_file(name):
    """A file name in typewriter type that may break after a dot or an underscore."""
    out = []
    for part in re.split(r"([._])", str(name)):
        out.append(tex_escape(part) + (r"\allowbreak{}" if part in (".", "_") else ""))
    return r"\texttt{" + "".join(out) + "}"


def utc_time(text):
    """'2026-08-09T23:33:45+00:00' -> '2026-08-09 23:33:45 UTC'."""
    stamp = datetime.datetime.fromisoformat(text)
    if stamp.tzinfo is None:
        raise ValueError(f"time without a zone: {text}")
    return stamp.astimezone(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def ranking_manifests(src, meta, sealed_summaries):
    """The manifests of the HOB and FRA rankings, checked against the model and the scoring."""
    manifests = {
        "HOB": src.json(
            HOB_MANIFEST, "HOB ranking manifest (published with the ranking)"
        ),
        "FRA": src.json(FRA_MANIFEST, "FRA ranking manifest"),
    }
    named = {
        "HOB": (
            manifests["HOB"]["provenance"]["model_checkpoint_sha256"],
            manifests["HOB"]["provenance"]["feature_manifest_content_hash"],
        ),
        "FRA": (
            manifests["FRA"]["checkpoint_sha256"],
            manifests["FRA"]["feature_manifest_content_hash"],
        ),
    }
    if sha256_file(FRA_MANIFEST) != FRA_MANIFEST_PUBLIC["sha256"]:
        raise ValueError("the FRA manifest is not the one published with the ranking")
    for code in SEALED_SETS:
        if named[code] != (meta["checkpoint_sha256"], meta["manifest_hash"]):
            raise ValueError(f"the {code} ranking names another model")
        published = manifests[code]["outputs"][f"{code.lower()}_p1p1_forecast.csv"]
        if published != sealed_summaries[code]["forecast_sha256"]:
            raise ValueError(f"the {code} ranking scored is not the ranking published")
    return manifests


def draft_file(src, code, record):
    """Public name, digest, Last-Modified date and retrieval date of a scored draft file."""
    if code == "HOB" and record.get("input") is None:
        forecast = src.json(HOB_OOS / "forecast_summary.json", "HOB September record")
        drafts = forecast["inputs"]["drafts"]
        if drafts["sha256"] != record["drafts_sha256"]:
            raise ValueError("HOB September record names another draft file")
        download = drafts["download"]
        return {
            "file": download["url"].rsplit("/", 1)[-1],
            "sha256": drafts["sha256"],
            "last_modified": http_date(download["last_modified"]),
            "retrieved": download["retrieved_at_utc"][:10],
            "kept": "",
        }
    source = record["input"]
    if source["sha256"] != record["drafts_sha256"]:
        raise ValueError(f"{code}: the scoring record names two draft files")
    if "derived_from" in source:
        origin = source["derived_from"]
        return {
            "file": origin["file"],
            "sha256": origin["sha256"],
            "last_modified": http_date(origin["last_modified"]),
            "retrieved": origin["fetched_at"][:10],
            "kept": "Premier Draft rows kept. ",
        }
    return {
        "file": source["url"].rsplit("/", 1)[-1],
        "sha256": source["sha256"],
        "last_modified": http_date(source["last_modified"]),
        "retrieved": source["retrieved_at"][:10],
        "kept": "",
    }


def table_record(src, meta, model, trad, manifests, week_sets):
    rows, records = [], []

    def add(item, where, digest, dates):
        records.append({"item": item, "where": where, "sha256": digest, "dates": dates})
        rows.append([item, where, tex_digest(digest), dates])

    for code in SEALED_SETS:
        name = f"{code.lower()}_p1p1_forecast.csv"
        public = PUBLIC_RANKINGS[code]
        add(
            f"{code} ranking",
            f"{tex_file(name)}, {public['where']} of {RANKING_REPOSITORY}",
            manifests[code]["outputs"][name],
            f"Generated {utc_time(manifests[code]['generated_at_utc'])}. Public "
            f"{public['public']}. First draft in the data {week_sets[code]['first_date']}.",
        )
    add(
        "HOB manifest",
        f"{tex_file(HOB_MANIFEST.name)}, {PUBLIC_RANKINGS['HOB']['where']}",
        sha256_file(HOB_MANIFEST),
        "",
    )
    add(
        "FRA manifest",
        f"{tex_file(FRA_MANIFEST_PUBLIC['name'])}, {PUBLIC_RANKINGS['FRA']['where']}",
        sha256_file(FRA_MANIFEST),
        "",
    )
    add(
        "Model checkpoint",
        "Named in both ranking manifests",
        meta["checkpoint_sha256"],
        f"Exported {meta['exported_at'][:10]}.",
    )
    add(
        "Feature manifest", "Named in both ranking manifests", meta["manifest_hash"], ""
    )
    for code in UNSEEN:
        scored = [("Premier", model[code]["summary"])]
        if code in TRAD_SETS:
            scored.append(("Traditional", trad[code]["summary"]))
        for label, record in scored:
            info = draft_file(src, code, record)
            add(
                f"{code} {label} Draft",
                f"17Lands {tex_file(info['file'])}",
                info["sha256"],
                f"{info['kept']}Last-Modified {info['last_modified']}. "
                f"Retrieved {info['retrieved']}.",
            )
    note = (
        "SHA-256 digest of each file. The rankings and their manifests are public at "
        f"{RANKING_REPOSITORY}. Generated is the time written in the ranking's manifest. "
        "Public is the creation time of the HOB tag and the publication time of the FRA "
        "release, as GitHub records them. "
        "First draft in the data is the earliest draft date in the set's 17Lands Premier "
        "Draft file. Draft files are the 17Lands public files scored in this paper, with "
        "the Last-Modified date the server gave and the date of download. TRK has no "
        "separate Premier Draft file, so its Premier Draft rows are taken from the "
        "combined Premier and Contender file."
    )
    colspec = (
        r"L{0.14\textwidth}L{0.27\textwidth}L{0.29\textwidth}" r"L{0.22\textwidth}"
    )
    return Table(
        "t11_record",
        colspec,
        ["Record", "Public file", "SHA-256", "Dates"],
        rows,
        pd.DataFrame(records),
        note,
    )


# -- numbers the prose quotes ------------------------------------------------


def numbers_model(meta, manifests, model, trad, macros):
    """The model's size and date, one-decimal headline figures and their comparisons."""
    training = manifests["HOB"]["provenance"]["training"]
    check_close(
        "validation top-1 in the HOB manifest",
        float(training["best_internal_val_top1"]),
        float(meta["checkpoint_val_top1"]),
    )
    macros.add(
        "oosModelDate", long_date(meta["exported_at"]), "date the model was exported"
    )
    macros.add(
        "oosModelFeatures",
        fmt_int(meta["feat_dim"]),
        "numbers per card the model reads",
    )
    macros.add("oosModelWidth", fmt_int(meta["d_model"]), "model width d")
    macros.add(
        "oosModelParamsMillions",
        fmt_fixed(training["n_params"] / 1e6, 1),
        "network parameters, millions",
    )
    macros.add(
        "oosFitPicksMillions",
        fmt_fixed(training["fit_picks"] / 1e6, 1),
        "training picks, millions",
    )
    val = float(meta["checkpoint_val_top1"])
    macros.add(
        "oosValTopOne", fmt_pct(val), "top-1 on held-out drafts of the training sets"
    )
    whole = {
        c: one_row(model[c]["metrics"], slice="all", picks="all_picks") for c in UNSEEN
    }
    for code, row in whole.items():
        macros.add(
            f"oos{code}TopOneRound",
            fmt_pct(row["top1"], 1),
            f"{code} all drafters, all picks, top-1, one decimal",
        )
    gaps = [val - float(row["top1"]) for row in whole.values()]
    macros.add(
        "oosValGapMin",
        fmt_pct(min(gaps), 1),
        "validation top-1 minus unseen top-1, smallest",
    )
    macros.add(
        "oosValGapMax",
        fmt_pct(max(gaps), 1),
        "validation top-1 minus unseen top-1, largest",
    )
    macros.add(
        "oosChanceRound",
        value_range([float(r["random_top1"]) for r in whole.values()]),
        "uniform chance on all picks of the unseen sets, one decimal",
    )
    total = sum(int(model[c]["summary"]["scored_rows"]) for c in UNSEEN)
    macros.add(
        "oosTotalPicksMillions",
        fmt_fixed(total / 1e6, 1),
        "picks over the three unseen sets, millions",
    )
    for code, value in DEVELOPMENT["top1"].items():
        macros.add(
            f"oosDev{code}TopOne", fmt_pct(value), f"{code} top-1 of the 29-set model"
        )
    dev = DEVELOPMENT["top1"].values()
    macros.add(
        "oosDevTopOneMin",
        fmt_pct(min(dev), 1),
        "lowest development-set top-1, one decimal",
    )
    macros.add(
        "oosDevTopOneMax",
        fmt_pct(max(dev), 1),
        "highest development-set top-1, one decimal",
    )
    ece = DEVELOPMENT["non_forced_ece"].values()
    macros.add(
        "oosDevECEMin",
        fmt_pct(min(ece)),
        "lowest development-set non-forced ECE, points",
    )
    macros.add(
        "oosDevECEMax",
        fmt_pct(max(ece)),
        "highest development-set non-forced ECE, points",
    )
    for code in TRAD_SETS:
        row = one_row(trad[code]["metrics"], slice="all", picks="all_picks")
        macros.add(
            f"oos{code}TradMinusPremier",
            fmt_pct(float(row["top1"]) - float(whole[code]["top1"]), 2, True),
            f"{code} Traditional minus Premier Draft top-1, all drafters, points",
        )


def numbers_position(model, macros):
    """Top-1 at the first pick of each pack, at its lowest point and at the last free pick."""
    frames = []
    for code in UNSEEN:
        part = model[code]["by_position"]
        frames.append(part[(part["slice"] == "all") & (part["picks"] == "all_picks")])
    data = pd.concat(frames, ignore_index=True)
    free = data[data["random_top1"] < 1.0 - 1e-9]
    last = free.groupby(["set", "pack_number"])["pick_number"].transform("max")
    first = free[free["pick_number"] == 0]
    final = free[free["pick_number"] == last]
    lows = free.loc[free.groupby(["set", "pack_number"])["top1"].idxmin()]
    for tag, part, what in (
        ("First", first, "first pick of a pack"),
        ("Low", lows, "lowest point of a pack"),
        ("Last", final, "last non-forced pick of a pack"),
    ):
        macros.add(
            f"oosPosition{tag}Min",
            fmt_pct(part["top1"].min(), 1),
            f"top-1 at the {what}, lowest over sets and packs",
        )
        macros.add(
            f"oosPosition{tag}Max",
            fmt_pct(part["top1"].max(), 1),
            f"top-1 at the {what}, highest over sets and packs",
        )
    macros.add(
        "oosPositionLowPicks",
        or_words(str(p + 1) for p in sorted(set(lows["pick_number"]))),
        "picks within the pack where top-1 is lowest",
    )
    macros.add(
        "oosChancePickOne",
        fmt_pct(first["random_top1"].mean(), 1),
        "uniform chance at the first pick of a pack",
    )
    macros.add(
        "oosChanceLastFree",
        fmt_pct(final["random_top1"].mean(), 1),
        "uniform chance at the last non-forced pick",
    )
    wide = free.pivot_table(
        index=["pack_number", "pick_number"], columns="set", values="top1"
    )
    lowest = wide.idxmin(axis=1).value_counts()
    macros.add(
        "oosPositionsFree",
        fmt_int(len(wide)),
        "non-forced positions in the three packs",
    )
    for code in UNSEEN:
        macros.add(
            f"oosPosition{code}Lowest",
            fmt_int(int(lowest.get(code, 0))),
            f"non-forced positions where {code} has the lowest top-1 of the three",
        )


def numbers_weeks(tables, week_sets, macros):
    """Changes in top-1 from week to week, on the unseen and on the trained sets."""
    frame = tables["top1_by_week"]
    shown = frame[frame["week"].le(MAX_WEEK)]
    trained = [s for s in week_order(week_sets) if s not in UNSEEN]

    def top(code, week):
        hit = shown[(shown["set"] == code) & (shown["week"] == week)]
        return float(hit.iloc[0]["top1"]) if len(hit) == 1 else None

    def add_range(name, values, what):
        if sign_pattern(values) != "positive":
            raise ValueError(f"{name}: not every value is positive: {values}")
        macros.add(name + "Min", fmt_pct(min(values), 1), what + ", smallest, points")
        macros.add(name + "Max", fmt_pct(max(values), 1), what + ", largest, points")

    add_range(
        "oosTrainedRiseWeekTwo",
        [top(c, 2) - top(c, 1) for c in trained if top(c, 2) is not None],
        "trained sets, top-1 in week 2 minus week 1",
    )
    add_range(
        "oosTrainedRiseWeekThree",
        [top(c, 3) - top(c, 1) for c in trained if top(c, 3) is not None],
        "trained sets, top-1 in week 3 minus week 1",
    )
    add_range(
        "oosUnseenDropWeekThree",
        [top(c, 1) - top(c, 3) for c in UNSEEN],
        "unseen sets, top-1 in week 1 minus week 3",
    )
    spreads = []
    for code in trained:
        later = shown[(shown["set"] == code) & (shown["week"] >= 3)]["top1"]
        if len(later) >= 2:
            spreads.append(float(later.max() - later.min()))
    macros.add(
        "oosTrainedFlatMax",
        fmt_pct(max(spreads), 1),
        "largest range of a trained set's weekly top-1 from week 3 on, points",
    )
    full = shown[~shown["partial"].astype(bool)]
    macros.add(
        "oosWeekSEMax",
        fmt_pct(full["top1_se"].max()),
        "largest standard error of top-1 in a full week, points",
    )


def numbers_first_pick(tables, macros):
    """The first-pick gap between the frozen model and the pick-rate tables."""
    frame = tables["first_pick_by_week"]
    frame = frame[frame["n_dates"] >= MIN_FIRST_PICK_DATES]
    unseen = frame[frame["set"].isin(UNSEEN)]
    own = unseen["own_week_top1"] - unseen["draftfm_top1_score_half"]
    later = unseen["week"] >= 2
    frozen = (unseen["week1_frozen_top1"] - unseen["draftfm_top1_score_half"])[later]
    if not ((own > 0).all() and (frozen > 0).all()):
        raise ValueError("a pick-rate table trails the model on an unseen set")
    macros.add(
        "oosFirstPickOwnLeadMin",
        fmt_pct(own.min(), 1),
        "own-week table minus model at the first pick, unseen sets, smallest",
    )
    macros.add(
        "oosFirstPickOwnLeadMax",
        fmt_pct(own.max(), 1),
        "own-week table minus model at the first pick, unseen sets, largest",
    )
    macros.add(
        "oosFirstPickFrozenLeadMin",
        fmt_pct(frozen.min(), 1),
        "week-1 table minus model from week 2 on, unseen sets, smallest",
    )
    macros.add(
        "oosFirstPickFrozenLeadMax",
        fmt_pct(frozen.max(), 1),
        "week-1 table minus model from week 2 on, unseen sets, largest",
    )
    # Rounded down, so that the prose can say "at least".
    macros.add(
        "oosFirstPickFrozenShareMin",
        fmt_fixed(math.floor(100 * (frozen / own[later]).min()), 0),
        "smallest share of the own-week lead that the week-1 table keeps, percent, rounded down",
    )
    trained = frame[~frame["set"].isin(UNSEEN)]
    gap = (trained["own_week_top1"] - trained["draftfm_top1_score_half"]).abs()
    macros.add(
        "oosFirstPickTrainedGapMax",
        fmt_pct(gap.max(), 1),
        "largest gap between model and own-week table on the trained sets, points",
    )
    macros.add(
        "oosFirstPickTrainedSets",
        join_words(dict.fromkeys(trained["set"])),
        "trained sets with first-pick rows",
    )
    for row in unseen.itertuples():
        if math.isfinite(row.own_week_equal_n_top1):
            macros.add(
                f"oos{row.set}FirstPickWeek{week_word(row.week)}EqualN",
                fmt_pct(row.own_week_equal_n_top1, 1),
                f"{row.set} first pick week {row.week}, own-week table on equal drafts",
            )
    # Over the weeks with an equal-draft refit, the refit never falls below its week-1
    # level, while the model falls on the same packs. The prose states both.
    drops = []
    for code in UNSEEN:
        part = unseen[unseen["set"] == code].sort_values("week")
        part = part[part["own_week_equal_n_top1"].map(math.isfinite)]
        if part.empty or part["week"].iloc[0] != 1:
            raise ValueError(f"{code} has no equal-draft refit in week 1")
        if (
            part["own_week_equal_n_top1"] < part["own_week_equal_n_top1"].iloc[0]
        ).any():
            raise ValueError(
                f"{code}: an equal-draft refit falls below its week-1 level"
            )
        drop = (
            part["draftfm_top1_score_half"].iloc[0]
            - part["draftfm_top1_score_half"].iloc[-1]
        )
        if not drop > 0:
            raise ValueError(
                f"{code}: the model does not fall over the equal-draft weeks"
            )
        drops.append(drop)
    macros.add(
        "oosFirstPickModelDropMin",
        fmt_pct(min(drops), 1),
        "model's first-pick fall from week 1 to the last equal-draft week, smallest, points",
    )
    macros.add(
        "oosFirstPickModelDropMax",
        fmt_pct(max(drops), 1),
        "model's first-pick fall from week 1 to the last equal-draft week, largest, points",
    )
    macros.add(
        "oosFirstPickChance",
        value_range(frame["uniform_chance_score_half"]),
        "uniform chance on first-pick packs",
    )


def numbers_rankings(src, manifests, sealed_summaries, week_sets, macros):
    """Ranking sizes and dates, and the HOB comparison with the reviews."""
    for code in SEALED_SETS:
        forecast = sealed_summaries[code]["forecast"]
        macros.add(
            f"oos{code}RankingNames",
            fmt_int(forecast["rows"]),
            f"{code} names in the ranking",
        )
        macros.add(
            f"oos{code}RankingScored",
            fmt_int(forecast["scored_cards"]),
            f"{code} ranked names other than basic lands",
        )
        macros.add(
            f"oos{code}RankingPublic",
            long_date(PUBLIC_RANKINGS[code]["public"]),
            f"{code} ranking, date it became public",
        )
        macros.add(
            f"oos{code}RankingGenerated",
            long_date(manifests[code]["generated_at_utc"]),
            f"{code} ranking, date it was generated (UTC)",
        )
        metrics = pd.read_csv(FIRST_PICK / code.lower() / "metrics.csv")
        row = one_row(metrics, packs="all", slice="all", source="forecast")
        macros.add(
            f"oos{code}RankingRound",
            fmt_pct(row["top1"], 1),
            f"{code} ranking, opening-pick top-1, all drafters, one decimal",
        )
        row = one_row(metrics, packs="all", slice="expert", source="forecast")
        macros.add(
            f"oos{code}RankingExpRound",
            fmt_pct(row["top1"], 1),
            f"{code} ranking, opening-pick top-1, experienced drafters, one decimal",
        )
    for code in UNSEEN:
        macros.add(
            f"oos{code}FirstDateLong",
            long_date(week_sets[code]["first_date"]),
            f"{code} first draft date, long form",
        )
    fra = manifests["FRA"]
    if fra["n_unique"] != sealed_summaries["FRA"]["forecast"]["rows"]:
        raise ValueError("the FRA manifest and the scored ranking differ in size")
    macros.add(
        "oosFRARankingMain",
        fmt_int(fra["n_by_set"]["fra"]),
        "FRA names from the main set, basic lands included",
    )
    macros.add(
        "oosFRARankingGuests",
        fmt_int(fra["n_by_set"]["spg"]),
        "FRA Special Guests names",
    )
    metrics = pd.read_csv(FIRST_PICK / "fra" / "metrics.csv")
    lead = one_row(metrics, packs="all", slice="all", source="rarity_first")[
        "forecast_minus_source"
    ]
    if not lead > 0:
        raise ValueError("the FRA ranking does not lead rarity first")
    macros.add(
        "oosFRARankingLeadRarityFirst",
        fmt_pct(lead, 2),
        "FRA ranking minus rarity first, all drafters, points, unsigned",
    )
    headline = src.csv(HOB_OOS / "headline.csv", "HOB September headline")
    shared = src.csv(HOB_OOS / "shared_p1p1.csv", "HOB September shared packs")
    september = src.json(HOB_OOS / "forecast_summary.json", "HOB September record")
    macros.add(
        "oosReviewBootstrapResamples",
        fmt_int(september["bootstrap"]["replicates"]),
        "bootstrap resamples of drafts in the September review comparison",
    )
    macros.add(
        "oosHOBRankingSharedRound",
        fmt_pct(one_row(headline, source="draftfm")["all_players"], 1),
        "HOB ranking, all drafters, shared packs, one decimal",
    )
    reviews = headline[headline["source"].isin(REVIEWS)]
    if len(reviews) != len(REVIEWS) or APP_ORDER not in set(headline["source"]):
        raise ValueError("the September headline lacks a review or the app order")
    macros.add(
        "oosReviewsAllMin",
        fmt_pct(reviews["all_players"].min(), 1),
        "lowest review, HOB opening picks, all drafters, one decimal",
    )
    macros.add(
        "oosReviewsAllMax",
        fmt_pct(reviews["all_players"].max(), 1),
        "highest review, HOB opening picks, all drafters, one decimal",
    )
    for row in shared.itertuples():
        tag = "All" if row.population == "all" else "Exp"
        name = f"oosLead{camel(row.source)}{tag}"
        what = f"HOB ranking minus {row.source}, {row.population}, shared packs"
        macros.add(name, fmt_pct(row.delta, 1, True), what + ", points")
        macros.add(name + "Lo", fmt_pct(row.delta_ci_low, 1, True), what + ", 95% low")
        macros.add(
            name + "Hi", fmt_pct(row.delta_ci_high, 1, True), what + ", 95% high"
        )
    leads = shared[shared["population"] == "all"]
    if not (leads["delta_ci_low"] > 0).all():
        raise ValueError("an interval of the all-drafter leads reaches zero")
    macros.add(
        "oosLeadAllMin",
        fmt_pct(leads["delta"].min(), 1),
        "smallest lead of the HOB ranking, all drafters, points",
    )
    macros.add(
        "oosLeadAllMax",
        fmt_pct(leads["delta"].max(), 1),
        "largest lead of the HOB ranking, all drafters, points",
    )
    ahead = shared[(shared["population"] == "expert") & (shared["delta_ci_high"] < 0)]
    if list(ahead["source"]) != ["limited_level_ups"]:
        raise ValueError(
            f"experienced sources ahead of the ranking: {list(ahead['source'])}"
        )
    llu = ahead.iloc[0]
    macros.add(
        "oosLimitedLevelUpsExpAhead",
        fmt_pct(-llu["delta"], 1),
        "Limited Level-Ups minus the HOB ranking, experienced, points",
    )
    macros.add(
        "oosLimitedLevelUpsExpAheadLo", fmt_pct(-llu["delta_ci_high"], 1), "its 95% low"
    )
    macros.add(
        "oosLimitedLevelUpsExpAheadHi", fmt_pct(-llu["delta_ci_low"], 1), "its 95% high"
    )


def numbers_skill(src, macros):
    """How far agreement falls when the skill inputs are permuted or held constant."""
    results = src.csv(KNOCKOUT / "results.csv", "skill knockout results")
    changes = src.csv(
        KNOCKOUT / "first_choice_changes.csv", "skill knockout first-choice changes"
    )
    for condition, label in (("B_permuted", "Permuted"), ("C_constant", "Constant")):
        part = results[
            (results["population"] == "all") & (results["condition"] == condition)
        ]
        drop = -part["d_top1"]
        if len(part) != len(UNSEEN) or not (drop > 0).all():
            raise ValueError(
                f"knockout {condition}: expected a drop on every unseen set"
            )
        macros.add(
            f"oosSkill{label}DropMin",
            fmt_pct(drop.min()),
            f"{label} inputs, smallest drop in top-1",
        )
        macros.add(
            f"oosSkill{label}DropMax",
            fmt_pct(drop.max()),
            f"{label} inputs, largest drop in top-1",
        )
    shown = changes["condition"].isin(["B_permuted", "C_constant"])
    changed = changes[(changes["population"] == "all") & shown]["first_choice_changed"]
    if len(changed) != 2 * len(UNSEEN):
        raise ValueError("knockout first-choice changes lack a set or a condition")
    macros.add(
        "oosSkillChangedMin",
        fmt_pct(changed.min(), 1),
        "share of picks whose first choice changes, smallest",
    )
    macros.add(
        "oosSkillChangedMax",
        fmt_pct(changed.max(), 1),
        "share of picks whose first choice changes, largest",
    )


def numbers_design(by_week_summary, sealed_summaries, model, macros):
    """Windows, thresholds and sample sizes that the prose states."""
    if by_week_summary["window_days"] != WINDOW_DAYS:
        raise ValueError("the by-week record uses another window")
    macros.add("oosWindowDays", fmt_int(WINDOW_DAYS), "days in the same window")
    macros.add(
        "oosWindowLastDay",
        fmt_int(WINDOW_DAYS - 1),
        "last day index of the same window",
    )
    macros.add(
        "oosPartialMinDates",
        fmt_int(by_week_summary["min_dates"]),
        "dates in a full week",
    )
    macros.add(
        "oosPartialMinPicks",
        fmt_int(by_week_summary["min_picks"]),
        "picks in a full week, at least",
    )
    macros.add(
        "oosFitMinAppearances",
        fmt_int(by_week_summary["min_appearances"]),
        "fit appearances a card needs for a pick rate",
    )
    minimum = {s["card_table"]["minimum_count"] for s in sealed_summaries.values()}
    if len(minimum) != 1:
        raise ValueError("the two rankings use different card-table minimums")
    macros.add(
        "oosObservedMinOffered",
        fmt_int(minimum.pop()),
        "opening packs a card needs for an observed rank",
    )
    macros.add(
        "oosExpWinRate",
        f"{evalproto.EXPERT_WR_BUCKET:.2f}",
        "experienced: win-rate bucket at least",
    )
    macros.add(
        "oosExpGames",
        fmt_int(evalproto.EXPERT_GAMES_BUCKET),
        "experienced: games bucket at least",
    )
    replicates = {model[c]["summary"]["bootstrap_replicates"] for c in UNSEEN}
    replicates |= {s["bootstrap_replicates"] for s in sealed_summaries.values()}
    if len(replicates) != 1:
        raise ValueError(f"bootstrap replicates differ: {replicates}")
    macros.add(
        "oosBootstrapResamples",
        fmt_int(replicates.pop()),
        "bootstrap resamples of drafts",
    )
    macros.add(
        "oosIntervalLevel",
        fmt_fixed(100 * INTERVAL_LEVEL, 0),
        "forecast interval level, percent",
    )
    macros.add(
        f"oos{NEXT_SET['code']}ReleaseLong",
        long_date(NEXT_SET["release"]),
        "next set tabletop release date, long form",
    )
    macros.add(
        f"oos{NEXT_SET['code']}ArenaLong",
        long_date(NEXT_SET["arena"]),
        "next set MTG Arena release date, long form",
    )


# -- figures -----------------------------------------------------------------


def figure_style():
    import matplotlib

    matplotlib.use("pdf")
    return {
        "font.family": "serif",
        "font.serif": ["STIX Two Text", "Times New Roman", "Times", "DejaVu Serif"],
        "mathtext.fontset": "stix",
        "font.size": 8.5,
        "axes.labelsize": 8.5,
        "xtick.labelsize": 7.5,
        "ytick.labelsize": 7.5,
        "legend.fontsize": 7.5,
        "axes.edgecolor": "#a0a0a0",
        "axes.linewidth": 0.6,
        "axes.labelcolor": "#222222",
        "xtick.color": "#555555",
        "ytick.color": "#555555",
        "text.color": "#222222",
        "xtick.major.width": 0.6,
        "ytick.major.width": 0.6,
        "xtick.major.size": 2.5,
        "ytick.major.size": 2.5,
        "axes.grid": True,
        "grid.color": "#e8e8e8",
        "grid.linewidth": 0.5,
        "axes.spines.top": False,
        "axes.spines.right": False,
        "legend.frameon": False,
        "pdf.fonttype": 42,
        "lines.linewidth": 1.4,
        "lines.markersize": 3.5,
        "path.simplify": False,
    }


def save_figure(fig, out, name, png_dir=None):
    out.mkdir(parents=True, exist_ok=True)
    fig.savefig(
        out / f"{name}.pdf",
        metadata={
            "CreationDate": None,
            "ModDate": None,
            "Creator": None,
            "Producer": None,
        },
    )
    if png_dir is not None:
        Path(png_dir).mkdir(parents=True, exist_ok=True)
        fig.savefig(Path(png_dir) / f"{name}.png", dpi=200)


def figure_by_position(model, out_data, out_figs, png_dir):
    import matplotlib.pyplot as plt

    frames = []
    for code in UNSEEN:
        part = model[code]["by_position"]
        part = part[(part["slice"] == "all") & (part["picks"] == "all_picks")]
        frames.append(
            part[
                [
                    "set",
                    "pack_number",
                    "pick_number",
                    "n_picks",
                    "top1",
                    "top1_lo",
                    "top1_hi",
                    "random_top1",
                ]
            ]
        )
    data = pd.concat(frames, ignore_index=True)
    chance = data.groupby(["pack_number", "pick_number"])["random_top1"].agg(
        ["mean", "min", "max"]
    )
    spread = float((chance["max"] - chance["min"]).max())
    if spread > 1e-3:
        raise ValueError(f"uniform chance differs across sets by {spread}")
    write_csv(out_data / "f1_top1_by_position.csv", data)
    with plt.rc_context(figure_style()):
        fig, axes = plt.subplots(1, 3, figsize=(6.5, 2.35), sharey=True)
        for pack, ax in enumerate(axes):
            sub = chance.loc[pack].reset_index()
            ax.plot(
                sub["pick_number"] + 1,
                100 * sub["mean"],
                color=GRAY,
                lw=1.0,
                label="Uniform chance",
            )
            for code in UNSEEN:
                part = data[(data["set"] == code) & (data["pack_number"] == pack)]
                ax.plot(
                    part["pick_number"] + 1,
                    100 * part["top1"],
                    color=SET_COLORS[code],
                    marker=SET_MARKERS[code],
                    markeredgecolor="white",
                    markeredgewidth=0.4,
                    label=code,
                )
            ax.set_xticks([1, 5, 10, 14])
            ax.set_xlim(0.5, 14.5)
            ax.set_ylim(0, 102)
            ax.text(
                0.03,
                0.97,
                f"Pack {pack + 1}",
                transform=ax.transAxes,
                va="top",
                ha="left",
                fontsize=7.5,
                color="#555555",
            )
            ax.set_xlabel("Pick within pack")
        axes[0].set_ylabel("Top-1 agreement (%)")
        handles, labels = axes[0].get_legend_handles_labels()
        order = [1, 2, 3, 0]
        fig.legend(
            [handles[i] for i in order],
            [labels[i] for i in order],
            loc="upper center",
            ncol=4,
            bbox_to_anchor=(0.5, 1.0),
        )
        fig.tight_layout(rect=(0, 0, 1, 0.92))
        save_figure(fig, out_figs, "f1_top1_by_position", png_dir)
        plt.close(fig)
    return spread


def figure_by_week(tables, week_sets, out_data, out_figs, png_dir):
    import matplotlib.pyplot as plt

    frame = tables["top1_by_week"]
    shown = frame[frame["week"].le(MAX_WEEK)]
    data = shown[
        [
            "set",
            "sample",
            "week",
            "first_date",
            "last_date",
            "n_dates",
            "partial",
            "picks",
            "top1",
            "top1_se",
        ]
    ]
    write_csv(out_data / "f2_top1_by_week.csv", data)
    trained = [s for s in week_order(week_sets) if s not in UNSEEN]
    ends = {code: data[data["set"] == code].iloc[-1] for code in trained + list(UNSEEN)}
    with plt.rc_context(figure_style()):
        fig, ax = plt.subplots(figsize=(6.5, 2.8))
        for code in trained:
            part = data[data["set"] == code]
            open_ = part["partial"].astype(bool).to_numpy()
            pct = 100 * part["top1"]
            ax.plot(
                part["week"],
                pct,
                color=GRAY,
                ls=(0, (4, 2)),
                lw=1.0,
                label="Trained sets" if code == trained[0] else None,
            )
            ax.plot(
                part["week"][~open_],
                pct[~open_],
                ls="none",
                color=GRAY,
                marker="o",
                markersize=2.5,
            )
            ax.plot(
                part["week"][open_],
                pct[open_],
                ls="none",
                color=GRAY,
                marker="o",
                markersize=2.5,
                markerfacecolor="white",
            )
        for code in UNSEEN:
            part = data[data["set"] == code]
            open_ = part["partial"].astype(bool).to_numpy()
            pct = 100 * part["top1"]
            ax.plot(part["week"], pct, color=SET_COLORS[code])
            ax.plot(
                [],
                [],
                color=SET_COLORS[code],
                marker=SET_MARKERS[code],
                markeredgecolor="white",
                markeredgewidth=0.4,
                label=f"{code} (unseen)",
            )
            ax.plot(
                part["week"][~open_],
                pct[~open_],
                ls="none",
                color=SET_COLORS[code],
                marker=SET_MARKERS[code],
                markeredgecolor="white",
                markeredgewidth=0.4,
            )
            ax.plot(
                part["week"][open_],
                pct[open_],
                ls="none",
                color=SET_COLORS[code],
                marker=SET_MARKERS[code],
                markerfacecolor="white",
                markeredgewidth=1.0,
            )
        # End labels: sets ending in the same week are spread apart vertically.
        for week in sorted({int(e["week"]) for e in ends.values()}):
            codes = [c for c, e in ends.items() if int(e["week"]) == week]
            placed = dodge([100 * float(ends[c]["top1"]) for c in codes], 0.85)
            for code, y in zip(codes, placed):
                unseen = code in UNSEEN
                # A set with one week drawn is labeled on the left, clear of the others.
                left = (data["set"] == code).sum() == 1
                ax.annotate(
                    code,
                    (week, 100 * float(ends[code]["top1"])),
                    xytext=(week - 0.09 if left else week + 0.09, y),
                    textcoords="data",
                    va="center",
                    ha="right" if left else "left",
                    fontsize=7.5 if unseen else 6.5,
                    color=DARK if unseen else "#666666",
                )
        ax.set_xlim(0.5, MAX_WEEK + 0.5)
        ax.set_xticks(range(1, MAX_WEEK + 1))
        ax.set_xlabel("Week since release (open markers: partial week)")
        ax.set_ylabel("Top-1 agreement (%)")
        ax.legend(loc="center right", bbox_to_anchor=(1.0, 0.42))
        fig.tight_layout()
        save_figure(fig, out_figs, "f2_top1_by_week", png_dir)
        plt.close(fig)


def figure_calibration(src, model, prediction_paths, out_data, out_figs, png_dir):
    import matplotlib.pyplot as plt

    frames, checks = [], {}
    for code in UNSEEN:
        record = model[code]["summary"]
        path = src.path(
            prediction_paths[code],
            f"{code} per-pick predictions (private)",
            expect_sha256=record["predictions_sha256"],
        )
        frame = pd.read_parquet(path, columns=["pack_size", "target_rank", "top_prob"])
        if len(frame) != record["scored_rows"]:
            raise ValueError(f"{code} predictions have {len(frame)} rows")
        nf = evalproto.non_forced(frame)
        bins, ece = calibration_bins(nf["top_prob"], nf["target_rank"] == 1)
        row = one_row(model[code]["metrics"], slice="all", picks="non_forced")
        check_close(f"{code} non-forced ECE from bins", ece, float(row["ece"]), 1e-9)
        check_close(
            f"{code} non-forced top-1", evalproto.top1(nf), float(row["top1"]), 1e-12
        )
        check_close(
            f"{code} non-forced mean top probability",
            float(nf["top_prob"].astype(np.float64).mean()),
            float(row["mean_top_prob"]),
            1e-9,
        )
        checks[code] = {
            "non_forced_picks": len(nf),
            "ece_from_bins": ece,
            "ece_metrics_csv": float(row["ece"]),
        }
        bins.insert(0, "set", code)
        frames.append(bins)
    data = pd.concat(frames, ignore_index=True)
    data["gap"] = data["mean_confidence"] - data["agreement"]
    write_csv(out_data / "f3_calibration.csv", data)
    with plt.rc_context(figure_style()):
        fig, (left, right) = plt.subplots(
            1, 2, figsize=(6.5, 2.9), gridspec_kw={"width_ratios": [1, 1.25]}
        )
        left.plot([0, 100], [0, 100], color=GRAY, lw=0.8, label="Perfect calibration")
        for code in UNSEEN:
            part = data[data["set"] == code]
            for ax, y in ((left, part["agreement"]), (right, part["gap"])):
                ax.plot(
                    100 * part["mean_confidence"],
                    100 * y,
                    color=SET_COLORS[code],
                    marker=SET_MARKERS[code],
                    markeredgecolor="white",
                    markeredgewidth=0.4,
                    label=code,
                )
        left.set_xlim(0, 100)
        left.set_ylim(0, 100)
        left.set_aspect("equal")
        left.set_xlabel("Mean top probability in bin (%)")
        left.set_ylabel("Top-1 agreement in bin (%)")
        left.legend(loc="upper left")
        right.axhline(0, color=GRAY, lw=0.8)
        right.set_xlim(0, 100)
        right.set_xlabel("Mean top probability in bin (%)")
        right.set_ylabel("Top probability minus agreement (points)")
        fig.tight_layout()
        save_figure(fig, out_figs, "f3_calibration", png_dir)
        plt.close(fig)
    return checks


def figure_first_pick_fra(tables, out_data, out_figs, png_dir):
    import matplotlib.pyplot as plt

    frame = tables["first_pick_by_week"]
    data = frame[frame["set"] == "FRA"].sort_values("week")[
        [
            "set",
            "week",
            "first_date",
            "last_date",
            "n_dates",
            "partial",
            "score_picks",
            "draftfm_top1_score_half",
            "draftfm_se",
            "own_week_top1",
            "own_week_se",
            "week1_frozen_top1",
            "week1_frozen_se",
        ]
    ]
    write_csv(out_data / "f4_fra_first_pick_by_week.csv", data)
    series = (
        (
            "draftfm_top1_score_half",
            "draftfm_se",
            "DraftFM",
            SET_COLORS["FRA"],
            "s",
            "-",
        ),
        ("own_week_top1", "own_week_se", "Own-week pick-rate table", DARK, "o", "-"),
        (
            "week1_frozen_top1",
            "week1_frozen_se",
            "Week-1 pick-rate table",
            GRAY,
            "D",
            (0, (4, 2)),
        ),
    )
    partial = data["partial"].astype(bool).to_numpy()
    with plt.rc_context(figure_style()):
        fig, ax = plt.subplots(figsize=(6.5, 2.6))
        for column, se, label, color, marker, style in series:
            x = data["week"].to_numpy()
            y = 100 * data[column].to_numpy()
            e = 100 * 1.96 * data[se].to_numpy()
            ax.plot(
                x,
                y,
                color=color,
                ls=style,
                lw=1.3,
                marker=marker,
                markersize=4.5,
                markeredgecolor="white",
                markeredgewidth=0.4,
                label=label,
                zorder=1,
            )
            ax.errorbar(
                x,
                y,
                yerr=e,
                fmt="none",
                ecolor=color,
                elinewidth=0.7,
                capsize=0,
                zorder=2,
            )
            ax.plot(
                x[~partial],
                y[~partial],
                ls="none",
                marker=marker,
                color=color,
                markeredgecolor="white",
                markeredgewidth=0.4,
                markersize=4.5,
                zorder=3,
            )
            ax.plot(
                x[partial],
                y[partial],
                ls="none",
                marker=marker,
                markerfacecolor="white",
                markeredgecolor=color,
                markeredgewidth=0.9,
                markersize=4.5,
                zorder=3,
            )
        ax.set_xticks(data["week"].tolist())
        ax.set_xticklabels(
            [
                f"{w}" + (" (partial)" if p else "")
                for w, p in zip(data["week"], partial)
            ]
        )
        ax.set_xlim(0.7, data["week"].max() + 0.3)
        ax.set_xlabel("Week since release (open markers: partial week)")
        ax.set_ylabel("First-pick top-1 (%)")
        ax.legend(loc="lower center", bbox_to_anchor=(0.5, 1.0), ncol=3)
        fig.tight_layout()
        save_figure(fig, out_figs, "f4_fra_first_pick_by_week", png_dir)
        plt.close(fig)


def figure_notes(out_data, spread, macros):
    """Caption facts for each figure, computed from the CSVs just written."""
    cal = pd.read_csv(out_data / "f3_calibration.csv")
    above = bool((cal["gap"] > 0).all())
    for code in UNSEEN:
        part = cal[cal["set"] == code]
        top = part.loc[part["gap"].idxmax()]
        macros.add(
            f"oos{code}CalMaxGap",
            fmt_pct(top["gap"], 1),
            f"{code} largest calibration gap over the 15 bins, points",
        )
        macros.add(
            f"oos{code}CalMaxGapAt",
            fmt_pct(top["mean_confidence"], 0),
            f"{code} mean top probability of that bin, percent",
        )
    macros.add("oosCalBins", fmt_int(CAL_BINS), "equal-mass calibration bins")
    return {
        "f1_top1_by_position": (
            "Top-1 by pick position over all picks of each unseen set, one panel per pack. "
            "The gray curve is the top-1 of a uniform random pick, averaged over the three "
            f"sets, which differ by at most {100 * spread:.3f} points at any position. The "
            "last pick of each pack is forced."
        ),
        "f2_top1_by_week": (
            "Top-1 over all picks by week since the set's first draft date. Solid lines are "
            "the unseen sets and dashed gray lines the trained sets. Open markers are partial "
            "weeks, with fewer than 7 dates of data or fewer than 20,000 picks."
        ),
        "f3_calibration": (
            f"Non-forced picks of each unseen set in {CAL_BINS} equal-mass bins of the "
            "model's top probability. Left: top-1 agreement against mean top probability, "
            "with the diagonal of perfect calibration. Right: mean top probability minus "
            "agreement. "
            + (
                "Every bin of every set lies below the diagonal, so the non-forced ECE equals "
                "the mean top probability minus top-1, row (e) of Table 9. "
                if above
                else ""
            )
            + "The bins are cut as for the published ECE and reproduce its non-forced value "
            "for each set."
        ),
        "f4_fra_first_pick_by_week": (
            "FRA first picks (pack 1, pick 1) on the score half of each week's drafts. "
            "The pick-rate tables are fit on the other half, of "
            "the same week or of week 1. Bars are 95\\% intervals, 1.96 standard errors. "
            "Open markers are partial weeks."
        ),
    }


# -- main --------------------------------------------------------------------


def default_predictions():
    return {
        "HOB": ROOT / "data/forecast_20260919/hob/model/predictions.parquet",
        "FRA": paths.DATA_ROOT / "eval/FRA/PremierDraft/predictions.parquet",
        "TRK": paths.DATA_ROOT / "eval/TRK/PremierDraft/predictions.parquet",
    }


def parse_predictions(items):
    out = default_predictions()
    for item in items or ():
        code, _, path = item.partition("=")
        if code.upper() not in UNSEEN or not path:
            raise ValueError(
                f"--predictions wants SET=PATH with SET in {UNSEEN}: {item}"
            )
        out[code.upper()] = Path(path)
    return out


def build(out_data, out_figs, prediction_paths, png_dir=None):
    src = Sources()
    macros = Macros()
    script = Path(__file__).resolve()
    meta, train = training_sets(src)
    model = load_model_results(src)
    trad = load_trad(src)
    by_week_summary, week_sets, tables = load_by_week(src, model)
    for code, entry in week_sets.items():
        if entry["sample"] == "in" and code not in train:
            raise ValueError(
                f"{code} is labeled in sample but is not in the training list"
            )
    if by_week_summary["checkpoint_sha256"] != meta["checkpoint_sha256"]:
        raise ValueError("by-week tables come from another checkpoint")
    for code in UNSEEN:
        if model[code]["summary"]["checkpoint_sha256"] != meta["checkpoint_sha256"]:
            raise ValueError(f"{code} was scored with another checkpoint")
    for code in UNSEEN:
        whole = one_row(model[code]["metrics"], slice="all", picks="all_picks")
        if week_sets[code]["day_span"] <= WINDOW_DAYS:
            check_close(
                f"{code} same window equals the whole file",
                float(one_row(tables["same_window"], set=code)["top1"]),
                float(whole["top1"]),
            )

    built = [
        table_data(src, model, week_sets, macros, len(train), train[-1]),
        table_headline(model, macros),
        table_same_window(tables, week_sets, macros),
        table_trad(trad, model, macros),
        table_by_week(tables, week_sets, macros),
        table_first_pick_week(tables, week_sets, macros),
    ]
    sealed_table, sealed_summaries = table_sealed(src, macros)
    built.append(sealed_table)
    built.append(table_creators(src, macros))
    built.append(table_cards(src, macros))
    sealed_metrics = {
        c: pd.read_csv(FIRST_PICK / c.lower() / "metrics.csv") for c in SEALED_SETS
    }
    built.append(table_forecast(model, tables, sealed_metrics, macros))
    built.append(table_knockout(src, model, macros))

    out_data.mkdir(parents=True, exist_ok=True)
    for table in built:
        table.write(out_data)

    spread = figure_by_position(model, out_data, out_figs, png_dir)
    figure_by_week(tables, week_sets, out_data, out_figs, png_dir)
    calibration = figure_calibration(
        src, model, prediction_paths, out_data, out_figs, png_dir
    )
    figure_first_pick_fra(tables, out_data, out_figs, png_dir)
    for name, text in figure_notes(out_data, spread, macros).items():
        write_text(out_data / f"{name}_note.tex", text + "\n")

    manifests = ranking_manifests(src, meta, sealed_summaries)
    record = table_record(src, meta, model, trad, manifests, week_sets)
    record.write(out_data)
    built.append(record)
    numbers_model(meta, manifests, model, trad, macros)
    numbers_position(model, macros)
    numbers_weeks(tables, week_sets, macros)
    numbers_first_pick(tables, macros)
    numbers_rankings(src, manifests, sealed_summaries, week_sets, macros)
    numbers_skill(src, macros)
    numbers_design(by_week_summary, sealed_summaries, model, macros)

    write_text(out_data / "numbers.tex", macros.render())
    sources = {
        "script": "scripts/build_oos_paper.py",
        "script_sha256": sha256_file(script),
        "evalproto_sha256": sha256_file(Path(evalproto.__file__)),
        "model": meta["model_id"],
        "checkpoint_sha256": meta["checkpoint_sha256"],
        "inputs": dict(sorted(src.files.items())),
        "checks": {
            "uniform_chance_max_spread_across_sets": spread,
            "calibration_bins_reproduce_metrics_ece": calibration,
        },
        "tables": [t.key for t in built],
        "figures": [
            "f1_top1_by_position",
            "f2_top1_by_week",
            "f3_calibration",
            "f4_fra_first_pick_by_week",
        ],
        "macros": len(macros.items),
    }
    write_text(
        out_data / "sources.json", json.dumps(sources, indent=2, sort_keys=False) + "\n"
    )
    return sources


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--out-data", type=Path, default=OUT_DATA)
    parser.add_argument("--out-figs", type=Path, default=OUT_FIGS)
    parser.add_argument(
        "--predictions",
        action="append",
        metavar="SET=PATH",
        help="per-pick predictions of an unseen set (private)",
    )
    parser.add_argument(
        "--png-dir", type=Path, help="also write PNG copies of the figures here"
    )
    args = parser.parse_args(argv)
    sources = build(
        args.out_data, args.out_figs, parse_predictions(args.predictions), args.png_dir
    )
    print(
        f"wrote {len(sources['tables'])} tables, {len(sources['figures'])} figures and "
        f"{sources['macros']} macros from {len(sources['inputs'])} inputs"
    )


if __name__ == "__main__":
    main()
