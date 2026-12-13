"""Contracts for the generic frozen-model set evaluation (synthetic, offline)."""

import json
import os
import time
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from mtga.lands import paths
from mtga.models.draftfm import FORMAT_IDS, OTHER_FORMAT_ID, load_assets
from scripts import eval_set_model as ev

REPO = Path(__file__).resolve().parents[1]
HOB_RESULTS = REPO / "docs/results/hob_model_20260927"
HASH = "synthetic-manifest-hash"
BASICS = ["Plains", "Island", "Swamp", "Mountain", "Forest"]
CARDS = ["Alpha", "Bofur, Reliable Guardian // Concerted Care"]
HEADER = ["Alpha", "Bofur, Reliable Guardian", *BASICS]
# Column 0 is the stub's score; columns 1-3 are the one-hot rarity block.
CARD_FEATURES = np.array([[3, 1, 0, 0], [1, 0, 0, 1]], dtype=np.float16)


@pytest.fixture
def model_dir(tmp_path):
    model = tmp_path / "model" / "v20260101_tiny_d4"
    model.mkdir(parents=True)
    meta = {
        "model_id": "_foundation/v20260101_tiny_d4",
        "manifest_hash": HASH,
        "feat_dim": 4,
        "set_ctx": False,
        "checkpoint": "/somewhere/private/best.pt",
        "checkpoint_sha256": "c" * 64,
        "config": {"sets": [["OLD", "PremierDraft"], ["OLD", "TradDraft"]]},
    }
    (model / "meta.json").write_text(json.dumps(meta))
    manifest = {
        "content_hash": HASH,
        "blocks": [{"name": "rarity", "start": 1, "columns": ["c", "u", "r"]}],
    }
    (model / "featurizer_manifest.json").write_text(json.dumps(manifest))
    for graph in ("card_encoder.onnx", "scorer.onnx"):
        (model / graph).write_bytes(b"stub-onnx")
    np.savez(model / "constants.npz", pool_null_input=np.zeros(4, dtype=np.float32))
    return model


@pytest.fixture
def sets_dir(tmp_path, monkeypatch):
    """A stand-in for electron/resources/draftfm/sets: TST and OLD lack basics."""
    sets = tmp_path / "sets"
    bundles = {
        "TST": (CARDS, CARD_FEATURES),
        "OLD": (CARDS, CARD_FEATURES),
        "BRO": (
            ["Other", *BASICS],
            np.array([[9, 0, 0, 1]] + [[0, 1, 0, 0]] * 5, dtype=np.float16),
        ),
    }
    for code, (names, features) in bundles.items():
        (sets / code).mkdir(parents=True)
        np.savez(
            sets / code / "assets.npz",
            features=features,
            rarity_ids=features[:, 1:].argmax(1).astype(np.uint8),
            names=np.array(names),
            grp_ids=np.array("{}"),
            manifest_hash=np.array(HASH),
            picks_per_pack=np.array(3),
            set=np.array(code),
        )
    index = {"sets": {"TST": {"picks_per_pack": 3}}}
    (sets / "index.json").write_text(json.dumps(index))
    monkeypatch.setattr(ev, "SETS", sets)
    return sets


def write_drafts(path, sidecar=None, expansion="TST", event="PremierDraft", packs=3):
    """Four drafts of three packs of three picks; the last pick is forced."""
    offered = (HEADER[:3], HEADER[1:3], HEADER[2:3])
    rows = []
    for draft in range(4):
        pool = dict.fromkeys(HEADER, 0)
        for pack in range(packs):
            for pick, names in enumerate(offered):
                chosen = names[(draft + pack) % len(names)]
                rows.append(
                    {
                        "expansion": expansion,
                        "event_type": event,
                        "draft_id": f"d{draft}",
                        "draft_time": f"2026-01-0{draft + 1} 00:00:00",
                        "pack_number": pack,
                        "pick_number": pick,
                        "pick": chosen,
                        "user_n_games_bucket": 500 if draft < 2 else 10,
                        "user_game_win_rate_bucket": 0.6 if draft < 2 else 0.5,
                        **{f"pack_card_{n}": int(n in names) for n in HEADER},
                        **{f"pool_{n}": c for n, c in pool.items()},
                    }
                )
                pool[chosen] += 1
    path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(rows).to_csv(path, index=False)
    if sidecar is not None:
        paths.meta_path(path).write_text(json.dumps(sidecar))
    return path


class StubSession:
    """card_encoder is the identity; the scorer sums each candidate's embedding."""

    feeds = []

    def __init__(self, path, *args, **kwargs):
        self.path = str(path)

    def run(self, outputs, feed):
        if self.path.endswith("card_encoder.onnx"):
            return [feed["features"].astype(np.float32)]
        StubSession.feeds.append(feed)
        logits = feed["pack_emb"].sum(-1).astype(np.float32)
        logits[feed["pack_mask"]] = -np.inf
        return [logits]


