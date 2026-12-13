#!/usr/bin/env python
"""Evaluate the frozen shipped DraftFM out of sample on one set's 17Lands drafts.

PYTHONPATH=. .venv/bin/python scripts/eval_set_model.py --set CODE all
PYTHONPATH=. .venv/bin/python scripts/eval_set_model.py --set CODE
    [--format PremierDraft] {assets,predict,report,all}
    [--drafts PATH] [--date YYYYMMDD]
    [--extra-assets NPZ]... [--alias 'DRAFT NAME=ASSET NAME']...

assets   build <DATA_ROOT>/eval/<CODE>/<FORMAT>/features.npz for the draft header
predict  verify inputs, score every observed pick, cache predictions privately
report   aggregate tables and figure from the cached predictions (no inference)

The method is docs/hob_model_protocol_20260927.md with the set, format and
picks per pack as parameters; scripts/eval_hob_model.py supplies the kernels.
No fitting or networking occurs.

Refusals, each with its explicit opt-in:
  a set in the model's training list            --allow-in-sample
  a result directory holding another result     --overwrite (or --public-dir)
  --bootstrap/--seed other than the protocol's  --nonstandard
The draft file's expansion and event_type columns must equal --set and
--format on every row, and --format must be one the model was trained with.

Every pack_card_ column must map to a feature row or the assets phase fails.
Cards the set's own features lack (a bonus sheet built as its own bundle by
scripts/build_app_bundle.py --set SHEET --out DIR) come from --extra-assets,
and a card the draft file spells differently is named with --alias;
features.json records which names came from where.
"""

import argparse
import datetime
import json
import platform
import re
import shutil
import tempfile
import time
from pathlib import Path

import numpy as np
import pandas as pd

from mtga.foundation import evalproto
from mtga.lands import paths
from mtga.lands.names import norm_17lands
from mtga.models.draftfm import FORMAT_IDS, load_assets
from scripts import eval_hob_model as hob

ROOT = Path(__file__).resolve().parents[1]
MODELS = ROOT / "electron/resources/draftfm/model"
SETS = ROOT / "electron/resources/draftfm/sets"
RESULTS = ROOT / "docs/results"
PROTOCOL = ROOT / "docs/hob_model_protocol_20260927.md"
# Recorded digests of the shipped export; used when it names the same checkpoint.
EXPORT_MANIFEST = ROOT / "paper/data/followup_20260920/forecast_manifest.json"
# Protocol constants: a public report with other values needs --nonstandard.
BOOTSTRAP = 1000
SEED = 20260809
# Position features and the by-position figure assume three packs.
PACKS = 3
SOURCE_COLUMNS = ["expansion", "event_type"]
# Fixed conditioning of a sealed first-pick forecast (scripts/score_hob_forecast.py).
FORECAST_PICKS_PER_PACK = 14
PPP_SAMPLE_ROWS = 200_000


def default_model():
    tags = sorted(p.parent.name for p in MODELS.glob("*/scorer.onnx"))
    if not tags:
        raise FileNotFoundError(f"no exported model under {public_path(MODELS)}")
    return MODELS / tags[-1]


def model_label(tag, sample="out-of-sample"):
    """v20260809_final_d256 -> DraftFM-final-d256, marked when in-sample."""
    label = "DraftFM-" + re.sub(r"^v\d+_", "", tag).replace("_", "-")
    return label if sample == "out-of-sample" else f"{label} ({sample})"


def public_path(path):
    """Repo-relative, data-root-relative, or bare file name: never absolute."""
    path = Path(path).resolve()
    for base, prefix in ((ROOT, ""), (paths.DATA_ROOT.resolve(), "$MTGA_DATA_ROOT/")):
        if path.is_relative_to(base):
            return prefix + path.relative_to(base).as_posix()
    return path.name


def sample_label(set_code, meta, allow_in_sample=False):
    """Refuse a training set unless explicitly allowed; then label it in-sample."""
    if set_code.upper() not in {s.upper() for s, _ in meta["config"]["sets"]}:
        return "out-of-sample"
    if not allow_in_sample:
        raise ValueError(
            f"{set_code} is in the training corpus of {meta['model_id']}: this "
            "would not be an out-of-sample evaluation. Pass --allow-in-sample "
            "to run it anyway; every output is then labeled in-sample."
        )
    return "in-sample"


def resolve_picks_per_pack(set_code, index, observed=None):
    """sets/index.json value, else the data's max pick_number + 1; they must agree."""
    listed = index.get("sets", {}).get(set_code, {}).get("picks_per_pack")
    if listed and observed and int(listed) != int(observed):
        raise ValueError(
            f"{set_code} picks per pack: sets/index.json says {listed}, "
            f"the draft file shows {observed}"
        )
    if not (listed or observed):
        raise ValueError(f"cannot determine picks per pack for {set_code}")
    return int(listed or observed)


