#!/usr/bin/env python
"""Score the frozen DraftFM with its two player inputs replaced.

PYTHONPATH=. .venv/bin/python scripts/eval_skill_knockout.py score --set CODE
    --drafts CSV --features DIR --baseline PARQUET
PYTHONPATH=. .venv/bin/python scripts/eval_skill_knockout.py report
    --set CODE [CODE ...]

score   score every pick of one set under five conditions and cache the
        per-pick results under <DATA_ROOT>/eval/skill_knockout_20261213/<CODE>/
report  write results.csv, first_choice_changes.csv and summary.json for the
        named sets from the cached results (no inference)

The model reads two player inputs, a win-rate bucket and a games-played
bucket. Every condition scores the same picks and changes only that pair.

  A true      the row's own pair. This must reproduce the baseline predictions.
  B permuted  the pair of another draft. Drafts are listed in order of first
              appearance and shuffled with numpy default_rng(20260809). Each
              draft takes the pair of the next draft in the shuffled order and
              the last takes the first's. That is one cycle over all drafts.
  C constant  the most common pair of the draft file, counted over rows
  D missing   id 255 for both inputs, the id the feed gives a missing bucket
  E serving   the pair the app feeds, from the export's meta.json

The tables measure how much the trained model relies on the two inputs. No
model was trained without them.

Scoring calls the evaluator's own functions (scripts/eval_set_model.py and
scripts/eval_hob_model.py) with the baseline's chunk and batch sizes. Condition
A must then equal the baseline value for value, or the run stops. No draft
file is copied or changed. The draft file, the features and the export must
carry the digests recorded in prediction_summary.json beside the baseline.
--features is the evaluator's private folder (features.npz and features.json)
or one npz file with its json beside it. A set in the model's training list is
refused.

Populations use the true buckets in every condition. "experienced" is
mtga.foundation.evalproto.expert_slice. Differences from A are paired by pick.
Their standard errors and bootstrap intervals treat drafts as clusters.
"""

import argparse
import json
import platform
import shutil
import tempfile
import time
from pathlib import Path

import numpy as np
import pandas as pd

from mtga.foundation import evalproto
from mtga.lands import paths
from mtga.lands.names import norm_17lands
from mtga.models.draftfm import load_assets
from scripts import eval_hob_model as hob
from scripts import eval_set_model as esm

ROOT = Path(__file__).resolve().parents[1]
EXPERIMENT = "skill_knockout"
RESULT_DATE = "20261213"
NAME = f"{EXPERIMENT}_{RESULT_DATE}"
PUBLIC = ROOT / "docs/results" / NAME
# The evaluation protocol's bootstrap settings. The seed also fixes the cycle.
BOOTSTRAP = esm.BOOTSTRAP
SEED = esm.SEED
# The id hob.skill_ids gives a missing bucket.
MISSING_ID = 255
SKILL_COLUMNS = ["user_n_games_bucket", "user_game_win_rate_bucket"]
CONDITIONS = {
    "A": "true",
    "B": "permuted",
    "C": "constant",
    "D": "missing",
    "E": "serving",
}
KEYS = ["draft_id", "pack_number", "pick_number"]
# This script's per-pick column and the baseline column it must equal.
BASELINE_COLUMNS = {
    **{key: key for key in KEYS},
    "pack_size": "pack_size",
    "wr_bucket": "wr_bucket",
    "n_games_bucket": "n_games_bucket",
    "rank_A": "target_rank",
    "prob_A": "pick_prob",
    "top_prob_A": "top_prob",
}
RESULT_POPULATIONS = ("all", "experienced", "other", "non_forced")
CHANGE_POPULATIONS = ("all", "non_forced", "p1p1")
# Identical for every set of one report. summary.json states them once.
MODEL_KEYS = (
    "model",
    "model_id",
    "checkpoint_sha256",
    "feature_manifest_content_hash",
    "export_sha256",
    "meta_sha256",
    "serving_pair",
    "missing_id",
    "permutation_seed",
)
NOTE = (
    "These tables measure how much the trained model relies on its two player "
    "inputs. No model was trained without the inputs, so the tables do not show "
    "how such a model would score."
)
DEFINITIONS = {
    "inputs": (
        "The model reads a win-rate bucket and a games-played bucket for the "
        "player. The feed encodes them as wr_id and games_id "
        "(scripts/eval_hob_model.py, skill_ids). wr_id is round(50 x win rate) "
        "clipped to 15..45. games_id is the position of the games bucket in "
        "1, 5, 10, 50, 100, 500, 1000. A missing bucket gets id 255."
    ),
    "conditions": {
        "A_true": (
            "Each pick is scored with its own pair. This equals the baseline "
            "predictions value for value."
        ),
        "B_permuted": (
            "Each draft is scored with the pair of another draft. The drafts "
            "are listed in order of first appearance in the draft file and "
            "shuffled with numpy default_rng(20260809). Each draft takes the "
            "pair of the next draft in the shuffled order, and the last takes "
            "the pair of the first. This is one cycle over all drafts, so no "
            "draft keeps its own row and every row is used once. A draft can "
            "still receive the bucket values it already had, when its donor "
            "sits in the same buckets."
        ),
        "C_constant": (
            "Every pick is scored with the most common pair of the set's draft "
            "file, counted over rows."
        ),
        "D_missing": "Every pick is scored with id 255 for both inputs.",
        "E_serving": (
            "Every pick is scored with the pair the app feeds, read from the "
            "serving entry of the export's meta.json."
        ),
    },
    "populations": {
        "all": "Every scored pick.",
        "experienced": (
            "Picks by players with a true win-rate bucket of at least 0.55 and "
            "a true games bucket of at least 100 "
            "(mtga.foundation.evalproto.expert_slice). The true buckets define "
            "the population in every condition."
        ),
        "other": "Every scored pick outside the experienced population.",
        "non_forced": "Picks with at least two cards in the pack.",
        "p1p1": "The opening pick of each draft.",
    },
    "results.csv": {
        "n_picks": "Scored picks in the population.",
        "n_drafts": "Drafts with at least one pick in the population.",
        "top1": (
            "Share of picks where no card in the pack scores above the human pick."
        ),
        "top3": (
            "Share of picks where at most two cards in the pack score above the "
            "human pick."
        ),
        "log_loss": (
            "Mean negative log probability of the human pick, in nats per pick."
        ),
        "mean_top_prob": "Mean probability the model gives its own first choice.",
        "d_top1, d_log_loss": (
            "The condition's value minus condition A's value on the same picks. "
            "Empty for condition A."
        ),
        "d_*_se": (
            "Standard error of the difference with drafts as clusters, from the "
            "linearized ratio of per-draft sums."
        ),
        "d_*_lo, d_*_hi": (
            "Percentile 95% interval of the difference from resampling whole "
            "drafts with replacement."
        ),
    },
    "first_choice_changes.csv": {
        "share_inputs_changed": (
            "Share of picks whose encoded pair differs from the true pair."
        ),
        "first_choice_changed": (
            "Share of picks where the model's top-scoring card differs from its "
            "top-scoring card in condition A."
        ),
        "first_choice_changed_se": (
            "Standard error of that share with drafts as clusters."
        ),
    },
}


