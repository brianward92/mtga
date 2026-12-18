#!/usr/bin/env python
"""Tabulate the frozen DraftFM's top-1 by week since each set's first draft date.

PYTHONPATH=. .venv/bin/python scripts/eval_by_week.py --inputs INPUTS.json
    [--results DIR] [--date YYYYMMDD] [--window-days N] [--model DIR] [--jobs N]

The script reads cached per-pick predictions and the raw 17Lands draft files
they were scored from. It runs no model and downloads nothing. Only aggregate
tables are written.

INPUTS.json is a list with one entry per set, in the order of the output rows:
  {"set": "FRA", "sample": "out", "predictions": PATH, "drafts": PATH}
sample is "in" for a set in the model's training list and "out" otherwise.
A relative path is read from the folder that holds INPUTS.json. The optional
key "published_metrics" names a metrics.csv written by
scripts/eval_set_model.py. The set's overall numbers must then equal that file.

Each predictions file must sit beside the prediction_summary.json written when
it was scored. The run stops if that record names another set, another model
checkpoint, or other sha256 digests than the files given here. It also stops
if a sample label disagrees with the model's training list.

Outputs, in --results (default docs/results/by_week_20261213):
  top1_by_week.csv            all picks, one row per set and week
  top1_by_week_nonforced.csv  picks with at least two cards in the pack
  first_pick_by_week.csv      first pick of the draft, with pick-rate baselines
  second_pick_by_week.csv     the same table at the second pick of pack 1
  same_window.csv             out-of-sample sets over the same first days
  summary.json                definitions, input digests and row counts

Every column is defined in definitions() below. The same text goes into
summary.json.
"""

import argparse
import csv
import datetime
import gzip
import hashlib
import io
import json
import os
import platform
import shutil
import tempfile
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd

from mtga.foundation import evalproto
from mtga.lands import paths
from mtga.lands.names import norm_17lands
from scripts import eval_set_model as base

ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "docs/results/by_week_20261213"
# A week is partial below either of these.
MIN_DATES = 7
MIN_PICKS = 20_000
# A card with fewer fit appearances than this gets pick rate 0.
MIN_APPEARANCES = 20
# Day indices 0 to 18 are the whole window of the HOB draft file.
WINDOW_DAYS = 19
SAMPLES = {"in": "in-sample", "out": "out-of-sample"}
ENTRY_KEYS = ("set", "sample", "predictions", "drafts")
PREDICTION_COLUMNS = [*evalproto.REQUIRED_COLUMNS, "draft_time", "pick", "log_loss"]
# The stored log loss and evalproto.log_loss differ only by single-precision rounding.
LOG_LOSS_TOLERANCE = 1e-8
PUBLISHED_TOLERANCE = 1e-9
WEEK_KEYS = ["set", "sample", "week", "first_date", "last_date", "n_dates", "partial"]
PICK_COLUMNS = [
    "set",
    "sample",
    "week",
    "pack_number",
    "pick_number",
    "first_date",
    "last_date",
    "n_dates",
    "partial",
    "picks",
    "draftfm_top1",
    "fit_picks",
    "score_picks",
    "draftfm_top1_score_half",
    "own_week_top1",
    "week1_frozen_top1",
    "draftfm_se",
    "own_week_se",
    "week1_frozen_se",
    "own_week_equal_n_top1",
    "equal_n_fit_picks",
    "uniform_chance_score_half",
    "cards_with_20_fit_appearances",
]
TABLES = {
    "top1_by_week.csv": [
        *WEEK_KEYS,
        "picks",
        "drafts",
        "top1",
        "top1_se",
        "log_loss",
        "mean_top_prob",
        "uniform_chance",
        "experienced_picks",
        "experienced_top1",
    ],
    "top1_by_week_nonforced.csv": [
        *WEEK_KEYS,
        "picks",
        "top1",
        "top1_se",
        "experienced_picks",
        "experienced_top1",
    ],
    "first_pick_by_week.csv": PICK_COLUMNS,
    "second_pick_by_week.csv": PICK_COLUMNS,
    "same_window.csv": [
        "set",
        "sample",
        "days",
        "first_date",
        "last_date",
        "n_dates",
        "picks",
        "drafts",
        "top1",
        "top1_se",
        "nonforced_picks",
        "nonforced_top1",
        "experienced_picks",
        "experienced_top1",
        "log_loss",
        "mean_top_prob",
    ],
}
# pick_number of each pick table. pack_number is 0 in both.
PICK_TABLES = {"first_pick_by_week.csv": 0, "second_pick_by_week.csv": 1}


