#!/usr/bin/env python
"""Prepare and score a new set with the frozen HOB model, without refitting.

Run ``prepare`` in .venv-embed, then ``score`` in the ONNX environment.
Inputs are an explicit Scryfall JSON array (including selected bonus cards),
the frozen feature manifest, and the sealed model export. No ratings are read.
The original score_hob_forecast.py and its published outputs are untouched.

``--checkpoint`` is optional. With it, the checkpoint file's sha256 must equal
the reference seal's, and nothing else changes. Without it, the export is
verified instead. Its meta.json must name the seal's checkpoint digest, and
every export file must match the digests in ``--export-manifest``. The default
record is the published FRA forecast manifest, which scripts/eval_set_model.py
also reads. Both manifests then say that the checkpoint file was not present.
"""

import argparse
from collections import Counter
from datetime import datetime, timezone
import json
from pathlib import Path

import numpy as np
import pandas as pd

from mtga.foundation import featurize, textemb
from mtga.lands.names import norm_17lands
from run_scryfall_processor import process_cards
from score_hob_forecast import LADDER, band_counts, score, sha256_file

# Scoring reads these export files. Their digests go in the forecast manifest.
EXPORT_SUFFIXES = (".onnx", ".onnx.data", ".npz")


def canonical_records(records, set_code):
    """Prefer main-set base printings to promotional rarity upgrades."""

    def key(r):
        number = r["collector_number"]
        return (
            r["set"].upper() != set_code,
            not number.isdigit(),
            int(number) if number.isdigit() else 999999,
            number,
            r["id"],
        )

    chosen = {}
    for row in sorted(records, key=key):
        if row.get("lang") != "en":
            raise ValueError("input must contain English card records only")
        chosen.setdefault(norm_17lands(row["name"]), row)
    return [chosen[n] for n in sorted(chosen)]


def export_hashes(version_dir):
    """sha256 of every export file that scoring reads, by file name."""
    return {
        p.name: sha256_file(p)
        for p in sorted(version_dir.iterdir())
        if p.name.endswith(EXPORT_SUFFIXES)
    }


def seal_export_mismatches(described, meta, graphs):
    """Fields of the seal's export description that this export contradicts.

    `described` is the seal's provenance.model_export block, `meta` is the
    export's meta.json and `graphs` lists the .onnx files in the export folder.
    A field the seal leaves out is skipped.
    """
    found = {
        "tag": str(meta.get("model_id", "")).rsplit("/", 1)[-1],
        "graphs": sorted(graphs),
        "opset": meta.get("opset"),
        "set_context_tower": meta.get("set_ctx"),
    }
    wrong = []
    for key, value in found.items():
        if key not in described:
            continue
        recorded = described[key]
        if key == "graphs":
            recorded = sorted(recorded)
        if recorded != value:
            wrong.append(key)
    return wrong


def verify_export_files(args, meta, seal):
    """Verify the export when the checkpoint file is not on this machine.

    The caller has checked that meta.json names the seal's checkpoint digest.
    Here the export must fit the seal's description of it, and every export
    file must match the digests recorded for that checkpoint. Any difference
    stops the run. Returns the record that the manifests carry.
    """
    # Imported here, so a run with --checkpoint loads nothing new.
    from scripts.eval_set_model import EXPORT_MANIFEST, verify_export

    described = seal["provenance"].get("model_export", {})
    graphs = [p.name for p in args.version_dir.glob("*.onnx")]
    wrong = seal_export_mismatches(described, meta, graphs)
    if wrong:
        raise ValueError(
            "export differs from the reference seal's description of it: "
            + ", ".join(wrong)
        )
    digests = export_hashes(args.version_dir)
    record = args.export_manifest or EXPORT_MANIFEST
    checked = verify_export(args.version_dir, meta, digests, record)
    if not checked.get("export_verified"):
        raise ValueError("the export could not be verified without the checkpoint")
    return {
        "stage": args.stage,
        "checkpoint_file": "not present",
        "checkpoint_sha256_source": "export meta.json, equal to the reference seal",
        **checked,
        "export_files_verified": sorted(digests),
        "statement": (
            "The checkpoint file was not present. The export was verified "
            "instead. Its meta.json names the checkpoint digest of the "
            f"reference seal, and its {len(digests)} files match the digests "
            f"recorded in {checked['export_manifest']}."
        ),
    }