def feature_files(path):
    """(npz, json) for the evaluator's private folder or for one npz file."""
    path = Path(path)
    npz = path / "features.npz" if path.is_dir() else path
    return npz, npz.with_suffix(".json")


def serving_pair(meta):
    """The ids the app feeds for the two inputs, from the export's meta.json."""
    serving = meta.get("serving") or {}
    if "wr_id" not in serving or "games_id" not in serving:
        raise ValueError("the export's meta.json records no serving pair")
    return {"wr_id": int(serving["wr_id"]), "games_id": int(serving["games_id"])}


def same_pair(games_a, wr_a, games_b, wr_b):
    """Row-wise equality of two skill pairs. A missing value equals a missing one."""

    def same(a, b):
        return (a == b) | (np.isnan(a) & np.isnan(b))

    return same(games_a, games_b) & same(wr_a, wr_b)


def draft_pairs(drafts):
    """One row per draft, in order of first appearance: its rows and its pair.

    Every row of a draft must carry the pair of the draft's first row.
    """
    frame = pd.read_csv(drafts, usecols=["draft_id", *SKILL_COLUMNS])
    codes, ids = pd.factorize(frame.draft_id, sort=False)
    if (codes < 0).any():
        raise ValueError("the draft file has rows without a draft_id")
    games = frame.user_n_games_bucket.to_numpy(dtype=float)
    wr = frame.user_game_win_rate_bucket.to_numpy(dtype=float)
    _, first = np.unique(codes, return_index=True)
    table = pd.DataFrame(
        {
            "draft_id": np.asarray(ids),
            "rows": np.bincount(codes),
            "games_true": games[first],
            "wr_true": wr[first],
        }
    )
    mixed = ~same_pair(games, wr, games[first][codes], wr[first][codes])
    if mixed.any():
        raise ValueError(
            f"{int(mixed.sum())} rows differ from the skill pair of their "
            "draft's first row"
        )
    return table


def donor_cycle(n, seed=SEED):
    """donor[i] is the draft whose pair draft i takes: one random cycle.

    The drafts 0..n-1 are shuffled. Each takes the pair of the next draft in
    the shuffled order, and the last takes the first's. No draft keeps its own
    row and every row is used once.
    """
    if n < 2:
        raise ValueError("the permuted condition needs at least two drafts")
    order = np.random.default_rng(seed).permutation(n)
    donor = np.empty(n, dtype=np.int64)
    donor[order] = np.roll(order, -1)
    return donor