def test_assets_cover_header_with_donor_basics_and_reject_unmapped(
    tmp_path, model_dir, sets_dir
):
    out = tmp_path / "private" / "features.npz"

    def build(names, source):
        donor = sets_dir / "BRO/assets.npz"
        return ev.build_assets("TST", names, source, donor, model_dir, 3, out)

    info = build(HEADER, sets_dir / "TST/assets.npz")
    assets = load_assets(out)
    assert assets["names"] == CARDS + BASICS
    assert (assets["picks_per_pack"], assets["manifest_hash"]) == (3, HASH)
    np.testing.assert_array_equal(assets["features"][:2], CARD_FEATURES)
    np.testing.assert_array_equal(assets["features"][2:], [[0, 1, 0, 0]] * 5)
    assert assets["rarity_ids"].tolist() == [0, 2, 0, 0, 0, 0, 0]
    assert info["basics_added"] == BASICS and info["cards"] == 7
    assert json.loads(out.with_suffix(".json").read_text()) == info
    assert info["features_sha256"] == ev.hob.sha(out)

    # Sealed forecast features carry only names and features.
    sealed = tmp_path / "sealed" / "features.npz"
    sealed.parent.mkdir()
    np.savez(sealed, names=np.array(CARDS), features=CARD_FEATURES)
    with pytest.raises(ValueError, match="no feature manifest hash"):
        build(HEADER, sealed)
    sidecar = sealed.with_name("features_manifest.json")
    sidecar.write_text(json.dumps({"feature_manifest_content_hash": HASH}))
    assert build(HEADER, sealed)["basics_added"] == BASICS
    assert load_assets(out)["rarity_ids"].tolist() == [0, 2, 0, 0, 0, 0, 0]

    with pytest.raises(ValueError, match=r"1 draft-file cards.*Mystery Card"):
        build(HEADER + ["Mystery Card"], sets_dir / "TST/assets.npz")
    sidecar.write_text(json.dumps({"feature_manifest_content_hash": "other"}))
    with pytest.raises(ValueError, match="feature manifest mismatch"):
        build(HEADER, sealed)

    # A sidecar that records digests vouches for one file and one checkpoint.
    vouched = {
        "feature_manifest_content_hash": HASH,
        "features_sha256": ev.hob.sha(sealed),
        "checkpoint_sha256": "c" * 64,
    }
    sidecar.write_text(json.dumps(vouched))
    info = build(HEADER, sealed)
    assert info["source_sidecar_checked"] == ["features_sha256", "checkpoint_sha256"]
    sidecar.write_text(json.dumps({**vouched, "checkpoint_sha256": "d" * 64}))
    with pytest.raises(ValueError, match="built for another checkpoint"):
        build(HEADER, sealed)
    sidecar.write_text(json.dumps(vouched))
    np.savez(sealed, names=np.array(CARDS), features=CARD_FEATURES * 0)
    with pytest.raises(ValueError, match="differs from the features_sha256"):
        build(HEADER, sealed)


def write_bundle(path, names, features, code, manifest_hash=HASH):
    features = np.array(features, dtype=np.float16)
    path.parent.mkdir(parents=True, exist_ok=True)
    np.savez(
        path,
        features=features,
        rarity_ids=features[:, 1:].argmax(1).astype(np.uint8),
        names=np.array(names),
        manifest_hash=np.array(manifest_hash),
        set=np.array(code),
    )
    return path


def test_extra_assets_and_aliases_fill_named_gaps_only(tmp_path, model_dir, sets_dir):
    out = tmp_path / "private" / "features.npz"
    donor = sets_dir / "BRO/assets.npz"
    source = write_bundle(
        tmp_path / "own.npz", ["Alpha", "Dots..."], CARD_FEATURES, "TST"
    )
    # The sheet's Alpha and Plains are never used: the set's own features and
    # the basic-land donor come first.
    sheet = write_bundle(
        tmp_path / "sheet" / "assets.npz",
        ["Plains", "Split Front // Split Back", "Alpha", "Other"],
        [[7, 0, 0, 1], [6, 0, 1, 0], [8, 0, 0, 1], [5, 0, 0, 1]],
        "SHT",
    )
    later = write_bundle(
        tmp_path / "later.npz", ["Other", "Second"], [[2, 1, 0, 0]] * 2, "LTR"
    )
    header = ["Alpha", "Dots . . .", "Other", "Split Front", *BASICS]
    alias = {"Dots . . .": "Dots..."}

    def build(names=header, extra=(sheet,), aliases=alias):
        return ev.build_assets(
            "TST", names, source, donor, model_dir, 3, out, extra, aliases
        )

    # Nothing is filled or respelled unless it is named.
    with pytest.raises(ValueError, match=r"3 draft-file cards.*Dots \. \. \..*Other"):
        build(extra=(), aliases=None)
    with pytest.raises(ValueError, match=r"1 draft-file cards.*Dots \. \. \."):
        build(aliases=None)
    with pytest.raises(ValueError, match=r"2 draft-file cards.*Other.*Split Front"):
        build(extra=())

    info = build()
    assets = load_assets(out)
    filled = ["Other", "Split Front // Split Back"]
    assert assets["names"] == ["Alpha", "Dots . . .", *filled, *BASICS]
    np.testing.assert_array_equal(assets["features"][:2], CARD_FEATURES)
    np.testing.assert_array_equal(assets["features"][2:4], [[5, 0, 0, 1], [6, 0, 1, 0]])
    np.testing.assert_array_equal(assets["features"][4:], [[0, 1, 0, 0]] * 5)
    assert assets["rarity_ids"].tolist() == [0, 2, 2, 1, 0, 0, 0, 0, 0]
    assert info["aliases"] == alias and info["basics_added"] == BASICS
    assert info["extra_assets"] == [
        {
            "source": "assets.npz",
            "source_sha256": ev.hob.sha(sheet),
            "set": "SHT",
            "built_at": None,
            "names": ["Other", "Split Front"],
        }
    ]
    assert json.loads(out.with_suffix(".json").read_text()) == info

    # Later files supply only what earlier ones left missing.
    info = build(names=header + ["Second"], extra=(sheet, later))
    taken = [e["names"] for e in info["extra_assets"]]
    assert taken == [["Other", "Split Front"], ["Second"]]
    np.testing.assert_array_equal(load_assets(out)["features"][2], [5, 0, 0, 1])

    with pytest.raises(ValueError, match="later.npz hold none of the 0 draft-file"):
        build(extra=(sheet, later))
    with pytest.raises(ValueError, match=r"1 draft-file cards.*Mystery Card"):
        build(names=header + ["Mystery Card"])
    other = write_bundle(tmp_path / "other.npz", ["Other"], [[5, 0, 0, 1]], "X", "h2")
    with pytest.raises(ValueError, match="other.npz use a different manifest"):
        build(extra=(other, sheet))
    sealed = tmp_path / "sealed.npz"
    np.savez(sealed, names=np.array(["Other"]), features=CARD_FEATURES[:1])
    with pytest.raises(ValueError, match="sealed.npz are not a set bundle"):
        build(extra=(sealed, sheet))
    # An alias joins an unmapped draft name to one of the set's own cards.
    for bad in ({"Alpha": "Dots..."}, {"Dots . . .": "Other"}, {"Nope": "Alpha"}):
        with pytest.raises(ValueError, match="alias .* draft-file card with no"):
            build(aliases=bad)