def definitions(window_days):
    """Plain-word definitions of the columns, as written into summary.json."""
    return {
        "day_index": (
            "Calendar date of draft_time minus the earliest calendar date in the "
            "set's draft file. The earliest date is day 0."
        ),
        "week": "Week k holds day indices 7(k-1) to 7k-1.",
        "first_date, last_date, n_dates": (
            "The first and last calendar dates with rows in the cell, and the "
            "number of calendar dates with rows."
        ),
        "partial": (
            f"A week is partial if it has fewer than {MIN_DATES} calendar dates "
            f"with data or fewer than {MIN_PICKS:,} picks. Both counts are over "
            "all picks of the week. Every table carries that same flag."
        ),
        "top1": (
            "Share of picks where the model's first choice is the drafter's pick. "
            "It is evalproto.top1, the mean of target_rank == 1. Forced picks "
            "count."
        ),
        "experienced": (
            f"Picks with wr_bucket >= {evalproto.EXPERT_WR_BUCKET} and "
            f"n_games_bucket >= {evalproto.EXPERT_GAMES_BUCKET}. It is "
            "evalproto.expert_slice."
        ),
        "non_forced": "Picks with pack_size >= 2. It is evalproto.non_forced.",
        "top1_se": (
            "Standard error of top-1 with drafts as the sampling unit. With n "
            "drafts it is sqrt(n / (n - 1) * sum of r^2) / picks, where r is a "
            "draft's hits minus top-1 times its picks."
        ),
        "log_loss": (
            "Mean of the log_loss column of the predictions. Each value is minus "
            "the natural log of the model's probability of the drafter's pick, "
            "stored in single precision."
        ),
        "mean_top_prob": "Mean probability the model gives its own first choice.",
        "uniform_chance": "Mean of 1 / pack_size, the top-1 of a uniform random pick.",
        "pick_tables": (
            "first_pick_by_week.csv covers the first pick of the draft, which is "
            "pack_number 0 and pick_number 0. Both count from 0. "
            "second_pick_by_week.csv covers pack_number 0 and pick_number 1. Each "
            "draft gives one row. A set whose draft file holds that row for fewer "
            "than half of its drafts has no rows in that table."
        ),
        "fit_score_split": (
            "Drafts are split by int(sha1(draft_id).hexdigest(), 16) % 2. The "
            "fit half is 0 and the score half is 1."
        ),
        "pick_rate": (
            "Pick rate of a card = (times it was picked at that position) / "
            "(packs at that position that contained it), counted over a set of "
            f"fit rows. A card with fewer than {MIN_APPEARANCES} fit appearances "
            "gets rate 0. A pack with two copies of a card counts once."
        ),
        "baseline": (
            "A baseline predicts the card in the pack with the highest pick rate. "
            "Ties split fractionally, so a hit among m tied cards scores 1/m."
        ),
        "own_week_top1": (
            "Rates fit on the fit half of week k and scored on the score half of "
            "week k."
        ),
        "week1_frozen_top1": (
            "Rates fit on the fit half of week 1 and scored on the score half of "
            "week k."
        ),
        "own_week_equal_n_top1": (
            "Own-week rates refit on the same number of drafts in every week. N "
            "is the smallest fit half among the set's full weeks at that "
            "position, given in equal_n_fit_picks. Each week uses its first N "
            "fit-half drafts in increasing order of "
            "int(sha1(draft_id).hexdigest(), 16). A week with fewer than N "
            "fit-half drafts has no value. N is 0 when the set has no full week."
        ),
        "draftfm_top1, draftfm_top1_score_half": (
            "The model's top-1 on all rows of the week at that position, and on "
            "the score half alone."
        ),
        "draftfm_se, own_week_se, week1_frozen_se": (
            "Standard errors on the score half, sqrt(sample variance / rows)."
        ),
        "uniform_chance_score_half": "Mean of 1 / pack_size over the score half.",
        "cards_with_20_fit_appearances": (
            f"Cards with at least {MIN_APPEARANCES} appearances in the week's "
            "fit half."
        ),
        "same_window": (
            "same_window.csv holds each out-of-sample set over day indices 0 to "
            f"{window_days - 1}, the first {window_days} days. Its columns follow "
            "the definitions above."
        ),
    }