def format_id_for(fmt):
    """The trained id of a draft format; an unknown name is an error, not id 2."""
    if fmt not in FORMAT_IDS:
        raise ValueError(
            f"format {fmt!r} is not one the model was trained with "
            f"({', '.join(FORMAT_IDS)}; names are case-sensitive)"
        )
    return FORMAT_IDS[fmt]


def header_names(drafts):
    columns = list(pd.read_csv(drafts, nrows=0))
    missing = [c for c in SOURCE_COLUMNS if c not in columns]
    if missing:
        raise ValueError(
            f"draft file has no {' or '.join(missing)} column: cannot confirm "
            "that it holds the --set and --format asked for"
        )
    return [c[10:] for c in columns if c.startswith("pack_card_")]


def check_source(frame, set_code, fmt):
    """Every row must be a draft of this set in this format."""
    sets = {str(v).upper() for v in frame.expansion.unique()}
    formats = {str(v) for v in frame.event_type.unique()}
    for column, flag, wanted, values in (
        ("expansion", "--set", set_code, sets),
        ("event_type", "--format", fmt, formats),
    ):
        if values - {wanted}:
            raise ValueError(
                f"draft file {column} is {sorted(values)}, but {flag} is {wanted}"
            )


def map_names(names, asset_names):
    indices = hob.asset_indices(names, asset_names)
    if (indices < 0).any():
        missing = [n for n, i in zip(names, indices) if i < 0]
        raise ValueError(f"{len(missing)} draft-file cards have no features: {missing}")
    return indices


def parse_alias(text):
    """'DRAFT NAME=ASSET NAME' -> (draft name, asset name)."""
    draft_name, _, asset_name = (part.strip() for part in text.partition("="))
    if not (draft_name and asset_name):
        raise ValueError(f"--alias wants 'DRAFT NAME=ASSET NAME', got {text!r}")
    return draft_name, asset_name