def test_extra_assets_and_alias_reach_the_scorer_from_the_command_line(
    data_root, tmp_path, model_dir, stubbed
):
    frame = pd.read_csv(write_drafts(tmp_path / "raw" / "plain.csv"))
    frame = frame.rename(columns=lambda c: c.replace("Alpha", "Alpha . . ."))
    frame["pick"] = frame.pick.replace("Alpha", "Alpha . . .")
    frame["pack_card_Bonus Legend"], frame["pool_Bonus Legend"] = 1, 0
    derived = {"file": "plain.csv", "sha256": "5" * 64, "filter": "none"}
    drafts = paths.raw_dataset_path("draft", "TST", "PremierDraft")
    frame.to_csv(drafts, index=False)
    paths.meta_path(drafts).write_text(json.dumps({"derived_from": derived}))
    sheet = write_bundle(
        tmp_path / "sheet" / "assets.npz", ["Bonus Legend"], [[5, 0, 0, 1]], "SHT"
    )
    fill = ("--extra-assets", str(sheet), "--alias", "Alpha . . .=Alpha")

    with pytest.raises(ValueError, match=r"2 draft-file cards have no features"):
        run(model_dir, "--set", "TST", "assets")
    with pytest.raises(ValueError, match="--alias wants 'DRAFT NAME=ASSET NAME'"):
        run(model_dir, "--set", "TST", *fill[:2], "--alias", "Alpha . . .", "assets")
    with pytest.raises(FileNotFoundError, match="no extra assets at"):
        run(model_dir, "--set", "TST", "--extra-assets", str(sheet) + "x", "assets")
    run(model_dir, "--set", "TST", *fill, "all")

    private = data_root / "eval" / "TST" / "PremierDraft"
    cached = json.loads((private / "prediction_summary.json").read_text())
    assembly = cached["feature_assembly"]
    assert assembly["aliases"] == {"Alpha . . .": "Alpha"}
    assert [e["names"] for e in assembly["extra_assets"]] == [["Bonus Legend"]]
    assert cached["input"]["derived_from"] == derived
    assert (cached["scored_rows"], cached["vocab_size"]) == (36, 8)
    assert cached["forced_picks"] == 0 and not any(cached["exclusions"].values())
    # The stub ranks the never-picked bonus card above every pick.
    predictions = pd.read_parquet(private / "predictions.parquet")
    assert (predictions.target_rank >= 2).all()
    assert predictions.n_options.tolist()[:3] == [4, 3, 2]


def test_picks_per_pack_prefers_index_and_requires_agreement():
    index = {"sets": {"KTK": {"picks_per_pack": 15}}}
    assert ev.resolve_picks_per_pack("KTK", index) == 15
    assert ev.resolve_picks_per_pack("KTK", index, 15) == 15
    assert ev.resolve_picks_per_pack("NEW", index, 13) == 13
    with pytest.raises(ValueError, match="says 15.*shows 14"):
        ev.resolve_picks_per_pack("KTK", index, 14)
    with pytest.raises(ValueError, match="cannot determine"):
        ev.resolve_picks_per_pack("NEW", index)
    shipped = json.loads((ev.SETS / "index.json").read_text())
    assert ev.resolve_picks_per_pack("HOB", shipped, 14) == 14