def day_index(date, first_date):
    """Whole days from the set's first draft date to a calendar date."""
    span = datetime.date.fromisoformat(date) - datetime.date.fromisoformat(first_date)
    return span.days


def week_of(day):
    """Week k holds day indices 7(k-1) to 7k-1."""
    return day // 7 + 1


def is_partial(n_dates, picks):
    return bool(n_dates < MIN_DATES or picks < MIN_PICKS)


def sha1_value(draft_id):
    return int(hashlib.sha1(draft_id.encode()).hexdigest(), 16)


def half_of(draft_id):
    """0 for the fit half and 1 for the score half."""
    return sha1_value(draft_id) % 2


def first_by_sha1(values, n):
    """Positions of the n smallest sha1 values, in increasing order of value."""
    return sorted(range(len(values)), key=values.__getitem__)[:n]


def fit_rates(pack, target):
    """Pick rate of every card over a set of fit rows.

    pack is a rows-by-cards matrix that is true where the pack holds the card.
    target is the column of the card picked in each row.
    """
    appearances = pack.sum(0).astype(float)
    picked = np.bincount(target, minlength=pack.shape[1]).astype(float)
    rates = np.divide(
        picked, appearances, out=np.zeros_like(picked), where=appearances > 0
    )
    rates[appearances < MIN_APPEARANCES] = 0.0
    return rates


def baseline_hits(rates, pack, target):
    """Fractional top-1 of taking the highest-rate card in each pack."""
    scores = np.where(pack, rates[None, :], -1.0)
    peak = scores.max(1)
    ties = (scores == peak[:, None]).sum(1)
    return (scores[np.arange(len(pack)), target] == peak) / ties


def mean(values):
    return float(np.mean(values)) if len(values) else float("nan")


def mean_se(values):
    """Standard error of the mean of independent rows."""
    if len(values) < 2:
        return float("nan")
    return float(np.std(values, ddof=1) / np.sqrt(len(values)))


def draft_se(frame):
    """Standard error of top-1 with drafts as the sampling unit (ratio estimator)."""
    hits = frame["target_rank"] == 1
    per = hits.groupby(frame["draft_id"], sort=False).agg(["sum", "size"])
    n = len(per)
    if n < 2:
        return float("nan")
    resid = per["sum"] - per["sum"].sum() / per["size"].sum() * per["size"]
    return float(np.sqrt(n / (n - 1) * (resid**2).sum()) / per["size"].sum())


def stored_log_loss(frame):
    return float(frame["log_loss"].astype(np.float64).mean())


def mean_top_prob(frame):
    return float(frame["top_prob"].astype(np.float64).mean())


def uniform_chance(frame):
    return float((1.0 / frame["pack_size"].astype(float)).mean())


def load_inputs(path):
    """The entries of INPUTS.json, with paths resolved and labels checked."""
    path = Path(path)
    entries = json.loads(path.read_text())
    if not isinstance(entries, list) or not entries:
        raise ValueError(f"{path.name} must be a non-empty json list of sets")
    folder = path.resolve().parent
    out = []
    for entry in entries:
        if not isinstance(entry, dict) or any(k not in entry for k in ENTRY_KEYS):
            raise ValueError(
                f"{path.name}: every entry needs {', '.join(ENTRY_KEYS)}, got {entry}"
            )
        unknown = sorted(set(entry) - {*ENTRY_KEYS, "published_metrics"})
        if unknown:
            raise ValueError(f"{path.name}: unknown keys {unknown}")
        code = str(entry["set"]).upper()
        if entry["sample"] not in SAMPLES:
            raise ValueError(
                f"{code}: sample must be one of {sorted(SAMPLES)}, "
                f"got {entry['sample']!r}"
            )
        if code in {e["set"] for e in out}:
            raise ValueError(f"{path.name} lists {code} twice")
        published = entry.get("published_metrics")
        out.append(
            {
                "set": code,
                "sample": entry["sample"],
                "predictions": folder / entry["predictions"],
                "drafts": folder / entry["drafts"],
                "published_metrics": folder / published if published else None,
            }
        )
    return out


