"""scripts/build_app_bundle.py: the offline per-set bundle the Electron app ships.

Everything is synthetic and hermetic: a tiny raw Scryfall `default_cards`
JSONL snapshot (the builder's only external input), a frozen manifest built
from it and stored next to a fake model export, a text-embedding cache under
the data root, and a curated vocab sidecar.
"""

import gzip
import importlib.util
import json
from pathlib import Path
from unittest import mock

import numpy as np
import pytest

from _synth import CARD_A, CARD_B, CARD_C, CARD_D, FMT, SET, VOCAB
from mtga import scryfall
from mtga.foundation import featurize, textemb
from mtga.lands import names as names_mod
from mtga.lands import paths

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"

spec = importlib.util.spec_from_file_location(
    "build_app_bundle", SCRIPTS / "build_app_bundle.py"
)
bab = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bab)

DFC = "Front Face // Back Face"
NEW_SET = "NEW"
HOB_CARD = "Hob Card"
HOB_ROOM = "Locked Room // Open Room"


# ---------------------------------------------------------------------------
# Synthetic Scryfall snapshot


def scry(
    name,
    set_="tst",
    arena_id=None,
    rarity="common",
    type_line="Creature — Human",
    mana_cost="{1}",
    cmc=1.0,
    colors=(),
    color_identity=(),
    oracle_text=None,
    layout="normal",
    digital=False,
    released_at="2024-09-27",
    booster=True,
    lang="en",
    faces=None,
    id_=None,
    games=("paper", "arena"),
):
    row = {
        "id": id_ or f"scry-{name.lower().replace(' ', '-').replace('/', '')}-{set_}",
        "name": name,
        "set": set_,
        "lang": lang,
        "rarity": rarity,
        "type_line": type_line,
        "mana_cost": mana_cost,
        "cmc": cmc,
        "colors": list(colors),
        "color_identity": list(color_identity),
        "oracle_text": (
            oracle_text if oracle_text is not None else f"{name} does a thing."
        ),
        "keywords": [],
        "layout": layout,
        "digital": digital,
        "released_at": released_at,
        "booster": booster,
        "games": list(games),
        "collector_number": "1",
    }
    if arena_id is not None:
        row["arena_id"] = arena_id
    if faces is not None:
        row["card_faces"] = faces
    return row


def face(
    name, mana_cost="{1}", type_line="Creature — Human", oracle_text=None, colors=()
):
    return {
        "name": name,
        "mana_cost": mana_cost,
        "type_line": type_line,
        "oracle_text": oracle_text or f"{name} face text.",
        "colors": list(colors),
    }


def snapshot_rows():
    return [
        # In-set printing, an out-of-set alt printing, and a token that must be
        # ignored even though Scryfall gave it an arena_id.
        scry(CARD_A, arena_id=101, rarity="common", colors="R", color_identity="R"),
        scry(
            CARD_A,
            set_="oth",
            arena_id=301,
            rarity="uncommon",
            colors="R",
            color_identity="R",
            released_at="2020-01-01",
        ),
        scry(CARD_A, set_="toth", arena_id=999, layout="token"),
        scry(CARD_B, arena_id=102, rarity="uncommon", colors="W", color_identity="W"),
        scry(CARD_C, arena_id=103, rarity="rare", colors="U", color_identity="U"),
        # Printed-colorless but green identity: colors and colorIdentity must
        # remain distinct in cards.json.
        scry(
            CARD_D,
            arena_id=104,
            rarity="common",
            colors=(),
            color_identity="G",
            type_line="Artifact — Equipment",
        ),
        # A transform DFC: mana cost lives on the front face.
        scry(
            DFC,
            arena_id=106,
            rarity="rare",
            type_line="Creature — Human // Creature — Wolf",
            mana_cost="",
            cmc=2.0,
            colors="R",
            color_identity="RG",
            layout="transform",
            faces=[
                face("Front Face", "{1}{R}", colors="R"),
                face("Back Face", "", "Creature — Wolf", colors="G"),
            ],
        ),
        # A basic land: rarity 'land' in cards.json, kept in the universe.
        scry(
            "Plains",
            arena_id=105,
            type_line="Basic Land — Plains",
            mana_cost="",
            cmc=0.0,
            colors="W",
            color_identity="W",
        ),
        # A no-vocab set: fallback is the union of booster and Arena-game
        # printings, independent of arena_id availability.
        scry("New Common", set_="new", arena_id=201, released_at="2026-08-01"),
        scry(
            "New Rare",
            set_="new",
            arena_id=202,
            rarity="rare",
            released_at="2026-08-01",
        ),
        scry(
            "New Promo",
            set_="new",
            arena_id=203,
            booster=False,
            released_at="2026-08-01",
        ),
        scry("New Paper Only", set_="new", released_at="2026-08-01"),
        scry("New Basic", set_="new", type_line="Basic Land — Forest", arena_id=204),
        # A printing in another set is never added to NEW's fallback universe.
        scry("Elsewhere Only", set_="oth", released_at="2020-01-01"),
        # HOB is Arena-advertised but its Scryfall arena_ids have not landed.
        scry(HOB_CARD, set_="hob", booster=False, released_at="2026-08-14"),
        scry(
            HOB_ROOM,
            set_="hob",
            booster=False,
            type_line="Enchantment — Room // Enchantment — Room",
            released_at="2026-08-14",
        ),
    ]


def write_snapshot(path, rows=None):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    opener = gzip.open if path.name.endswith(".gz") else open
    with opener(path, "wt", encoding="utf-8") as fh:
        for row in rows if rows is not None else snapshot_rows():
            fh.write(json.dumps(row) + "\n")
    return path


ALL_NAMES = VOCAB + [DFC, "Plains"]


@pytest.fixture
def world(data_root, tmp_path):
    """Snapshot + vocab + manifest-in-model-dir + text cache."""
    snap_path = write_snapshot(bab.scryfall_dir() / "default_cards-2026-08-15.jsonl.gz")
    vocab_file = paths.vocab_path(SET, FMT)
    vocab_file.parent.mkdir(parents=True, exist_ok=True)
    vocab_file.write_text(json.dumps({"set": SET, "format": FMT, "names": ALL_NAMES}))

    snapshot = bab.Snapshot(snap_path)
    cards, faces = snapshot.frames()
    manifest = featurize.build_manifest({SET: ALL_NAMES}, cards, faces)
    model_dir = tmp_path / "model" / "v1"
    model_dir.mkdir(parents=True)
    (model_dir / "meta.json").write_text(
        json.dumps(
            {"model_id": "_foundation/v1", "manifest_hash": manifest["content_hash"]}
        )
    )
    featurize.save_manifest(manifest, model_dir / "featurizer_manifest.json")

    textemb._write_cache(
        paths.TEXT_EMB_CACHE,
        {
            names_mod.norm_17lands(n): np.full(
                textemb.EMBED_DIM, 0.25, dtype=np.float32
            )
            for n in ALL_NAMES
            + [
                "New Common",
                "New Rare",
                "New Promo",
                "New Paper Only",
                HOB_CARD,
                HOB_ROOM,
            ]
        },
    )
    return {
        "snapshot": snapshot,
        "manifest": manifest,
        "model_dir": model_dir,
        "out": tmp_path / "sets",
    }


def _build(world, sets, **kw):
    return bab.build(sets, world["out"], world["snapshot"], world["model_dir"], **kw)


# ---------------------------------------------------------------------------


