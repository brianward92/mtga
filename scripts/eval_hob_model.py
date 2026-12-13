#!/usr/bin/env python
"""Evaluate the unchanged final DraftFM on full HOB contexts; cache then report.

PYTHONPATH=. .venv/bin/python scripts/eval_hob_model.py predict
PYTHONPATH=. .venv/bin/python scripts/eval_hob_model.py report

See docs/hob_model_protocol_20260927.md. No fitting or networking occurs.
"""

import argparse
import hashlib
import io
import json
import platform
import subprocess
import time
from pathlib import Path

import numpy as np
import pandas as pd

from mtga.foundation import evalproto
from mtga.lands.names import norm_17lands
from mtga.models.draftfm import load_assets, position_features
from scripts import eval_rebuild_dev as original

ROOT = Path(__file__).resolve().parents[1]
INPUT = ROOT / "data/forecast_20260919/inputs/draft_data_public.HOB.PremierDraft.csv.gz"
PRIVATE = ROOT / "data/forecast_20260919/hob/model"
PUBLIC = ROOT / "docs/results/hob_model_20260927"
MODEL = ROOT / "electron/resources/draftfm/model/v20260809_final_d256"
ASSETS = ROOT / "data/forecast_20260919/inputs/hob_frozen_features.npz"
MANIFEST = ROOT / "paper/data/followup_20260920/forecast_manifest.json"
PROTOCOL = ROOT / "docs/hob_model_protocol_20260927.md"
DRAFT_SHA = "e4388244f7b0678f45b6c665126e54d9ec3e2c465d11be5b20a8faefd3e4015f"
BASICS = {"Plains", "Island", "Swamp", "Mountain", "Forest"}
GAMES_BUCKETS = (1, 5, 10, 50, 100, 500, 1000)
TEXT_ASSET_REV = "489379668b24f8ebd2a65404a69df2a609e78864"
TEXT_ASSET_SHA = "6d93707a4b6d7f9b856b43e24fc06a8269bb4b996d4c3f69b4a32d7ed7a629a3"


def sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def prepare(args):
    """Recover frozen features from sealed source tables and historical text vectors.

    Rebuild every structured row from source, using every original text vector.
    This does not select individual feature changes by their forecast scores.
    """
    from mtga.foundation import featurize
    from mtga.lands import paths

    seal = json.loads(args.seal_manifest.read_text())
    chain = seal["provenance"]["scryfall_source_chain"]["layer_2_processed_tables"]
    source_paths = {
        "cards_parquet_sha256": paths.SCRYFALL_CARDS_PARQUET,
        "card_faces_parquet_sha256": paths.SCRYFALL_FACES_PARQUET,
        "sets_parquet_sha256": paths.SCRYFALL_SETS_PARQUET,
    }
    digests = {key: sha(path) for key, path in source_paths.items()}
    if any(digests[key] != chain[key] for key in source_paths):
        raise ValueError("processed card inputs differ from original public seal")
    manifest = featurize.load_manifest(args.model / "featurizer_manifest.json")
    if (
        featurize.content_hash(manifest)
        != seal["provenance"]["feature_manifest_content_hash"]
    ):
        raise ValueError("feature manifest does not reproduce original seal")
    historical_bytes = subprocess.check_output(
        [
            "git",
            "show",
            f"{TEXT_ASSET_REV}:electron/resources/draftfm/sets/HOB/assets.npz",
        ],
        cwd=ROOT,
    )
    if hashlib.sha256(historical_bytes).hexdigest() != TEXT_ASSET_SHA:
        raise ValueError("historical HOB text asset digest mismatch")
    historical = np.load(io.BytesIO(historical_bytes))
    basics = load_assets(args.basic_assets)
    if (
        str(historical["manifest_hash"]) != manifest["content_hash"]
        or basics["manifest_hash"] != manifest["content_hash"]
    ):
        raise ValueError("historical text asset manifest mismatch")
    names = pd.read_csv(args.forecast).name.tolist()
    structured, _ = featurize.featurize(names, manifest)
    old_lookup = {
        norm_17lands(n.split(" // ")[0]): i for i, n in enumerate(historical["names"])
    }
    text_vectors = []
    for name in names:
        if name in BASICS:
            text_vectors.append(basics["features"][basics["names"].index(name), 391:])
        else:
            text_vectors.append(
                historical["features"][
                    old_lookup[norm_17lands(name.split(" // ")[0])], 391:
                ]
            )
    features = np.concatenate([structured, np.stack(text_vectors)], axis=1).astype(
        np.float16
    )
    rarity = next(b for b in manifest["blocks"] if b["name"] == "rarity")
    r = rarity["start"]
    args.assets.parent.mkdir(parents=True, exist_ok=True)
    np.savez(
        args.assets,
        features=features,
        names=np.array(names),
        rarity_ids=structured[:, r : r + len(rarity["columns"])]
        .argmax(1)
        .astype(np.uint8),
        grp_ids=np.array("{}"),
        manifest_hash=np.array(manifest["content_hash"]),
        picks_per_pack=np.array(14),
        set=np.array("HOB"),
        text_missing=np.array("[]"),
        built_at=np.array(
            "recovered from sealed source tables and historical frozen vectors"
        ),
    )
    metadata = {
        "processed_source_sha256": digests,
        "historical_text_asset_git_revision": TEXT_ASSET_REV,
        "historical_text_asset_sha256": TEXT_ASSET_SHA,
        "basic_asset_sha256": sha(args.basic_assets),
        "feature_manifest_content_hash": manifest["content_hash"],
        "features_sha256": sha(args.assets),
        "cards": len(names),
        "recovery": "all structured rows rebuilt from sealed processed tables; all text vectors recovered from historical model assets",
    }
    args.assets.with_suffix(".json").write_text(json.dumps(metadata, indent=2) + "\n")
    print(json.dumps(metadata, indent=2), flush=True)