def assign_pairs(table, seed=SEED):
    """Add each draft's donor and the donor's pair to the per-draft table."""
    donor = donor_cycle(len(table), seed)
    out = table.copy()
    out["donor_draft_id"] = table.draft_id.to_numpy()[donor]
    out["games_permuted"] = table.games_true.to_numpy()[donor]
    out["wr_permuted"] = table.wr_true.to_numpy()[donor]
    return out


def modal_pair(table):
    """The most common pair of the per-draft table, counted over rows.

    A tie for first place is an error. A missing bucket is returned as None.
    """
    counts = (
        table.groupby(["games_true", "wr_true"], dropna=False)
        .agg(rows=("rows", "sum"), drafts=("rows", "size"))
        .reset_index()
        .sort_values("rows", ascending=False, kind="stable")
    )
    top = counts.iloc[0]
    if len(counts) > 1 and counts.rows.iloc[1] == top.rows:
        raise ValueError("the most common skill pair is tied")
    games, wr = float(top.games_true), float(top.wr_true)
    return {
        "user_n_games_bucket": None if np.isnan(games) else int(games),
        "user_game_win_rate_bucket": None if np.isnan(wr) else wr,
        "rows": int(top.rows),
        "drafts": int(top.drafts),
    }


def pair_ids(pair, m=1):
    """(wr_id, games_id) arrays of length m for one modal_pair result."""
    games = pair["user_n_games_bucket"]
    wr = pair["user_game_win_rate_bucket"]
    return hob.skill_ids(
        np.full(m, np.nan if wr is None else wr),
        np.full(m, np.nan if games is None else games),
    )


def condition_ids(feed, donor_wr, donor_games, constant, serving):
    """The (wr_id, games_id) arrays of every condition for one batch.

    `feed` holds the batch's true ids. `donor_wr` and `donor_games` are the
    raw bucket values of each row's donor draft. `constant` is a modal_pair
    result and `serving` a serving_pair result.
    """
    m = len(feed["wr_id"])

    def full(value):
        return np.full(m, value, dtype=np.int64)

    return {
        "A": (feed["wr_id"], feed["games_id"]),
        "B": hob.skill_ids(donor_wr, donor_games),
        "C": pair_ids(constant, m),
        "D": (full(MISSING_ID), full(MISSING_ID)),
        "E": (full(serving["wr_id"]), full(serving["games_id"])),
    }


def score_batch(scorer, feed, slots, target_pos, ids):
    """Per-pick columns of one batch under every condition in `ids`."""
    rows = np.arange(len(target_pos))
    out = {}
    for name, (wr_id, games_id) in ids.items():
        logits = scorer.run(["logits"], dict(feed, wr_id=wr_id, games_id=games_id))[0]
        metrics = hob.logits_metrics(logits, target_pos)
        out[f"wr_id_{name}"] = wr_id.astype(np.int16)
        out[f"games_id_{name}"] = games_id.astype(np.int16)
        # The draft-header index of the card the model scores highest.
        out[f"first_{name}"] = slots[rows, logits.argmax(1)].astype(np.int16)
        out[f"rank_{name}"] = metrics["target_rank"]
        out[f"prob_{name}"] = metrics["pick_prob"]
        out[f"top_prob_{name}"] = metrics["top_prob"]
        out[f"ties_{name}"] = metrics["top_tie_count"]
    return out


def verify_inputs(args, meta):
    """Hold the draft file, the features and the export to the baseline's record."""
    record_path = args.baseline.with_name("prediction_summary.json")
    record = json.loads(record_path.read_text())
    npz, side = feature_files(args.features)
    export = sorted(args.model.glob("*.onnx*")) + [args.model / "constants.npz"]
    digests = {
        "export_sha256": {p.name: hob.sha(p) for p in export},
        "meta_sha256": hob.sha(args.model / "meta.json"),
        "drafts_sha256": hob.sha(args.drafts),
        "features_sha256": hob.sha(npz),
        "baseline_predictions_sha256": hob.sha(args.baseline),
        "baseline_summary_sha256": hob.sha(record_path),
    }
    if record.get("smoke_limit"):
        raise ValueError("the baseline is a smoke run")
    if (record["set"], record["format"]) != (args.set, args.format):
        raise ValueError(
            f"the baseline is for {record['set']} {record['format']}, "
            f"not {args.set} {args.format}"
        )
    with np.load(npz, allow_pickle=False) as z:
        feature_set = str(z["set"])
    if feature_set.upper() != args.set:
        raise ValueError(f"the features are for {feature_set}, not {args.set}")
    recorded = json.loads(side.read_text())["features_sha256"]
    for found, wanted, message in (
        (
            digests["baseline_predictions_sha256"],
            record["predictions_sha256"],
            "the baseline predictions differ from the digest recorded beside them",
        ),
        (
            digests["drafts_sha256"],
            record["drafts_sha256"],
            "the draft file is not the one the baseline scored",
        ),
        (
            digests["features_sha256"],
            record["assets_sha256"],
            "the features are not the ones the baseline used",
        ),
        (
            digests["features_sha256"],
            recorded,
            f"the features differ from the digest recorded in {side.name}",
        ),
        (
            meta["checkpoint_sha256"],
            record["checkpoint_sha256"],
            "the baseline was scored with another checkpoint",
        ),
        (
            digests["export_sha256"],
            record["export_sha256"],
            "the export differs from the one the baseline used",
        ),
    ):
        if found != wanted:
            raise ValueError(message)
    return digests