def test_build_writes_assets_cards_index(world):
    (world["out"] / SET).mkdir(parents=True)
    (world["out"] / SET / "ratings.json").write_text("{}")  # stale, must go

    entries, failures, index, stale = _build(world, [SET])
    assert failures == {} and stale == []
    set_dir = world["out"] / SET
    assert not (set_dir / "ratings.json").exists()

    with np.load(set_dir / "assets.npz") as z:
        names = [str(n) for n in z["names"]]
        grp = json.loads(str(z["grp_ids"]))
        assert names == ALL_NAMES  # vocab order
        assert z["features"].dtype == np.float16
        assert z["features"].shape == (
            len(ALL_NAMES),
            featurize.N_FEATURES + textemb.EMBED_DIM,
        )
        assert str(z["manifest_hash"]) == world["manifest"]["content_hash"]
        assert int(z["picks_per_pack"]) == 14
        assert str(z["set"]) == SET
        assert json.loads(str(z["text_missing"])) == []
        # rarity block: common, uncommon, rare, common, rare(dfc), other(basic land? no: common)
        assert z["rarity_ids"].tolist()[:4] == [0, 1, 2, 0]
        # text block served from the cache
        assert float(z["features"][0, featurize.N_FEATURES]) == pytest.approx(
            0.25, rel=1e-2
        )
    # in-set arena_id first, then the alt printing; token dropped.
    assert grp[CARD_A] == [101, 301]
    assert grp[CARD_B] == [102]
    assert grp[DFC] == [106]
    assert grp["Plains"] == [105]

    cards = json.loads((set_dir / "cards.json").read_text())
    assert cards["set"] == SET
    assert cards["scryfall_updated_at"] == "2026-08-15"
    assert list(cards["cards"]) == ALL_NAMES
    assert set(cards) == {"set", "scryfall_updated_at", "built_at", "cards"}
    expected_card_keys = {
        "rarity",
        "colors",
        "colorIdentity",
        "manaCost",
        "manaValue",
        "type",
        "scryfallId",
        "oracleText",
        "faces",
        "hasBackFace",
    }
    assert cards["cards"][CARD_A] == {
        "rarity": "common",
        "colors": "R",
        "colorIdentity": "R",
        "manaCost": "{1}",
        "manaValue": 1,
        "type": "Creature — Human",
        # CARD_A also has an out-of-set Arena printing. Provenance follows
        # the in-set raw Scryfall printing selected for display metadata.
        "scryfallId": f"scry-{CARD_A.lower().replace(' ', '-')}-tst",
        "oracleText": f"{CARD_A} does a thing.",
        "faces": [],
        "hasBackFace": False,
    }
    assert all(set(card) == expected_card_keys for card in cards["cards"].values())
    assert cards["cards"][DFC]["manaCost"] == "{1}{R}"  # front face
    assert cards["cards"][DFC]["colors"] == "R"
    assert cards["cards"][DFC]["colorIdentity"] == "RG"
    assert cards["cards"][CARD_D]["colors"] == ""
    assert cards["cards"][CARD_D]["colorIdentity"] == "G"
    assert cards["cards"]["Plains"]["rarity"] == "land"
    assert cards["cards"]["Plains"]["colors"] == ""
    assert cards["cards"]["Plains"]["colorIdentity"] == "W"
    serialized = json.dumps(cards)
    assert "grpId" not in serialized and "image" not in serialized
    assert "rating" not in serialized and "overlay" not in serialized
    assert "\n" not in (set_dir / "cards.json").read_text()  # compact

    assert index["model_id"] == "_foundation/v1"
    assert index["model_manifest_hash"] == world["manifest"]["content_hash"]
    assert index["scryfall_updated_at"] == "2026-08-15"
    entry = index["sets"][SET]
    assert list(index) == [
        "built_at",
        "model_id",
        "model_manifest_hash",
        "scryfall_updated_at",
        "sets",
    ]
    assert tuple(entry) == bab.PUBLIC_SET_KEYS == tuple(sorted(bab.PUBLIC_SET_KEYS))
    assert entry["scryfall_updated_at"] == "2026-08-15"
    assert index["built_at"] == entry["built_at"]
    assert entry["picks_per_pack"] == 14
    assert entry["cards"] == len(ALL_NAMES)
    assert entry["grp_ids"] == sum(len(v) for v in grp.values())
    assert entry["text_missing"] == 0
    assert json.loads((world["out"] / "index.json").read_text()) == index
    assert entries[SET]["_names_without_grp_ids"] == []


def test_no_vocab_set_uses_scryfall_booster_or_arena_printings(world):
    entries, failures, index, _ = _build(world, [NEW_SET])
    assert failures == {}
    with np.load(world["out"] / NEW_SET / "assets.npz") as z:
        names = [str(n) for n in z["names"]]
        grp = json.loads(str(z["grp_ids"]))
    # Arena promo and paper-only booster are included; basics and a printing
    # from another set are excluded. Missing ids remain explicit in report mode.
    assert names == ["New Common", "New Paper Only", "New Promo", "New Rare"]
    assert grp == {
        "New Common": [201],
        "New Paper Only": [],
        "New Promo": [203],
        "New Rare": [202],
    }
    assert entries[NEW_SET]["names_source"] == "scryfall"
    assert entries[NEW_SET]["_names_without_grp_ids"] == ["New Paper Only"]
    assert index["sets"][NEW_SET]["cards"] == 4
    assert index["sets"][NEW_SET]["grp_ids"] == 3


def test_idempotent_and_index_merges_other_sets(world):
    _build(world, [SET])
    first = (world["out"] / SET / "cards.json").read_text()
    payload = json.loads((world["out"] / "index.json").read_text())
    other = {
        "picks_per_pack": 15,
        "manifest_hash": world["manifest"]["content_hash"],
        "cards": 1,
        "grp_ids": 1,
        "text_missing": 0,
        "built_at": "x",
    }
    payload["sets"]["ZZZ"] = dict(other, legacy_extra="removed")
    payload["sets"]["OLD"] = dict(other, manifest_hash="deadbeef")
    (world["out"] / "index.json").write_text(json.dumps(payload))

    _, _, index, stale = _build(world, [SET])
    second = json.loads((world["out"] / SET / "cards.json").read_text())
    assert {k: v for k, v in second.items() if k != "built_at"} == {
        k: v for k, v in json.loads(first).items() if k != "built_at"
    }
    # ZZZ predates per-set stamps and has no cards.json: it inherits the
    # index's previous top-level stamp.
    assert index["sets"]["ZZZ"] == dict(other, scryfall_updated_at="2026-08-15")
    assert list(index["sets"]) == [SET, "ZZZ"]
    assert stale == ["OLD"]
    assert index["built_at"] == index["sets"][SET]["built_at"]  # "x" is no date


def test_incompatible_index_entries_and_failed_requested_set_are_dropped(world):
    _build(world, [SET])
    index_path = world["out"] / "index.json"
    payload = json.loads(index_path.read_text())
    payload["model_manifest_hash"] = "deadbeef"
    payload["sets"]["OLD"] = dict(payload["sets"][SET])
    index_path.write_text(json.dumps(payload))

    entries, failures, index, stale = _build(world, [NEW_SET, "BAD"])
    assert failures["BAD"].startswith("no card universe")
    assert set(entries) == {NEW_SET}
    assert set(index["sets"]) == {NEW_SET}
    assert stale == ["OLD", SET]


def _newer_snapshot(world, date="2026-11-25", stamp="2026-11-25T22:06:35.065+00:00"):
    path = write_snapshot(bab.scryfall_dir() / f"default_cards-{date}.jsonl.gz")
    return bab.Snapshot(path, stamp)


def test_one_set_from_a_newer_snapshot_keeps_the_other_sets_and_stamps(world):
    _build(world, [SET, NEW_SET])
    index_path = world["out"] / "index.json"
    before = json.loads(index_path.read_text())
    kept_files = {
        name: (world["out"] / SET / name).read_bytes()
        for name in ("assets.npz", "cards.json")
    }
    overlay = {HOB_CARD: [900], "Locked Room": [901]}

    entries, failures, index, stale = bab.build(
        ["HOB"],
        world["out"],
        _newer_snapshot(world),
        world["model_dir"],
        arena_ids=overlay,
    )
    assert failures == {} and stale == [] and set(entries) == {"HOB"}
    assert list(index["sets"]) == ["HOB", NEW_SET, SET]
    assert index["sets"][SET] == before["sets"][SET]
    assert index["sets"][NEW_SET] == before["sets"][NEW_SET]
    assert index["sets"][SET]["scryfall_updated_at"] == "2026-08-15"
    assert index["sets"]["HOB"]["scryfall_updated_at"] == (
        "2026-11-25T22:06:35.065+00:00"
    )
    # Top level: the newest per-set stamps.
    assert index["scryfall_updated_at"] == "2026-11-25T22:06:35.065+00:00"
    assert index["built_at"] == index["sets"]["HOB"]["built_at"]
    assert json.loads(index_path.read_text()) == index
    for name, data in kept_files.items():
        assert (world["out"] / SET / name).read_bytes() == data

    # Refreshing an older set afterwards leaves the newer set and the
    # top-level stamp alone.
    _, _, again, stale = _build(world, [NEW_SET])
    assert stale == [] and list(again["sets"]) == ["HOB", NEW_SET, SET]
    assert again["sets"]["HOB"] == index["sets"]["HOB"]
    assert again["sets"][NEW_SET]["scryfall_updated_at"] == "2026-08-15"
    assert again["scryfall_updated_at"] == "2026-11-25T22:06:35.065+00:00"


def _distinct_build_times(monkeypatch):
    """Give every `_now()` call its own second, so built_at stamps differ."""
    stamps = (f"2026-12-01T00:00:{second:02d}" for second in range(60))
    monkeypatch.setattr(bab, "_now", lambda: next(stamps))