def test_training_sets_are_refused_unless_labeled_in_sample(tmp_path, model_dir):
    meta = json.loads((model_dir / "meta.json").read_text())
    assert ev.sample_label("NEW", meta) == "out-of-sample"
    with pytest.raises(ValueError, match="OLD is in the training corpus"):
        ev.sample_label("OLD", meta)
    assert ev.sample_label("OLD", meta, allow_in_sample=True) == "in-sample"
    assert ev.model_label(model_dir.name) == "DraftFM-tiny-d4"
    assert ev.model_label(model_dir.name, "in-sample") == "DraftFM-tiny-d4 (in-sample)"
    # The refusal precedes every other step, including locating the draft file.
    with pytest.raises(ValueError, match="training corpus"):
        ev.main(["--set", "old", "--model", str(model_dir), "all"])
    # Neither side's letter case lets a training set through.
    mixed = {"model_id": "m", "config": {"sets": [["Cube", "PremierDraft"]]}}
    for code in ("CUBE", "cube", "Cube"):
        with pytest.raises(ValueError, match="training corpus"):
            ev.sample_label(code, mixed)
    with pytest.raises(ValueError, match="training corpus"):
        ev.sample_label("old", meta)

    # Whatever tag ships, its own training sets are refused.
    shipped = ev.default_model()
    meta = json.loads((shipped / "meta.json").read_text())
    assert ev.model_label(shipped.name).startswith("DraftFM-")
    with pytest.raises(ValueError, match="training corpus"):
        ev.sample_label(meta["config"]["sets"][0][0].lower(), meta)


def test_default_model_is_the_last_exported_tag(tmp_path, monkeypatch):
    monkeypatch.setattr(ev, "MODELS", tmp_path / "model")
    with pytest.raises(FileNotFoundError, match="no exported model"):
        ev.default_model()
    for tag, graph in (
        ("v20250101_a_d8", "scorer.onnx"),
        ("v20260101_b_d8", "scorer.onnx"),
        ("v20270101_unfinished", "card_encoder.onnx"),
    ):
        (tmp_path / "model" / tag).mkdir(parents=True)
        (tmp_path / "model" / tag / graph).write_bytes(b"stub")
    assert ev.default_model() == tmp_path / "model" / "v20260101_b_d8"
    assert ev.model_label(ev.default_model().name) == "DraftFM-b-d8"


@pytest.fixture
def twelve_hours_ahead():
    """A local zone whose calendar date differs from UTC's at the test's mtime."""
    before = os.environ.get("TZ")
    os.environ["TZ"] = "TST-12"
    time.tzset()
    yield
    if before is None:
        del os.environ["TZ"]
    else:
        os.environ["TZ"] = before
    time.tzset()


def test_draft_digest_checks_sidecar_then_first_use_record(
    tmp_path, twelve_hours_ahead
):
    drafts = write_drafts(tmp_path / "raw" / "drafts.csv")
    digest = ev.hob.sha(drafts)
    sidecar = paths.meta_path(drafts)

    sidecar.write_text(json.dumps({"sha256": "0" * 64}))
    with pytest.raises(ValueError, match="differs from its .meta.json sidecar"):
        ev.verify_drafts(drafts, tmp_path / "a")
    assert not (tmp_path / "a" / "input.json").exists()
    meta = {"sha256": digest, "retrieved_at_utc": "2026-09-19T22:56:02+00:00"}
    sidecar.write_text(json.dumps(meta))
    record = ev.verify_drafts(drafts, tmp_path / "a")
    assert (record["sha256"], record["sha256_source"]) == (digest, "sidecar")
    assert record["retrieved_at"].startswith("2026-09-19")

    # The repo downloader's sidecar has no sha256: record it, then hold to it.
    sidecar.write_text(json.dumps({"etag": "e", "fetched_at": "2026-01-02T03:04:05"}))
    record = ev.verify_drafts(drafts, tmp_path / "b")
    assert record["sha256_source"] == "computed on first use"
    assert (record["retrieved_at"], record["etag"]) == ("2026-01-02T03:04:05", "e")
    assert json.loads((tmp_path / "b" / "input.json").read_text()) == record
    assert ev.verify_drafts(drafts, tmp_path / "b") == record
    assert "/" not in record["drafts"]

    sidecar.unlink()
    os.utime(drafts, (1_780_000_000, 1_780_000_000))
    record = ev.verify_drafts(drafts, tmp_path / "c")
    assert record["retrieved_at_source"] == "file modification time"
    # 2026-05-28T20:26:40Z, in local time like the downloader's fetched_at.
    assert record["retrieved_at"] == "2026-05-29T08:26:40"

    # The record binds once predictions were scored from it; before that a
    # refused run's record is replaced by the file actually used.
    for used in ("a", "b"):
        (tmp_path / used / "predictions.parquet").write_bytes(b"")
    drafts.write_text(drafts.read_text() + "\n")
    for used in ("a", "b"):
        with pytest.raises(ValueError, match="first recorded in input.json"):
            ev.verify_drafts(drafts, tmp_path / used)
    assert ev.verify_drafts(drafts, tmp_path / "c")["sha256"] == ev.hob.sha(drafts)


