"""scripts/score_set_forecast.py: the model check with and without best.pt.

Every export here is a few small stub files in a temporary folder. Nothing is
scored and no text encoder is loaded.
"""

import argparse
import hashlib
import importlib
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
CHECKPOINT = "c" * 64
EXPORT_FILES = {
    "card_encoder.onnx": b"encoder graph",
    "card_encoder.onnx.data": b"encoder weights",
    "constants.npz": b"constants",
    "scorer.onnx": b"scorer graph",
    "scorer.onnx.data": b"scorer weights",
}


@pytest.fixture(scope="module")
def scorer():
    scripts = str(REPO / "scripts")
    sys.path.insert(0, scripts)  # the forecast script imports its siblings by name
    try:
        return importlib.import_module("score_set_forecast")
    finally:
        sys.path.remove(scripts)


def sha(blob):
    return hashlib.sha256(blob).hexdigest()


def write_json(path, value):
    path.write_text(json.dumps(value))
    return path


@pytest.fixture
def setup(tmp_path, scorer, monkeypatch):
    """An export folder, its feature manifest, a seal and a digest record."""
    export = tmp_path / "v_test"
    export.mkdir()
    for name, blob in EXPORT_FILES.items():
        (export / name).write_bytes(blob)
    meta = {
        "model_id": "_foundation/v_test",
        "checkpoint_sha256": CHECKPOINT,
        "manifest_hash": "m" * 64,
        "opset": 18,
        "set_ctx": False,
        "config": {"sets": [["HOB", "PremierDraft"]]},
    }
    write_json(export / "meta.json", meta)
    manifest = write_json(
        tmp_path / "featurizer_manifest.json", {"content_hash": "m" * 64}
    )
    # The real hash covers the featurizer's settings. The stub only needs a match.
    monkeypatch.setattr(scorer.featurize, "content_hash", lambda m: "f" * 64)
    seal = write_json(
        tmp_path / "seal_manifest.json",
        {
            "provenance": {
                "feature_manifest_content_hash": "f" * 64,
                "model_checkpoint_sha256": CHECKPOINT,
                "model_export": {
                    "graphs": ["scorer.onnx", "card_encoder.onnx"],
                    "opset": 18,
                    "set_context_tower": False,
                    "tag": "v_test",
                },
            }
        },
    )
    record = write_json(
        tmp_path / "forecast_manifest.json",
        {
            "checkpoint_sha256": CHECKPOINT,
            "export_sha256": {n: sha(b) for n, b in EXPORT_FILES.items()},
        },
    )
    args = argparse.Namespace(
        stage="prepare",
        set_code="NEW",
        manifest=manifest,
        version_dir=export,
        reference_seal=seal,
        checkpoint=None,
        export_manifest=record,
        out_dir=tmp_path / "out",
    )
    return args, meta


def test_without_the_checkpoint_the_export_is_verified_and_said_so(setup, scorer):
    args, _ = setup
    _, _, verification = scorer.verify_model(args)
    assert verification["checkpoint_file"] == "not present"
    assert verification["export_verified"] is True
    assert verification["export_files_verified"] == sorted(EXPORT_FILES)
    assert verification["statement"].startswith(
        "The checkpoint file was not present. The export was verified instead."
    )
    assert "its 5 files match" in verification["statement"]


def test_with_the_checkpoint_nothing_else_is_checked_or_recorded(
    setup, scorer, tmp_path
):
    args, _ = setup
    checkpoint = tmp_path / "best.pt"
    checkpoint.write_bytes(b"weights")
    args.checkpoint, args.export_manifest = checkpoint, None
    # The stub file's digest is not the sealed one, so the run must stop.
    with pytest.raises(ValueError, match="checkpoint bytes differ"):
        scorer.verify_model(args)
    seal = json.loads(args.reference_seal.read_text())
    seal["provenance"]["model_checkpoint_sha256"] = sha(b"weights")
    args.reference_seal.write_text(json.dumps(seal))
    meta = json.loads((args.version_dir / "meta.json").read_text())
    meta["checkpoint_sha256"] = sha(b"weights")
    (args.version_dir / "meta.json").write_text(json.dumps(meta))
    # A tampered export file is not looked at when best.pt itself is checked.
    (args.version_dir / "scorer.onnx").write_bytes(b"other graph")
    _, _, verification = scorer.verify_model(args)
    assert verification is None


def test_a_changed_export_file_stops_the_run(setup, scorer):
    args, _ = setup
    (args.version_dir / "scorer.onnx.data").write_bytes(b"retrained weights")
    with pytest.raises(ValueError, match="export digest mismatch: scorer.onnx.data"):
        scorer.verify_model(args)


def test_a_record_for_another_checkpoint_stops_the_run(setup, scorer):
    args, _ = setup
    record = json.loads(args.export_manifest.read_text())
    record["checkpoint_sha256"] = "d" * 64
    args.export_manifest.write_text(json.dumps(record))
    with pytest.raises(ValueError, match="does not record the export digests"):
        scorer.verify_model(args)


def test_an_export_file_the_record_lacks_stops_the_run(setup, scorer):
    args, _ = setup
    (args.version_dir / "extra.npz").write_bytes(b"new table")
    with pytest.raises(ValueError, match="records no digest for extra.npz"):
        scorer.verify_model(args)


def test_meta_must_name_the_sealed_checkpoint(setup, scorer):
    args, meta = setup
    meta["checkpoint_sha256"] = "d" * 64
    (args.version_dir / "meta.json").write_text(json.dumps(meta))
    with pytest.raises(ValueError, match="not the sealed HOB checkpoint"):
        scorer.verify_model(args)


def test_seal_export_mismatches_names_each_differing_field(scorer):
    described = {
        "graphs": ["scorer.onnx", "card_encoder.onnx"],
        "opset": 18,
        "set_context_tower": False,
        "tag": "v_test",
        "tolerance": 1e-4,  # not a property of the export: ignored
    }
    meta = {"model_id": "_foundation/v_test", "opset": 18, "set_ctx": False}
    graphs = ["card_encoder.onnx", "scorer.onnx"]
    assert scorer.seal_export_mismatches(described, meta, graphs) == []
    other = {"model_id": "_foundation/v_other", "opset": 17, "set_ctx": True}
    assert scorer.seal_export_mismatches(described, other, graphs[:1]) == [
        "tag",
        "graphs",
        "opset",
        "set_context_tower",
    ]
    # A field the seal leaves out is skipped.
    assert scorer.seal_export_mismatches({"opset": 18}, other, graphs) == ["opset"]


def test_a_different_export_tag_stops_the_run(setup, scorer):
    args, meta = setup
    meta["model_id"] = "_foundation/v_other"
    (args.version_dir / "meta.json").write_text(json.dumps(meta))
    with pytest.raises(ValueError, match="description of it: tag"):
        scorer.verify_model(args)


def test_export_manifest_is_refused_alongside_the_checkpoint(scorer, tmp_path):
    common = ["prepare", "--set", "NEW"] + [
        part
        for flag in ("cards", "manifest", "version-dir", "reference-seal", "out-dir")
        for part in (f"--{flag}", str(tmp_path / flag))
    ]
    with pytest.raises(SystemExit):
        scorer.main(
            common
            + ["--checkpoint", str(tmp_path / "best.pt")]
            + ["--export-manifest", str(tmp_path / "record.json")]
        )
    assert not (tmp_path / "out-dir").exists()