def verify_model(args):
    """Check the feature manifest and the model against the reference seal.

    Returns the manifest, the export's meta.json and a verification record.
    The record is None when the checkpoint file itself was checked. Without
    the checkpoint file it describes the export check that took its place.
    """
    manifest = json.loads(args.manifest.read_text())
    meta = json.loads((args.version_dir / "meta.json").read_text())
    seal = json.loads(args.reference_seal.read_text())
    expected = seal["provenance"]
    if featurize.content_hash(manifest) != expected["feature_manifest_content_hash"]:
        raise ValueError("feature manifest differs from the HOB seal")
    if meta["manifest_hash"] != manifest["content_hash"]:
        raise ValueError("export and feature manifest do not match")
    if meta["checkpoint_sha256"] != expected["model_checkpoint_sha256"]:
        raise ValueError("export is not the sealed HOB checkpoint")
    verification = None
    if args.checkpoint is None:
        verification = verify_export_files(args, meta, seal)
    elif sha256_file(args.checkpoint) != expected["model_checkpoint_sha256"]:
        raise ValueError("checkpoint bytes differ from the HOB seal")
    if args.set_code in {s for s, _ in meta["config"]["sets"]}:
        raise ValueError("target set is in the training corpus")
    return manifest, meta, verification


def prepare(args):
    manifest, meta, verification = verify_model(args)
    raw = json.loads(args.cards.read_text())
    canonical = canonical_records(raw, args.set_code)
    if len(canonical) < 2:
        raise ValueError("need at least two unique cards")
    tables = process_cards(canonical)
    cards = tables["cards"]
    cards["released_at"] = [r["released_at"] for r in canonical]
    names = [r["name"] for r in canonical]
    struct, provenance = featurize.featurize(
        names, manifest, cards, tables["card_faces"]
    )
    inputs = featurize.embed_inputs(names, cards, tables["card_faces"])
    texts = {n: textemb.normalize_oracle(**spec) for n, spec in inputs.items()}
    # Fresh per-snapshot cache: an old name-only cache can hide oracle changes.
    cache = args.out_dir / f"text_{sha256_file(args.cards)[:16]}.npz"
    vectors = textemb.embed_names(names, cache, texts_by_name=texts)
    table = np.concatenate([struct, vectors], axis=1).astype(np.float16)
    if table.shape != (len(names), 775) or not np.isfinite(table).all():
        raise ValueError("invalid feature matrix")
    np.savez(args.out_dir / "features.npz", names=names, features=table)
    counts = Counter(norm_17lands(r["name"]) for r in raw)
    rows = []
    for r in canonical:
        rows.append(
            {
                "name": r["name"],
                "set": r["set"].upper(),
                "collector_number": r["collector_number"],
                "rarity": r["rarity"],
                "colors": "".join(r.get("colors", [])),
                "mana_cost": r.get("mana_cost", ""),
                "type_line": r["type_line"],
                "display_only_basic": "Basic Land" in r["type_line"],
                "n_printings": counts[norm_17lands(r["name"])],
            }
        )
    pd.DataFrame(rows).to_csv(args.out_dir / "cards.csv", index=False)
    known = {k.casefold() for k in manifest["keyword_vocab"]}
    unknown = sorted(
        {
            k
            for r in canonical
            for k in r.get("keywords", [])
            if k.casefold() not in known
        }
    )
    info = {
        "set": args.set_code,
        "cards_sha256": sha256_file(args.cards),
        "feature_manifest_content_hash": manifest["content_hash"],
        "checkpoint_sha256": meta["checkpoint_sha256"],
        "features_sha256": sha256_file(args.out_dir / "features.npz"),
        "card_table_sha256": sha256_file(args.out_dir / "cards.csv"),
        "n_records": len(raw),
        "n_unique": len(names),
        "n_by_set": dict(Counter(r["set"] for r in canonical)),
        "unmatched_keywords": unknown,
        "canonical_printing_rule": "main set first, then lowest numeric collector number, then id",
        "provenance": provenance,
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
    }
    if verification:
        info["model_verification"] = verification
    (args.out_dir / "features_manifest.json").write_text(
        json.dumps(info, indent=2) + "\n"
    )
    print(json.dumps({k: v for k, v in info.items() if k != "provenance"}, indent=2))