def test_feed_carries_the_draft_formats_id():
    frame = pd.DataFrame(
        {
            "pack_number": [0, 1],
            "pick_number": [0, 2],
            "user_game_win_rate_bucket": [0.56, np.nan],
            "user_n_games_bucket": [100, np.nan],
        }
    )
    table = np.eye(3, dtype=np.float32)
    pack = np.array([[1, 1, 0], [0, 1, 1]])
    pool = np.array([[0, 0, 0], [1, 0, 0]])
    ids = {}
    for name in ("PremierDraft", "TradDraft", "QuickDraft"):
        format_id = FORMAT_IDS.get(name, OTHER_FORMAT_ID)
        feed, _, _ = ev.make_feed(
            frame, pack, pool, table, np.zeros(3), 3, 13, format_id
        )
        assert feed["format_id"].dtype == np.int64
        ids[name] = feed["format_id"].tolist()
        np.testing.assert_allclose(feed["set_scalars"][0], [3 / 400, 1, 0, 0])
    assert ids == {"PremierDraft": [0, 0], "TradDraft": [1, 1], "QuickDraft": [2, 2]}
    # Everything else is the HOB feed, whose format id is PremierDraft's zero.
    reference, _, _ = ev.hob.make_feed(frame, pack, pool, table, np.zeros(3), 3, 13)
    default, _, _ = ev.make_feed(frame, pack, pool, table, np.zeros(3), 3, 13)
    assert reference.keys() == default.keys()
    for key in reference:
        np.testing.assert_array_equal(reference[key], default[key])


def run(model_dir, *argv):
    ev.main(["--model", str(model_dir), "--bootstrap", "20", "--nonstandard", *argv])


@pytest.fixture
def stubbed(data_root, tmp_path, sets_dir, monkeypatch):
    """Stub inference, and keep results and the export manifest under tmp_path."""
    import onnxruntime

    monkeypatch.setattr(onnxruntime, "InferenceSession", StubSession)
    monkeypatch.setattr(ev, "RESULTS", tmp_path / "results")
    monkeypatch.setattr(ev, "EXPORT_MANIFEST", tmp_path / "export_manifest.json")
    StubSession.feeds = []
    return tmp_path / "results"


def test_all_phases_write_the_hob_schema_from_default_locations(
    data_root, tmp_path, model_dir, stubbed, monkeypatch
):
    import onnxruntime

    drafts = write_drafts(
        paths.raw_dataset_path("draft", "TST", "TradDraft"),
        {"etag": "e", "fetched_at": "2026-01-02T03:04:05"},
        event="TradDraft",
    )
    run(model_dir, "--set", "tst", "--format", "TradDraft", "all")

    private = data_root / "eval" / "TST" / "TradDraft"
    assert load_assets(private / "features.npz")["names"] == CARDS + BASICS
    predictions = pd.read_parquet(private / "predictions.parquet")
    assert len(predictions) == 36 and "sample" not in predictions
    # The stub ranks Alpha > Bofur > Plains, and draft 0 opens on Alpha.
    assert predictions.target_rank.iloc[:3].tolist() == [1, 1, 1]
    assert StubSession.feeds
    for feed in StubSession.feeds:
        assert (feed["format_id"] == FORMAT_IDS["TradDraft"]).all()
    cached = json.loads((private / "prediction_summary.json").read_text())
    assert cached["input"]["sha256"] == ev.hob.sha(drafts)
    assert cached["input"]["sha256_source"] == "computed on first use"
    assert (cached["scored_rows"], cached["drafts"]) == (36, 4)
    assert cached["forced_picks"] == 12 and not any(cached["exclusions"].values())
    assert (cached["picks_per_pack"], cached["sample"]) == (3, "out-of-sample")
    assert cached["checkpoint_sha256"] == "c" * 64
    assert cached["export_verified"] is False and cached["packs"] == 3

    out = tmp_path / "results" / "tst_model_20260102"
    assert sorted(p.name for p in out.iterdir()) == [
        "by_position.csv",
        "metrics.csv",
        "model_by_position.png",
        "summary.json",
    ]
    for name in ("metrics.csv", "by_position.csv"):
        with open(HOB_RESULTS / name) as reference, open(out / name) as produced:
            assert produced.readline() == reference.readline()
    metrics = pd.read_csv(out / "metrics.csv")
    assert metrics[["slice", "picks"]].agg("/".join, axis=1).tolist() == [
        "all/all_picks",
        "all/non_forced",
        "expert/all_picks",
        "expert/non_forced",
    ]
    assert metrics.n_picks.tolist() == [36, 24, 18, 12]
    assert set(metrics.model) == {"DraftFM-tiny-d4"}
    assert set(metrics.format) == {"TradDraft"}
    text = (out / "summary.json").read_text()
    for private_text in (str(tmp_path), str(Path.home()), "/somewhere/private"):
        assert private_text not in text
    summary = json.loads(text)
    assert summary["input"]["drafts"].startswith("$MTGA_DATA_ROOT/17lands/raw/")
    assert summary["bootstrap_replicates"] == 20
    assert summary["bootstrap_seed"] == 20260809
    assert summary["nonstandard"] is True
    assert summary["metrics"][0]["top1"] == pytest.approx(metrics.top1[0])
    # What scripts/sets.py reads: the tag, not the tables' display label.
    identity = {k: summary[k] for k in ("set", "format", "sample", "model")}
    assert identity == {
        "set": "TST",
        "format": "TradDraft",
        "sample": "out-of-sample",
        "model": model_dir.name,
    }
    assert summary["model_label"] == summary["metrics"][0]["model"]
    assert summary["export_verified"] is False
    assert summary["outputs_sha256"]["metrics.csv"] == ev.hob.sha(out / "metrics.csv")

    # report needs neither the model nor the draft file; predict holds to the record.
    monkeypatch.setattr(onnxruntime, "InferenceSession", None)
    target = ("--set", "TST", "--format", "TradDraft")
    drafts.unlink()
    run(model_dir, *target, "--date", "20260303", "report")
    dated = tmp_path / "results" / "tst_model_20260303"
    assert (dated / "metrics.csv").read_bytes() == (out / "metrics.csv").read_bytes()
    drafts.write_bytes(b"a different snapshot")
    with pytest.raises(ValueError, match="first recorded in input.json"):
        run(model_dir, *target, "predict")
    with pytest.raises(ValueError, match="different set or format"):
        ev.report(
            ev.argparse.Namespace(set="TST", format="PremierDraft", private_dir=private)
        )