def build_assets(
    set_code,
    names,
    source,
    basic_assets,
    model,
    picks_per_pack,
    out,
    extra_assets=(),
    aliases=None,
):
    """Write load_assets-readable features covering every draft-header card.

    Rows come from `source` (a set bundle's assets.npz, or sealed forecast
    features with only names and features); basic lands the source lacks are
    taken from `basic_assets`, as the HOB feature recovery took them from BRO.
    Other cards the source lacks are taken from `extra_assets`, in order: set
    bundles built against the same feature manifest. `aliases` maps a draft
    name to the source's spelling of the same card; the row keeps its features
    and takes the draft name.
    """
    meta = json.loads((model / "meta.json").read_text())
    manifest = json.loads((model / "featurizer_manifest.json").read_text())
    expected = meta["manifest_hash"]
    if manifest["content_hash"] != expected:
        raise ValueError("model meta and featurizer manifest disagree")
    with np.load(source, allow_pickle=False) as z:
        src = {k: z[k] for k in z.files}
    sidecar = Path(source).with_name("features_manifest.json")
    side = json.loads(sidecar.read_text()) if sidecar.exists() else {}
    src_hash = side.get("feature_manifest_content_hash")
    if "manifest_hash" in src:
        src_hash = str(src["manifest_hash"])
    if not src_hash:
        raise ValueError(f"{Path(source).name} records no feature manifest hash")
    if src_hash != expected:
        raise ValueError(
            f"feature manifest mismatch: features {src_hash[:12]} "
            f"vs model {expected[:12]}"
        )
    # A sealed-features sidecar vouches for one file built for one checkpoint.
    source_sha = hob.sha(source)
    if side.get("features_sha256") and side["features_sha256"] != source_sha:
        raise ValueError(
            f"{Path(source).name} sha256 differs from the features_sha256 "
            f"recorded in {sidecar.name}"
        )
    if (
        side.get("checkpoint_sha256")
        and side["checkpoint_sha256"] != meta["checkpoint_sha256"]
    ):
        raise ValueError(
            f"{sidecar.name} records features built for another checkpoint "
            f"than {meta['model_id']}"
        )
    features = src["features"]
    if features.shape[1] != meta["feat_dim"]:
        raise ValueError("feature width differs from the model's")
    block = next(b for b in manifest["blocks"] if b["name"] == "rarity")
    one_hot = features[:, block["start"] : block["start"] + len(block["columns"])]
    rarity = src.get("rarity_ids", one_hot.argmax(1)).astype(np.uint8)
    asset_names = [str(n) for n in src["names"]]
    aliases = dict(aliases or {})
    unmapped = {
        n for n, i in zip(names, hob.asset_indices(names, asset_names)) if i < 0
    }
    for draft_name, asset_name in aliases.items():
        if draft_name not in unmapped or asset_name not in asset_names:
            raise ValueError(
                f"alias {draft_name!r}={asset_name!r}: the first must be a "
                "draft-file card with no features, the second a card of "
                f"{Path(source).name}"
            )
        asset_names[asset_names.index(asset_name)] = draft_name
    missing = [
        n for n, i in zip(names, hob.asset_indices(names, asset_names)) if i < 0
    ]
    basics = [n for n in missing if n in hob.BASICS]
    extras = []
    for path in extra_assets:
        wanted = [n for n in missing if n not in hob.BASICS]
        with np.load(path, allow_pickle=False) as z:
            if "manifest_hash" not in z.files or "rarity_ids" not in z.files:
                raise ValueError(
                    f"extra assets {Path(path).name} are not a set bundle with "
                    "manifest_hash and rarity_ids"
                )
            if str(z["manifest_hash"]) != expected:
                raise ValueError(
                    f"extra assets {Path(path).name} use a different manifest"
                )
            if z["features"].shape[1] != features.shape[1]:
                raise ValueError(
                    f"extra assets {Path(path).name} have another feature width"
                )
            extra_names = [str(n) for n in z["names"]]
            found = hob.asset_indices(wanted, extra_names)
            taken = [n for n, i in zip(wanted, found) if i >= 0]
            if not taken:
                raise ValueError(
                    f"extra assets {Path(path).name} hold none of the "
                    f"{len(wanted)} draft-file cards still lacking features"
                )
            rows = found[found >= 0]
            features = np.concatenate(
                [features, z["features"][rows].astype(features.dtype)]
            )
            rarity = np.concatenate([rarity, z["rarity_ids"][rows].astype(np.uint8)])
            extras.append(
                {
                    "source": public_path(path),
                    "source_sha256": hob.sha(path),
                    "set": str(z["set"]) if "set" in z.files else None,
                    "built_at": str(z["built_at"]) if "built_at" in z.files else None,
                    "names": taken,
                }
            )
        asset_names += [extra_names[i] for i in rows]
        missing = [n for n in missing if n not in taken]
    if basics:
        with np.load(basic_assets, allow_pickle=False) as z:
            if str(z["manifest_hash"]) != expected:
                raise ValueError("basic-land assets use a different manifest")
            rows = [[str(n) for n in z["names"]].index(n) for n in basics]
            features = np.concatenate(
                [features, z["features"][rows].astype(features.dtype)]
            )
            rarity = np.concatenate([rarity, z["rarity_ids"][rows].astype(np.uint8)])
        asset_names += basics
    map_names(names, asset_names)
    out.parent.mkdir(parents=True, exist_ok=True)
    np.savez(
        out,
        features=features,
        names=np.array(asset_names),
        rarity_ids=rarity,
        grp_ids=np.array(str(src.get("grp_ids", "{}"))),
        manifest_hash=np.array(expected),
        picks_per_pack=np.array(picks_per_pack),
        set=np.array(set_code),
        text_missing=np.array(str(src.get("text_missing", "[]"))),
        built_at=np.array(str(src.get("built_at", "sealed forecast features"))),
    )
    info = {
        "source": public_path(source),
        "source_sha256": source_sha,
        "source_sidecar_checked": [
            k for k in ("features_sha256", "checkpoint_sha256") if side.get(k)
        ],
        "basics_added": basics,
        "basic_assets": public_path(basic_assets) if basics else None,
        "basic_asset_sha256": hob.sha(basic_assets) if basics else None,
        "extra_assets": extras,
        "aliases": aliases,
        "feature_manifest_content_hash": expected,
        "features_sha256": hob.sha(out),
        "cards": len(asset_names),
        "draft_header_cards": len(names),
        "picks_per_pack": picks_per_pack,
    }
    out.with_suffix(".json").write_text(json.dumps(info, indent=2) + "\n")
    return info


def assets(args):
    # Fail fast on the wrong file: the first rows here, every row in predict.
    names = header_names(args.drafts)
    sample = pd.read_csv(
        args.drafts, usecols=[*SOURCE_COLUMNS, "pick_number"], nrows=PPP_SAMPLE_ROWS
    )
    check_source(sample, args.set, args.format)
    source = args.features or SETS / args.set / "assets.npz"
    if not source.exists():
        raise FileNotFoundError(
            f"no features at {public_path(source)}: build the set bundle with "
            "scripts/build_app_bundle.py or pass --features"
        )
    ppp = resolve_picks_per_pack(
        args.set,
        json.loads((SETS / "index.json").read_text()),
        int(sample.pick_number.max()) + 1,
    )
    info = build_assets(
        args.set,
        names,
        source,
        args.basic_assets,
        args.model,
        ppp,
        args.private_dir / "features.npz",
        args.extra_assets,
        dict(parse_alias(text) for text in args.alias),
    )
    print(json.dumps(info, indent=2), flush=True)