def test_rebuilding_a_set_from_a_newer_snapshot_updates_its_stamp(world, monkeypatch):
    _distinct_build_times(monkeypatch)
    _build(world, [SET, NEW_SET])
    index_path = world["out"] / "index.json"
    before = json.loads(index_path.read_text())
    assert before["sets"][SET]["scryfall_updated_at"] == "2026-08-15"
    assert before["scryfall_updated_at"] == "2026-08-15"

    newer = "2026-11-25T22:06:35.065+00:00"
    entries, failures, index, stale = bab.build(
        [SET], world["out"], _newer_snapshot(world, stamp=newer), world["model_dir"]
    )
    assert failures == {} and stale == [] and set(entries) == {SET}
    assert list(index["sets"]) == [NEW_SET, SET]
    # The rebuilt set carries the snapshot it was rebuilt from, in the index
    # and in its own cards.json; the other set is untouched.
    assert index["sets"][SET]["scryfall_updated_at"] == newer
    assert index["sets"][SET]["built_at"] > before["sets"][SET]["built_at"]
    cards = json.loads((world["out"] / SET / "cards.json").read_text())
    assert cards["scryfall_updated_at"] == newer
    assert cards["built_at"] == index["sets"][SET]["built_at"]
    assert index["sets"][NEW_SET] == before["sets"][NEW_SET]
    assert index["scryfall_updated_at"] == newer
    assert index["built_at"] == index["sets"][SET]["built_at"]
    assert json.loads(index_path.read_text()) == index


def test_all_requested_failed_recomputes_top_level_stamps_and_stays_sorted(
    world, monkeypatch
):
    _distinct_build_times(monkeypatch)
    _build(world, [SET])
    overlay = {HOB_CARD: [900], "Locked Room": [901]}
    newer = _newer_snapshot(world)
    bab.build(["HOB"], world["out"], newer, world["model_dir"], arena_ids=overlay)
    index_path = world["out"] / "index.json"
    before = json.loads(index_path.read_text())
    assert before["scryfall_updated_at"] == "2026-11-25T22:06:35.065+00:00"
    assert before["built_at"] == before["sets"]["HOB"]["built_at"]
    assert before["built_at"] != before["sets"][SET]["built_at"]

    # Without the overlay HOB fails, and it is the only requested set.
    entries, failures, _, stale = bab.build(
        ["HOB"], world["out"], newer, world["model_dir"]
    )
    assert entries == {} and set(failures) == {"HOB"} and stale == []
    raw = index_path.read_text()
    after = json.loads(raw)
    assert after["sets"] == {SET: before["sets"][SET]}
    # The removed set's snapshot and build time no longer label the index.
    assert after["scryfall_updated_at"] == "2026-08-15"
    assert after["built_at"] == before["sets"][SET]["built_at"]
    assert after["model_id"] == before["model_id"]
    assert after["model_manifest_hash"] == before["model_manifest_hash"]
    assert raw == json.dumps(
        after, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    )
    # The same entries always produce the same file: update_index agrees.
    meta = {"model_id": after["model_id"]}
    bab.update_index(world["out"], {}, meta, world["manifest"])
    assert index_path.read_text() == raw


def test_dropping_a_failed_set_keeps_a_legacy_index_stamp(tmp_path):
    entry = {"built_at": "2026-08-15T21:33:20", "cards": 1}
    stamped = dict(entry, scryfall_updated_at="2026-08-15")
    top = {"scryfall_updated_at": "2026-08-16", "built_at": "2026-09-25T20:40:27"}
    index_path = tmp_path / "index.json"

    # AAA has no stamp of its own: update_index gives it the top-level one,
    # so the top level must survive the removal of BBB.
    index_path.write_text(json.dumps(dict(top, sets={"BBB": stamped, "AAA": entry})))
    assert bab.drop_failed_index_entries(tmp_path, {"BBB": "boom"}) == ["BBB"]
    assert json.loads(index_path.read_text()) == dict(top, sets={"AAA": entry})
    assert index_path.read_text().startswith('{"built_at":')  # sorted keys

    # A failed set that is not in the index leaves the file's bytes alone.
    original = index_path.read_bytes()
    assert bab.drop_failed_index_entries(tmp_path, {"ZZZ": "boom"}) == []
    assert index_path.read_bytes() == original


def test_manifest_mismatch_is_still_stale_whatever_the_snapshot(world):
    _build(world, [SET])
    index_path = world["out"] / "index.json"
    payload = json.loads(index_path.read_text())
    good = payload["sets"][SET]
    payload["sets"]["OLD"] = dict(good, manifest_hash="deadbeef")
    payload["sets"]["BROKEN"] = {"picks_per_pack": 14}
    payload["sets"]["ZZZ"] = dict(good, scryfall_updated_at="2026-08-01")
    index_path.write_text(json.dumps(payload))

    _, _, index, stale = bab.build(
        [NEW_SET], world["out"], _newer_snapshot(world), world["model_dir"]
    )
    assert stale == ["BROKEN", "OLD"]
    assert list(index["sets"]) == [NEW_SET, SET, "ZZZ"]
    assert index["sets"]["ZZZ"] == payload["sets"]["ZZZ"]

    # An index written for another model manifest keeps nothing.
    payload = json.loads(index_path.read_text())
    payload["model_manifest_hash"] = "deadbeef"
    index_path.write_text(json.dumps(payload))
    _, _, index, stale = _build(world, [NEW_SET])
    assert stale == [SET, "ZZZ"]
    assert list(index["sets"]) == [NEW_SET]


def test_legacy_index_without_per_set_stamps_is_upgraded(world):
    out = world["out"]
    manifest_hash = world["manifest"]["content_hash"]
    legacy = {  # key order as the hand-merged entry had it
        "picks_per_pack": 14,
        "manifest_hash": manifest_hash,
        "cards": 2,
        "grp_ids": 3,
        "text_missing": 0,
        "built_at": "2026-08-15T21:33:20",
    }
    for code, stamp in (("AAA", "2026-11-25T22:06:35.065+00:00"), ("BBB", None)):
        (out / code).mkdir(parents=True)
        cards = {"set": code, "built_at": "x", "cards": {}}
        if stamp:
            cards["scryfall_updated_at"] = stamp
        (out / code / "cards.json").write_text(json.dumps(cards))
    (out / "CCC").mkdir()
    (out / "CCC" / "cards.json").write_text("{not json")
    stamped = dict(legacy, scryfall_updated_at="2026-09-25T21:05:40.773+00:00")
    index_path = out / "index.json"
    index_path.write_text(
        json.dumps(
            {
                "built_at": "2026-09-25T20:40:27",
                "model_id": "_foundation/v1",
                "model_manifest_hash": manifest_hash,
                "scryfall_updated_at": "2026-08-16T21:05:33.870+00:00",
                "sets": {
                    "DDD": stamped,
                    "CCC": legacy,
                    "BBB": legacy,
                    "AAA": dict(legacy, built_at="2026-11-25T20:36:08"),
                },
            }
        )
    )

    meta = {"model_id": "_foundation/v1"}
    index, stale = bab.update_index(out, {}, meta, world["manifest"])
    assert stale == []
    assert list(index["sets"]) == ["AAA", "BBB", "CCC", "DDD"]
    # cards.json's own stamp wins; otherwise the previous top-level stamp.
    assert index["sets"]["AAA"] == dict(
        legacy,
        built_at="2026-11-25T20:36:08",
        scryfall_updated_at="2026-11-25T22:06:35.065+00:00",
    )
    inherited = dict(legacy, scryfall_updated_at="2026-08-16T21:05:33.870+00:00")
    assert index["sets"]["BBB"] == index["sets"]["CCC"] == inherited
    assert index["sets"]["DDD"] == stamped
    assert index["built_at"] == "2026-11-25T20:36:08"
    assert index["scryfall_updated_at"] == "2026-11-25T22:06:35.065+00:00"
    assert index["model_id"] == "_foundation/v1"

    # Rewriting the upgraded index changes nothing: no clock is involved.
    first = index_path.read_bytes()
    assert bab.update_index(out, {}, meta, world["manifest"]) == (index, [])
    assert index_path.read_bytes() == first

    # No per-set stamp, no cards.json stamp and no top-level one: unusable.
    payload = json.loads(first)
    del payload["scryfall_updated_at"]
    payload["sets"]["EEE"] = legacy
    index_path.write_text(json.dumps(payload))
    index, stale = bab.update_index(out, {}, meta, world["manifest"])
    assert stale == ["EEE"] and list(index["sets"]) == ["AAA", "BBB", "CCC", "DDD"]


def test_index_file_has_sorted_keys_and_compact_deterministic_bytes(world):
    _build(world, [SET, NEW_SET])
    index_path = world["out"] / "index.json"
    raw = index_path.read_text()
    index = json.loads(raw)
    assert raw == json.dumps(
        index, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    )
    assert list(index) == sorted(index)
    assert list(index["sets"]) == sorted(index["sets"])
    assert all(list(entry) == sorted(entry) for entry in index["sets"].values())

    # A hand-merged, unsorted index is rewritten in the canonical order.
    scrambled = {key: index[key] for key in reversed(list(index))}
    scrambled["sets"] = {
        code: {key: entry[key] for key in reversed(list(entry))}
        for code, entry in reversed(list(index["sets"].items()))
    }
    index_path.write_text(json.dumps(scrambled))
    meta = {"model_id": index["model_id"]}
    bab.update_index(world["out"], {}, meta, world["manifest"])
    assert index_path.read_text() == raw