def verify_scoring_record(entry, meta):
    """Tie the predictions and the draft file to the record made at scoring time.

    Returns that record and the sha256 of both files.
    """
    code = entry["set"]
    for key in ("predictions", "drafts"):
        if not entry[key].exists():
            raise FileNotFoundError(
                f"{code}: no {key} at {base.public_path(entry[key])}"
            )
    listed = base.sample_label(code, meta, allow_in_sample=True)
    if listed != SAMPLES[entry["sample"]]:
        raise ValueError(
            f"{code} is labeled {entry['sample']!r}, but the training list of "
            f"{meta['model_id']} makes it {listed}"
        )
    record_path = entry["predictions"].with_name("prediction_summary.json")
    if not record_path.exists():
        raise FileNotFoundError(
            f"{code}: no prediction_summary.json beside the predictions"
        )
    record = json.loads(record_path.read_text())
    if record.get("smoke_limit"):
        raise ValueError(f"{code}: the predictions are from a smoke run")
    digests = {key: base.hob.sha(entry[key]) for key in ("predictions", "drafts")}
    checks = (
        ("set", str(record.get("set", "")).upper(), code),
        (
            "checkpoint_sha256",
            record.get("checkpoint_sha256"),
            meta["checkpoint_sha256"],
        ),
        (
            "predictions_sha256",
            record.get("predictions_sha256"),
            digests["predictions"],
        ),
        ("drafts_sha256", record.get("drafts_sha256"), digests["drafts"]),
    )
    for name, recorded, found in checks:
        if recorded != found:
            raise ValueError(
                f"{code}: the scoring record has {name} {recorded}, but this run "
                f"has {found}"
            )
    sidecar = paths.meta_path(entry["drafts"])
    side = json.loads(sidecar.read_text()) if sidecar.exists() else {}
    if side.get("sha256", digests["drafts"]) != digests["drafts"]:
        raise ValueError(
            f"{code}: draft file sha256 differs from its .meta.json sidecar"
        )
    return record, digests


def read_early_picks(path, chunk_lines=20_000):
    """One pass over a raw draft file.

    Returns the rows of the first two picks of pack 1 and the row count of
    every calendar date in the file. Lines are filtered on pack_number and
    pick_number before pandas parses them. Only draft_id, draft_time, pick
    and the pack_card_ columns are parsed.
    """
    name = Path(path).name
    keep = ["draft_id", "draft_time", "pack_number", "pick_number", "pick"]
    dates = {}
    frames, packs = [], []
    with gzip.open(path, "rb") as handle:
        header_line = handle.readline()
        header = next(csv.reader([header_line.decode("utf-8")]))
        missing = [column for column in keep if column not in header]
        if missing:
            raise ValueError(f"{name}: no {' or '.join(missing)} column")
        i_time, i_pack, i_pick, cut = (
            header.index(c)
            for c in ("draft_time", "pack_number", "pick_number", "pick")
        )
        # The fields before pick hold no quoted commas, so a plain split works.
        if max(i_time, i_pack, i_pick) > cut or any(
            "," in column or '"' in column for column in header[:cut]
        ):
            raise ValueError(f"{name}: unexpected column order")
        pack_cols = [c for c in header if c.startswith("pack_card_")]
        buffer = []

        def flush():
            # A file with no early pick still gives one empty frame.
            if not buffer and frames:
                return
            frame = pd.read_csv(
                io.BytesIO(header_line + b"".join(buffer)),
                usecols=keep + pack_cols,
                dtype={"draft_id": str, "draft_time": str, "pick": str},
            )
            buffer.clear()
            if not ((frame.pack_number == 0) & frame.pick_number.isin([0, 1])).all():
                raise ValueError(f"{name}: the line filter kept a later pick")
            counts = frame[pack_cols].to_numpy(dtype=float)
            if np.isnan(counts).any() or (counts < 0).any():
                raise ValueError(f"{name}: missing or negative pack counts")
            frames.append(frame[keep])
            # A count above 1 still counts the pack once.
            packs.append(counts > 0)

        for line in handle:
            head = line.split(b",", cut)
            if len(head) <= cut:
                if line.strip():
                    raise ValueError(f"{name}: a row ends before the pick column")
                continue
            day = head[i_time][:10]
            dates[day] = dates.get(day, 0) + 1
            if head[i_pack] == b"0" and head[i_pick] in (b"0", b"1"):
                buffer.append(line)
                if len(buffer) >= chunk_lines:
                    flush()
        flush()
    frame = pd.concat(frames, ignore_index=True)
    return {
        "draft_id": frame["draft_id"].to_numpy(str),
        "draft_time": frame["draft_time"].to_numpy(str),
        "pick_number": frame["pick_number"].to_numpy(np.int8),
        "pick": frame["pick"].to_numpy(str),
        "pack": np.concatenate(packs),
        "names": [c[len("pack_card_") :] for c in pack_cols],
        "date_rows": {day.decode("utf-8"): rows for day, rows in sorted(dates.items())},
    }