def test_allowed_in_sample_run_labels_every_output(
    data_root, tmp_path, model_dir, stubbed
):
    raw = paths.raw_dataset_path("draft", "OLD", "PremierDraft")
    write_drafts(raw, expansion="OLD")
    out = tmp_path / "public"
    argv = ["--set", "OLD", "--public-dir", str(out), "all"]
    with pytest.raises(ValueError, match="training corpus"):
        run(model_dir, *argv)
    assert not (data_root / "eval").exists()
    # Not in sets/index.json: picks per pack come from the data.
    run(model_dir, "--allow-in-sample", *argv)
    private = data_root / "eval" / "OLD" / "PremierDraft"
    predictions = pd.read_parquet(private / "predictions.parquet")
    assert set(predictions["sample"]) == {"in-sample"}
    cached = json.loads((private / "prediction_summary.json").read_text())
    assert cached["picks_per_pack"] == 3
    assert (out / "model_by_position_in_sample.png").exists()
    assert not (out / "model_by_position.png").exists()
    for name in ("metrics.csv", "by_position.csv"):
        assert set(pd.read_csv(out / name).model) == {"DraftFM-tiny-d4 (in-sample)"}
    summary = json.loads((out / "summary.json").read_text())
    assert summary["sample"] == "in-sample" and summary["format_id"] == 0
    assert summary["model"] == model_dir.name
    assert summary["model_label"] == "DraftFM-tiny-d4 (in-sample)"
    retrieved = summary["input"]["retrieved_at"]
    assert summary["result_date"] == retrieved[:10].replace("-", "")


def test_set_and_format_must_match_every_row_of_the_file(
    data_root, tmp_path, model_dir, stubbed, monkeypatch
):
    drafts = write_drafts(tmp_path / "raw" / "tst_premier.csv")
    features = ("--features", str(ev.SETS / "TST/assets.npz"))

    def attempt(*argv, private="p"):
        where = ("--private-dir", str(tmp_path / private), "--drafts", str(drafts))
        run(model_dir, *where, *features, *argv)

    # The reviewer's case: another set's code and a mistyped format name.
    with pytest.raises(ValueError, match="'tradDraft' is not one the model"):
        attempt("--set", "NEW", "--format", "tradDraft", "all")
    for name in ("QuickDraft", "premierdraft"):
        with pytest.raises(ValueError, match="not one the model was trained with"):
            attempt("--set", "TST", "--format", name, "all")
        with pytest.raises(ValueError, match="not one the model was trained with"):
            ev.format_id_for(name)
    with pytest.raises(ValueError, match=r"expansion is \['TST'\], but --set is NEW"):
        attempt("--set", "NEW", "all")
    with pytest.raises(ValueError, match="event_type is .*but --format is TradDraft"):
        attempt("--set", "TST", "--format", "TradDraft", "all")
    assert not (tmp_path / "p").exists() and not stubbed.exists()

    # assets samples the first rows; predict holds every row to the flags.
    frame = pd.read_csv(drafts)
    frame.loc[len(frame) - 9 :, "event_type"] = "TradDraft"
    frame.to_csv(drafts, index=False)
    monkeypatch.setattr(ev, "PPP_SAMPLE_ROWS", 9)
    attempt("--set", "TST", "assets")
    with pytest.raises(ValueError, match="event_type is .*'TradDraft'"):
        attempt("--set", "TST", "predict")
    assert not (tmp_path / "p" / "predictions.parquet").exists()
    frame.loc[len(frame) - 9 :, ["event_type", "expansion"]] = ["PremierDraft", "OTH"]
    frame.to_csv(drafts, index=False)
    for private in ("q", "r"):
        attempt("--set", "TST", "assets", private=private)
    with pytest.raises(ValueError, match="expansion is .*'OTH'"):
        attempt("--set", "TST", "--chunk-size", "5", "predict", private="q")
    assert not (tmp_path / "q" / "predictions.parquet").exists()

    frame.drop(columns="expansion").to_csv(drafts, index=False)
    for phase, private in (("assets", "s"), ("predict", "r")):
        with pytest.raises(ValueError, match="no expansion column"):
            attempt("--set", "TST", phase, private=private)