def test_stamp_order_is_chronological_not_lexical():
    assert bab._newest(["2026-08-15", "2026-08-15T21:05:41.265+00:00"]) == (
        "2026-08-15T21:05:41.265+00:00"
    )
    assert bab._newest(["2026-08-16T01:00:00+02:00", "2026-08-15T23:30:00Z"]) == (
        "2026-08-15T23:30:00Z"
    )
    assert bab._newest(["x", "2026-08-15", None]) == "2026-08-15"
    assert bab._newest([]) is None


def test_all_failed_does_not_rewrite_index_and_removes_stale_ratings(world):
    world["out"].mkdir()
    index_path = world["out"] / "index.json"
    original = b'{"legacy":true}'
    index_path.write_bytes(original)
    bad_dir = world["out"] / "BAD"
    bad_dir.mkdir()
    (bad_dir / "ratings.json").write_text("{}")

    entries, failures, index, stale = _build(world, ["BAD"])
    assert entries == {} and "BAD" in failures and stale == []
    assert index["sets"] == {}
    assert index_path.read_bytes() == original
    assert not (bad_dir / "ratings.json").exists()


def test_unmatched_vocab_name_fails_that_set_and_continues(world):
    vocab_file = paths.vocab_path("BAD", FMT)
    vocab_file.write_text(
        json.dumps({"set": "BAD", "format": FMT, "names": [CARD_A, "Never Printed"]})
    )
    entries, failures, index, _ = _build(world, ["BAD", SET])
    assert set(entries) == {SET}
    assert "Never Printed" in failures["BAD"]
    assert (
        not (world["out"] / "BAD").exists()
        or not (world["out"] / "BAD" / "assets.npz").exists()
    )
    assert list(index["sets"]) == [SET]


def test_malformed_unrelated_vocab_does_not_defeat_per_set_continuation(world):
    bad = paths.vocab_path("BAD", FMT)
    bad.write_text("{not json")
    entries, failures, index, _ = _build(world, ["BAD", SET])
    assert set(entries) == {SET}
    assert "BAD" in failures
    assert list(index["sets"]) == [SET]


@pytest.mark.parametrize(
    "payload, message",
    [
        ("[]", "non-empty JSON object"),
        ("{}", "non-empty JSON object"),
        ('{"Card":1}', "non-empty array"),
        ('{"Card":[]}', "non-empty array"),
        ('{"Card":[true]}', "positive JSON integers"),
        ('{"Card":[1.5]}', "positive JSON integers"),
        ('{"Card":[0]}', "positive JSON integers"),
        ('{"Card":[1,1]}', "repeats grpId"),
        ('{"Card":[1],"Other":[1]}', "assigned to both"),
        ('{" Card":[1]}', "whitespace-padded"),
        ('{"Card":[1],"Card":[2]}', "repeats JSON key"),
    ],
)
def test_arena_id_overlay_validation_is_strict(tmp_path, payload, message):
    path = tmp_path / "arena-ids.json"
    path.write_text(payload)
    with pytest.raises(bab.BundleError, match=message):
        bab.load_arena_ids(path)


def test_arena_id_overlay_maps_room_front_to_full_model_row(world, tmp_path):
    path = tmp_path / "hob-arena-ids.json"
    path.write_text(json.dumps({HOB_CARD: [900], "Locked Room": [901]}))
    overlay = bab.load_arena_ids(path)

    grp, provenance = bab.universe("HOB", world["snapshot"], arena_ids=overlay)
    assert grp == {HOB_CARD: [900], HOB_ROOM: [901]}
    assert provenance["arena_ids_used"] == {HOB_CARD, "Locked Room"}
    assert provenance["names_without_grp_ids"] == []

    entries, failures, index, _ = _build(world, ["HOB"], arena_ids=overlay)
    assert failures == {}
    assert entries["HOB"]["grp_ids"] == 2
    assert set(index["sets"]) == {"HOB"}
    with np.load(world["out"] / "HOB" / "assets.npz") as z:
        assert json.loads(str(z["grp_ids"]))[HOB_ROOM] == [901]


def test_hob_overlay_must_be_complete_and_aliases_unambiguous(world):
    with pytest.raises(bab.BundleError) as err:
        bab.universe(
            "HOB", world["snapshot"], arena_ids={HOB_CARD: [900], "Typo": [999]}
        )
    message = str(err.value)
    assert "does not cover 1 model row" in message
    assert HOB_ROOM in message and "Unresolved overlay names" in message
    assert "Typo" in message

    with pytest.raises(bab.BundleError, match="ambiguous"):
        bab.apply_arena_ids("TST", {"A": [], "A // B": []}, {"A": [1]})
    with pytest.raises(bab.BundleError, match="already maps"):
        bab.apply_arena_ids("TST", {"A": [1], "B": []}, {"B": [1]})


def test_hob_without_overlay_fails_loudly_continues_and_removes_stale_output(world):
    hob_dir = world["out"] / "HOB"
    hob_dir.mkdir(parents=True)
    (hob_dir / "assets.npz").write_bytes(b"stale")
    (hob_dir / "cards.json").write_text("stale")
    (hob_dir / "ratings.json").write_text("stale")
    (hob_dir / "keep.txt").write_text("unrelated")

    entries, failures, index, stale = _build(world, ["HOB", SET])
    assert set(entries) == {SET}
    assert "HOB" not in index["sets"]
    assert stale == []
    assert (
        "Scryfall has no arena_id for HOB yet; re-run after Scryfall updates"
        in failures["HOB"]
    )
    assert HOB_CARD in failures["HOB"] and HOB_ROOM in failures["HOB"]
    assert not (hob_dir / "assets.npz").exists()
    assert not (hob_dir / "cards.json").exists()
    assert not (hob_dir / "ratings.json").exists()
    assert (hob_dir / "keep.txt").read_text() == "unrelated"


def test_hob_only_failure_removes_existing_index_entry_without_refreshing_index(
    world,
):
    overlay = {HOB_CARD: [900], "Locked Room": [901]}
    _build(world, ["HOB"], arena_ids=overlay)
    index_path = world["out"] / "index.json"
    before = json.loads(index_path.read_text())
    assert "HOB" in before["sets"]

    entries, failures, _, _ = _build(world, ["HOB"])
    assert entries == {} and "HOB" in failures
    after = json.loads(index_path.read_text())
    # No set is left, so no stamp is: neither the removed set's stamps nor
    # the failed run's clock and snapshot label the empty index.
    assert after == dict(before, sets={}, built_at=None, scryfall_updated_at=None)
    assert not (world["out"] / "HOB" / "assets.npz").exists()


def test_missing_grp_id_policy_is_localized_and_reports_every_name(
    world, monkeypatch, capsys
):
    grp, provenance = bab.universe(NEW_SET, world["snapshot"])
    assert grp["New Paper Only"] == []
    assert provenance["names_without_grp_ids"] == ["New Paper Only"]

    monkeypatch.setattr(bab, "MISSING_GRP_IDS_POLICY", "fail")
    with pytest.raises(bab.BundleError) as err:
        bab.universe(NEW_SET, world["snapshot"])
    assert '["New Paper Only"]' in str(err.value)

    missing = [f"Missing {i}" for i in range(9)]
    entry = {
        "cards": 9,
        "grp_ids": 0,
        "text_missing": 0,
        "names_source": "scryfall",
        "_names_without_grp_ids": missing,
    }
    (world["out"] / NEW_SET).mkdir(parents=True)
    bab._report(
        world["out"],
        {NEW_SET: entry},
        {},
        {"model_id": "m", "model_manifest_hash": "h", "sets": {}},
        [],
        world["snapshot"],
        world["model_dir"],
    )
    report = capsys.readouterr().out
    assert json.dumps(missing) in report


def test_later_feature_failure_keeps_missing_grp_ids_in_error(world, monkeypatch):
    def fail_features(*args, **kwargs):
        raise RuntimeError("feature boom")

    monkeypatch.setattr(bab, "feature_table", fail_features)
    entries, failures, _, _ = _build(world, [NEW_SET])
    assert entries == {}
    assert "feature boom" in failures[NEW_SET]
    assert '["New Paper Only"]' in failures[NEW_SET]