def load_predictions(path, set_code):
    import pyarrow.parquet as pq

    have = set(pq.read_schema(path).names)
    missing = [c for c in PREDICTION_COLUMNS if c not in have]
    if missing:
        raise ValueError(f"{set_code}: the predictions lack columns {missing}")
    return evalproto.validate(pd.read_parquet(path, columns=PREDICTION_COLUMNS))


def add_weeks(frame, date_rows, set_code):
    """Add the date, day and week of every pick. Returns the set's first date.

    Day 0 is the earliest calendar date in the draft file. The predictions
    must hold the same number of rows as that file on every date.
    """
    if not date_rows:
        raise ValueError(f"{set_code}: the draft file has no rows")
    dates = frame["draft_time"].str.slice(0, 10)
    if dates.value_counts().to_dict() != date_rows:
        raise ValueError(
            f"{set_code}: rows per date differ between the draft file and the "
            "predictions"
        )
    first = min(date_rows)
    frame["date"] = dates
    frame["day"] = dates.map({d: day_index(d, first) for d in date_rows}).astype(int)
    frame["week"] = week_of(frame["day"])
    per_draft = frame[["draft_id", "date"]].drop_duplicates()
    if per_draft["draft_id"].duplicated().any():
        raise ValueError(f"{set_code}: a draft has picks on more than one date")
    return first


def overall_cells(frame):
    """Pick count and top-1 of the four populations of a published metrics.csv."""
    expert = evalproto.expert_slice(frame)
    cells = (
        ("all", "all_picks", frame),
        ("all", "non_forced", evalproto.non_forced(frame)),
        ("expert", "all_picks", expert),
        ("expert", "non_forced", evalproto.non_forced(expert)),
    )
    return [
        {
            "slice": label,
            "picks": policy,
            "n_picks": len(sub),
            "top1": evalproto.top1(sub) if len(sub) else None,
        }
        for label, policy, sub in cells
    ]


def check_published(set_code, cells, path):
    """The overall numbers must equal the set's published metrics.csv."""
    published = pd.read_csv(path)
    if {str(v).upper() for v in published["set"].unique()} != {set_code}:
        raise ValueError(f"{set_code}: {base.public_path(path)} is for another set")
    for cell in cells:
        row = published[
            (published["slice"] == cell["slice"])
            & (published["picks"] == cell["picks"])
        ]
        label = f"{set_code} {cell['slice']}/{cell['picks']}"
        if len(row) != 1:
            raise ValueError(f"{label}: no single row in {base.public_path(path)}")
        n_picks, top1 = int(row["n_picks"].iloc[0]), float(row["top1"].iloc[0])
        close = cell["n_picks"] == 0 or abs(top1 - cell["top1"]) <= PUBLISHED_TOLERANCE
        if n_picks != cell["n_picks"] or not close:
            raise ValueError(
                f"{label}: computed top-1 {cell['top1']} on {cell['n_picks']:,} "
                f"picks, published {top1} on {n_picks:,}"
            )


def week_rows(set_code, sample, frame):
    """Rows of the two by-week tables, and the partial flag of every week."""
    all_rows, nonforced_rows, partial = [], [], {}
    for week, cell in frame.groupby("week", sort=True):
        n_dates = int(cell["date"].nunique())
        flag = is_partial(n_dates, len(cell))
        partial[int(week)] = flag
        keys = {
            "set": set_code,
            "sample": sample,
            "week": int(week),
            "first_date": cell["date"].min(),
            "last_date": cell["date"].max(),
            "n_dates": n_dates,
            "partial": flag,
        }
        expert = evalproto.expert_slice(cell)
        all_rows.append(
            {
                **keys,
                "picks": len(cell),
                "drafts": int(cell["draft_id"].nunique()),
                "top1": evalproto.top1(cell),
                "top1_se": draft_se(cell),
                "log_loss": stored_log_loss(cell),
                "mean_top_prob": mean_top_prob(cell),
                "uniform_chance": uniform_chance(cell),
                "experienced_picks": len(expert),
                "experienced_top1": evalproto.top1(expert),
            }
        )
        nonforced = evalproto.non_forced(cell)
        expert_nonforced = evalproto.non_forced(expert)
        nonforced_rows.append(
            {
                **keys,
                "picks": len(nonforced),
                "top1": evalproto.top1(nonforced),
                "top1_se": draft_se(nonforced),
                "experienced_picks": len(expert_nonforced),
                "experienced_top1": evalproto.top1(expert_nonforced),
            }
        )
    return all_rows, nonforced_rows, partial