def verify_drafts(drafts, private):
    """Check the draft file's sha256 against its sidecar and the first-use record."""
    digest = hob.sha(drafts)
    sidecar = paths.meta_path(drafts)
    side = json.loads(sidecar.read_text()) if sidecar.exists() else {}
    if side.get("sha256") and side["sha256"] != digest:
        raise ValueError("draft file sha256 differs from its .meta.json sidecar")
    record_path = private / "input.json"
    if record_path.exists():
        record = json.loads(record_path.read_text())
        if record["sha256"] == digest:
            return record
        # The record binds once predictions exist; a run that was refused
        # before scoring leaves nothing that depends on it.
        if (private / "predictions.parquet").exists():
            raise ValueError(
                f"draft file sha256 differs from the one first recorded in "
                f"{record_path.name}; use a new private directory for a new snapshot"
            )
    retrieved = side.get("retrieved_at_utc") or side.get("fetched_at")
    # Naive local time, as the downloader's fetched_at (mtga/lands/download.py).
    mtime = datetime.datetime.fromtimestamp(Path(drafts).stat().st_mtime)
    record = {
        "drafts": public_path(drafts),
        "sha256": digest,
        "sha256_source": "sidecar" if side.get("sha256") else "computed on first use",
        "bytes": Path(drafts).stat().st_size,
        "retrieved_at": retrieved or mtime.isoformat(timespec="seconds"),
        "retrieved_at_source": "sidecar" if retrieved else "file modification time",
        # derived_from: the source file and row filter of a derived draft file.
        **{
            k: side[k]
            for k in ("url", "etag", "last_modified", "derived_from")
            if side.get(k)
        },
    }
    private.mkdir(parents=True, exist_ok=True)
    record_path.write_text(json.dumps(record, indent=2) + "\n")
    return record


def make_feed(frame, pack, pool, table, null, vocab_size, ppp, format_id=0):
    """hob.make_feed with the draft format's id instead of PremierDraft's zero."""
    feed, slots, sizes = hob.make_feed(frame, pack, pool, table, null, vocab_size, ppp)
    feed["format_id"] = np.full(len(frame), format_id, dtype=np.int64)
    return feed, slots, sizes


def verify_export(model, meta, digests, manifest_path=None):
    """Check the export's files against a manifest recording their digests.

    An explicit manifest must name this checkpoint and match. Without one, the
    forecast manifest is used when it names this checkpoint; otherwise the
    export is recorded as unverified rather than refused.
    """
    unverified = {"export_verified": False, "export_manifest": None}
    path = manifest_path or EXPORT_MANIFEST
    if not path.exists():
        if manifest_path:
            raise FileNotFoundError(f"no export manifest at {public_path(path)}")
        return unverified
    manifest = json.loads(path.read_text())
    recorded = manifest.get("export_sha256")
    if manifest.get("checkpoint_sha256") != meta["checkpoint_sha256"] or not recorded:
        if manifest_path:
            raise ValueError(
                f"{path.name} does not record the export digests of "
                f"{meta['model_id']}'s checkpoint"
            )
        return unverified
    missing = sorted(set(digests) - set(recorded))
    if missing:
        if manifest_path:
            raise ValueError(
                f"{path.name} records no digest for {', '.join(missing)}"
            )
        return unverified
    for name, digest in recorded.items():
        target = model / name
        found = digests.get(name) or (hob.sha(target) if target.is_file() else None)
        if found != digest:
            raise ValueError(
                f"export digest mismatch: {name} differs from {public_path(path)}"
            )
    return {
        "export_verified": True,
        "export_manifest": public_path(path),
        "export_manifest_sha256": hob.sha(path),
    }