def verify_inputs(args):
    manifest = json.loads(args.manifest.read_text())
    meta = json.loads((args.model / "meta.json").read_text())
    if meta["checkpoint_sha256"] != manifest["checkpoint_sha256"]:
        raise ValueError("checkpoint identity mismatch")
    digests = {name: sha(args.model / name) for name in manifest["export_sha256"]}
    if digests != manifest["export_sha256"]:
        raise ValueError("export digest mismatch")
    assets = load_assets(args.assets)
    expected = manifest["feature_manifest_content_hash"]
    if assets["manifest_hash"] != expected or meta["manifest_hash"] != expected:
        raise ValueError("feature manifest mismatch")
    if assets["features"].shape[1] != meta["feat_dim"] or meta["set_ctx"]:
        raise ValueError("unexpected model architecture")
    raw_sha = sha(args.drafts)
    if raw_sha != args.drafts_sha:
        raise ValueError("draft snapshot digest mismatch")
    recovery = json.loads(args.assets.with_suffix(".json").read_text())
    if recovery["features_sha256"] != sha(args.assets):
        raise ValueError("recovered feature digest mismatch")
    return assets, {
        "checkpoint_sha256": meta["checkpoint_sha256"],
        "feature_manifest_content_hash": expected,
        "export_sha256": digests,
        "export_validation": meta["validation"],
        "drafts_sha256": raw_sha,
        "assets_sha256": sha(args.assets),
        "assets_built_at": str(np.load(args.assets)["built_at"]),
        "feature_recovery": recovery,
        "script_sha256": sha(Path(__file__)),
        "protocol_sha256": sha(PROTOCOL),
        "python": platform.python_version(),
        "numpy": np.__version__,
        "pandas": pd.__version__,
    }