def pick_rows(set_code, sample, frame, early, partial, pick_number):
    """Rows of a pick table at pack_number 0 and the given pick_number.

    Also returns the number of rows the draft file holds at that position.
    """
    label = f"pack_number 0, pick_number {pick_number}"
    at = early["pick_number"] == pick_number
    held = int(at.sum())
    rows = frame[(frame["pack_number"] == 0) & (frame["pick_number"] == pick_number)]
    if len(rows) != held:
        raise ValueError(
            f"{set_code}: the draft file holds {held:,} rows at {label}, the "
            f"predictions {len(rows):,}"
        )
    if held < 0.5 * frame["draft_id"].nunique():
        return [], held
    ids, picks, pack = early["draft_id"][at], early["pick"][at], early["pack"][at]
    rows = rows.set_index("draft_id")
    if rows.index.has_duplicates or len(set(ids.tolist())) != len(ids):
        raise ValueError(f"{set_code}: duplicate rows at {label}")
    if set(rows.index) != set(ids.tolist()):
        raise ValueError(
            f"{set_code}: drafts at {label} differ between the draft file and "
            "the predictions"
        )
    rows = rows.loc[ids]
    if (rows["pick"].to_numpy(str) != picks).any():
        raise ValueError(f"{set_code}: picks at {label} differ from the predictions")
    if (rows["draft_time"].to_numpy(str) != early["draft_time"][at]).any():
        raise ValueError(f"{set_code}: draft_time at {label} differs")
    lookup = {norm_17lands(name): i for i, name in enumerate(early["names"])}
    if len(lookup) != len(early["names"]):
        raise ValueError(f"{set_code}: pack columns collide after normalization")
    target = np.array([lookup.get(norm_17lands(name), -1) for name in picks.tolist()])
    if (target < 0).any() or not pack[np.arange(len(pack)), target].all():
        raise ValueError(f"{set_code}: a pick at {label} is not a card in its pack")
    if (pack.sum(1) != rows["pack_size"].to_numpy()).any():
        raise ValueError(f"{set_code}: distinct pack cards differ from pack_size")
    values = [sha1_value(draft_id) for draft_id in ids.tolist()]
    half = np.array([value % 2 for value in values])
    fit, score = half == 0, half == 1
    week = rows["week"].to_numpy()
    hit = (rows["target_rank"] == 1).to_numpy(float)
    chance = 1.0 / rows["pack_size"].to_numpy(float)
    weeks = sorted(set(week.tolist()))
    # Equal-size control: the smallest fit half among the full weeks.
    full = [w for w in weeks if not partial[w]]
    n_equal = min((int((fit & (week == w)).sum()) for w in full), default=0)
    first_week = fit & (week == 1)
    week1 = fit_rates(pack[first_week], target[first_week])
    out = []
    for w in weeks:
        in_week = week == w
        f, s = fit & in_week, score & in_week
        own_hits = baseline_hits(fit_rates(pack[f], target[f]), pack[s], target[s])
        if first_week.any():
            frozen_hits = baseline_hits(week1, pack[s], target[s])
        else:
            frozen_hits = np.full(int(s.sum()), np.nan)
        equal = float("nan")
        f_idx = np.flatnonzero(f)
        if n_equal and len(f_idx) >= n_equal:
            chosen = f_idx[first_by_sha1([values[i] for i in f_idx], n_equal)]
            rates = fit_rates(pack[chosen], target[chosen])
            equal = mean(baseline_hits(rates, pack[s], target[s]))
        cell = rows[in_week]
        out.append(
            {
                "set": set_code,
                "sample": sample,
                "week": int(w),
                "pack_number": 0,
                "pick_number": pick_number,
                "first_date": cell["date"].min(),
                "last_date": cell["date"].max(),
                "n_dates": int(cell["date"].nunique()),
                "partial": partial[w],
                "picks": int(in_week.sum()),
                "draftfm_top1": mean(hit[in_week]),
                "fit_picks": int(f.sum()),
                "score_picks": int(s.sum()),
                "draftfm_top1_score_half": mean(hit[s]),
                "own_week_top1": mean(own_hits),
                "week1_frozen_top1": mean(frozen_hits),
                "draftfm_se": mean_se(hit[s]),
                "own_week_se": mean_se(own_hits),
                "week1_frozen_se": mean_se(frozen_hits),
                "own_week_equal_n_top1": equal,
                "equal_n_fit_picks": n_equal,
                "uniform_chance_score_half": mean(chance[s]),
                "cards_with_20_fit_appearances": int(
                    (pack[f].sum(0) >= MIN_APPEARANCES).sum()
                ),
            }
        )
    return out, held