def test_missing_text_fails_with_setup_command_unless_allowed(world, monkeypatch):
    textemb._write_cache(
        paths.TEXT_EMB_CACHE,
        {
            names_mod.norm_17lands(n): np.full(
                textemb.EMBED_DIM, 0.25, dtype=np.float32
            )
            for n in ALL_NAMES
            if n not in (CARD_B, DFC)
        },
    )

    def no_encoder():
        raise ImportError("no sentence_transformers")

    monkeypatch.setattr(textemb, "_load_encoder", no_encoder)

    entries, failures, _, _ = _build(world, [SET])
    assert entries == {}
    message = failures[SET]
    assert "setup_embed.sh" in message and ".venv-embed/bin/python" in message
    assert CARD_B in message and DFC in message
    assert not (world["out"] / SET / "assets.npz").exists()

    entries, failures, _, _ = _build(world, [SET], allow_missing_text=True)
    assert failures == {}
    with np.load(world["out"] / SET / "assets.npz") as z:
        assert json.loads(str(z["text_missing"])) == [CARD_B, DFC]
        row = ALL_NAMES.index(CARD_B)
        assert not z["features"][row, featurize.N_FEATURES :].any()
        assert z["features"][0, featurize.N_FEATURES :].any()
    assert entries[SET]["text_missing"] == 2


def test_missing_text_is_embedded_in_process_when_encoder_importable(
    world, monkeypatch
):
    textemb._write_cache(
        paths.TEXT_EMB_CACHE,
        {
            names_mod.norm_17lands(n): np.full(
                textemb.EMBED_DIM, 0.25, dtype=np.float32
            )
            for n in ALL_NAMES
            if n != DFC
        },
    )
    seen = {}

    class Encoder:
        def encode(self, texts, normalize_embeddings=True, convert_to_numpy=True):
            seen["texts"] = list(texts)
            return np.full((len(texts), textemb.EMBED_DIM), 0.5, dtype=np.float32)

    monkeypatch.setattr(textemb, "_load_encoder", lambda: Encoder())

    _, failures, _, _ = _build(world, [SET])
    assert failures == {}
    # the embed string came from the raw snapshot (front + back face text)
    assert seen["texts"] == [
        textemb.normalize_oracle(
            DFC,
            "Creature — Human // Creature — Wolf",
            "Front Face face text.",
            "Back Face face text.",
        )
    ]
    assert names_mod.norm_17lands(DFC) in textemb._read_cache(paths.TEXT_EMB_CACHE)
    with np.load(world["out"] / SET / "assets.npz") as z:
        assert json.loads(str(z["text_missing"])) == []
        assert float(
            z["features"][ALL_NAMES.index(DFC), featurize.N_FEATURES]
        ) == pytest.approx(0.5, rel=1e-2)


def test_model_manifest_must_match_meta(world):
    meta_path = world["model_dir"] / "meta.json"
    meta_path.write_text(json.dumps({"model_id": "x"}))
    with pytest.raises(bab.BundleError, match="no manifest_hash"):
        bab.load_model(world["model_dir"])

    meta_path.write_text(json.dumps({"model_id": "x", "manifest_hash": "0" * 64}))
    with pytest.raises(bab.BundleError, match="manifest_hash"):
        bab.load_model(world["model_dir"])

    manifest_path = world["model_dir"] / "featurizer_manifest.json"
    payload = json.loads(manifest_path.read_text())
    payload["subtype_vocab"].append("Tampered")
    manifest_path.write_text(json.dumps(payload))
    with pytest.raises(bab.BundleError, match="content_hash"):
        bab.load_model(world["model_dir"])

    manifest_path.unlink()
    with pytest.raises(bab.BundleError, match="missing"):
        bab.load_model(world["model_dir"])


def test_snapshot_discovery_min_date_and_fetch(data_root, monkeypatch):
    with pytest.raises(bab.BundleError) as err:
        bab.ensure_snapshot()
    assert str(bab.scryfall_dir() / "default_cards-YYYY-MM-DD.jsonl.gz") in str(
        err.value
    )
    assert "--fetch" in str(err.value) and "default_cards" in str(err.value)

    old = write_snapshot(bab.scryfall_dir() / "default_cards-2026-08-01.jsonl.gz")
    new = write_snapshot(bab.scryfall_dir() / "default_cards-2026-08-10.jsonl")
    (bab.scryfall_dir() / "default_cards-2026-08-10.jsonl.gz.part").write_text("")
    assert bab.ensure_snapshot() == (new, "2026-08-10")  # newest dated file wins
    assert bab.ensure_snapshot(explicit=old) == (old, "2026-08-01")
    undated = write_snapshot(bab.scryfall_dir() / "default_cards.jsonl.gz")
    with pytest.raises(bab.BundleError, match="dated raw default_cards"):
        bab.ensure_snapshot(explicit=undated)
    with pytest.raises(bab.BundleError, match="YYYY-MM-DD"):
        bab.ensure_snapshot(min_date="yesterday")
    with pytest.raises(bab.BundleError, match="2026-08-12"):
        bab.ensure_snapshot(min_date="2026-08-12")
    with pytest.raises(bab.BundleError, match="older"):
        bab.ensure_snapshot(explicit=old, min_date="2026-08-05")

    # --fetch: the bulk-data listing names the file; the sidecar keeps updated_at.
    item = {
        "type": "default_cards",
        "updated_at": "2026-08-15T21:05:41.265+00:00",
        "jsonl_download_uri": "https://data.scryfall.io/x.jsonl.gz",
    }
    monkeypatch.setattr(
        scryfall, "get_bulk_data_item", lambda data_type, refresh=False: item
    )

    def fake_download(data_type, dest, item=None, **kwargs):
        write_snapshot(dest)
        scryfall.bulk_meta_path(dest).write_text(
            json.dumps(
                {
                    "type": data_type,
                    "updated_at": item["updated_at"],
                }
            )
        )
        return item

    monkeypatch.setattr(scryfall, "download_bulk_data", fake_download)
    path, updated = bab.ensure_snapshot(min_date="2026-08-12", fetch=True)
    assert path == bab.scryfall_dir() / "default_cards-2026-08-15.jsonl.gz"
    assert updated == "2026-08-15T21:05:41.265+00:00"
    # already on disk: not downloaded again
    monkeypatch.setattr(
        scryfall,
        "download_bulk_data",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("re-downloaded")),
    )
    assert bab.ensure_snapshot(fetch=True)[0] == path

    legacy = dict(
        item, jsonl_download_uri=None, download_uri="https://data.scryfall.io/x.json.gz"
    )
    monkeypatch.setattr(
        scryfall, "get_bulk_data_item", lambda data_type, refresh=False: legacy
    )
    monkeypatch.setattr(scryfall, "download_bulk_data", fake_download)
    assert bab.ensure_snapshot(fetch=True)[0].name == "default_cards-2026-08-15.json.gz"


def test_snapshot_sidecar_must_match_type_date_and_timestamp(data_root):
    path = write_snapshot(bab.scryfall_dir() / "default_cards-2026-08-15.jsonl.gz")
    meta = scryfall.bulk_meta_path(path)
    meta.write_text(
        json.dumps({"type": "all_cards", "updated_at": "2026-08-15T00:00:00Z"})
    )
    with pytest.raises(bab.BundleError, match="not 'default_cards'"):
        bab.snapshot_updated_at(path)
    meta.write_text(
        json.dumps({"type": "default_cards", "updated_at": "2026-08-14T00:00:00Z"})
    )
    with pytest.raises(bab.BundleError, match="does not match"):
        bab.snapshot_updated_at(path)
    meta.write_text(json.dumps({"type": "default_cards", "updated_at": "nonsense"}))
    with pytest.raises(bab.BundleError, match="invalid updated_at"):
        bab.snapshot_updated_at(path)


def test_iter_bulk_cards_reads_jsonl_and_array_plain_gzip_bom_and_magic(tmp_path):
    rows = [{"name": "A"}, {"name": "B"}]
    gz = write_snapshot(tmp_path / "a.jsonl.gz", rows)
    jl = write_snapshot(tmp_path / "a.jsonl", rows)
    js = tmp_path / "a.json"
    js.write_text("\ufeff  \n" + json.dumps(rows))
    json_gz = tmp_path / "a.json.gz"
    with gzip.open(json_gz, "wt", encoding="utf-8") as fh:
        json.dump(rows, fh)
    magic = tmp_path / "payload-without-gzip-suffix.json"
    magic.write_bytes(gz.read_bytes())
    for path in (gz, jl, js, json_gz, magic):
        assert list(scryfall.iter_bulk_cards(path)) == rows


def test_iter_bulk_cards_errors_have_file_and_line_context(tmp_path):
    empty = tmp_path / "empty.jsonl"
    empty.write_text("")
    with pytest.raises(ValueError, match="empty Scryfall bulk file"):
        list(scryfall.iter_bulk_cards(empty))

    bad_line = tmp_path / "bad.jsonl"
    bad_line.write_text('{"name":"ok"}\n{bad\n')
    with pytest.raises(ValueError, match=r"bad\.jsonl at line 2"):
        list(scryfall.iter_bulk_cards(bad_line))

    bad_array = tmp_path / "bad.json"
    bad_array.write_text("[{}")
    with pytest.raises(ValueError, match="invalid JSON array"):
        list(scryfall.iter_bulk_cards(bad_array))