def verify_forecast(path, digest, assets, table, scorer, null):
    """Reproduce a sealed first-pick forecast, as hob.verify_sealed_scores does."""
    if hob.sha(path) != digest:
        raise ValueError("sealed forecast digest mismatch")
    forecast = pd.read_csv(path)
    n = len(forecast)
    indices = hob.asset_indices(forecast.name, assets["names"])
    if (indices < 0).any() or len(set(indices.tolist())) != n:
        raise ValueError("sealed forecast universe mismatch")
    frame = pd.DataFrame(
        {
            "pack_number": [0],
            "pick_number": [0],
            "user_game_win_rate_bucket": [0.56],
            "user_n_games_bucket": [100],
        }
    )
    feed, _, _ = hob.make_feed(
        frame,
        np.ones((1, n), dtype=np.int16),
        np.zeros((1, n), dtype=np.int16),
        table[indices],
        null,
        n,
        FORECAST_PICKS_PER_PACK,
    )
    logits = scorer.run(["logits"], feed)[0][0]
    diff = float(np.max(np.abs(logits - forecast.score.to_numpy())))
    if diff > 1e-4 or not np.array_equal(
        np.argsort(-logits), np.argsort(-forecast.score.to_numpy())
    ):
        raise ValueError(f"sealed forecast reproduction failed: max logit error {diff}")
    return {
        "sealed_forecast_sha256": digest,
        "sealed_forecast_max_abs_logit_error": diff,
        "sealed_forecast_identical_ordering": True,
        "sealed_forecast_cards_reproduced": n,
    }