def window_row(set_code, sample, frame, days):
    """One same_window.csv row: the set's first `days` day indices."""
    cell = frame[frame["day"] < days]
    nonforced = evalproto.non_forced(cell)
    expert = evalproto.expert_slice(cell)
    return {
        "set": set_code,
        "sample": sample,
        "days": days,
        "first_date": cell["date"].min(),
        "last_date": cell["date"].max(),
        "n_dates": int(cell["date"].nunique()),
        "picks": len(cell),
        "drafts": int(cell["draft_id"].nunique()),
        "top1": evalproto.top1(cell),
        "top1_se": draft_se(cell),
        "nonforced_picks": len(nonforced),
        "nonforced_top1": evalproto.top1(nonforced),
        "experienced_picks": len(expert),
        "experienced_top1": evalproto.top1(expert),
        "log_loss": stored_log_loss(cell),
        "mean_top_prob": mean_top_prob(cell),
    }


def one_set(job):
    """Every table row of one set, and its record for summary.json."""
    entry, meta, window_days = job
    code, sample = entry["set"], entry["sample"]
    record, digests = verify_scoring_record(entry, meta)
    early = read_early_picks(entry["drafts"])
    frame = load_predictions(entry["predictions"], code)
    if len(frame) != record.get("scored_rows", len(frame)):
        raise ValueError(f"{code}: the scoring record counts other rows")
    first_date = add_weeks(frame, early["date_rows"], code)
    if (int(frame["pack_number"].min()), int(frame["pick_number"].min())) != (0, 0):
        raise ValueError(f"{code}: packs and picks do not count from 0")
    if abs(stored_log_loss(frame) - evalproto.log_loss(frame)) > LOG_LOSS_TOLERANCE:
        raise ValueError(f"{code}: the log_loss column is not -log(pick_prob)")
    cells = overall_cells(frame)
    published = entry["published_metrics"]
    if published:
        check_published(code, cells, published)
    all_rows, nonforced_rows, partial = week_rows(code, sample, frame)
    tables = {
        "top1_by_week.csv": all_rows,
        "top1_by_week_nonforced.csv": nonforced_rows,
    }
    held = {}
    for name, pick_number in PICK_TABLES.items():
        tables[name], held[name] = pick_rows(
            code, sample, frame, early, partial, pick_number
        )
    out_of_sample = sample == "out"
    tables["same_window.csv"] = (
        [window_row(code, sample, frame, window_days)] if out_of_sample else []
    )
    dates = sorted(early["date_rows"])
    span = pd.date_range(dates[0], dates[-1]).strftime("%Y-%m-%d")
    info = {
        "set": code,
        "sample": sample,
        "format": record.get("format"),
        "predictions_file": entry["predictions"].name,
        "predictions_sha256": digests["predictions"],
        "drafts_file": entry["drafts"].name,
        "drafts_sha256": digests["drafts"],
        "scoring_record": "prediction_summary.json",
        "n_picks": len(frame),
        "n_drafts": int(frame["draft_id"].nunique()),
        "draft_file_rows": int(sum(early["date_rows"].values())),
        "first_date": first_date,
        "last_date": dates[-1],
        "n_dates": len(dates),
        "day_span": int(frame["day"].max()) + 1,
        "dates_without_rows": sorted(set(span) - set(dates)),
        "weeks": len(partial),
        "full_weeks": [week for week, flag in partial.items() if not flag],
        "first_pick_rows": held["first_pick_by_week.csv"],
        "second_pick_rows": held["second_pick_by_week.csv"],
        "overall": cells,
        "published_metrics": base.public_path(published) if published else None,
        "published_metrics_sha256": base.hob.sha(published) if published else None,
    }
    return {"tables": tables, "info": info}