def run_score(args):
    manifest, meta, verification = verify_model(args)
    info = json.loads((args.out_dir / "features_manifest.json").read_text())
    for key, path in [
        ("cards_sha256", args.cards),
        ("features_sha256", args.out_dir / "features.npz"),
        ("card_table_sha256", args.out_dir / "cards.csv"),
    ]:
        if sha256_file(path) != info[key]:
            raise ValueError(f"prepared input changed: {path}")
    if info["feature_manifest_content_hash"] != manifest["content_hash"]:
        raise ValueError("prepared features use a different manifest")
    frame = pd.read_csv(args.out_dir / "cards.csv", keep_default_na=False)
    with np.load(args.out_dir / "features.npz", allow_pickle=False) as z:
        if list(z["names"]) != frame["name"].tolist():
            raise ValueError("feature names are misaligned")
        table = z["features"].astype(np.float32)
    logits = score(args.version_dir, table, None)
    if not np.isfinite(logits).all():
        raise ValueError("non-finite scores")
    order = np.argsort(-logits, kind="stable")
    frame["score"] = logits
    frame = frame.iloc[order].reset_index(drop=True)
    n = len(frame)
    frame.insert(0, "rank", np.arange(1, n + 1))
    frame["percentile"] = (100 * (n - frame["rank"]) / (n - 1)).round(4)
    frame["letter"] = [
        g for (g, _), count in zip(LADDER, band_counts(n)) for _ in range(count)
    ]
    frame["score"] = frame["score"].round(6)
    csv = args.out_dir / f"{args.set_code.lower()}_p1p1_forecast.csv"
    frame.to_csv(csv, index=False, lineterminator="\n")
    parquet = csv.with_suffix(".parquet")
    frame.to_parquet(parquet, index=False)
    graph_hashes = export_hashes(args.version_dir)
    # Each stage reports its own model check, so the prepare record is renamed.
    carried = {
        k: v for k, v in info.items() if k not in ("provenance", "model_verification")
    }
    result = {
        **carried,
        "status": "local candidate; not publicly sealed",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "conditioning": {
            "wr_id": 28,
            "games_id": 4,
            "format_id": 0,
            "pack_number": 0,
            "pick_number": 0,
            "pool": "empty",
            "picks_per_pack": 14,
            "set_scalars": [n / 400, 0, 1, 0],
        },
        "ladder_percent": dict(LADDER),
        "band_counts": dict(zip(dict(LADDER), band_counts(n))),
        "letter_scope": "all unique names including display-only basics; presentation only",
        "export_sha256": graph_hashes,
        "scorer_sha256": sha256_file(Path(__file__)),
        "reference_scorer_sha256": sha256_file(
            Path(__file__).with_name("score_hob_forecast.py")
        ),
        "outputs": {p.name: sha256_file(p) for p in (csv, parquet)},
    }
    if "model_verification" in info:
        result["prepare_model_verification"] = info["model_verification"]
    if verification:
        result["model_verification"] = verification
    (args.out_dir / "forecast_manifest.json").write_text(
        json.dumps(result, indent=2) + "\n"
    )
    print(frame.head(10)[["rank", "name", "letter", "score"]].to_string(index=False))
    if verification:
        print(verification["statement"])


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("stage", choices=["prepare", "score"])
    p.add_argument("--set", dest="set_code", required=True, type=str.upper)
    for arg in [
        "cards",
        "manifest",
        "version-dir",
        "reference-seal",
        "out-dir",
    ]:
        p.add_argument("--" + arg, required=True, type=Path)
    p.add_argument(
        "--checkpoint",
        type=Path,
        help="best.pt of the sealed model. Without it the export is verified instead.",
    )
    p.add_argument(
        "--export-manifest",
        type=Path,
        help="JSON recording checkpoint_sha256 and export_sha256. Read only "
        "without --checkpoint. Default: the published FRA forecast manifest.",
    )
    args = p.parse_args(argv)
    if args.checkpoint and args.export_manifest:
        p.error("--export-manifest is read only without --checkpoint")
    args.out_dir.mkdir(parents=True, exist_ok=True)
    (prepare if args.stage == "prepare" else run_score)(args)


if __name__ == "__main__":
    main()