def verify_sealed_scores(args, assets, table, scorer, null):
    """Check all 193 reconstructed feature rows against the original public seal."""
    if (
        sha(args.forecast)
        != "a16c34767aa382e7703f480207f8480484e29ad22bbab2142aa2195e9b9a94a9"
    ):
        raise ValueError("original HOB forecast digest mismatch")
    forecast = pd.read_csv(args.forecast)
    indices = asset_indices(forecast.name, assets["names"])
    if (indices < 0).any() or len(forecast) != len(assets["names"]):
        raise ValueError("original HOB forecast universe mismatch")
    frame = pd.DataFrame(
        {
            "pack_number": [0],
            "pick_number": [0],
            "user_game_win_rate_bucket": [0.56],
            "user_n_games_bucket": [100],
        }
    )
    n = len(forecast)
    feed, _, _ = make_feed(
        frame,
        np.ones((1, n), dtype=np.int16),
        np.zeros((1, n), dtype=np.int16),
        table[indices],
        null,
        n,
        14,
    )
    logits = scorer.run(["logits"], feed)[0][0]
    diff = float(np.max(np.abs(logits - forecast.score.to_numpy())))
    if diff > 1e-4 or not np.array_equal(
        np.argsort(-logits), np.argsort(-forecast.score.to_numpy())
    ):
        raise ValueError(f"sealed forecast reproduction failed: max logit error {diff}")
    return {
        "sealed_forecast_sha256": sha(args.forecast),
        "sealed_forecast_max_abs_logit_error": diff,
        "sealed_forecast_identical_ordering": True,
        "sealed_forecast_cards_reproduced": n,
    }


def asset_indices(raw_names, asset_names):
    lookup = {}
    for i, name in enumerate(asset_names):
        for alias in {norm_17lands(name), norm_17lands(name.split(" // ")[0])}:
            if alias in lookup and lookup[alias] != i:
                raise ValueError(f"ambiguous asset alias: {alias}")
            lookup[alias] = i
    return np.array([lookup.get(norm_17lands(n), -1) for n in raw_names])


def sparse_inputs(counts, table, null=None):
    """Distinct candidate rows, padded and masked; counts preserve pool copies."""
    valid = counts > 0
    sizes = valid.sum(1)
    width = max(1, int(sizes.max()))
    slots = np.zeros((len(counts), width), dtype=np.int64)
    values = np.zeros_like(slots)
    mask = np.ones_like(slots, dtype=bool)
    rows, cols = np.nonzero(valid)
    starts = np.cumsum(sizes) - sizes
    positions = np.arange(len(rows)) - starts[rows]
    slots[rows, positions] = cols
    values[rows, positions] = np.minimum(counts[rows, cols], 8)
    mask[rows, positions] = False
    emb = table[slots].copy()
    if null is not None:
        empty = sizes == 0
        emb[empty, 0] = null
        mask[empty, 0] = False
    return emb, values, mask, slots, sizes


def skill_ids(wr, games):
    wr = np.asarray(wr, dtype=float)
    ids = np.clip(np.round(np.nan_to_num(wr, nan=-1.0) * 50), 15, 45).astype(np.int64)
    ids[np.isnan(wr)] = 255
    gids = np.full(len(wr), 255, dtype=np.int64)
    for i, bucket in enumerate(GAMES_BUCKETS):
        gids[np.asarray(games) == bucket] = i
    return ids, gids


def make_feed(frame, pack, pool, table, null, vocab_size, ppp):
    pe, pc, pm, _, _ = sparse_inputs(pool, table, null)
    ke, _, km, slots, sizes = sparse_inputs(pack, table)
    wr, games = skill_ids(frame.user_game_win_rate_bucket, frame.user_n_games_bucket)
    feed = {
        "pool_emb": pe,
        "pool_counts": pc,
        "pool_mask": pm,
        "pack_emb": ke,
        "pack_mask": km,
        "wr_id": wr,
        "games_id": games,
        "format_id": np.zeros(len(frame), dtype=np.int64),
        "position": np.concatenate(
            [
                position_features(int(p), int(k), ppp)
                for p, k in zip(frame.pack_number, frame.pick_number)
            ]
        ),
        "set_scalars": np.tile(
            np.array(
                [[vocab_size / 400, ppp == 13, ppp == 14, ppp == 15]], dtype=np.float32
            ),
            (len(frame), 1),
        ),
    }
    return feed, slots, sizes