def test_download_bulk_data_streams_and_writes_sidecar(tmp_path, monkeypatch):
    item = {
        "type": "default_cards",
        "updated_at": "2026-08-15T21:05:41+00:00",
        "jsonl_download_uri": "https://data.scryfall.io/x.jsonl.gz",
        "size": 3,
    }
    monkeypatch.setattr(
        scryfall, "get_bulk_data_item", lambda data_type, refresh=False: item
    )
    response = mock.MagicMock()
    response.__enter__.return_value = response
    response.iter_content.return_value = [b"ab", b"c"]
    monkeypatch.setattr(scryfall.requests, "get", lambda *a, **k: response)
    dest = tmp_path / "default_cards-2026-08-15.jsonl.gz"
    assert scryfall.download_bulk_data("default_cards", dest) == item
    assert dest.read_bytes() == b"abc"
    meta = json.loads(scryfall.bulk_meta_path(dest).read_text())
    assert meta["updated_at"] == item["updated_at"]
    assert meta["download_uri"] == item["jsonl_download_uri"]
    assert scryfall.bulk_item_date(item) == "2026-08-15"
    assert scryfall.bulk_item_extension(item) == ".jsonl.gz"


def test_download_bulk_data_cleans_partial_file_on_size_failure(tmp_path, monkeypatch):
    item = {
        "type": "default_cards",
        "updated_at": "20260815T210541+00:00",
        "download_uri": "https://data.scryfall.io/x.json",
        "size": 99,
    }
    response = mock.MagicMock()
    response.__enter__.return_value = response
    response.iter_content.return_value = [b"abc"]
    monkeypatch.setattr(scryfall.requests, "get", lambda *args, **kwargs: response)
    dest = tmp_path / "default_cards-2026-08-15.json"
    with pytest.raises(OSError, match="listing size"):
        scryfall.download_bulk_data("default_cards", dest, item=item)
    assert not dest.exists()
    assert not dest.with_name(dest.name + ".part").exists()
    assert scryfall.bulk_item_date(item) == "2026-08-15"
    assert scryfall.bulk_item_extension(item) == ".json"
    with pytest.raises(ValueError, match="positive"):
        scryfall.download_bulk_data("default_cards", dest, item=item, chunk_size=0)


def test_main_reports_failures_with_nonzero_exit(world, monkeypatch, capsys):
    monkeypatch.setattr(
        bab, "resolve_model_dir", lambda tag=None, model_root=None: world["model_dir"]
    )
    vocab_file = paths.vocab_path("BAD", FMT)
    vocab_file.write_text(
        json.dumps({"set": "BAD", "format": FMT, "names": ["Never Printed"]})
    )
    code = bab.main(["--set", SET, "--set", "BAD", "--out", str(world["out"])])
    assert code == 1
    captured = capsys.readouterr()
    assert "FAILED BAD" in captured.err and "Never Printed" in captured.err
    assert SET in captured.out and "grpIds" in captured.out
    assert bab.main(["--set", SET, "--out", str(world["out"])]) == 0
    assert bab.main(["--all", "--out", str(world["out"])]) == 1

    # A dropped entry is reported whether its manifest differs or it lacks
    # fields, so the warning names both causes.
    capsys.readouterr()
    index_path = world["out"] / "index.json"
    payload = json.loads(index_path.read_text())
    payload["sets"]["OLD"] = dict(payload["sets"][SET], manifest_hash="deadbeef")
    payload["sets"]["BROKEN"] = {"picks_per_pack": 14}
    index_path.write_text(json.dumps(payload))
    assert bab.main(["--set", SET, "--out", str(world["out"])]) == 0
    err = capsys.readouterr().err
    assert "dropped incompatible or malformed index entries: ['BROKEN', 'OLD']" in err


def test_main_accepts_explicit_arena_ids_file(world, monkeypatch):
    monkeypatch.setattr(
        bab, "resolve_model_dir", lambda tag=None, model_root=None: world["model_dir"]
    )
    overlay_path = world["out"].parent / "hob-arena-ids.json"
    overlay_path.write_text(json.dumps({HOB_CARD: [900], "Locked Room": [901]}))
    assert (
        bab.main(
            [
                "--set",
                "HOB",
                "--arena-ids",
                str(overlay_path),
                "--out",
                str(world["out"]),
            ]
        )
        == 0
    )


SHEET = "SHT"
SHEET_CARD = "Sheet Guest"
SHEET_OTHER = "Sheet Other"
ELLIPSIS = "Ends Here..."
ELLIPSIS_DRAFT = "Ends Here . . ."


def _sheet_snapshot(world):
    """The fixture snapshot plus a bonus sheet for NEW and one NEW card that
    the draft data spells its own way."""
    rows = snapshot_rows() + [
        # The sheet's own printing: on Arena, outside boosters, no arena_id.
        scry(
            SHEET_CARD,
            set_="sht",
            rarity="mythic",
            booster=False,
            released_at="2026-08-01",
        ),
        # An older printing holds the only Scryfall arena_id.
        scry(
            SHEET_CARD,
            set_="oth",
            arena_id=401,
            rarity="rare",
            released_at="2020-01-01",
        ),
        # A newer printing elsewhere must supply neither features nor art.
        scry(SHEET_CARD, set_="zzz", rarity="uncommon", released_at="2027-01-01"),
        scry(
            SHEET_OTHER,
            set_="sht",
            rarity="mythic",
            booster=False,
            released_at="2026-08-01",
        ),
        # A sheet reprint of a card the set already has adds no second row.
        scry(
            "New Rare",
            set_="sht",
            rarity="mythic",
            booster=False,
            released_at="2026-08-01",
        ),
        scry(ELLIPSIS, set_="new", released_at="2026-08-01"),
    ]
    path = write_snapshot(
        bab.scryfall_dir() / "default_cards-2026-11-25.jsonl.gz", rows
    )
    cache = textemb._read_cache(paths.TEXT_EMB_CACHE)
    for name in (SHEET_CARD, SHEET_OTHER, ELLIPSIS):
        cache[names_mod.norm_17lands(name)] = np.full(
            textemb.EMBED_DIM, 0.25, dtype=np.float32
        )
    textemb._write_cache(paths.TEXT_EMB_CACHE, cache)
    return bab.Snapshot(path, "2026-11-25T22:06:35.065+00:00")


def _read_bundle(world, set_code):
    with np.load(world["out"] / set_code / "assets.npz") as z:
        names = [str(n) for n in z["names"]]
        grp = json.loads(str(z["grp_ids"]))
        rarity = dict(zip(names, z["rarity_ids"].tolist()))
        features = z["features"].copy()
    cards = json.loads((world["out"] / set_code / "cards.json").read_text())["cards"]
    return names, grp, rarity, features, cards


def test_bonus_sheet_rows_follow_the_set_and_use_the_sheet_printing(world):
    snapshot = _sheet_snapshot(world)
    entries, failures, index, _ = bab.build(
        [NEW_SET], world["out"], snapshot, world["model_dir"], bonus_sheets=["sht"]
    )
    assert failures == {}
    names, grp, rarity, with_sheet, cards = _read_bundle(world, NEW_SET)
    # The set's own rows come first and keep their order.
    own = [ELLIPSIS, "New Common", "New Paper Only", "New Promo", "New Rare"]
    assert names == own + [SHEET_CARD, SHEET_OTHER]
    assert list(cards) == names
    assert grp[SHEET_CARD] == [401] and grp[SHEET_OTHER] == []
    assert entries[NEW_SET]["_names_without_grp_ids"] == [
        ELLIPSIS,
        "New Paper Only",
        SHEET_OTHER,
    ]
    # The sheet printing is mythic. The newer one elsewhere is uncommon.
    assert rarity[SHEET_CARD] == 3 and rarity["New Rare"] == 2
    assert cards[SHEET_CARD]["rarity"] == "mythic"
    assert cards[SHEET_CARD]["scryfallId"] == "scry-sheet-guest-sht"
    assert cards["New Rare"]["scryfallId"] == "scry-new-rare-new"
    assert entries[NEW_SET]["names_source"] == "scryfall+SHT"
    assert index["sets"][NEW_SET]["cards"] == 7
    assert index["sets"][NEW_SET]["grp_ids"] == 4

    # Without the option the same snapshot gives the set's own rows, and the
    # sheet does not change one bit of them.
    entries, failures, index, _ = bab.build(
        [NEW_SET], world["out"], snapshot, world["model_dir"]
    )
    assert failures == {}
    names, _, _, without_sheet, _ = _read_bundle(world, NEW_SET)
    assert names == own
    assert entries[NEW_SET]["names_source"] == "scryfall"
    assert with_sheet[: len(own)].tobytes() == without_sheet.tobytes()