def check_baseline(part, base, start):
    """Condition A must equal the baseline rows from `start`, value for value."""
    ref = base.iloc[start : start + len(part)]
    if len(ref) != len(part):
        raise ValueError("this pass scored more rows than the baseline holds")
    for mine, theirs in BASELINE_COLUMNS.items():
        a, b = part[mine].to_numpy(), ref[theirs].to_numpy()
        equal_nan = a.dtype.kind == "f" and b.dtype.kind == "f"
        if not np.array_equal(a, b, equal_nan=equal_nan):
            raise ValueError(
                f"condition A differs from the baseline in {theirs} within rows "
                f"{start}..{start + len(part) - 1}. Use the baseline's "
                "--batch-size, --chunk-size and --threads."
            )


def score(args):
    import onnxruntime as ort
    import pyarrow

    start = time.time()
    model = args.model
    meta = json.loads((model / "meta.json").read_text())
    if esm.sample_label(args.set, meta, allow_in_sample=True) != "out-of-sample":
        raise ValueError(
            f"{args.set} is in the training corpus of {meta['model_id']}: this "
            "script scores unseen sets only"
        )
    format_id = esm.format_id_for(args.format)
    serving = serving_pair(meta)
    digests = verify_inputs(args, meta)
    npz, _ = feature_files(args.features)
    assets = load_assets(npz)
    if assets["manifest_hash"] != meta["manifest_hash"]:
        raise ValueError("feature manifest mismatch")
    if assets["features"].shape[1] != meta["feat_dim"] or meta["set_ctx"]:
        raise ValueError("unexpected model architecture")
    names = esm.header_names(args.drafts)
    indices = esm.map_names(names, assets["names"])

    # Pass 1: every draft's pair, its donor and the most common pair.
    table = assign_pairs(draft_pairs(args.drafts))
    constant = modal_pair(table)
    position = pd.Index(table.draft_id)
    pairs = {c: table[c].to_numpy() for c in table.columns if c != "draft_id"}
    unchanged = same_pair(
        pairs["games_true"],
        pairs["wr_true"],
        pairs["games_permuted"],
        pairs["wr_permuted"],
    )
    print(
        f"{args.set}: {int(table.rows.sum()):,} rows, {len(table):,} drafts, "
        f"most common pair {constant}",
        flush=True,
    )

    base = pd.read_parquet(args.baseline, columns=list(BASELINE_COLUMNS.values()))
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = args.threads
    opts.inter_op_num_threads = 1
    encoder, scorer = (
        ort.InferenceSession(
            str(model / name), opts, providers=["CPUExecutionProvider"]
        )
        for name in ("card_encoder.onnx", "scorer.onnx")
    )
    card_table = encoder.run(["card_emb"], {"features": assets["features"]})[0]
    null = np.load(model / "constants.npz")["pool_null_input"].astype(np.float32)
    ppp = assets["picks_per_pack"]
    context = (card_table[indices], null, len(names), ppp, format_id)

    # Pass 2: the evaluator's loop, with the scorer run once per condition.
    pack_cols = ["pack_card_" + n for n in names]
    pool_cols = ["pool_" + n for n in names]
    fields = [*KEYS, "pick", *SKILL_COLUMNS]
    name_lookup = {norm_17lands(n): i for i, n in enumerate(names)}
    exclusions = {"unknown_pick": 0, "absent_target": 0, "empty_pack": 0}
    frames = []
    count = done = 0
    reader = pd.read_csv(
        args.drafts,
        usecols=esm.SOURCE_COLUMNS + fields + pack_cols + pool_cols,
        chunksize=args.chunk_size,
    )
    for chunk in reader:
        if args.limit and count >= args.limit:
            break
        if args.limit:
            chunk = chunk.iloc[: args.limit - count]
        esm.check_source(chunk, args.set, args.format)
        count += len(chunk)
        pack = chunk[pack_cols].to_numpy(dtype=np.int16)
        pool = chunk[pool_cols].to_numpy(dtype=np.int16)
        if (pack < 0).any() or (pool < 0).any():
            raise ValueError("negative pack/pool counts")
        targets = np.array([name_lookup.get(norm_17lands(n), -1) for n in chunk.pick])
        valid = np.ones(len(chunk), dtype=bool)
        reasons = {
            "unknown_pick": targets < 0,
            "absent_target": pack[np.arange(len(pack)), np.maximum(targets, 0)] <= 0,
            "empty_pack": (pack > 0).sum(1) == 0,
        }
        for name, mask in reasons.items():
            exclusions[name] += int((valid & mask).sum())
            valid &= ~mask
        chunk = chunk.loc[valid].reset_index(drop=True)
        pack, pool, targets = pack[valid], pool[valid], targets[valid]
        draft = position.get_indexer(chunk.draft_id)
        if (draft < 0).any():
            raise ValueError("a scored row's draft is missing from the first pass")
        parts = []
        for lo in range(0, len(chunk), args.batch_size):
            hi = min(lo + args.batch_size, len(chunk))
            batch = chunk.iloc[lo:hi]
            feed, slots, sizes = esm.make_feed(
                batch, pack[lo:hi], pool[lo:hi], *context
            )
            target_pos = (slots == targets[lo:hi, None]).argmax(1)
            rows = draft[lo:hi]
            own = hob.skill_ids(pairs["wr_true"][rows], pairs["games_true"][rows])
            if not all(
                np.array_equal(a, b)
                for a, b in zip(own, (feed["wr_id"], feed["games_id"]))
            ):
                raise ValueError("a row's pair differs from its draft's pair")
            ids = condition_ids(
                feed,
                pairs["wr_permuted"][rows],
                pairs["games_permuted"][rows],
                constant,
                serving,
            )
            out = {key: batch[key].to_numpy() for key in KEYS}
            out["pack_size"] = sizes.astype(np.int8)
            out["target"] = targets[lo:hi].astype(np.int16)
            # The two columns evalproto.expert_slice reads, as the evaluator
            # writes them.
            out["wr_bucket"] = np.where(
                feed["wr_id"] == MISSING_ID, np.nan, feed["wr_id"] / 50.0
            )
            out["n_games_bucket"] = batch.user_n_games_bucket.fillna(0).to_numpy(
                dtype=np.int16
            )
            out.update(score_batch(scorer, feed, slots, target_pos, ids))
            parts.append(pd.DataFrame(out))
        if parts:
            part = pd.concat(parts, ignore_index=True)
            check_baseline(part, base, done)
            done += len(part)
            frames.append(part)
        print(
            f"{args.set}: scored {done:,}/{count:,} rows "
            f"({count / (time.time() - start):,.0f}/s)",
            flush=True,
        )
    picks = pd.concat(frames, ignore_index=True)
    if not args.limit and len(picks) != len(base):
        raise ValueError(
            f"the baseline holds {len(base):,} rows, this pass scored {len(picks):,}"
        )
    if picks.duplicated(KEYS).any():
        raise ValueError("duplicate raw draft/pack/pick keys")

    out_dir = args.private_dir / args.set
    out_dir.mkdir(parents=True, exist_ok=True)
    picks.to_parquet(out_dir / "picks.parquet", index=False)
    table.to_csv(out_dir / "assignment.csv", index=False)
    (out_dir / "names.json").write_text(json.dumps(names) + "\n")
    wr_id, games_id = (int(ids[0]) for ids in pair_ids(constant))
    rows = int(table.rows.sum())
    summary = {
        "experiment": EXPERIMENT,
        "set": args.set,
        "format": args.format,
        "format_id": format_id,
        "model": model.name,
        "model_id": meta["model_id"],
        "checkpoint_sha256": meta["checkpoint_sha256"],
        "feature_manifest_content_hash": meta["manifest_hash"],
        "export_sha256": digests["export_sha256"],
        "meta_sha256": digests["meta_sha256"],
        "serving_pair": serving,
        "missing_id": MISSING_ID,
        "permutation_seed": SEED,
        "drafts": esm.public_path(args.drafts),
        "drafts_sha256": digests["drafts_sha256"],
        "features": esm.public_path(npz),
        "features_sha256": digests["features_sha256"],
        "baseline": esm.public_path(args.baseline),
        "baseline_predictions_sha256": digests["baseline_predictions_sha256"],
        "baseline_summary_sha256": digests["baseline_summary_sha256"],
        "condition_a_equals_baseline": True,
        "baseline_columns_compared": sorted(set(BASELINE_COLUMNS.values())),
        "input_rows": count,
        "scored_picks": len(picks),
        "exclusions": exclusions,
        "draft_file_rows": rows,
        "draft_file_drafts": len(table),
        "constant_pair": {
            **constant,
            "wr_id": wr_id,
            "games_id": games_id,
            "share_of_rows": constant["rows"] / rows,
        },
        "permuted_drafts_with_unchanged_pair": int(unchanged.sum()),
        "permuted_rows_with_unchanged_pair": int(
            table.rows.to_numpy()[unchanged].sum()
        ),
        "picks_sha256": hob.sha(out_dir / "picks.parquet"),
        "assignment_sha256": hob.sha(out_dir / "assignment.csv"),
        "script_sha256": hob.sha(Path(__file__)),
        "imported_sha256": imported_digests(),
        "python": platform.python_version(),
        "numpy": np.__version__,
        "pandas": pd.__version__,
        "pyarrow": pyarrow.__version__,
        "onnxruntime": ort.__version__,
        "threads": args.threads,
        "batch_size": args.batch_size,
        "chunk_size": args.chunk_size,
        "elapsed_s": round(time.time() - start, 2),
        "smoke_limit": args.limit,
    }
    (out_dir / "score_summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(json.dumps(summary, indent=2), flush=True)


def imported_digests():
    """Digests of the files whose functions define the scoring and the slices."""
    files = (Path(esm.__file__), Path(hob.__file__), Path(evalproto.__file__))
    return {esm.public_path(path): hob.sha(path) for path in files}


def by_draft(codes, n_drafts, mask, values):
    """Per-draft sum of `values` and pick count over the masked picks.

    Drafts keep their order of first appearance. Drafts with no masked pick
    are dropped.
    """
    n = np.bincount(codes[mask], minlength=n_drafts).astype(float)
    total = np.bincount(codes[mask], weights=values[mask], minlength=n_drafts)
    keep = n > 0
    return total[keep], n[keep]


def ratio_se(total, n):
    """Standard error of sum(total) / sum(n) with one row per draft.

    This is the linearized ratio estimator with drafts as clusters.
    """
    g = len(n)
    if g < 2:
        return float("nan")
    theta = total.sum() / n.sum()
    resid = total - theta * n
    return float(np.sqrt(g / (g - 1) * (resid**2).sum()) / n.sum())


def draft_bootstrap(total, n, replicates=BOOTSTRAP, seed=SEED):
    """Percentile 95% interval of sum(total) / sum(n) over resampled drafts."""
    rng = np.random.default_rng(seed)
    g = len(n)
    reps = np.empty(replicates)
    for i in range(replicates):
        chosen = rng.integers(0, g, size=g)
        reps[i] = total[chosen].sum() / n[chosen].sum()
    lo, hi = np.percentile(reps, [2.5, 97.5])
    return float(lo), float(hi)


def paired_difference(codes, n_drafts, mask, diff, replicates=BOOTSTRAP, seed=SEED):
    """Mean of the per-pick `diff` over the masked picks, with its SE and interval.

    Keys are suffixes: "" the mean, "_se" the draft-clustered standard error,
    "_lo" and "_hi" the draft bootstrap interval.
    """
    total, n = by_draft(codes, n_drafts, mask, diff)
    if not len(n):
        return dict.fromkeys(("", "_se", "_lo", "_hi"), float("nan"))
    lo, hi = draft_bootstrap(total, n, replicates, seed)
    return {
        "": float(total.sum() / n.sum()),
        "_se": ratio_se(total, n),
        "_lo": lo,
        "_hi": hi,
    }


def population_masks(picks):
    """Boolean masks over the picks, from the true buckets and the pack size."""

    def mask(sub):
        out = np.zeros(len(picks), dtype=bool)
        out[sub.index.to_numpy()] = True
        return out

    expert = mask(evalproto.expert_slice(picks))
    return {
        "all": np.ones(len(picks), dtype=bool),
        "experienced": expert,
        "other": ~expert,
        "non_forced": mask(evalproto.non_forced(picks)),
        "p1p1": ((picks.pack_number == 0) & (picks.pick_number == 0)).to_numpy(),
    }


def pick_values(picks, name):
    """Per-pick float64 values of one condition, whose means are the metrics."""
    rank = picks[f"rank_{name}"].to_numpy()
    prob = picks[f"prob_{name}"].to_numpy(dtype=np.float64)
    return {
        "top1": (rank == 1).astype(float),
        "top3": (rank <= 3).astype(float),
        "log_loss": -np.log(np.clip(prob, 1e-12, 1.0)),
        "mean_top_prob": picks[f"top_prob_{name}"].to_numpy(dtype=np.float64),
    }


def protocol_metrics(picks, name, mask):
    """evalproto's point statistics of one condition on a population."""
    view = pd.DataFrame(
        {
            "target_rank": picks[f"rank_{name}"].to_numpy()[mask],
            "pick_prob": picks[f"prob_{name}"].to_numpy()[mask],
        }
    )
    return {
        "top1": evalproto.top1(view),
        "top3": evalproto.topk(view, 3),
        "log_loss": evalproto.log_loss(view),
    }


def tables(picks, set_code, replicates=BOOTSTRAP, seed=SEED):
    """The results.csv rows and first_choice_changes.csv rows of one set.

    `picks` is the per-pick frame the score phase writes.
    """
    picks = picks.reset_index(drop=True)
    codes, ids = pd.factorize(picks.draft_id, sort=False)
    g = len(ids)
    masks = population_masks(picks)
    values = {name: pick_values(picks, name) for name in CONDITIONS}
    results = []
    for population in RESULT_POPULATIONS:
        mask = masks[population]
        base = {
            "set": set_code,
            "population": population,
            "n_picks": int(mask.sum()),
            "n_drafts": int(len(np.unique(codes[mask]))),
        }
        row_a = None
        for name, label in CONDITIONS.items():
            row = {**base, "condition": f"{name}_{label}"}
            if base["n_picks"]:
                row.update(protocol_metrics(picks, name, mask))
                means = {m: float(v[mask].mean()) for m, v in values[name].items()}
                for metric in ("top1", "top3", "log_loss"):
                    if not np.isclose(row[metric], means[metric], atol=1e-12):
                        raise ValueError(f"metric parity failed: {metric}")
                row["mean_top_prob"] = means["mean_top_prob"]
            for metric in ("top1", "log_loss"):
                stats = dict.fromkeys(("", "_se", "_lo", "_hi"), float("nan"))
                if name != "A":
                    diff = values[name][metric] - values["A"][metric]
                    stats = paired_difference(codes, g, mask, diff, replicates, seed)
                    # The paired mean is the difference of the two table values.
                    if base["n_picks"] and not np.isclose(
                        stats[""], row[metric] - row_a[metric], atol=1e-9
                    ):
                        raise ValueError(f"paired difference parity failed: {metric}")
                row.update({f"d_{metric}{key}": v for key, v in stats.items()})
            row_a = row_a or row
            results.append(row)
    results = pd.DataFrame(results)
    leading = ["set", "population", "condition"]
    results = results[leading + [c for c in results.columns if c not in leading]]

    changes = []
    first_a = picks.first_A.to_numpy()
    for population in CHANGE_POPULATIONS:
        mask = masks[population]
        for name, label in list(CONDITIONS.items())[1:]:
            moved = (picks[f"first_{name}"].to_numpy() != first_a).astype(float)
            changed = (
                picks[f"wr_id_{name}"].to_numpy() != picks.wr_id_A.to_numpy()
            ) | (picks[f"games_id_{name}"].to_numpy() != picks.games_id_A.to_numpy())
            if moved[~changed].any():
                raise ValueError("a first choice moved on a pick with unchanged inputs")
            total, n = by_draft(codes, g, mask, moved)
            some = len(n) > 0
            changes.append(
                {
                    "set": set_code,
                    "population": population,
                    "condition": f"{name}_{label}",
                    "n_picks": int(mask.sum()),
                    "n_drafts": len(n),
                    "share_inputs_changed": (
                        float(changed[mask].mean()) if some else float("nan")
                    ),
                    "first_choice_changed": (
                        float(total.sum() / n.sum()) if some else float("nan")
                    ),
                    "first_choice_changed_se": ratio_se(total, n),
                }
            )
    return results, pd.DataFrame(changes)


def set_facts(picks):
    """Counts that describe one set's picks and true inputs, for summary.json."""
    return {
        "picks": len(picks),
        "drafts": int(picks.draft_id.nunique()),
        "forced_picks": int((picks.pack_size < 2).sum()),
        "experienced_picks": int(len(evalproto.expert_slice(picks))),
        "picks_with_missing_true_win_rate": int((picks.wr_id_A == MISSING_ID).sum()),
        "picks_with_missing_true_games": int((picks.games_id_A == MISSING_ID).sum()),
        "picks_with_tied_top_score": {
            f"{name}_{label}": int((picks[f"ties_{name}"] > 1).sum())
            for name, label in CONDITIONS.items()
        },
    }


def check_public_dir(out, overwrite=False):
    """Refuse to write into a folder that holds another script's result."""
    if overwrite or not out.exists() or not any(out.iterdir()):
        return
    try:
        old = json.loads((out / "summary.json").read_text())
    except (FileNotFoundError, ValueError):
        old = {}
    if not isinstance(old, dict) or old.get("experiment") != EXPERIMENT:
        raise ValueError(
            f"{esm.public_path(out)} holds files that are not a {EXPERIMENT} "
            "result: pass another --public-dir, or --overwrite"
        )


def report(args):
    import pyarrow

    nonstandard = esm.check_bootstrap(args)
    out = args.public_dir
    check_public_dir(out, args.overwrite)
    results, changes, sets, model = [], [], {}, None
    for code in args.set:
        private = args.private_dir / code
        cached = json.loads((private / "score_summary.json").read_text())
        if cached["smoke_limit"]:
            raise ValueError(f"{code}: refusing a public report from a smoke run")
        if cached["set"] != code or not cached["condition_a_equals_baseline"]:
            raise ValueError(f"{code}: the cached results are not a checked {code} run")
        if cached["format"] != args.format:
            raise ValueError(
                f"{code}: cached format {cached['format']} differs from {args.format}"
            )
        if hob.sha(private / "picks.parquet") != cached["picks_sha256"]:
            raise ValueError(f"{code}: cached per-pick digest mismatch")
        identity = {key: cached.pop(key) for key in MODEL_KEYS}
        if model not in (None, identity):
            raise ValueError(f"{code} was scored with another export or seed")
        model = identity
        picks = pd.read_parquet(private / "picks.parquet")
        rows, moved = tables(picks, code, args.bootstrap, args.seed)
        results.append(rows)
        changes.append(moved)
        del cached["experiment"], cached["smoke_limit"]
        sets[code] = {**cached, **set_facts(picks)}
        print(f"{code}: {len(picks):,} picks", flush=True)
    results = pd.concat(results, ignore_index=True)
    changes = pd.concat(changes, ignore_index=True)
    files = ("results.csv", "first_choice_changes.csv")
    # Stage everything, so that a refusal leaves the public directory untouched.
    with tempfile.TemporaryDirectory() as tmp:
        stage = Path(tmp)
        results.to_csv(stage / files[0], index=False)
        changes.to_csv(stage / files[1], index=False)
        summary = {
            "experiment": EXPERIMENT,
            "result_date": RESULT_DATE,
            "note": NOTE,
            "definitions": DEFINITIONS,
            **model,
            "bootstrap_replicates": args.bootstrap,
            "bootstrap_seed": args.seed,
            "bootstrap_unit": "exact raw draft_id",
            "nonstandard": nonstandard,
            "sets": sets,
            "report_script_sha256": hob.sha(Path(__file__)),
            "imported_sha256": imported_digests(),
            "python": platform.python_version(),
            "numpy": np.__version__,
            "pandas": pd.__version__,
            "pyarrow": pyarrow.__version__,
            "outputs_sha256": {name: hob.sha(stage / name) for name in files},
        }
        text = json.dumps(summary, indent=2) + "\n"
        for private_text in {str(ROOT), str(Path.home()), str(paths.DATA_ROOT)}:
            if private_text in text:
                raise ValueError("summary.json would contain an absolute local path")
        out.mkdir(parents=True, exist_ok=True)
        for name in files:
            shutil.copyfile(stage / name, out / name)
        (out / "summary.json").write_text(text)
    shown = ["set", "population", "condition", "n_picks", "top1", "d_top1", "d_top1_se"]
    print(results[shown + ["log_loss", "d_log_loss"]].to_string(index=False))
    print(changes.to_string(index=False), flush=True)
    print(f"wrote {esm.public_path(out)}", flush=True)


PHASES = {"score": score, "report": report}


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("phase", choices=tuple(PHASES))
    parser.add_argument(
        "--set",
        required=True,
        nargs="+",
        type=str.upper,
        help="one set to score, or the sets of a report in table order",
    )
    parser.add_argument("--format", default="PremierDraft")
    parser.add_argument(
        "--drafts", type=Path, help="the draft file the baseline scored"
    )
    parser.add_argument(
        "--features",
        type=Path,
        help="the evaluator's private folder, or one features npz with its json",
    )
    parser.add_argument(
        "--baseline",
        type=Path,
        help="the baseline predictions.parquet, with prediction_summary.json beside it",
    )
    parser.add_argument("--model", type=Path, help="default: last exported tag")
    parser.add_argument(
        "--private-dir",
        type=Path,
        help=f"per-pick cache, one folder per set. Default: <DATA_ROOT>/eval/{NAME}",
    )
    parser.add_argument("--public-dir", type=Path, default=PUBLIC)
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="write into a public directory that holds another result",
    )
    parser.add_argument(
        "--nonstandard",
        action="store_true",
        help="allow a public report with a non-protocol --bootstrap or --seed",
    )
    parser.add_argument("--batch-size", type=int, default=512)
    parser.add_argument("--chunk-size", type=int, default=32768)
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--bootstrap", type=int, default=BOOTSTRAP)
    parser.add_argument("--seed", type=int, default=SEED, help="the bootstrap seed")
    args = parser.parse_args(argv)
    esm.format_id_for(args.format)
    args.private_dir = args.private_dir or paths.DATA_ROOT / "eval" / NAME
    if len(set(args.set)) != len(args.set):
        raise ValueError("--set names a set twice")
    if args.phase == "score":
        if len(args.set) != 1:
            raise ValueError("score takes one --set")
        args.set = args.set[0]
        for flag in ("drafts", "features", "baseline"):
            path = getattr(args, flag)
            if path is None:
                raise ValueError(f"score needs --{flag}")
            if not path.exists():
                raise FileNotFoundError(f"no --{flag} at {esm.public_path(path)}")
        args.model = args.model or esm.default_model()
    PHASES[args.phase](args)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, FileNotFoundError) as error:
        raise SystemExit(f"error: {error}")