def predict(args):
    import onnxruntime as ort
    import pyarrow

    private = args.private_dir
    meta = json.loads((args.model / "meta.json").read_text())
    sample = sample_label(args.set, meta, args.allow_in_sample)
    format_id = format_id_for(args.format)
    assembly = json.loads((private / "features.json").read_text())
    if assembly["features_sha256"] != hob.sha(private / "features.npz"):
        raise ValueError("assembled feature digest mismatch: rerun the assets phase")
    with np.load(private / "features.npz", allow_pickle=False) as z:
        cached_set = str(z["set"])
    if cached_set.upper() != args.set.upper():
        raise ValueError(
            f"cached features are for {cached_set}, not {args.set}: rerun the "
            "assets phase or use another --private-dir"
        )
    record = verify_drafts(args.drafts, private)
    names = header_names(args.drafts)
    assets = load_assets(private / "features.npz")
    if assets["manifest_hash"] != meta["manifest_hash"]:
        raise ValueError("feature manifest mismatch")
    if assets["features"].shape[1] != meta["feat_dim"] or meta["set_ctx"]:
        raise ValueError("unexpected model architecture")
    indices = map_names(names, assets["names"])
    ppp = assets["picks_per_pack"]
    export = sorted(args.model.glob("*.onnx*")) + [args.model / "constants.npz"]
    export_sha = {p.name: hob.sha(p) for p in export}
    provenance = {
        "set": args.set,
        "format": args.format,
        "format_id": format_id,
        # "model" is the exported tag; the tables' model column is the label.
        "model": args.model.name,
        "model_label": model_label(args.model.name, sample),
        "model_tag": args.model.name,
        "model_id": meta["model_id"],
        "sample": sample,
        "conditioning": "human: observed skill, pack, pool, and position",
        "checkpoint_sha256": meta["checkpoint_sha256"],
        "feature_manifest_content_hash": meta["manifest_hash"],
        "export_sha256": export_sha,
        **verify_export(args.model, meta, export_sha, args.export_manifest),
        "export_validation": meta.get("validation"),
        "input": record,
        "drafts_sha256": record["sha256"],
        "assets_sha256": assembly["features_sha256"],
        "feature_assembly": assembly,
        "script_sha256": hob.sha(Path(__file__)),
        "kernel_script_sha256": hob.sha(Path(hob.__file__)),
        "protocol": public_path(PROTOCOL),
        "protocol_sha256": hob.sha(PROTOCOL),
        "python": platform.python_version(),
        "numpy": np.__version__,
        "pandas": pd.__version__,
        "pyarrow": pyarrow.__version__,
        "onnxruntime": ort.__version__,
        "threads": args.threads,
        "batch_size": args.batch_size,
    }
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = args.threads
    opts.inter_op_num_threads = 1
    encoder, scorer = (
        ort.InferenceSession(
            str(args.model / name), opts, providers=["CPUExecutionProvider"]
        )
        for name in ("card_encoder.onnx", "scorer.onnx")
    )
    table = encoder.run(["card_emb"], {"features": assets["features"]})[0]
    null = np.load(args.model / "constants.npz")["pool_null_input"].astype(np.float32)
    if args.forecast:
        if not args.forecast_sha:
            raise ValueError("--forecast needs --forecast-sha")
        provenance.update(
            verify_forecast(
                args.forecast, args.forecast_sha, assets, table, scorer, null
            )
        )
    # Keep raw vocabulary size as original shard scalars do, even zero-count basics.
    source_table = table[indices]
    context = (source_table, null, len(names), ppp, format_id)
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
    exclusions = {"unknown_pick": 0, "absent_target": 0, "empty_pack": 0}
    count = skill_slice_disagreements = parity_cases = 0
    parity_max = 0.0
    max_pick = -1
    start = time.time()
    name_lookup = {norm_17lands(n): i for i, n in enumerate(names)}
    basic_indices = np.array([n in hob.BASICS for n in names])
    reader = pd.read_csv(
        args.drafts,
        usecols=SOURCE_COLUMNS + fields + pack_cols + pool_cols,
        chunksize=args.chunk_size,
    )
    for chunk in reader:
        if args.limit and count >= args.limit:
            break
        if args.limit:
            chunk = chunk.iloc[: args.limit - count]
        check_source(chunk, args.set, args.format)
        if int(chunk.pack_number.max()) >= PACKS:
            raise ValueError(
                f"the draft file has more than {PACKS} packs per draft: the "
                "position features and figure are defined for three"
            )
        count += len(chunk)
        max_pick = max(max_pick, int(chunk.pick_number.max()))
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
        for lo in range(0, len(chunk), args.batch_size):
            hi = min(lo + args.batch_size, len(chunk))
            batch = chunk.iloc[lo:hi]
            feed, slots, sizes = make_feed(batch, pack[lo:hi], pool[lo:hi], *context)
            logits = scorer.run(["logits"], feed)[0]
            target_pos = (slots == targets[lo:hi, None]).argmax(1)
            if parity_cases < 60:
                for j in (0, len(batch) // 2, len(batch) - 1):
                    k = slice(lo + j, lo + j + 1)
                    one, _, _ = make_feed(
                        batch.iloc[j : j + 1], pack[k], pool[k], *context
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
            for key, val in hob.logits_metrics(logits, target_pos).items():
                out[key] = val
            nonbasic_mask = ~feed["pack_mask"] & ~basic_indices[slots]
            n_nonbasic = nonbasic_mask.sum(1)
            nonbasic_logits = np.where(nonbasic_mask, logits, -np.inf)
            valid_nonbasic = (n_nonbasic > 0) & ~basic_indices[targets[lo:hi]]
            out["n_nonbasic_options"] = n_nonbasic.astype(np.int8)
            out["nonbasic_top1_fractional"] = np.nan
            out["nonbasic_top_tie_count"] = np.nan
            if valid_nonbasic.any():
                nb = hob.logits_metrics(
                    nonbasic_logits[valid_nonbasic], target_pos[valid_nonbasic]
                )
                out.loc[valid_nonbasic, "nonbasic_top1_fractional"] = nb[
                    "top1_fractional"
                ]
                out.loc[valid_nonbasic, "nonbasic_top_tie_count"] = nb["top_tie_count"]
            out["log_loss"] = -np.log(np.clip(out.pick_prob.to_numpy(), 1e-12, 1))
            frames.append(out)
        print(
            f"scored {sum(map(len, frames)):,}/{count:,} rows "
            f"({count / (time.time() - start):,.0f}/s)",
            flush=True,
        )
    if not args.limit and max_pick + 1 != ppp:
        raise ValueError(
            f"assets say {ppp} picks per pack, the draft file shows {max_pick + 1}"
        )
    predictions = pd.concat(frames, ignore_index=True)
    packs = int(predictions.pack_number.max()) + 1
    if not args.limit and packs != PACKS:
        raise ValueError(
            f"the draft file has {packs} packs per draft: the position features "
            f"and figure are defined for {PACKS}"
        )
    if predictions.duplicated(["draft_id", "pack_number", "pick_number"]).any():
        raise ValueError("duplicate raw draft/pack/pick keys")
    if sample != "out-of-sample":
        predictions["sample"] = sample
    predictions.to_parquet(private / "predictions.parquet", index=False)
    provenance.update(
        {
            "vocab_size": len(names),
            "asset_names": len(assets["names"]),
            "picks_per_pack": ppp,
            "packs": packs,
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
            "predictions_sha256": hob.sha(private / "predictions.parquet"),
            "smoke_limit": args.limit,
        }
    )
    (private / "prediction_summary.json").write_text(
        json.dumps(provenance, indent=2) + "\n"
    )
    print(json.dumps(provenance, indent=2), flush=True)


def metric_tables(frame, base, b, seed):
    """Overall rows and per-position curves, in the HOB metrics.csv schema."""
    rows, curves = [], []
    for label, sliced in (("all", frame), ("expert", evalproto.expert_slice(frame))):
        for policy, sub in (
            ("all_picks", sliced),
            ("non_forced", evalproto.non_forced(sliced)),
        ):
            cell_base = {**base, "slice": label, "picks": policy}
            # An empty population stays in the table, marked by zero counts.
            empty = {"n_picks": 0, "n_drafts": 0}
            rows.append(
                {**cell_base, **(hob.metric_row(sub, b, seed) if len(sub) else empty)}
            )
            for (pack, pick), cell in sub.groupby(
                ["pack_number", "pick_number"], sort=True
            ):
                curves.append(
                    {
                        **cell_base,
                        "pack_number": int(pack),
                        "pick_number": int(pick),
                        **hob.metric_row(cell, b, seed),
                    }
                )
    return rows, curves


def result_date(text):
    """A YYYYMMDD string naming a real calendar date."""
    try:
        if not re.fullmatch(r"\d{8}", text):
            raise ValueError
        datetime.datetime.strptime(text, "%Y%m%d")
    except ValueError:
        raise ValueError(
            f"result date must be a calendar date as YYYYMMDD, got {text!r}"
        ) from None
    return text


def check_bootstrap(args):
    """True when --bootstrap/--seed leave the protocol; that needs --nonstandard."""
    nonstandard = (args.bootstrap, args.seed) != (BOOTSTRAP, SEED)
    if nonstandard and not args.nonstandard:
        raise ValueError(
            f"--bootstrap {args.bootstrap} --seed {args.seed} differ from the "
            f"protocol's {BOOTSTRAP} and {SEED}: pass --nonstandard to publish "
            "such a report; its summary.json then says so"
        )
    return nonstandard


def check_public_dir(out, identity, overwrite=False):
    """Refuse to replace a different published result; return its summary.

    `identity` is the set, format, predictions digest and bootstrap settings of
    the result about to be written. Rewriting this script's own result of the
    same predictions is idempotent and allowed; a summary.json from another
    script (the published HOB one) is never replaced silently.
    """
    path = out / "summary.json"
    try:
        old = json.loads(path.read_text()) if path.exists() else None
    except ValueError:
        old = {}
    if path.exists() and not isinstance(old, dict):
        old = {}
    if overwrite:
        return old or {}
    if old is None:
        held = [n for n in ("metrics.csv", "by_position.csv") if (out / n).exists()]
        if held:
            raise ValueError(
                f"{public_path(out)} already holds {' and '.join(held)} with no "
                "summary.json: pass another --public-dir, or --overwrite"
            )
        return {}
    differs = [k for k, v in identity.items() if old.get(k) != v]
    if "outputs_sha256" not in old:
        differs.append("writer (its summary.json is not from this script)")
    if differs:
        raise ValueError(
            f"{public_path(out)} already holds a result with a different "
            f"{', '.join(differs)}: pass --public-dir to keep both, or "
            "--overwrite to replace it"
        )
    return old


def report(args):
    private = args.private_dir
    summary = json.loads((private / "prediction_summary.json").read_text())
    if summary["smoke_limit"]:
        raise ValueError("refusing public report from a smoke run")
    if (summary["set"], summary["format"]) != (args.set, args.format):
        raise ValueError("cached predictions are for a different set or format")
    if hob.sha(private / "predictions.parquet") != summary["predictions_sha256"]:
        raise ValueError("cached prediction digest mismatch")
    if summary["packs"] != PACKS:
        raise ValueError(
            f"cached predictions cover {summary['packs']} packs per draft: the "
            f"figure is defined for {PACKS}"
        )
    nonstandard = check_bootstrap(args)
    date = result_date(
        args.date or summary["input"]["retrieved_at"][:10].replace("-", "")
    )
    out = args.public_dir or RESULTS / f"{args.set.lower()}_model_{date}"
    identity = {k: summary[k] for k in ("set", "format", "predictions_sha256")}
    identity.update(bootstrap_replicates=args.bootstrap, bootstrap_seed=args.seed)
    old = check_public_dir(out, identity, args.overwrite)
    frame = pd.read_parquet(private / "predictions.parquet")
    # The tables keep the HOB label; "model" in summary.json is the exported tag.
    label = model_label(summary["model_tag"], summary["sample"])
    base = {"model": label, "set": args.set, "format": args.format}
    rows, curves = metric_tables(frame, base, args.bootstrap, args.seed)
    figure = "model_by_position.png"
    if summary["sample"] != "out-of-sample":
        figure = f"model_by_position_{summary['sample'].replace('-', '_')}.png"
    files = ("metrics.csv", "by_position.csv", figure)
    # Stage everything, so that a refusal leaves the public directory untouched.
    with tempfile.TemporaryDirectory() as tmp:
        stage = Path(tmp)
        pd.DataFrame(rows).to_csv(stage / "metrics.csv", index=False)
        pd.DataFrame(curves).to_csv(stage / "by_position.csv", index=False)
        (stage / "plot").mkdir()
        hob.plot(pd.DataFrame(curves), stage / "plot")
        shutil.copyfile(stage / "plot" / "model_by_position.png", stage / figure)
        summary.update(
            model=summary["model_tag"],
            model_label=label,
            export_verified=summary.get("export_verified", False),
            result_date=date,
            bootstrap_replicates=args.bootstrap,
            bootstrap_seed=args.seed,
            nonstandard=nonstandard,
            bootstrap_unit="exact raw draft_id",
            ece_bins=15,
            ece_interval="fixed full-sample equal-mass bin assignments",
            metrics=rows,
            report_script_sha256=hob.sha(Path(__file__)),
            outputs_sha256={name: hob.sha(stage / name) for name in files},
        )
        text = json.dumps(summary, indent=2) + "\n"
        for private_text in {str(ROOT), str(Path.home()), str(paths.DATA_ROOT)}:
            if private_text in text:
                raise ValueError("summary.json would contain an absolute local path")
        out.mkdir(parents=True, exist_ok=True)
        for name in files:
            shutil.copyfile(stage / name, out / name)
        (out / "summary.json").write_text(text)
    # An --overwrite of another sample's result must not leave its figure behind.
    for name in set(old.get("outputs_sha256", {})) - set(files):
        if re.fullmatch(r"model_by_position\w*\.png", name):
            (out / name).unlink(missing_ok=True)
    shown = ["slice", "picks", "n_picks", "top1", "top3", "log_loss", "ece"]
    print(pd.DataFrame(rows).filter(shown).to_string(index=False), flush=True)
    print(f"wrote {public_path(out)}", flush=True)


PHASES = {"assets": assets, "predict": predict, "report": report}


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("phase", choices=(*PHASES, "all"))
    parser.add_argument("--set", required=True, type=str.upper)
    parser.add_argument("--format", default="PremierDraft")
    parser.add_argument("--drafts", type=Path, help="default: the raw 17Lands dump")
    parser.add_argument("--date", help="YYYYMMDD result date; default: retrieval date")
    parser.add_argument("--model", type=Path, help="default: last exported tag")
    parser.add_argument("--features", type=Path, help="sealed features npz")
    parser.add_argument("--basic-assets", type=Path, default=SETS / "BRO/assets.npz")
    parser.add_argument(
        "--extra-assets",
        type=Path,
        action="append",
        default=[],
        metavar="NPZ",
        help="a set bundle's assets.npz supplying draft-file cards that the "
        "set's own features lack, such as a bonus sheet (repeatable, in order)",
    )
    parser.add_argument(
        "--alias",
        action="append",
        default=[],
        metavar="'DRAFT NAME=ASSET NAME'",
        help="a draft-file card that the set's features spell differently "
        "(repeatable)",
    )
    parser.add_argument("--private-dir", type=Path)
    parser.add_argument("--public-dir", type=Path)
    parser.add_argument("--allow-in-sample", action="store_true")
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="replace a different result already in the public directory",
    )
    parser.add_argument(
        "--nonstandard",
        action="store_true",
        help="allow a public report with a non-protocol --bootstrap or --seed",
    )
    parser.add_argument(
        "--export-manifest",
        type=Path,
        help="json recording checkpoint_sha256 and export_sha256 to verify the "
        "model against; default: the forecast manifest when it names the checkpoint",
    )
    parser.add_argument("--forecast", type=Path, help="sealed first-pick forecast csv")
    parser.add_argument("--forecast-sha")
    parser.add_argument("--batch-size", type=int, default=512)
    parser.add_argument("--chunk-size", type=int, default=32768)
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--bootstrap", type=int, default=BOOTSTRAP)
    parser.add_argument("--seed", type=int, default=SEED)
    args = parser.parse_args(argv)
    format_id_for(args.format)
    for text in args.alias:
        parse_alias(text)
    for path in args.extra_assets:
        if not path.exists():
            raise FileNotFoundError(f"no extra assets at {public_path(path)}")
    if bool(args.forecast) != bool(args.forecast_sha):
        raise ValueError("--forecast and --forecast-sha must be given together")
    if args.date:
        result_date(args.date)
    if args.phase in ("report", "all"):
        check_bootstrap(args)
    args.model = args.model or default_model()
    args.drafts = args.drafts or paths.raw_dataset_path("draft", args.set, args.format)
    args.private_dir = args.private_dir or (
        paths.DATA_ROOT / "eval" / args.set / args.format
    )
    if args.phase != "report":
        sample_label(
            args.set,
            json.loads((args.model / "meta.json").read_text()),
            args.allow_in_sample,
        )
        if not args.drafts.exists():
            raise FileNotFoundError(
                f"no draft file at {public_path(args.drafts)}: pass --drafts"
            )
    for phase in PHASES if args.phase == "all" else (args.phase,):
        PHASES[phase](args)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, FileNotFoundError) as error:
        raise SystemExit(f"error: {error}")