def test_draft_name_renames_one_row_and_the_overlay_may_use_either_spelling(
    world, tmp_path
):
    snapshot = _sheet_snapshot(world)
    # The two spellings do not normalize to the same key, so nothing but an
    # explicit name joins them.
    assert names_mod.norm_17lands(ELLIPSIS) != names_mod.norm_17lands(ELLIPSIS_DRAFT)
    draft_names = bab.parse_draft_names([f"{ELLIPSIS} = {ELLIPSIS_DRAFT}"])
    assert draft_names == {ELLIPSIS: ELLIPSIS_DRAFT}

    path = tmp_path / "ids.json"
    for overlay_name in (ELLIPSIS_DRAFT, ELLIPSIS):
        path.write_text(json.dumps({overlay_name: [777]}))
        entries, failures, _, _ = bab.build(
            [NEW_SET],
            world["out"],
            snapshot,
            world["model_dir"],
            arena_ids=bab.load_arena_ids(path),
            draft_names=draft_names,
        )
        assert failures == {}
        names, grp, _, renamed, cards = _read_bundle(world, NEW_SET)
        assert names[0] == ELLIPSIS_DRAFT and ELLIPSIS not in names
        assert grp[ELLIPSIS_DRAFT] == [777] and ELLIPSIS not in grp
        assert list(cards) == names
        # The card entry is still the Scryfall printing of the card.
        assert cards[ELLIPSIS_DRAFT]["scryfallId"] == "scry-ends-here...-new"
        assert entries[NEW_SET]["_names_without_grp_ids"] == ["New Paper Only"]

    # Without the draft name Arena's spelling reaches no row.
    path.write_text(json.dumps({ELLIPSIS_DRAFT: [777]}))
    entries, failures, _, _ = bab.build(
        [NEW_SET],
        world["out"],
        snapshot,
        world["model_dir"],
        arena_ids=bab.load_arena_ids(path),
    )
    assert failures == {}
    names, grp, _, plain, _ = _read_bundle(world, NEW_SET)
    assert names[0] == ELLIPSIS and grp[ELLIPSIS] == []
    # The rename changes names only.
    assert renamed.tobytes() == plain.tobytes()


def test_bonus_sheet_and_draft_name_are_refused_when_they_cannot_apply(world):
    snapshot = _sheet_snapshot(world)

    def failure(set_code, **kw):
        _, failures, _, _ = bab.build(
            [set_code], world["out"], snapshot, world["model_dir"], **kw
        )
        return failures[set_code]

    assert "curated vocab" in failure(SET, bonus_sheets=[SHEET])
    assert "has no English booster" in failure(NEW_SET, bonus_sheets=["NOPE"])
    assert "names no row" in failure(NEW_SET, draft_names={"Never Printed": "X"})
    assert "same name" in failure(NEW_SET, draft_names={ELLIPSIS: "New Common"})
    for kw in ({"bonus_sheets": [SHEET]}, {"draft_names": {ELLIPSIS: "X"}}):
        with pytest.raises(bab.BundleError, match="exactly one --set"):
            bab.build([SET, NEW_SET], world["out"], snapshot, world["model_dir"], **kw)

    assert bab.bonus_sheet_codes(["sht", "SHT", " sds "]) == ["SHT", "SDS"]
    with pytest.raises(bab.BundleError, match="invalid bonus sheet code"):
        bab.bonus_sheet_codes(["../sht"])
    with pytest.raises(bab.BundleError, match="is the set being built"):
        bab.bonus_sheet_codes(["new"], [NEW_SET])
    with pytest.raises(bab.BundleError, match="SCRYFALL NAME=DRAFT NAME"):
        bab.parse_draft_names(["no separator"])
    with pytest.raises(bab.BundleError, match="two spellings"):
        bab.parse_draft_names(["A=B", "A=C"])
    assert bab.parse_draft_names(["A=B", "A=B"]) == {"A": "B"}


def test_main_accepts_bonus_sheet_and_draft_name(world, monkeypatch, capsys):
    monkeypatch.setattr(
        bab, "resolve_model_dir", lambda tag=None, model_root=None: world["model_dir"]
    )
    snapshot = _sheet_snapshot(world)
    overlay_path = world["out"].parent / "new-arena-ids.json"
    overlay_path.write_text(json.dumps({ELLIPSIS_DRAFT: [777], SHEET_OTHER: [778]}))
    argv = [
        "--set",
        NEW_SET,
        "--bonus-sheet",
        "sht",
        "--draft-name",
        f"{ELLIPSIS}={ELLIPSIS_DRAFT}",
        "--arena-ids",
        str(overlay_path),
        "--scryfall",
        str(snapshot.path),
        "--out",
        str(world["out"]),
    ]
    assert bab.main(argv) == 0
    assert "scryfall+SHT" in capsys.readouterr().out
    names, grp, _, _, _ = _read_bundle(world, NEW_SET)
    assert names[0] == ELLIPSIS_DRAFT and names[-2:] == [SHEET_CARD, SHEET_OTHER]
    assert grp[ELLIPSIS_DRAFT] == [777] and grp[SHEET_OTHER] == [778]
    index = json.loads((world["out"] / "index.json").read_text())
    assert index["sets"][NEW_SET]["cards"] == 7
    assert index["sets"][NEW_SET]["grp_ids"] == 6

    assert bab.main(["--set", SET] + argv) == 2
    assert "exactly one --set" in capsys.readouterr().err


def test_all_set_selection_includes_hob_once(monkeypatch):
    monkeypatch.setattr(bab, "curated_sets", lambda: ["AAA", "HOB", "ZZZ"])
    assert bab.selected_sets(["hob", "AAA", "aaa"], include_all=True) == [
        "HOB",
        "AAA",
        "ZZZ",
    ]
    with pytest.raises(bab.BundleError, match="invalid set code"):
        bab.selected_sets(["../HOB"])


def test_helpers_normalize_identity_fields():
    assert bab._colors(["B", "U"]) == "UB"
    assert bab._colors(["G", "W", "U"]) == "WUG"
    assert bab._colors(None) == ""
    assert (
        bab._rarity({"type_line": "Basic Land — Forest", "rarity": "common"}) == "land"
    )
    assert bab._rarity({"type_line": "Instant", "rarity": "Mythic"}) == "mythic"
    assert bab.card_entry(
        {
            "id": "scry-equipment",
            "name": "Equipment",
            "type_line": "Artifact — Equipment",
            "rarity": "uncommon",
            "colors": [],
            "color_identity": ["G"],
            "mana_cost": "{2}",
            "cmc": 2,
        }
    ) == {
        "rarity": "uncommon",
        "colors": "",
        "colorIdentity": "G",
        "manaCost": "{2}",
        "manaValue": 2,
        "type": "Artifact — Equipment",
        "scryfallId": "scry-equipment",
        "oracleText": "",
        "faces": [],
        "hasBackFace": False,
    }
    assert (
        bab.card_entry(
            {
                "id": "scry-land",
                "name": "Land",
                "type_line": "Land — Forest",
                "rarity": "rare",
                "colors": ["G"],
                "color_identity": ["G"],
                "mana_cost": "",
                "cmc": 0,
            }
        )["colors"]
        == ""
    )
    with pytest.raises(bab.BundleError, match="no Scryfall id"):
        bab.card_entry({"name": "No Identity"})
    assert bab._mana_value(3.0) == 3
    assert bab._mana_value(2.5) == 2.5
    assert bab._mana_value(None) is None
    assert bab.snapshot_date("default_cards-2026-08-15.jsonl.gz") == "2026-08-15"
    assert bab.snapshot_date("default_cards-2026-08-15.json") == "2026-08-15"
    assert bab.snapshot_date("all_cards_20260808.json") is None


# ---------------------------------------------------------------------------
# Basic lands for a set without a curated vocab


def _basic_land_source(world, tmp_path, width):
    """A set bundle holding the five basic lands, as BRO's does."""
    src = tmp_path / "basics" / "SRC"
    src.mkdir(parents=True)
    names = ["Source Card", *bab.BASIC_LANDS]
    rng = np.random.default_rng(7)
    features = rng.normal(size=(len(names), width)).astype(np.float16)
    block = next(b for b in world["manifest"]["blocks"] if b["name"] == "rarity")
    features[:, block["start"] : block["start"] + len(block["columns"])] = 0
    features[:, block["start"]] = 1  # rarity id 0, as the shipped basics have
    grp = {"Source Card": [900]}
    grp.update({n: [910 + i, 920 + i] for i, n in enumerate(bab.BASIC_LANDS)})
    np.savez(
        src / "assets.npz",
        features=features,
        rarity_ids=np.zeros(len(names), np.uint8),
        names=np.array(names),
        grp_ids=json.dumps(grp),
        manifest_hash=world["manifest"]["content_hash"],
        picks_per_pack=14,
        set="SRC",
        text_missing="[]",
        built_at="2026-08-15T21:33:20",
    )
    cards = {n: {"rarity": "land", "type": f"Basic Land — {n}"} for n in names}
    (src / "cards.json").write_text(json.dumps({"set": "SRC", "cards": cards}))
    return src / "assets.npz", features, grp