def test_predict_holds_to_the_assets_phase(data_root, tmp_path, model_dir, stubbed):
    drafts = write_drafts(tmp_path / "raw" / "tst.csv")
    where = ("--private-dir", str(tmp_path / "p"), "--drafts", str(drafts))
    run(model_dir, "--set", "TST", *where, "assets")

    # The cached features belong to one set.
    other = write_drafts(tmp_path / "raw" / "new.csv", expansion="NEW")
    with pytest.raises(ValueError, match="cached features are for TST, not NEW"):
        run(model_dir, "--set", "NEW", *where[:2], "--drafts", str(other), "predict")

    # A header card the assets phase never saw is an error, not an exclusion.
    frame = pd.read_csv(drafts)
    frame["pack_card_Mystery Card"] = frame["pool_Mystery Card"] = 0
    wider = tmp_path / "raw" / "wider.csv"
    frame.to_csv(wider, index=False)
    with pytest.raises(ValueError, match=r"1 draft-file cards.*Mystery Card"):
        run(model_dir, "--set", "TST", *where[:2], "--drafts", str(wider), "predict")
    assert not (tmp_path / "p" / "predictions.parquet").exists()


def test_export_is_verified_against_a_manifest_for_its_checkpoint(
    data_root, tmp_path, model_dir, stubbed
):
    meta = json.loads((model_dir / "meta.json").read_text())
    names = ("card_encoder.onnx", "scorer.onnx", "constants.npz")
    digests = {name: ev.hob.sha(model_dir / name) for name in names}
    unverified = {"export_verified": False, "export_manifest": None}
    manifest = tmp_path / "given" / "manifest.json"
    manifest.parent.mkdir()

    def write(path, checkpoint="c" * 64, **changed):
        recorded = {"checkpoint_sha256": checkpoint, "export_sha256": digests}
        path.write_text(json.dumps({**recorded, **changed}))

    # No default manifest, or one for another checkpoint: recorded, not refused.
    assert ev.verify_export(model_dir, meta, digests) == unverified
    write(ev.EXPORT_MANIFEST, checkpoint="d" * 64)
    assert ev.verify_export(model_dir, meta, digests) == unverified
    # An explicit manifest must be about this checkpoint.
    write(manifest, checkpoint="d" * 64)
    with pytest.raises(ValueError, match="does not record the export digests"):
        ev.verify_export(model_dir, meta, digests, manifest)
    with pytest.raises(FileNotFoundError, match="no export manifest"):
        ev.verify_export(model_dir, meta, digests, tmp_path / "absent.json")

    for path, given in ((ev.EXPORT_MANIFEST, None), (manifest, manifest)):
        write(path)
        verified = ev.verify_export(model_dir, meta, digests, given)
        assert verified["export_verified"] is True
        assert verified["export_manifest"] == path.name
        assert verified["export_manifest_sha256"] == ev.hob.sha(path)
        write(path, export_sha256={**digests, "scorer.onnx": "0" * 64})
        with pytest.raises(ValueError, match="export digest mismatch: scorer.onnx"):
            ev.verify_export(model_dir, meta, digests, given)
        write(path, export_sha256={**digests, "scorer.onnx.data": "0" * 64})
        with pytest.raises(ValueError, match="mismatch: scorer.onnx.data"):
            ev.verify_export(model_dir, meta, digests, given)
    ev.EXPORT_MANIFEST.unlink()

    # Both summaries carry the outcome; a modified export stops predict.
    drafts = write_drafts(tmp_path / "raw" / "tst.csv")
    write(manifest)
    out = tmp_path / "public"
    where = ("--private-dir", str(tmp_path / "p"), "--drafts", str(drafts))
    argv = ("--set", "TST", *where, "--public-dir", str(out))
    run(model_dir, *argv, "--export-manifest", str(manifest), "all")
    cached = json.loads((tmp_path / "p" / "prediction_summary.json").read_text())
    summary = json.loads((out / "summary.json").read_text())
    for written in (cached, summary):
        assert written["export_verified"] is True
        assert written["export_manifest"] == "manifest.json"
    (model_dir / "scorer.onnx").write_bytes(b"re-exported")
    with pytest.raises(ValueError, match="export digest mismatch: scorer.onnx"):
        run(model_dir, *argv, "--export-manifest", str(manifest), "predict")


def test_report_refuses_to_replace_a_different_result(
    data_root, tmp_path, model_dir, stubbed
):
    dated = {"fetched_at": "2026-01-02T03:04:05"}
    for event in ("PremierDraft", "TradDraft"):
        write_drafts(
            paths.raw_dataset_path("draft", "TST", event), dated, event=event
        )
    out = stubbed / "tst_model_20260102"
    run(model_dir, "--set", "TST", "all")
    first = {p.name: p.read_bytes() for p in out.iterdir()}
    assert json.loads(first["summary.json"])["format"] == "PremierDraft"

    def unchanged():
        return {p.name: p.read_bytes() for p in out.iterdir()} == first

    # The same predictions and settings rewrite the same bytes.
    run(model_dir, "--set", "TST", "report")
    assert unchanged()

    # Another format of the set defaults to the same directory.
    trad = ("--set", "TST", "--format", "TradDraft")
    with pytest.raises(ValueError, match="already holds a result with a different"):
        run(model_dir, *trad, "all")
    with pytest.raises(ValueError, match="different bootstrap_replicates"):
        run(model_dir, "--set", "TST", "--bootstrap", "21", "report")
    other = {**json.loads(first["summary.json"]), "predictions_sha256": "0" * 64}
    (out / "summary.json").write_text(json.dumps(other))
    with pytest.raises(ValueError, match="different predictions_sha256"):
        run(model_dir, "--set", "TST", "report")
    # The same predictions summarized by another script, as the HOB result is.
    other = json.loads(first["summary.json"])
    del other["outputs_sha256"]
    (out / "summary.json").write_text(json.dumps(other))
    with pytest.raises(ValueError, match=r"different writer \(its summary.json"):
        run(model_dir, "--set", "TST", "report")
    (out / "summary.json").write_text("not json")
    with pytest.raises(ValueError, match="different set, format"):
        run(model_dir, "--set", "TST", "report")
    (out / "summary.json").unlink()
    with pytest.raises(ValueError, match="with no summary.json"):
        run(model_dir, "--set", "TST", "report")
    (out / "summary.json").write_bytes(first["summary.json"])
    assert unchanged()

    separate = tmp_path / "trad"
    run(model_dir, *trad, "--public-dir", str(separate), "report")
    assert set(pd.read_csv(separate / "metrics.csv").format) == {"TradDraft"}
    assert unchanged()
    run(model_dir, *trad, "--overwrite", "report")
    assert json.loads((out / "summary.json").read_text())["format"] == "TradDraft"
    assert (out / "metrics.csv").read_bytes() == (separate / "metrics.csv").read_bytes()