def logits_metrics(logits, targets):
    target_logits = logits[np.arange(len(logits)), targets]
    rank = 1 + (logits > target_logits[:, None]).sum(1)
    peak = logits.max(1)
    exp = np.exp(logits - peak[:, None])
    prob = exp / exp.sum(1, keepdims=True)
    ties = (logits == peak[:, None]).sum(1)
    return {
        "target_rank": rank.astype(np.int8),
        "top1": rank == 1,
        "top3": rank <= 3,
        "pick_prob": prob[np.arange(len(prob)), targets],
        "top_prob": prob.max(1),
        "argmax_hit": logits.argmax(1) == targets,
        "top_tie_count": ties.astype(np.int8),
        "top1_fractional": (rank == 1) / ties,
    }


def predict(args):
    import onnxruntime as ort

    assets, provenance = verify_inputs(args)
    args.private.mkdir(parents=True, exist_ok=True)
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = args.threads
    opts.inter_op_num_threads = 1
    encoder = ort.InferenceSession(
        str(args.model / "card_encoder.onnx"), opts, providers=["CPUExecutionProvider"]
    )
    scorer = ort.InferenceSession(
        str(args.model / "scorer.onnx"), opts, providers=["CPUExecutionProvider"]
    )
    table = encoder.run(["card_emb"], {"features": assets["features"]})[0]
    null = np.load(args.model / "constants.npz")["pool_null_input"].astype(np.float32)
    provenance.update(verify_sealed_scores(args, assets, table, scorer, null))
    header = pd.read_csv(args.drafts, nrows=0)
    names = [c[10:] for c in header if c.startswith("pack_card_")]
    indices = asset_indices(names, assets["names"])
    unknown = indices < 0
    # Keep raw vocabulary size as original shard scalars do, even zero-count basics.
    source_table = table[np.maximum(indices, 0)]
    pack_cols = ["pack_card_" + n for n in names]
    pool_cols = ["pool_" + n for n in names]
    fields = [
        "draft_id",
        "draft_time",
        "pack_number",
        "pick_number",
        "pick",
        "user_game_win_rate_bucket",
        "user_n_games_bucket",
    ]
    frames = []
    exclusions = {
        "unknown_pack_or_pool": 0,
        "unknown_pick": 0,
        "absent_target": 0,
        "empty_pack": 0,
    }
    count = 0
    parity_max = 0.0
    parity_cases = 0
    start = time.time()
    name_lookup = {norm_17lands(n): i for i, n in enumerate(names)}
    basic_indices = np.array([n in BASICS for n in names])
    skill_slice_disagreements = 0
    reader = pd.read_csv(
        args.drafts, usecols=fields + pack_cols + pool_cols, chunksize=args.chunk_size
    )
    for chunk in reader:
        if args.limit and count >= args.limit:
            break
        if args.limit:
            chunk = chunk.iloc[: args.limit - count]
        count += len(chunk)
        pack = chunk[pack_cols].to_numpy(dtype=np.int16)
        pool = chunk[pool_cols].to_numpy(dtype=np.int16)
        if (pack < 0).any() or (pool < 0).any():
            raise ValueError("negative pack/pool counts")
        targets = np.array([name_lookup.get(norm_17lands(n), -1) for n in chunk.pick])
        valid = np.ones(len(chunk), dtype=bool)
        reasons = {
            "unknown_pack_or_pool": (
                (pack[:, unknown] > 0).any(1) | (pool[:, unknown] > 0).any(1)
            ),
            "unknown_pick": (targets < 0) | unknown[np.maximum(targets, 0)],
            "absent_target": pack[np.arange(len(pack)), np.maximum(targets, 0)] <= 0,
            "empty_pack": (pack > 0).sum(1) == 0,
        }
        for name, mask in reasons.items():
            exclusions[name] += int((valid & mask).sum())
            valid &= ~mask
        chunk = chunk.loc[valid].reset_index(drop=True)
        pack, pool, targets = pack[valid], pool[valid], targets[valid]
        for lo in range(0, len(chunk), args.batch_size):
            hi = min(lo + args.batch_size, len(chunk))
            batch = chunk.iloc[lo:hi]
            feed, slots, sizes = make_feed(
                batch,
                pack[lo:hi],
                pool[lo:hi],
                source_table,
                null,
                len(names),
                assets["picks_per_pack"],
            )
            logits = scorer.run(["logits"], feed)[0]
            target_pos = (slots == targets[lo:hi, None]).argmax(1)
            if parity_cases < 60:
                for j in (0, len(batch) // 2, len(batch) - 1):
                    one, _, _ = make_feed(
                        batch.iloc[j : j + 1],
                        pack[lo + j : lo + j + 1],
                        pool[lo + j : lo + j + 1],
                        source_table,
                        null,
                        len(names),
                        assets["picks_per_pack"],
                    )
                    check = scorer.run(["logits"], one)[0][0]
                    diff = float(
                        np.max(np.abs(check[: sizes[j]] - logits[j, : sizes[j]]))
                    )
                    parity_max = max(parity_max, diff)
                    parity_cases += 1
                    if diff > 1e-4:
                        raise ValueError(f"batch/individual parity failed: {diff}")
            out = batch[fields[:5]].copy().reset_index(drop=True)
            out["raw_wr_bucket"] = batch.user_game_win_rate_bucket.to_numpy()
            wr_ids = feed["wr_id"]
            out["wr_bucket"] = np.where(wr_ids == 255, np.nan, wr_ids / 50.0)
            skill_slice_disagreements += int(
                ((out.raw_wr_bucket >= 0.55) != (out.wr_bucket >= 0.55)).sum()
            )
            out["n_games_bucket"] = batch.user_n_games_bucket.fillna(0).to_numpy(
                dtype=np.int16
            )
            out["n_options"] = out["pack_size"] = sizes.astype(np.int8)
            for key, val in logits_metrics(logits, target_pos).items():
                out[key] = val
            nonbasic_mask = ~feed["pack_mask"] & ~basic_indices[slots]
            n_nonbasic = nonbasic_mask.sum(1)
            nonbasic_logits = np.where(nonbasic_mask, logits, -np.inf)
            valid_nonbasic = (n_nonbasic > 0) & ~basic_indices[targets[lo:hi]]
            out["n_nonbasic_options"] = n_nonbasic.astype(np.int8)
            out["nonbasic_top1_fractional"] = np.nan
            out["nonbasic_top_tie_count"] = np.nan
            if valid_nonbasic.any():
                nb = logits_metrics(
                    nonbasic_logits[valid_nonbasic], target_pos[valid_nonbasic]
                )
                out.loc[valid_nonbasic, "nonbasic_top1_fractional"] = nb[
                    "top1_fractional"
                ]
                out.loc[valid_nonbasic, "nonbasic_top_tie_count"] = nb["top_tie_count"]
            out["log_loss"] = -np.log(np.clip(out.pick_prob.to_numpy(), 1e-12, 1))
            frames.append(out)
        print(
            f"scored {sum(map(len, frames)):,}/{count:,} rows ({count/(time.time()-start):,.0f}/s)",
            flush=True,
        )
    predictions = pd.concat(frames, ignore_index=True)
    if predictions.duplicated(["draft_id", "pack_number", "pick_number"]).any():
        raise ValueError("duplicate raw draft/pack/pick keys")
    predictions.to_parquet(args.private / "predictions.parquet", index=False)
    provenance.update(
        {
            "set": "HOB",
            "format": "PremierDraft",
            "model": "DraftFM-final-d256",
            "conditioning": "human: observed skill, pack, pool, and position",
            "vocab_size": len(names),
            "asset_names": len(assets["names"]),
            "unknown_asset_names": [n for n, missing in zip(names, unknown) if missing],
            "picks_per_pack": assets["picks_per_pack"],
            "input_rows": count,
            "scored_rows": len(predictions),
            "drafts": int(predictions.draft_id.nunique()),
            "exclusions": exclusions,
            "forced_picks": int((predictions.n_options == 1).sum()),
            "date_min": predictions.draft_time.min(),
            "date_max": predictions.draft_time.max(),
            "argmax_rank_disagreements": int(
                (predictions.argmax_hit != predictions.top1).sum()
            ),
            "raw_vs_encoded_expert_slice_disagreements": skill_slice_disagreements,
            "batch_individual_parity_cases": parity_cases,
            "batch_individual_max_abs_logit_error": parity_max,
            "elapsed_s": round(time.time() - start, 2),
            "onnxruntime": ort.__version__,
            "predictions_sha256": sha(args.private / "predictions.parquet"),
            "smoke_limit": args.limit,
        }
    )
    (args.private / "prediction_summary.json").write_text(
        json.dumps(provenance, indent=2) + "\n"
    )
    print(json.dumps(provenance, indent=2), flush=True)


def chance_metrics(frame, b, seed):
    values = np.column_stack(
        [
            (frame.target_rank == 1).to_numpy(float),
            1 / frame.n_options.to_numpy(float),
            frame.top_prob.to_numpy(float),
        ]
    )
    codes, ids = pd.factorize(frame.draft_id, sort=False)
    counts = np.bincount(codes).astype(float)
    sums = np.column_stack([np.bincount(codes, weights=v) for v in values.T])
    rng = np.random.default_rng(seed)
    reps = np.empty((b, 3))
    for i in range(b):
        chosen = rng.integers(0, len(ids), size=len(ids))
        reps[i] = sums[chosen].sum(0) / counts[chosen].sum()
    point = values.mean(0)
    result = {}
    for name, value, samples in (
        ("random_top1", point[1], reps[:, 1]),
        ("mean_top_prob", point[2], reps[:, 2]),
    ):
        lo, hi = np.percentile(samples, [2.5, 97.5])
        result.update(
            {name: float(value), name + "_lo": float(lo), name + "_hi": float(hi)}
        )
    if point[1] < 1:
        defined = reps[:, 1] < 1
        normalized = (reps[defined, 0] - reps[defined, 1]) / (1 - reps[defined, 1])
        lo, hi = (
            np.percentile(normalized, [2.5, 97.5]) if len(normalized) else (None, None)
        )
        result.update(
            chance_normalized=float((point[0] - point[1]) / (1 - point[1])),
            chance_normalized_lo=float(lo) if lo is not None else None,
            chance_normalized_hi=float(hi) if hi is not None else None,
            chance_normalized_undefined_resamples=int((~defined).sum()),
        )
    else:
        result.update(
            chance_normalized=None,
            chance_normalized_lo=None,
            chance_normalized_hi=None,
            chance_normalized_undefined_resamples=b,
        )
    return result


def metric_row(frame, b, seed):
    row, _ = original.block_metrics(frame, b, seed)
    for name, fn in (
        ("top1", evalproto.top1),
        ("top3", evalproto.topk),
        ("log_loss", evalproto.log_loss),
        ("ece", evalproto.ece),
    ):
        if not np.isclose(row[name], fn(frame), atol=1e-12):
            raise ValueError(f"metric parity failed: {name}")
    return {**row, **chance_metrics(frame, b, seed)}


def report(args):
    args.out.mkdir(parents=True, exist_ok=True)
    provenance = json.loads((args.private / "prediction_summary.json").read_text())
    if provenance["smoke_limit"]:
        raise ValueError("refusing public report from a smoke run")
    if sha(args.private / "predictions.parquet") != provenance["predictions_sha256"]:
        raise ValueError("cached prediction digest mismatch")
    frame = pd.read_parquet(args.private / "predictions.parquet")
    rows, curves = [], []
    for label, sliced in (("all", frame), ("expert", evalproto.expert_slice(frame))):
        for policy, sub in (
            ("all_picks", sliced),
            ("non_forced", evalproto.non_forced(sliced)),
        ):
            base = {
                "model": "DraftFM-final-d256",
                "set": "HOB",
                "format": "PremierDraft",
                "slice": label,
                "picks": policy,
            }
            row = {**base, **metric_row(sub, args.bootstrap, args.seed)}
            rows.append(row)
            print(
                f"{label}/{policy}: {row['n_picks']:,} picks top1={row['top1']:.6f}",
                flush=True,
            )
            for (pack, pick), cell in sub.groupby(
                ["pack_number", "pick_number"], sort=True
            ):
                curves.append(
                    {
                        **base,
                        "pack_number": int(pack),
                        "pick_number": int(pick),
                        **metric_row(cell, args.bootstrap, args.seed),
                    }
                )
    pd.DataFrame(rows).to_csv(args.out / "metrics.csv", index=False)
    pd.DataFrame(curves).to_csv(args.out / "by_position.csv", index=False)
    provenance.update(
        bootstrap_replicates=args.bootstrap,
        bootstrap_seed=args.seed,
        bootstrap_unit="exact raw draft_id",
        ece_bins=15,
        ece_interval="fixed full-sample equal-mass bin assignments",
        metrics=rows,
        report_script_sha256=sha(Path(__file__)),
        report_protocol_sha256=sha(PROTOCOL),
    )
    (args.out / "summary.json").write_text(json.dumps(provenance, indent=2) + "\n")
    plot(pd.DataFrame(curves), args.out)


def plot(curves, out):
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    plt.rcParams.update({"font.family": "DejaVu Sans", "font.size": 10})
    fig, axes = plt.subplots(2, 3, figsize=(10, 5.6), sharex=True, sharey="row")
    for pack in range(3):
        for label, color, title in (
            ("all", "#2a78d6", "All players"),
            ("expert", "#eb6834", "Experienced players"),
        ):
            cell = curves[
                (curves.slice == label)
                & (curves.picks == "non_forced")
                & (curves.pack_number == pack)
            ]
            x = cell.pick_number.to_numpy() + 1
            for ax, metric in (
                (axes[0, pack], "top1"),
                (axes[1, pack], "chance_normalized"),
            ):
                ax.plot(x, 100 * cell[metric], color=color, label=title)
                ax.fill_between(
                    x,
                    100 * cell[metric + "_lo"],
                    100 * cell[metric + "_hi"],
                    color=color,
                    alpha=0.15,
                )
            if label == "all":
                axes[0, pack].plot(
                    x,
                    100 * cell.random_top1,
                    "--",
                    color="#777777",
                    label="Uniform chance",
                )
        axes[0, pack].set_title(f"Pack {pack+1}")
        axes[1, pack].set_xlabel("Pick within pack")
        for ax in axes[:, pack]:
            ax.grid(axis="y", alpha=0.2)
            ax.spines[["top", "right"]].set_visible(False)
            ax.set_xticks([1, 4, 7, 10, 13])
    axes[0, 0].set_ylabel("Top-1 agreement (%)")
    axes[1, 0].set_ylabel("Chance-normalized (%)")
    handles, labels = axes[0, 0].get_legend_handles_labels()
    fig.legend(handles, labels, loc="lower center", ncol=3, frameon=False)
    fig.tight_layout(rect=(0, 0.06, 1, 1))
    for suffix in ("pdf", "png", "svg"):
        fig.savefig(out / f"model_by_position.{suffix}", dpi=180, bbox_inches="tight")
    plt.close(fig)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("prepare", "predict", "report"))
    parser.add_argument("--drafts", type=Path, default=INPUT)
    parser.add_argument("--drafts-sha", default=DRAFT_SHA)
    parser.add_argument("--model", type=Path, default=MODEL)
    parser.add_argument("--assets", type=Path, default=ASSETS)
    parser.add_argument(
        "--basic-assets",
        type=Path,
        default=ROOT / "electron/resources/draftfm/sets/BRO/assets.npz",
    )
    parser.add_argument(
        "--forecast",
        type=Path,
        default=ROOT / "data/forecast_20260919/inputs/hob_p1p1_forecast.csv",
    )
    parser.add_argument("--manifest", type=Path, default=MANIFEST)
    parser.add_argument(
        "--seal-manifest",
        type=Path,
        default=ROOT / "data/forecast_20260919/inputs/seal_manifest.json",
    )
    parser.add_argument("--private", type=Path, default=PRIVATE)
    parser.add_argument("--out", type=Path, default=PUBLIC)
    parser.add_argument("--batch-size", type=int, default=512)
    parser.add_argument("--chunk-size", type=int, default=32768)
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--bootstrap", type=int, default=1000)
    parser.add_argument("--seed", type=int, default=20260809)
    args = parser.parse_args()
    {"prepare": prepare, "predict": predict, "report": report}[args.phase](args)


if __name__ == "__main__":
    main()