def write_results(out, tables, summary):
    """Stage every file, so that a refusal leaves the results folder untouched."""
    with tempfile.TemporaryDirectory() as tmp:
        stage = Path(tmp)
        for name, table in tables.items():
            table.to_csv(stage / name, index=False)
        summary["outputs_sha256"] = {
            name: base.hob.sha(stage / name) for name in tables
        }
        text = json.dumps(summary, indent=2, allow_nan=False) + "\n"
        for private_text in {str(ROOT), str(Path.home()), str(paths.DATA_ROOT)}:
            if private_text in text:
                raise ValueError("summary.json would contain an absolute local path")
        out.mkdir(parents=True, exist_ok=True)
        for name in tables:
            shutil.copyfile(stage / name, out / name)
        (out / "summary.json").write_text(text)


def main(argv=None):
    import pyarrow

    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--inputs",
        type=Path,
        required=True,
        help="json list of sets with their predictions and draft files",
    )
    parser.add_argument(
        "--results", type=Path, default=RESULTS, help="folder for the tables"
    )
    parser.add_argument("--date", help="YYYYMMDD result date. default: today")
    parser.add_argument(
        "--window-days",
        type=int,
        default=WINDOW_DAYS,
        help="first days covered by same_window.csv",
    )
    parser.add_argument("--model", type=Path, help="default: last exported tag")
    parser.add_argument(
        "--jobs", type=int, help="sets read in parallel. default: one per set"
    )
    args = parser.parse_args(argv)
    date = base.result_date(args.date or datetime.date.today().strftime("%Y%m%d"))
    if args.window_days < 1:
        raise ValueError("--window-days must be at least 1")
    entries = load_inputs(args.inputs)
    model = args.model or base.default_model()
    meta = json.loads((model / "meta.json").read_text())
    meta = {k: meta[k] for k in ("model_id", "checkpoint_sha256", "config")}
    jobs = [(entry, meta, args.window_days) for entry in entries]
    workers = args.jobs or min(len(jobs), os.cpu_count() or 1)
    if workers > 1:
        with ProcessPoolExecutor(workers) as pool:
            results = list(pool.map(one_set, jobs))
    else:
        results = [one_set(job) for job in jobs]
    tables = {
        name: pd.DataFrame(
            [row for result in results for row in result["tables"][name]],
            columns=columns,
        )
        for name, columns in TABLES.items()
    }
    summary = {
        "result_date": date,
        "script": base.public_path(Path(__file__)),
        "script_sha256": base.hob.sha(Path(__file__)),
        "evalproto_sha256": base.hob.sha(Path(evalproto.__file__)),
        "model": model.name,
        "model_id": meta["model_id"],
        "checkpoint_sha256": meta["checkpoint_sha256"],
        "min_dates": MIN_DATES,
        "min_picks": MIN_PICKS,
        "min_appearances": MIN_APPEARANCES,
        "window_days": args.window_days,
        "definitions": definitions(args.window_days),
        "sets": [result["info"] for result in results],
        "rows": {name: len(table) for name, table in tables.items()},
        "python": platform.python_version(),
        "numpy": np.__version__,
        "pandas": pd.__version__,
        "pyarrow": pyarrow.__version__,
    }
    write_results(args.results, tables, summary)
    for info in summary["sets"]:
        print(
            f"{info['set']} ({info['sample']}): {info['n_picks']:,} picks, "
            f"{info['n_drafts']:,} drafts, {info['first_date']} to "
            f"{info['last_date']}, top-1 {info['overall'][0]['top1']:.6f}",
            flush=True,
        )
    for name, table in tables.items():
        print(f"\n{name}")
        print(table.to_string(index=False, float_format=lambda v: f"{v:.4f}"))
    print(f"\nwrote {base.public_path(args.results)}", flush=True)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, FileNotFoundError) as error:
        raise SystemExit(f"error: {error}")