def test_overwrite_drops_the_replaced_samples_figure(
    data_root, tmp_path, model_dir, stubbed
):
    out = tmp_path / "public"
    for code, flags in (("TST", ()), ("OLD", ("--allow-in-sample", "--overwrite"))):
        raw = paths.raw_dataset_path("draft", code, "PremierDraft")
        write_drafts(raw, expansion=code)
        run(model_dir, "--set", code, "--public-dir", str(out), *flags, "all")
    assert sorted(p.name for p in out.iterdir()) == [
        "by_position.csv",
        "metrics.csv",
        "model_by_position_in_sample.png",
        "summary.json",
    ]


def test_report_refusals_leave_the_public_directory_untouched(
    data_root, tmp_path, model_dir, stubbed
):
    out = tmp_path / "public"
    private = tmp_path / "p"
    # A sidecar field holding a local absolute path would reach summary.json.
    leak = {"fetched_at": "2026-01-02T03:04:05", "url": f"file://{data_root}/x.csv"}
    drafts = write_drafts(tmp_path / "raw" / "tst.csv", leak)
    where = ("--private-dir", str(private), "--drafts", str(drafts))
    argv = ("--set", "TST", *where, "--public-dir", str(out))

    run(model_dir, *argv, "--limit", "9", "assets")
    run(model_dir, *argv, "--limit", "9", "predict")
    assert len(pd.read_parquet(private / "predictions.parquet")) == 9
    with pytest.raises(ValueError, match="refusing public report from a smoke run"):
        run(model_dir, *argv, "report")

    run(model_dir, *argv, "predict")
    with pytest.raises(ValueError, match="would contain an absolute local path"):
        run(model_dir, *argv, "report")

    # Protocol bootstrap settings, unless explicitly waived; real dates only.
    plain = ["--model", str(model_dir), *argv]
    for changed in (("--bootstrap", "20"), ("--seed", "1")):
        with pytest.raises(ValueError, match="pass --nonstandard"):
            ev.main([*plain, *changed, "report"])
        with pytest.raises(ValueError, match="pass --nonstandard"):
            ev.main([*plain, *changed, "all"])
    for date in ("20269999", "20260230", "2026010", "2026-01-02"):
        with pytest.raises(ValueError, match="calendar date as YYYYMMDD"):
            ev.main([*plain, "--date", date, "report"])
    with pytest.raises(ValueError, match="must be given together"):
        ev.main([*plain, "--forecast-sha", "0" * 64, "report"])
    with pytest.raises(ValueError, match="must be given together"):
        ev.main([*plain, "--forecast", str(drafts), "predict"])
    assert not out.exists()

    # The same cached predictions publish once the leak is gone.
    record = json.loads((private / "prediction_summary.json").read_text())
    del record["input"]["url"]
    (private / "prediction_summary.json").write_text(json.dumps(record))
    ev.main([*plain, "--bootstrap", "20", "--nonstandard", "report"])
    assert json.loads((out / "summary.json").read_text())["nonstandard"] is True


def test_three_packs_are_required(data_root, tmp_path, model_dir, stubbed):
    for packs, message in ((4, "more than 3 packs"), (2, "has 2 packs per draft")):
        drafts = write_drafts(tmp_path / "raw" / f"packs{packs}.csv", packs=packs)
        private = tmp_path / f"p{packs}"
        where = ("--private-dir", str(private), "--drafts", str(drafts))
        with pytest.raises(ValueError, match=message):
            run(model_dir, "--set", "TST", *where, "--public-dir", str(tmp_path), "all")
        assert not (private / "predictions.parquet").exists()
    cached = {"smoke_limit": 0, "set": "TST", "format": "PremierDraft", "packs": 2}
    (private / "prediction_summary.json").write_text(json.dumps(cached))
    (private / "predictions.parquet").write_bytes(b"")
    cached["predictions_sha256"] = ev.hob.sha(private / "predictions.parquet")
    (private / "prediction_summary.json").write_text(json.dumps(cached))
    with pytest.raises(ValueError, match="cover 2 packs per draft"):
        run(model_dir, "--set", "TST", "--private-dir", str(private), "report")