def test_basic_lands_follow_the_rows_of_a_set_without_vocab(world, tmp_path):
    entries, failures, index, _ = _build(world, [NEW_SET])
    assert failures == {}
    own, own_grp, _, own_features, own_cards = _read_bundle(world, NEW_SET)
    assert not set(bab.BASIC_LANDS) & set(own)
    source, source_features, source_grp = _basic_land_source(
        world, tmp_path, own_features.shape[1]
    )

    entries, failures, index, _ = _build(world, [NEW_SET], basic_lands=source)
    assert failures == {}
    names, grp, rarity, features, cards = _read_bundle(world, NEW_SET)
    assert names == own + list(bab.BASIC_LANDS)
    # The set's own rows do not change, and each basic is the source's row.
    assert features[: len(own)].tobytes() == own_features.tobytes()
    assert features[len(own) :].tobytes() == source_features[1:].tobytes()
    assert {n: grp[n] for n in bab.BASIC_LANDS} == {
        n: source_grp[n] for n in bab.BASIC_LANDS
    }
    assert all(rarity[n] == 0 for n in bab.BASIC_LANDS)
    assert {n: cards[n] for n in own} == own_cards
    assert cards["Forest"] == {"rarity": "land", "type": "Basic Land — Forest"}
    assert entries[NEW_SET]["names_source"] == "scryfall+basics"
    assert index["sets"][NEW_SET]["cards"] == len(own) + 5
    assert index["sets"][NEW_SET]["grp_ids"] == (
        sum(len(g) for g in own_grp.values()) + 10
    )

    # A curated vocab keeps its own basic lands. The fixture's lists Plains
    # only, so the other four are appended and Plains keeps its own row.
    _, failures, _, _ = _build(world, [SET], basic_lands=source)
    assert failures == {}
    names, grp, _, _, _ = _read_bundle(world, SET)
    assert names.count("Plains") == 1 and grp["Plains"] == [105]
    assert names[-4:] == ["Forest", "Island", "Mountain", "Swamp"]


def test_add_basic_lands_patches_a_bundle_in_place(world, tmp_path, monkeypatch):
    monkeypatch.setattr(
        bab, "resolve_model_dir", lambda tag=None, model_root=None: world["model_dir"]
    )
    _, failures, _, _ = _build(world, [NEW_SET])
    assert failures == {}
    assets = world["out"] / NEW_SET / "assets.npz"
    with np.load(assets) as z:
        before = {k: z[k].copy() for k in z.files}
    cards_path = world["out"] / NEW_SET / "cards.json"
    cards_before = json.loads(cards_path.read_text())
    # HOB's cards.json is indented. The patch keeps that layout.
    cards_path.write_text(json.dumps(cards_before, indent=2, ensure_ascii=False) + "\n")
    source, _, _ = _basic_land_source(world, tmp_path, before["features"].shape[1])
    argv = ["--set", NEW_SET, "--add-basic-lands", "--basic-lands", str(source)]
    argv += ["--out", str(world["out"])]

    assert bab.main(argv) == 0
    with np.load(assets) as z:
        after = {k: z[k].copy() for k in z.files}
    n = len(before["names"])
    assert list(after) == list(before)
    assert after["features"][:n].tobytes() == before["features"].tobytes()
    assert after["rarity_ids"][:n].tobytes() == before["rarity_ids"].tobytes()
    assert [str(x) for x in after["names"]] == [
        *(str(x) for x in before["names"]),
        *bab.BASIC_LANDS,
    ]
    for key in ("manifest_hash", "picks_per_pack", "set", "text_missing"):
        assert after[key] == before[key]
    # The old Arena id map is a prefix of the new one: no id moved.
    assert str(after["grp_ids"]).startswith(str(before["grp_ids"])[:-1])
    cards_text = cards_path.read_text()
    cards_after = json.loads(cards_text)
    assert cards_text == json.dumps(cards_after, indent=2, ensure_ascii=False) + "\n"
    assert {k: cards_after["cards"][k] for k in cards_before["cards"]} == (
        cards_before["cards"]
    )
    assert cards_after["built_at"] == str(after["built_at"])
    index = json.loads((world["out"] / "index.json").read_text())
    assert index["sets"][NEW_SET]["cards"] == n + 5
    assert index["sets"][NEW_SET]["built_at"] == str(after["built_at"])

    # A rebuild with --basic-lands gives the same rows.
    _, failures, _, _ = _build(world, [NEW_SET], basic_lands=source)
    assert failures == {}
    with np.load(assets) as z:
        rebuilt = {k: z[k].copy() for k in z.files}
    for key in ("features", "rarity_ids", "names", "grp_ids", "picks_per_pack"):
        assert rebuilt[key].tobytes() == after[key].tobytes(), key

    # A set that has all five is left alone.
    stamp = assets.stat().st_mtime_ns
    assert bab.main(argv) == 0
    assert assets.stat().st_mtime_ns == stamp


def test_basic_land_features_and_refusals(world, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(
        bab, "resolve_model_dir", lambda tag=None, model_root=None: world["model_dir"]
    )
    _, failures, _, _ = _build(world, [NEW_SET])
    assert failures == {}
    width = _read_bundle(world, NEW_SET)[3].shape[1]
    source, source_features, _ = _basic_land_source(world, tmp_path, width)
    manifest = world["manifest"]

    # Feature rows from another file, such as a set's saved forecast features.
    other = tmp_path / "forecast" / "features.npz"
    other.parent.mkdir()
    replaced = source_features[1:] + np.float16(1)
    block = next(b for b in manifest["blocks"] if b["name"] == "rarity")
    r0, r1 = block["start"], block["start"] + len(block["columns"])
    replaced[:, r0:r1] = source_features[1:, r0:r1]
    np.savez(other, names=np.array(bab.BASIC_LANDS), features=replaced)
    with pytest.raises(bab.BundleError, match="no feature manifest hash"):
        bab.load_basic_lands(source, manifest, other)
    (other.parent / "features_manifest.json").write_text(
        json.dumps({"feature_manifest_content_hash": manifest["content_hash"]})
    )
    basics = bab.load_basic_lands(source, manifest, other)
    assert np.stack([basics[n]["features"] for n in bab.BASIC_LANDS]).tobytes() == (
        replaced.tobytes()
    )
    # A replacement row of another rarity is refused.
    wrong = replaced.copy()
    wrong[0, r0:r1] = 0
    wrong[0, r0 + 1] = 1
    np.savez(other, names=np.array(bab.BASIC_LANDS), features=wrong)
    with pytest.raises(bab.BundleError, match="Forest has another rarity"):
        bab.load_basic_lands(source, manifest, other)

    out = ["--out", str(world["out"])]
    assert bab.main(["--set", NEW_SET, "--add-basic-lands", *out]) == 2
    assert "needs --basic-lands" in capsys.readouterr().err
    assert bab.main(["--set", NEW_SET, "--basic-land-features", str(other)]) == 2
    assert "needs --basic-lands" in capsys.readouterr().err
    argv = ["--set", "NONE", "--add-basic-lands", "--basic-lands", str(source)]
    assert bab.main(argv + out) == 2
    assert "no bundle" in capsys.readouterr().err

    # Another manifest, or a source without all five basics, is refused.
    bad = dict(manifest, content_hash="0" * 64)
    with pytest.raises(bab.BundleError, match="another feature manifest"):
        bab.load_basic_lands(source, bad)
    with np.load(source) as z:
        partial = {k: z[k] for k in z.files}
    partial["names"] = np.array(["Source Card", "Forest", "Island", "X", "Y", "Z"])
    np.savez(source, **partial)
    with pytest.raises(bab.BundleError, match="no row for Mountain, Plains, Swamp"):
        bab.load_basic_lands(source, manifest)

    # A basic land's Arena id may not already belong to a set row.
    basics = {n: dict(basics[n], grp_ids=[201]) for n in bab.BASIC_LANDS}
    with pytest.raises(bab.BundleError, match="201 \\(New Common\\)"):
        bab.append_basic_lands(
            NEW_SET,
            ["New Common"],
            np.zeros((1, width), np.float16),
            np.zeros(1, np.uint8),
            {"New Common": [201]},
            {"New Common": {}},
            basics,
        )
