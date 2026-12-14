#!/usr/bin/env python
"""Build the offline per-set bundle the Electron app ships.

Single external input: a dated raw Scryfall bulk snapshot (`default_cards`,
jsonl / jsonl.gz / json) at <data root>/scryfall/default_cards-<YYYY-MM-DD>
.jsonl.gz (newest wins; --scryfall PATH overrides; --fetch downloads the
current one through mtga.scryfall's bulk-data API and names it after the
listing's `updated_at`). Scryfall's `arena_id` supplies Arena grpIds; the
frozen featurizer manifest travels with the model in the repo
(electron/resources/draftfm/model/<tag>/featurizer_manifest.json); text
embeddings come from the data-root cache (extended in-process when
sentence-transformers is importable, else a hard failure pointing at
scripts/setup_embed.sh — --allow-missing-text zero-fills instead).

Per set, under electron/resources/draftfm/sets/<SET>/:

  assets.npz   features fp16 [N, 775] through the frozen manifest, rarity_ids,
               names, grp_ids (JSON name -> [grpIds]), manifest_hash,
               picks_per_pack, set, text_missing, built_at
  cards.json   {"set", "scryfall_updated_at", "built_at",
                "cards": {name: {rarity, colors, colorIdentity, manaCost,
                                   manaValue, type, scryfallId}}}
               — one entry per NAME (grpId -> name lives in assets.npz)
  index.json   {"model_id", "model_manifest_hash", "scryfall_updated_at",
                "built_at", "sets": {SET: {picks_per_pack, manifest_hash,
                cards, grp_ids, text_missing, built_at,
                scryfall_updated_at}}}, keys sorted, merged over any existing
               index so sets can be built one at a time. Each set records the
               snapshot it was built from; the top-level stamps are the
               newest per-set ones. Building one set keeps every other entry
               built against the same model manifest and drops (and reports)
               the rest.

Universe per set: names = the curated draft vocab when it exists (training
sets; already includes bonus sheets), else the non-basic English names among
the set's Scryfall booster or Arena-game printings. grpIds per name = every
Scryfall printing with an arena_id whose oracle name matches (in-set first,
then other sets). No ratings, art, processed card store, or hand-maintained
Arena-id data ships in the repository. A complete, explicit JSON
name-to-grpIds mapping may be supplied with --arena-ids for a set whose
Scryfall ids have not landed yet.

A set with no curated vocab can name a bonus sheet with --bonus-sheet CODE.
The sheet's cards become rows after the set's own rows. Each takes its
features and its cards.json entry from the sheet's printing.
--draft-name 'SCRYFALL NAME=DRAFT NAME' writes one row under the spelling the
draft data and Arena use. The --arena-ids file may use either spelling. Both
options need exactly one --set.

A set with no curated vocab has no basic lands of its own. --basic-lands
ASSETS appends the five basic lands of another set bundle (features, rarity,
Arena ids, card entries) after the other rows, as the evaluator adds them
(scripts/eval_set_model.py --basic-assets). --basic-land-features NPZ takes
the five feature rows from another file built against the same manifest.
--add-basic-lands appends them to a set's existing bundle in place, keeping
every existing row, and reads no Scryfall snapshot.

  build_app_bundle.py --set DSK
  build_app_bundle.py --all --fetch
  build_app_bundle.py --set MSH --scryfall /tmp/default_cards-2026-08-15.jsonl.gz
  build_app_bundle.py --set TRK --bonus-sheet SDS --arena-ids ids.json \\
      --draft-name 'All Good Things...=All Good Things . . .' \\
      --basic-lands electron/resources/draftfm/sets/BRO/assets.npz
  build_app_bundle.py --set HOB --add-basic-lands \\
      --basic-lands electron/resources/draftfm/sets/BRO/assets.npz
"""

import argparse
import datetime
import json
import os
import re
import sys
from pathlib import Path

import numpy as np
import pandas as pd

from mtga import scryfall
from mtga.foundation import featurize, textemb
from mtga.lands import corpus, names as names_mod, paths

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = REPO_ROOT / "electron" / "resources" / "draftfm" / "sets"
MODEL_ROOT = REPO_ROOT / "electron" / "resources" / "draftfm" / "model"
BULK_TYPE = "default_cards"
ALL_EXTRA_SETS = ("HOB",)
BASIC_LANDS = ("Forest", "Island", "Mountain", "Plains", "Swamp")
SET_CODE_RE = re.compile(r"^[A-Z0-9]+$")
SNAPSHOT_RE = re.compile(
    r"^default_cards-(\d{4}-\d{2}-\d{2})\.(jsonl\.gz|jsonl|json\.gz|json)$"
)
COLOR_ORDER = "WUBRG"
# Printings that are never a pack card, even when Scryfall gives them an id.
SKIP_LAYOUTS = frozenset({"token", "double_faced_token", "emblem", "art_series"})
EMBED_SETUP = REPO_ROOT / "scripts" / "setup_embed.sh"
EMBED_PYTHON = REPO_ROOT / ".venv-embed" / "bin" / "python"

# Scryfall can briefly advertise Arena availability before publishing
# arena_id. Sparse gaps in normal sets are reported while otherwise useful
# assets build; the near-empty day-zero HOB case is rejected explicitly in
# universe(). Keep the generic policy switch here so its behavior stays tested.
MISSING_GRP_IDS_POLICY = "report"
# Sorted: index.json is written with sorted keys.
PUBLIC_SET_KEYS = (
    "built_at",
    "cards",
    "grp_ids",
    "manifest_hash",
    "picks_per_pack",
    "scryfall_updated_at",
    "text_missing",
)


class BundleError(RuntimeError):
    """A per-set or setup failure with a message meant for the terminal."""


# ---------------------------------------------------------------------------
# CLI


def create_parser():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--set",
        action="append",
        dest="sets",
        default=[],
        metavar="SET",
        help="set code (repeatable)",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="every set with a curated draft vocab, plus HOB (and any --set)",
    )
    parser.add_argument(
        "--scryfall",
        default=None,
        metavar="PATH",
        help="dated raw Scryfall default_cards snapshot (jsonl, jsonl.gz, "
        "json or json.gz); "
        "default: newest <data root>/scryfall/default_cards-YYYY-MM-DD.jsonl.gz",
    )
    parser.add_argument(
        "--min-date",
        default=None,
        metavar="YYYY-MM-DD",
        help="refuse a snapshot older than this date",
    )
    parser.add_argument(
        "--fetch",
        action="store_true",
        help="resolve and download the current default_cards bulk listing",
    )
    parser.add_argument(
        "--out", default=str(DEFAULT_OUT), help=f"bundle root (default: {DEFAULT_OUT})"
    )
    parser.add_argument(
        "--data-root",
        default=None,
        help="override MTGA_DATA_ROOT (must be set before mtga imports; the "
        "script re-execs itself)",
    )
    parser.add_argument(
        "--allow-missing-text",
        action="store_true",
        help="zero-fill text embeddings missing from the cache instead of "
        "failing (recorded in the npz's text_missing)",
    )
    parser.add_argument(
        "--model-tag",
        default=None,
        help="model dir under electron/resources/draftfm/model "
        "(default: newest tag with a meta.json)",
    )
    parser.add_argument(
        "--arena-ids",
        default=None,
        metavar="PATH",
        help="optional JSON object mapping card names to non-empty grpId arrays; "
        "nothing is loaded implicitly",
    )
    parser.add_argument(
        "--bonus-sheet",
        action="append",
        dest="bonus_sheets",
        default=[],
        metavar="CODE",
        help="Scryfall set code of a bonus sheet dealt in the set's packs "
        "(repeatable). Its cards become rows after the set's own rows. Needs "
        "exactly one --set, and that set must have no curated vocab",
    )
    parser.add_argument(
        "--draft-name",
        action="append",
        dest="draft_names",
        default=[],
        metavar="'SCRYFALL NAME=DRAFT NAME'",
        help="write one row under the spelling the draft data and Arena use "
        "(repeatable). Needs exactly one --set",
    )
    parser.add_argument(
        "--basic-lands",
        default=None,
        metavar="ASSETS",
        help="a set bundle's assets.npz (cards.json beside it) whose five basic "
        "lands are appended, with their Arena ids and card entries, to a set "
        "that lacks them. The evaluator adds the same rows "
        "(eval_set_model.py --basic-assets)",
    )
    parser.add_argument(
        "--basic-land-features",
        default=None,
        metavar="NPZ",
        help="take the five basic-land feature rows from this file (names and "
        "features, same feature manifest) instead of --basic-lands",
    )
    parser.add_argument(
        "--add-basic-lands",
        action="store_true",
        help="append the basic lands of --basic-lands to each --set's existing "
        "bundle instead of rebuilding it. Existing rows are kept as they are, "
        "and no Scryfall snapshot is read",
    )
    return parser


def bonus_sheet_codes(raw, set_codes=()):
    """Normalize and dedupe --bonus-sheet codes."""
    result = []
    for value in raw or ():
        code = str(value).strip().upper()
        if not SET_CODE_RE.fullmatch(code):
            raise BundleError(
                f"invalid bonus sheet code {value!r}; expected only ASCII "
                "letters and digits"
            )
        if code in set_codes:
            raise BundleError(f"bonus sheet {code} is the set being built")
        if code not in result:
            result.append(code)
    return result


def parse_draft_names(texts):
    """['SCRYFALL NAME=DRAFT NAME', ...] -> {Scryfall name: draft name}."""
    result = {}
    for text in texts or ():
        scryfall_name, _, draft_name = (part.strip() for part in text.partition("="))
        if not (scryfall_name and draft_name):
            raise BundleError(
                f"--draft-name wants 'SCRYFALL NAME=DRAFT NAME', got {text!r}"
            )
        if scryfall_name in result and result[scryfall_name] != draft_name:
            raise BundleError(f"--draft-name gives {scryfall_name!r} two spellings")
        result[scryfall_name] = draft_name
    return result


def require_one_set(set_codes, bonus_sheets, draft_names):
    """A bonus sheet and a draft spelling describe one set, so refuse more."""
    if (bonus_sheets or draft_names) and len(set_codes) != 1:
        raise BundleError(
            "--bonus-sheet and --draft-name describe one set; pass exactly one "
            f"--set (got {len(set_codes)})"
        )


def load_arena_ids(path):
    """Load a strictly validated explicit ``name -> [grpIds]`` overlay."""
    path = Path(path)
    if not path.is_file():
        raise BundleError(f"--arena-ids {path} does not exist or is not a file")

    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise BundleError(f"--arena-ids {path} repeats JSON key {key!r}")
            result[key] = value
        return result

    try:
        payload = json.loads(path.read_text(), object_pairs_hook=unique_object)
    except (json.JSONDecodeError, OSError) as err:
        raise BundleError(f"could not read --arena-ids {path}: {err}") from err
    if not isinstance(payload, dict) or not payload:
        raise BundleError(
            f"--arena-ids {path} must be a non-empty JSON object mapping "
            "names to grpId arrays"
        )

    result = {}
    owner = {}
    for name, raw_ids in payload.items():
        if not isinstance(name, str) or not name or name != name.strip():
            raise BundleError(
                f"--arena-ids {path} has an empty or whitespace-padded card name"
            )
        if not isinstance(raw_ids, list) or not raw_ids:
            raise BundleError(
                f"--arena-ids {path}: {name!r} must map to a non-empty array"
            )
        ids = []
        for value in raw_ids:
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise BundleError(
                    f"--arena-ids {path}: {name!r} has invalid grpId {value!r}; "
                    "grpIds must be positive JSON integers"
                )
            if value in ids:
                raise BundleError(f"--arena-ids {path}: {name!r} repeats grpId {value}")
            if value in owner:
                raise BundleError(
                    f"--arena-ids {path}: grpId {value} is assigned to both "
                    f"{owner[value]!r} and {name!r}"
                )
            ids.append(value)
            owner[value] = name
        result[name] = ids
    return result


# ---------------------------------------------------------------------------
# Scryfall snapshot on disk / fetch


def scryfall_dir():
    return paths.DATA_ROOT / "scryfall"


def snapshot_date(path):
    """'YYYY-MM-DD' from the snapshot file name (None when unnamed)."""
    match = SNAPSHOT_RE.match(Path(path).name)
    return match.group(1) if match else None


def _date(value, label):
    """Validate and normalize a CLI/file ISO date."""
    try:
        return datetime.date.fromisoformat(str(value)).isoformat()
    except ValueError as err:
        raise BundleError(f"{label} must be YYYY-MM-DD, got {value!r}") from err


def validate_snapshot_path(path):
    """Require the dated default_cards filename that freezes provenance."""
    path = Path(path)
    if not path.is_file():
        raise BundleError(f"Scryfall snapshot {path} does not exist or is not a file")
    date = snapshot_date(path)
    if date is None:
        raise BundleError(
            f"Scryfall snapshot {path} is not a dated raw default_cards file; "
            "expected default_cards-YYYY-MM-DD.jsonl.gz (also accepts "
            ".jsonl, .json, or .json.gz)"
        )
    _date(date, f"snapshot filename {path.name}")
    return date


def snapshot_updated_at(path):
    """Precise `updated_at` from the download sidecar, else the file date."""
    path = Path(path)
    file_date = validate_snapshot_path(path)
    meta = scryfall.bulk_meta_path(path)
    if meta.exists():
        try:
            payload = json.loads(meta.read_text())
            if payload.get("type") not in (None, BULK_TYPE):
                raise BundleError(
                    f"{meta} describes {payload.get('type')!r}, not {BULK_TYPE!r}"
                )
            stamp = payload.get("updated_at")
            if stamp:
                try:
                    updated_date = scryfall.bulk_item_date(
                        {"type": BULK_TYPE, "updated_at": stamp}
                    )
                except ValueError as err:
                    raise BundleError(f"invalid updated_at in {meta}: {err}") from err
                if updated_date != file_date:
                    raise BundleError(
                        f"{meta} updated_at date {updated_date} does not match "
                        f"snapshot filename date {file_date}"
                    )
                return str(stamp)
        except (json.JSONDecodeError, AttributeError, OSError) as err:
            raise BundleError(
                f"could not read Scryfall metadata {meta}: {err}"
            ) from err
    return file_date


def list_snapshots(directory=None):
    """[(date, path)] newest first for every dated snapshot in the dir."""
    directory = scryfall_dir() if directory is None else Path(directory)
    if not directory.is_dir():
        return []
    found = []
    for child in directory.iterdir():
        date = snapshot_date(child.name)
        if date and child.is_file():
            found.append((date, child))
    # Date is authoritative. The filename tiebreak makes selection stable when
    # a user keeps both legacy JSON and current JSONL for the same day.
    return sorted(found, key=lambda item: (item[0], item[1].name), reverse=True)


def _wanted_message(min_date):
    want = scryfall_dir() / "default_cards-YYYY-MM-DD.jsonl.gz"
    newer = f" dated {min_date} or newer" if min_date else ""
    return (
        f"no usable Scryfall snapshot{newer}. Wanted: {want} (Scryfall bulk-data "
        f"type `{BULK_TYPE}`, listed at {scryfall.BULK_DATA_URL}; jsonl.gz, "
        f"jsonl or json). Re-run with --fetch to download the current one, or "
        f"pass --scryfall PATH."
    )


def ensure_snapshot(explicit=None, min_date=None, fetch=False):
    """Resolve the snapshot to build from: (path, updated_at)."""
    min_date = _date(min_date, "--min-date") if min_date else None
    if explicit:
        path = Path(explicit)
        date = validate_snapshot_path(path)
        if min_date and date < min_date:
            raise BundleError(
                f"--scryfall {path} is dated {date}, older than --min-date {min_date}"
            )
        return path, snapshot_updated_at(path)

    if fetch:
        item = scryfall.get_bulk_data_item(BULK_TYPE, refresh=True)
        date = scryfall.bulk_item_date(item)
        if min_date and date < min_date:
            raise BundleError(
                f"Scryfall's current `{BULK_TYPE}` bulk file is dated {date}, older "
                f"than --min-date {min_date}; try again later"
            )
        extension = scryfall.bulk_item_extension(item)
        dest = scryfall_dir() / f"default_cards-{date}{extension}"
        meta_path = scryfall.bulk_meta_path(dest)
        current = False
        if dest.is_file() and meta_path.is_file():
            try:
                meta = json.loads(meta_path.read_text())
                expected_size = item.get("size")
                size_matches = expected_size is None or dest.stat().st_size == int(
                    expected_size
                )
                current = (
                    meta.get("type") == BULK_TYPE
                    and meta.get("updated_at") == item.get("updated_at")
                    and size_matches
                )
            except (json.JSONDecodeError, OSError, TypeError, ValueError):
                current = False
        if not current:
            scryfall.download_bulk_data(BULK_TYPE, dest, item=item)
        return dest, str(item["updated_at"])

    for date, path in list_snapshots():
        if not min_date or date >= min_date:
            return path, snapshot_updated_at(path)
        break  # newest is too old; nothing older can help
    raise BundleError(_wanted_message(min_date))


# ---------------------------------------------------------------------------
# The loaded snapshot


def _join(values):
    return ",".join(values or [])


def _norm(name):
    return names_mod.norm(name or "")


def _front(name):
    return (name or "").split(" // ")[0]


def _back(name):
    parts = (name or "").split(" // ")
    return parts[1] if len(parts) > 1 else None


def _released_key(row):
    """Newest first, unknown last (mirrors featurize._released_sort_key)."""
    date = row.get("released_at") or ""
    return "".join(chr(255 - ord(c)) for c in date) if date else "￿"


class Snapshot:
    """A raw default_cards snapshot indexed for name -> printings lookups."""

    def __init__(self, path, updated_at=None):
        self.path = Path(path)
        file_date = validate_snapshot_path(self.path)
        self.updated_at = updated_at or snapshot_updated_at(path)
        try:
            updated_date = scryfall.bulk_item_date(
                {"type": BULK_TYPE, "updated_at": self.updated_at}
            )
        except ValueError as err:
            raise BundleError(
                f"invalid snapshot updated_at {self.updated_at!r}"
            ) from err
        if updated_date != file_date:
            raise BundleError(
                f"snapshot updated_at date {updated_date} does not match "
                f"filename date {file_date}"
            )
        self.rows = []
        self.by_full, self.by_front, self.by_back = {}, {}, {}
        self.by_set = {}
        for record_number, card in enumerate(
            scryfall.iter_bulk_cards(self.path), start=1
        ):
            if not isinstance(card, dict):
                raise BundleError(
                    f"{self.path}: Scryfall record {record_number} is not an object"
                )
            if not card.get("name") or not card.get("set"):
                raise BundleError(
                    f"{self.path}: Scryfall record {record_number} lacks name or set"
                )
            if card.get("layout") in SKIP_LAYOUTS:
                continue
            i = len(self.rows)
            self.rows.append(card)
            name = card.get("name") or ""
            full = _norm(name)
            self.by_full.setdefault(full, []).append(i)
            front = _norm(_front(name))
            if front != full:
                self.by_front.setdefault(front, []).append(i)
            back = _back(name)
            if back is not None:
                self.by_back.setdefault(_norm(back), []).append(i)
            self.by_set.setdefault((card.get("set") or "").upper(), []).append(i)
        self._frames = None

    # -- name matching --------------------------------------------------

    def matches(self, name):
        """(row indices, match kind) for a 17Lands/Scryfall name: full name
        first, then front face, then back face (featurize.resolve_names)."""
        key = names_mod.norm_17lands(name)
        for kind, index in (
            ("full", self.by_full),
            ("front", self.by_front),
            ("back", self.by_back),
        ):
            hits = index.get(key)
            if hits:
                return hits, kind
        return [], None

    def arena_ids(self, name, set_code, bonus_sheets=()):
        """Every arena_id whose oracle name matches: in-set printings first,
        then the set's bonus sheets, then other sets newest-first."""
        hits, _ = self.matches(name)
        rank = _set_rank(set_code, bonus_sheets)
        ranked = sorted(
            (self.rows[i] for i in hits if self.rows[i].get("arena_id")),
            key=lambda r: (rank(r), _released_key(r), str(r.get("id"))),
        )
        ids = []
        for row in ranked:
            grp = int(row["arena_id"])
            if grp not in ids:
                ids.append(grp)
        return ids

    def display_row(self, name, set_code, bonus_sheets=()):
        """The printing cards.json describes: in-set, else the set's bonus
        sheet, else newest paper, else newest digital."""
        hits, _ = self.matches(name)
        rank = _set_rank(set_code, bonus_sheets)
        english = [self.rows[i] for i in hits if self.rows[i].get("lang") == "en"]
        candidates = english or [self.rows[i] for i in hits]
        if not candidates:
            return None
        return min(
            candidates,
            key=lambda r: (
                rank(r),
                1 if r.get("digital") else 0,
                _released_key(r),
                str(r.get("id")),
            ),
        )

    def set_universe(self, set_code):
        """Scryfall's draft universe: non-basic English booster/Arena cards.

        `arena_id` can lag the `games: ["arena"]` flag, notably for preview
        season sets, so id availability must not define the name universe.
        """
        rows = [
            self.rows[i]
            for i in self.by_set.get(set_code.upper(), [])
            if self.rows[i].get("lang") == "en"
            and (
                self.rows[i].get("booster")
                or "arena" in (self.rows[i].get("games") or [])
                or self.rows[i].get("arena_id")
            )
            and not _is_basic_land(self.rows[i])
        ]
        rows.sort(key=lambda r: (_collector_key(r.get("collector_number")), r["name"]))
        names = []
        for row in rows:
            if row["name"] not in names:
                names.append(row["name"])
        return names

    # -- featurizer frames ------------------------------------------------

    def frames(self):
        """(cards, faces) DataFrames in the processed-parquet schema the
        frozen featurizer joins against (English rows only, as the training
        parquet was)."""
        if self._frames is None:
            cards, faces = [], []
            for card in self.rows:
                if card.get("lang") != "en":
                    continue
                cards.append(
                    {
                        "id": card.get("id"),
                        "name": card.get("name"),
                        "set": card.get("set"),
                        "rarity": card.get("rarity"),
                        "type_line": card.get("type_line"),
                        "mana_cost": card.get("mana_cost"),
                        "cmc": card.get("cmc"),
                        "colors": _join(card.get("colors")),
                        "color_identity": _join(card.get("color_identity")),
                        "oracle_text": card.get("oracle_text"),
                        "power": card.get("power"),
                        "toughness": card.get("toughness"),
                        "loyalty": card.get("loyalty"),
                        "keywords": _join(card.get("keywords")),
                        "layout": card.get("layout"),
                        "digital": bool(card.get("digital")),
                        "released_at": card.get("released_at"),
                    }
                )
                for index, face in enumerate(card.get("card_faces") or []):
                    faces.append(
                        {
                            "card_id": card.get("id"),
                            "face_index": index,
                            "name": face.get("name"),
                            "mana_cost": face.get("mana_cost"),
                            "type_line": face.get("type_line"),
                            "oracle_text": face.get("oracle_text"),
                            "colors": _join(face.get("colors")),
                            "power": face.get("power"),
                            "toughness": face.get("toughness"),
                            "loyalty": face.get("loyalty"),
                        }
                    )
            self._frames = (pd.DataFrame(cards), pd.DataFrame(faces))
        return self._frames

    def frames_for(self, names):
        """The (cards, faces) rows that can match any of `names`, so the
        featurizer never scans the whole snapshot per set."""
        cards, faces = self.frames()
        ids = set()
        for name in names:
            hits, _ = self.matches(name)
            ids.update(self.rows[i].get("id") for i in hits)
        sub = cards[cards["id"].isin(ids)]
        sub_faces = faces[faces["card_id"].isin(ids)] if len(faces) else faces
        return sub, sub_faces


def _set_rank(set_code, bonus_sheets=()):
    """Row -> 0 in-set, 1 on one of the set's bonus sheets (corpus registry
    plus any passed in), 2 anywhere else."""
    code = set_code.upper()
    bonus = {str(b).upper() for b in bonus_sheets}
    if code in corpus.CORPUS:
        bonus |= {b.upper() for b in corpus.CORPUS[code].bonus_sheets}

    def rank(row):
        row_set = (row.get("set") or "").upper()
        return 0 if row_set == code else 1 if row_set in bonus else 2

    return rank


def _collector_key(value):
    text = str(value or "")
    match = re.match(r"(\d+)", text)
    return (int(match.group(1)) if match else 10**9, text)


def _is_basic_land(row):
    front_type = (row.get("type_line") or "").split(" // ")[0]
    return front_type.startswith("Basic Land") or front_type.startswith(
        "Basic Snow Land"
    )


# ---------------------------------------------------------------------------
# Model dir + frozen manifest


def resolve_model_dir(tag=None, model_root=None):
    root = MODEL_ROOT if model_root is None else Path(model_root)
    if tag:
        model_dir = root / tag
        if not (model_dir / "meta.json").exists():
            raise BundleError(f"model dir {model_dir} has no meta.json")
        return model_dir
    tags = (
        sorted(p.name for p in root.iterdir() if (p / "meta.json").exists())
        if root.is_dir()
        else []
    )
    if not tags:
        raise BundleError(f"no model export with a meta.json under {root}")
    return root / tags[-1]


def load_model(model_dir):
    """(meta, manifest) with the manifest verified against meta.manifest_hash."""
    model_dir = Path(model_dir)
    meta = json.loads((model_dir / "meta.json").read_text())
    manifest_path = model_dir / "featurizer_manifest.json"
    if not manifest_path.exists():
        raise BundleError(
            f"{manifest_path} is missing: copy the frozen featurizer manifest "
            f"the model was trained with next to its meta.json"
        )
    manifest = featurize.load_manifest(manifest_path)
    recorded = manifest.get("content_hash")
    if featurize.content_hash(manifest) != recorded:
        raise BundleError(f"{manifest_path}: content_hash does not match its content")
    expected = meta.get("manifest_hash")
    if not expected:
        raise BundleError(f"{model_dir / 'meta.json'} has no manifest_hash")
    if expected != recorded:
        raise BundleError(
            f"{manifest_path} hash {recorded[:12]} != model meta manifest_hash "
            f"{str(expected)[:12]}"
        )
    return meta, manifest


# ---------------------------------------------------------------------------
# Universe: curated vocab / Scryfall


def curated_sets():
    codes = set()
    draft_dir = paths.CURATED_DIR / "draft"
    if draft_dir.is_dir():
        for vocab_file in draft_dir.glob("*.vocab.json"):
            codes.add(vocab_file.name.split(".")[0])
    return sorted(codes)


def vocab_names(set_code):
    """Ordered union of the set's curated vocab sidecars ([] when none)."""
    names = []
    draft_dir = paths.CURATED_DIR / "draft"
    for vocab_file in sorted(draft_dir.glob(f"{set_code}.*.vocab.json")):
        for name in json.loads(vocab_file.read_text())["names"]:
            if name not in names:
                names.append(name)
    return names


def vocab_membership():
    """{norm_17lands(name): [set codes]} over every curated vocab — the
    printing preference the training features were built with."""
    member = {}
    for code in curated_sets():
        try:
            set_names = vocab_names(code)
        except (BundleError, json.JSONDecodeError, OSError, KeyError, TypeError):
            # The requested set will report its own malformed vocab from
            # universe(); an unrelated bad sidecar must not stop other sets.
            continue
        for name in set_names:
            member.setdefault(names_mod.norm_17lands(name), []).append(code)
    return member


def _missing_grp_ids_message(set_code, missing):
    return (
        f"{set_code}: {len(missing)} name(s) have no Scryfall arena_id: "
        f"{json.dumps(missing, ensure_ascii=False)}"
    )


def _handle_missing_grp_ids(set_code, missing):
    """Apply the single, explicit policy for names Scryfall cannot identify."""
    if not missing or MISSING_GRP_IDS_POLICY == "report":
        return
    message = _missing_grp_ids_message(set_code, missing)
    if MISSING_GRP_IDS_POLICY == "fail":
        raise BundleError(message)
    raise BundleError(
        f"invalid MISSING_GRP_IDS_POLICY {MISSING_GRP_IDS_POLICY!r}; "
        f"expected 'report' or 'fail'. {message}"
    )


def apply_arena_ids(set_code, grp_lists, arena_ids, draft_names=None):
    """Merge an explicit overlay, resolving face aliases to full model rows.

    Returns the overlay keys used by this set. An alias must resolve to exactly
    one universe row; this prevents a grpId from silently targeting the wrong
    row when a face name is ambiguous. A row's draft spelling (`draft_names`)
    is one more alias, so the overlay may use Arena's own title.
    """
    aliases = {}
    grp_owner = {}
    draft_names = draft_names or {}
    for model_name in grp_lists:
        keys = {names_mod.norm_17lands(model_name)}
        front = _front(model_name)
        back = _back(model_name)
        keys.add(names_mod.norm_17lands(front))
        if back:
            keys.add(names_mod.norm_17lands(back))
        if model_name in draft_names:
            keys.add(names_mod.norm_17lands(draft_names[model_name]))
        for key in keys:
            aliases.setdefault(key, []).append(model_name)
        for grp_id in grp_lists[model_name]:
            previous = grp_owner.get(grp_id)
            if previous is not None and previous != model_name:
                raise BundleError(
                    f"{set_code}: Scryfall grpId {grp_id} resolves to both "
                    f"{previous!r} and {model_name!r}"
                )
            grp_owner[grp_id] = model_name

    used = set()
    for overlay_name, overlay_ids in arena_ids.items():
        key = names_mod.norm_17lands(overlay_name)
        targets = aliases.get(key, [])
        if not targets:
            continue
        if len(targets) != 1:
            raise BundleError(
                f"{set_code}: --arena-ids name {overlay_name!r} is ambiguous; "
                f"it matches model rows {json.dumps(targets, ensure_ascii=False)}"
            )
        target = targets[0]
        used.add(overlay_name)
        for grp_id in overlay_ids:
            previous = grp_owner.get(grp_id)
            if previous is not None and previous != target:
                raise BundleError(
                    f"{set_code}: --arena-ids grpId {grp_id} targets {target!r} "
                    f"but Scryfall already maps it to {previous!r}"
                )
            if grp_id not in grp_lists[target]:
                grp_lists[target].append(grp_id)
            grp_owner[grp_id] = target
    return used


def universe(set_code, snapshot, arena_ids=None, bonus_sheets=(), draft_names=None):
    """Ordered {name: [grpIds]} plus internal reporting metadata.

    Names are Scryfall's here. `draft_names` only lets the --arena-ids overlay
    reach a row by its draft spelling. build_set writes the draft spelling.
    """
    names = vocab_names(set_code)
    source = "vocab"
    if names and bonus_sheets:
        raise BundleError(
            f"{set_code} has a curated vocab, which already lists its "
            "bonus-sheet cards; drop --bonus-sheet"
        )
    if not names:
        source = "scryfall"
        names = snapshot.set_universe(set_code)
    if not names:
        raise BundleError(
            f"no card universe for {set_code}: no curated vocab, no Scryfall "
            "English booster or Arena-game printings"
        )
    sheet_of = {}
    for sheet in bonus_sheets:
        sheet_names = snapshot.set_universe(sheet)
        if not sheet_names:
            raise BundleError(
                f"{set_code}: bonus sheet {sheet} has no English booster or "
                "Arena-game printings in the Scryfall snapshot"
            )
        for name in sheet_names:
            if name not in names:
                names.append(name)
                sheet_of[name] = sheet
        source += f"+{sheet}"

    unmatched = [name for name in names if not snapshot.matches(name)[0]]
    if unmatched:
        raise BundleError(
            f"{set_code}: {len(unmatched)} universe name(s) do not resolve in "
            f"the raw Scryfall snapshot: {json.dumps(unmatched, ensure_ascii=False)}"
        )
    unknown = [name for name in (draft_names or {}) if name not in names]
    if unknown:
        raise BundleError(
            f"{set_code}: --draft-name names no row of the set: "
            f"{json.dumps(unknown, ensure_ascii=False)}"
        )

    grp_lists = {}
    for name in names:
        grp_lists[name] = snapshot.arena_ids(name, set_code, bonus_sheets)
    overlay_used = set()
    if arena_ids is not None:
        overlay_used = apply_arena_ids(set_code, grp_lists, arena_ids, draft_names)
    missing = [name for name, ids in grp_lists.items() if not ids]
    if set_code == "HOB" and missing:
        if arena_ids is None:
            raise BundleError(
                "Scryfall has no arena_id for HOB yet; re-run after Scryfall "
                "updates, or pass --arena-ids PATH with a complete JSON "
                f"name-to-grpIds mapping. Missing: "
                f"{json.dumps(missing, ensure_ascii=False)}"
            )
        unused = [name for name in arena_ids if name not in overlay_used]
        detail = (
            f" Unresolved overlay names: {json.dumps(unused, ensure_ascii=False)}"
            if unused
            else ""
        )
        raise BundleError(
            f"HOB: --arena-ids does not cover {len(missing)} model row(s): "
            f"{json.dumps(missing, ensure_ascii=False)}.{detail}"
        )
    _handle_missing_grp_ids(set_code, missing)
    return grp_lists, {
        "source": source,
        "names_without_grp_ids": missing,
        "arena_ids_used": overlay_used,
        "sheet_of": sheet_of,
    }


# ---------------------------------------------------------------------------
# Features + text


def feature_table(
    set_code,
    names,
    snapshot,
    manifest,
    allow_missing_text=False,
    run_hint="",
    membership=None,
    sheet_of=None,
):
    """(features fp16 [N, 775], rarity_ids u8 [N], text_missing names)."""
    membership = vocab_membership() if membership is None else membership
    sheet_of = sheet_of or {}
    prefer = {}
    for name in names:
        # Training built one feature row per name preferring any set whose
        # vocab carried it; the same preference here keeps served features
        # identical to the trained ones. Brand-new names prefer their set. A
        # bonus-sheet name prefers its sheet's printing.
        prefer[name] = membership.get(names_mod.norm_17lands(name)) or [
            sheet_of.get(name, set_code)
        ]
    cards, faces = snapshot.frames_for(names)
    struct, _ = featurize.featurize(
        names, manifest, cards, faces, prefer_sets_by_name=prefer
    )

    norms = [names_mod.norm_17lands(n) for n in names]
    cache = textemb._read_cache(paths.TEXT_EMB_CACHE)
    missing = [n for n, key in zip(names, norms) if key not in cache]
    text_missing = []
    if missing:
        inputs = featurize.embed_inputs(
            missing, cards, faces, prefer_sets_by_name=prefer
        )
        texts = {
            name: textemb.normalize_oracle(
                spec["name"],
                spec["type_line"],
                spec["oracle_front"],
                spec["oracle_back"],
            )
            for name, spec in inputs.items()
        }
        try:
            text = textemb.embed_names(names, paths.TEXT_EMB_CACHE, texts_by_name=texts)
        except RuntimeError as err:
            if not allow_missing_text:
                listing = "\n  ".join(missing[:20]) + (
                    "\n  ..." if len(missing) > 20 else ""
                )
                raise BundleError(
                    f"{set_code}: {len(missing)} name(s) have no cached text "
                    f"embedding and sentence-transformers is not importable in "
                    f"this interpreter. Either:\n"
                    f"  bash {EMBED_SETUP}\n"
                    f"  {EMBED_PYTHON} {Path(__file__).resolve()} {run_hint}\n"
                    f"(embeds them and extends {paths.TEXT_EMB_CACHE}), or pass "
                    f"--allow-missing-text to zero-fill. Missing:\n  {listing}"
                ) from err
            text = np.zeros((len(names), textemb.EMBED_DIM), dtype=np.float32)
            for i, key in enumerate(norms):
                if key in cache:
                    text[i] = cache[key]
                else:
                    text_missing.append(names[i])
    else:
        text = np.stack([cache[key] for key in norms]).astype(np.float32)

    rarity_block = next(b for b in manifest["blocks"] if b["name"] == "rarity")
    r0, width = rarity_block["start"], len(rarity_block["columns"])
    rarity_ids = struct[:, r0 : r0 + width].argmax(axis=1).astype(np.uint8)
    features = np.concatenate([struct, text], axis=1).astype(np.float16)
    return features, rarity_ids, text_missing


def picks_per_pack_for(set_code):
    if set_code in corpus.CORPUS:
        return corpus.CORPUS[set_code].picks_per_pack
    draft_dir = paths.CURATED_DIR / "draft"
    for meta in sorted(draft_dir.glob(f"{set_code}.*.parquet.meta.json")):
        try:
            recorded = json.loads(meta.read_text()).get("picks_per_pack")
        except (json.JSONDecodeError, OSError):
            recorded = None
        if recorded:
            return int(recorded)
    return 14


# ---------------------------------------------------------------------------
# cards.json


def _colors(letters):
    have = {c for c in (letters or []) if c in COLOR_ORDER}
    return "".join(c for c in COLOR_ORDER if c in have)


def _mana_value(value):
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return int(number) if number == int(number) else number


def _rarity(row):
    if _is_basic_land(row):
        return "land"  # the app sorts basics after commons, as Arena does
    return (row.get("rarity") or "").lower()


def _front_is_land(row):
    front_type = (row.get("type_line") or "").split(" // ")[0]
    card_types = front_type.split("—", 1)[0].split()
    return "Land" in card_types


def card_entry(row):
    faces = row.get("card_faces") or []
    mana_cost = row.get("mana_cost")
    if not mana_cost and faces:
        mana_cost = faces[0].get("mana_cost") or ""
    scryfall_id = row.get("id")
    if not isinstance(scryfall_id, str) or not scryfall_id:
        raise BundleError(f"card {row.get('name')!r} has no Scryfall id")
    return {
        "rarity": _rarity(row),
        # Arena's color sort uses the printed colors, not commander color
        # identity. Lands are deliberately colorless in this field.
        "colors": "" if _front_is_land(row) else _colors(row.get("colors")),
        "colorIdentity": _colors(row.get("color_identity")),
        "manaCost": mana_cost or "",
        "manaValue": _mana_value(row.get("cmc")),
        "type": row.get("type_line") or "",
        "scryfallId": scryfall_id,
        "oracleText": row.get("oracle_text") or "",
        "hasBackFace": bool(len(faces) > 1 and faces[1].get("image_uris")),
        "faces": [
            {
                "name": face.get("name") or "",
                "type": face.get("type_line") or "",
                "manaCost": face.get("mana_cost") or "",
                "oracleText": face.get("oracle_text") or "",
            }
            for face in faces
        ],
    }


def build_cards(set_code, names, snapshot, bonus_sheets=()):
    cards = {}
    for name in names:
        row = snapshot.display_row(name, set_code, bonus_sheets)
        if row is None:
            raise BundleError(f"{set_code}: no Scryfall identity for {name!r}")
        cards[name] = card_entry(row)
    return cards


# ---------------------------------------------------------------------------
# Basic lands


def _features_manifest_hash(path, arrays):
    """The feature manifest hash a features file records, else None."""
    if "manifest_hash" in arrays:
        return str(arrays["manifest_hash"])
    sidecar = Path(path).with_name("features_manifest.json")
    if sidecar.exists():
        return json.loads(sidecar.read_text()).get("feature_manifest_content_hash")
    return None


def load_basic_lands(path, manifest, features_path=None):
    """The five basic-land rows of a set bundle, ready to append to another set.

    `path` is a set bundle's assets.npz built against `manifest`, with its
    cards.json beside it. It gives each basic land its features, rarity id,
    Arena ids and card entry. The evaluator adds basic lands from the same
    kind of file (scripts/eval_set_model.py --basic-assets, BRO by default).
    `features_path` optionally replaces the five feature rows with those of
    another file built against the same manifest, such as a set's saved
    forecast features. Returns {name: {"features", "rarity_id", "grp_ids",
    "card"}} in BASIC_LANDS order.
    """
    expected = manifest["content_hash"]
    path = Path(path)
    with np.load(path, allow_pickle=False) as z:
        bundle = {k: z[k] for k in z.files}
    if any(k not in bundle for k in ("manifest_hash", "rarity_ids", "grp_ids")):
        raise BundleError(f"{path} is not a set bundle with rarity_ids and grp_ids")
    if str(bundle["manifest_hash"]) != expected:
        raise BundleError(f"{path} was built against another feature manifest")
    names = [str(n) for n in bundle["names"]]
    missing = [n for n in BASIC_LANDS if n not in names]
    if missing:
        raise BundleError(f"{path} has no row for {', '.join(missing)}")
    grp = json.loads(str(bundle["grp_ids"]))
    cards = json.loads((path.parent / "cards.json").read_text())["cards"]
    features = {n: bundle["features"][names.index(n)] for n in BASIC_LANDS}
    rarity = {n: int(bundle["rarity_ids"][names.index(n)]) for n in BASIC_LANDS}
    if features_path is not None:
        with np.load(features_path, allow_pickle=False) as z:
            other = {k: z[k] for k in z.files}
        if _features_manifest_hash(features_path, other) != expected:
            raise BundleError(
                f"{features_path} records no feature manifest hash or another one"
            )
        if other["features"].shape[1] != bundle["features"].shape[1]:
            raise BundleError(f"{features_path} has another feature width")
        other_names = [str(n) for n in other["names"]]
        missing = [n for n in BASIC_LANDS if n not in other_names]
        if missing:
            raise BundleError(f"{features_path} has no row for {', '.join(missing)}")
        block = next(b for b in manifest["blocks"] if b["name"] == "rarity")
        r0, width = block["start"], len(block["columns"])
        for n in BASIC_LANDS:
            row = other["features"][other_names.index(n)].astype(np.float16)
            if int(row[r0 : r0 + width].argmax()) != rarity[n]:
                raise BundleError(f"{features_path}: {n} has another rarity")
            features[n] = row
    return {
        n: {
            "features": features[n].astype(np.float16),
            "rarity_id": rarity[n],
            "grp_ids": [int(g) for g in grp.get(n, [])],
            "card": cards[n],
        }
        for n in BASIC_LANDS
    }


def append_basic_lands(set_code, names, features, rarity_ids, grp_lists, cards, basics):
    """Append the basic lands a set lacks, after every other row.

    Existing rows are not changed. Returns (names, features, rarity_ids,
    grp_lists, cards, added).
    """
    added = [n for n in BASIC_LANDS if n not in names]
    if not added:
        return names, features, rarity_ids, grp_lists, cards, []
    owner = {g: name for name, ids in grp_lists.items() for g in ids}
    clashes = sorted(
        {f"{g} ({owner[g]})" for n in added for g in basics[n]["grp_ids"] if g in owner}
    )
    if clashes:
        raise BundleError(
            f"{set_code}: basic-land Arena ids already belong to other rows: "
            f"{', '.join(clashes)}"
        )
    grp_lists = dict(grp_lists)
    cards = dict(cards)
    for n in added:
        grp_lists[n] = list(basics[n]["grp_ids"])
        cards[n] = basics[n]["card"]
    return (
        list(names) + added,
        np.concatenate(
            [features, np.stack([basics[n]["features"] for n in added])]
        ).astype(np.float16),
        np.concatenate(
            [rarity_ids, np.array([basics[n]["rarity_id"] for n in added], np.uint8)]
        ).astype(np.uint8),
        grp_lists,
        cards,
        added,
    )


def add_basic_lands(set_code, out_dir, basics, meta, manifest):
    """Append the basic lands to an already built set, in place.

    Every existing row, Arena id and card entry stays as it is. The set's
    built_at becomes the time of this change. Returns the names added (none
    when the set already has all five, and then nothing is written).
    """
    set_dir = Path(out_dir) / set_code
    assets_path = set_dir / "assets.npz"
    if not assets_path.exists():
        raise BundleError(f"{set_code}: no bundle at {assets_path} to add basics to")
    with np.load(assets_path, allow_pickle=False) as z:
        arrays = {k: z[k] for k in z.files}
    if str(arrays["manifest_hash"]) != manifest["content_hash"]:
        raise BundleError(f"{set_code}: bundle was built against another manifest")
    names = [str(n) for n in arrays["names"]]
    cards_text = (set_dir / "cards.json").read_text(encoding="utf-8")
    cards_file = json.loads(cards_text)
    names, features, rarity_ids, grp_lists, cards, added = append_basic_lands(
        set_code,
        names,
        arrays["features"],
        arrays["rarity_ids"],
        json.loads(str(arrays["grp_ids"])),
        cards_file["cards"],
        basics,
    )
    if not added:
        return []
    built_at = _now()
    arrays.update(
        features=features,
        rarity_ids=rarity_ids,
        names=np.array(names),
        grp_ids=np.array(json.dumps(grp_lists)),
        built_at=np.array(built_at),
    )
    tmp = set_dir / "assets.npz.tmp.npz"
    np.savez(tmp, **arrays)
    os.replace(tmp, assets_path)
    payload = dict(cards_file, built_at=built_at, cards=cards)
    if cards_text.startswith("{\n"):
        # Keep an indented file indented (HOB's), so its diff shows the change.
        tmp = set_dir / "cards.json.tmp"
        tmp.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        os.replace(tmp, set_dir / "cards.json")
    else:
        _write_json(set_dir / "cards.json", payload)
    index = json.loads((Path(out_dir) / "index.json").read_text())
    entry = dict(
        index["sets"][set_code],
        cards=len(names),
        grp_ids=sum(len(g) for g in grp_lists.values()),
        built_at=built_at,
    )
    update_index(out_dir, {set_code: entry}, meta, manifest, requested=[set_code])
    return added


# ---------------------------------------------------------------------------
# Orchestration


def _write_json(path, payload, sort_keys=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(
            payload,
            fh,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=sort_keys,
        )
    os.replace(tmp, path)


def _now():
    return datetime.datetime.now().isoformat(timespec="seconds")


def apply_draft_names(set_code, names, grp_lists, cards, draft_names):
    """Rename rows to the spelling the draft data uses. Row order is kept."""
    if not draft_names:
        return names, grp_lists, cards
    renamed = [draft_names.get(name, name) for name in names]
    repeats = sorted({name for name in renamed if renamed.count(name) > 1})
    if repeats:
        raise BundleError(
            f"{set_code}: --draft-name would give two rows the same name: "
            f"{json.dumps(repeats, ensure_ascii=False)}"
        )
    return (
        renamed,
        {draft_names.get(name, name): ids for name, ids in grp_lists.items()},
        {draft_names.get(name, name): entry for name, entry in cards.items()},
    )


def build_set(
    set_code,
    out_dir,
    snapshot,
    manifest,
    allow_missing_text=False,
    run_hint="",
    membership=None,
    arena_ids=None,
    bonus_sheets=(),
    draft_names=None,
    basics=None,
):
    """Write <out>/<SET>/{assets.npz,cards.json}; returns the index entry.

    `basics` (from load_basic_lands) appends the basic lands the set lacks
    after its other rows. A curated vocab already lists them.
    """
    grp_lists, prov = universe(
        set_code,
        snapshot,
        arena_ids=arena_ids,
        bonus_sheets=bonus_sheets,
        draft_names=draft_names,
    )
    names = list(grp_lists)
    missing_grp_ids = prov["names_without_grp_ids"]
    try:
        cards = build_cards(set_code, names, snapshot, bonus_sheets)
        features, rarity_ids, text_missing = feature_table(
            set_code,
            names,
            snapshot,
            manifest,
            allow_missing_text,
            run_hint,
            membership,
            prov["sheet_of"],
        )
    except Exception as err:
        if missing_grp_ids:
            raise BundleError(
                f"{err}\n{_missing_grp_ids_message(set_code, missing_grp_ids)}"
            ) from err
        raise
    # Features and card entries are looked up under Scryfall's names. Only the
    # written row names take the draft spelling.
    names, grp_lists, cards = apply_draft_names(
        set_code, names, grp_lists, cards, draft_names
    )
    missing_grp_ids = [(draft_names or {}).get(n, n) for n in missing_grp_ids]
    names_source = prov["source"]
    if basics:
        names, features, rarity_ids, grp_lists, cards, added = append_basic_lands(
            set_code, names, features, rarity_ids, grp_lists, cards, basics
        )
        if added:
            names_source += "+basics"
    built_at = _now()
    set_dir = Path(out_dir) / set_code
    set_dir.mkdir(parents=True, exist_ok=True)

    tmp = set_dir / "assets.npz.tmp.npz"
    np.savez(
        tmp,
        features=features,
        rarity_ids=rarity_ids,
        names=np.array(names),
        grp_ids=json.dumps(grp_lists),
        manifest_hash=manifest["content_hash"],
        picks_per_pack=picks_per_pack_for(set_code),
        set=set_code,
        text_missing=json.dumps(text_missing),
        built_at=built_at,
    )
    os.replace(tmp, set_dir / "assets.npz")

    _write_json(
        set_dir / "cards.json",
        {
            "set": set_code,
            "scryfall_updated_at": snapshot.updated_at,
            "built_at": built_at,
            "cards": cards,
        },
    )
    stale = set_dir / "ratings.json"
    if stale.exists():
        stale.unlink()

    return {
        "picks_per_pack": picks_per_pack_for(set_code),
        "manifest_hash": manifest["content_hash"],
        "cards": len(names),
        "grp_ids": sum(len(g) for g in grp_lists.values()),
        "text_missing": len(text_missing),
        "built_at": built_at,
        "scryfall_updated_at": snapshot.updated_at,
        "names_source": names_source,
        "_names_without_grp_ids": missing_grp_ids,
    }


def selected_sets(explicit, include_all=False):
    """Normalize/dedupe CLI set codes; --all always includes HOB."""
    result = []
    for raw in explicit:
        code = str(raw).strip().upper()
        if code and not SET_CODE_RE.fullmatch(code):
            raise BundleError(
                f"invalid set code {raw!r}; expected only ASCII letters and digits"
            )
        if code and code not in result:
            result.append(code)
    if include_all:
        for code in curated_sets() + list(ALL_EXTRA_SETS):
            if code not in result:
                result.append(code)
    return result


def invalidate_set_output(out_dir, set_code):
    """Remove known generated files so a failed rebuild cannot be discovered."""
    set_dir = Path(out_dir) / set_code
    errors = []
    for filename in ("assets.npz", "cards.json", "ratings.json"):
        path = set_dir / filename
        try:
            path.unlink(missing_ok=True)
        except OSError as err:
            errors.append(f"{path}: {err}")
    try:
        set_dir.rmdir()
    except (FileNotFoundError, OSError):
        pass
    return errors


def _stamp_key(stamp):
    """Chronological sort key for an ISO date or datetime (unparseable first)."""
    text = str(stamp)
    try:
        when = datetime.datetime.fromisoformat(text)
    except ValueError:
        return (0, 0.0, text)
    if when.tzinfo is None:
        when = when.replace(tzinfo=datetime.timezone.utc)
    return (1, when.timestamp(), text)


def _newest(stamps):
    stamps = [stamp for stamp in stamps if stamp]
    return max(stamps, key=_stamp_key) if stamps else None


def _cards_stamp(out_dir, set_code):
    """`scryfall_updated_at` recorded in <out>/<SET>/cards.json, else None."""
    if not SET_CODE_RE.fullmatch(str(set_code)):
        return None
    try:
        payload = json.loads((Path(out_dir) / set_code / "cards.json").read_text())
    except (OSError, ValueError):
        return None
    stamp = payload.get("scryfall_updated_at") if isinstance(payload, dict) else None
    return stamp if isinstance(stamp, str) and stamp else None


def update_index(out_dir, entries, meta, manifest, requested=()):
    """Merge freshly built entries over <out>/index.json and rewrite it.

    Each set entry records the Scryfall snapshot it was built from, so sets
    built from different snapshots coexist. Existing entries are kept as they
    are unless they were built against another model manifest (or are
    malformed): those are dropped and returned as stale. An entry written
    before per-set stamps existed takes the stamp in its own cards.json, else
    the index's previous top-level stamp. The top-level stamps are the newest
    per-set ones, so the same entries always produce the same file.
    """
    index_path = Path(out_dir) / "index.json"
    payload = {}
    if index_path.exists():
        try:
            payload = json.loads(index_path.read_text())
        except (json.JSONDecodeError, AttributeError):
            payload = {}
    payload = payload if isinstance(payload, dict) else {}
    manifest_hash = manifest["content_hash"]
    previous_stamp = payload.get("scryfall_updated_at")

    def public_entry(entry):
        if not isinstance(entry, dict) or any(
            key not in entry for key in PUBLIC_SET_KEYS
        ):
            return None
        return {key: entry[key] for key in PUBLIC_SET_KEYS}

    raw_existing = payload.get("sets", {})
    raw_existing = raw_existing if isinstance(raw_existing, dict) else {}
    compatible_index = payload.get("model_manifest_hash") == manifest_hash
    existing, stale = {}, []
    for code, entry in raw_existing.items():
        # Requested sets are deliberately replaced or omitted after a failed
        # rebuild; they are not unrelated stale-manifest entries.
        if code in requested:
            continue
        if isinstance(entry, dict) and not entry.get("scryfall_updated_at"):
            stamp = _cards_stamp(out_dir, code) or previous_stamp
            if stamp:
                entry = dict(entry, scryfall_updated_at=stamp)
        clean = public_entry(entry)
        if (
            not compatible_index
            or clean is None
            or clean["manifest_hash"] != manifest_hash
        ):
            stale.append(code)
            continue
        existing[code] = clean

    public = {}
    for code, entry in entries.items():
        clean = public_entry(entry)
        if clean is None:  # an internal programming error, never user data
            raise BundleError(f"{code}: builder produced an incomplete index entry")
        public[code] = clean
    existing.update(public)
    sets = {code: existing[code] for code in sorted(existing)}
    index = {
        "built_at": _newest(entry["built_at"] for entry in sets.values()),
        "model_id": meta.get("model_id"),
        "model_manifest_hash": manifest_hash,
        "scryfall_updated_at": _newest(
            entry["scryfall_updated_at"] for entry in sets.values()
        ),
        "sets": sets,
    }
    _write_json(index_path, index, sort_keys=True)
    return index, sorted(stale)


def drop_failed_index_entries(out_dir, failed_sets):
    """Remove failed requested sets from an existing index.

    The remaining entries are left as they are and no clock is read. The two
    top-level stamps are recomputed as the newest per-set ones, as
    update_index writes them, so a removed set's snapshot no longer labels the
    index. An index holding an entry without its own stamps keeps its
    top-level ones: update_index reads them as that entry's fallback. An index
    in which no failed set appears is not rewritten.
    """
    index_path = Path(out_dir) / "index.json"
    if not index_path.is_file():
        return []
    try:
        payload = json.loads(index_path.read_text())
    except (json.JSONDecodeError, OSError):
        return []
    if not isinstance(payload, dict) or not isinstance(payload.get("sets"), dict):
        return []
    removed = [code for code in failed_sets if code in payload["sets"]]
    if removed:
        for code in removed:
            del payload["sets"][code]
        remaining = list(payload["sets"].values())
        if all(
            isinstance(entry, dict)
            and entry.get("built_at")
            and entry.get("scryfall_updated_at")
            for entry in remaining
        ):
            payload["built_at"] = _newest(entry["built_at"] for entry in remaining)
            payload["scryfall_updated_at"] = _newest(
                entry["scryfall_updated_at"] for entry in remaining
            )
        _write_json(index_path, payload, sort_keys=True)
    return removed


def build(
    set_codes,
    out_dir,
    snapshot,
    model_dir,
    allow_missing_text=False,
    run_hint="",
    arena_ids=None,
    bonus_sheets=(),
    draft_names=None,
    basic_lands=None,
    basic_land_features=None,
):
    """Build every set (continuing past per-set failures).

    Returns (entries, failures, index, stale): entries/failures keyed by set,
    failures holding the message; the index reflects the sets that built.
    """
    set_codes = selected_sets(set_codes)
    bonus_sheets = bonus_sheet_codes(bonus_sheets, set_codes)
    require_one_set(set_codes, bonus_sheets, draft_names)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    meta, manifest = load_model(model_dir)
    basics = (
        load_basic_lands(basic_lands, manifest, basic_land_features)
        if basic_lands
        else None
    )
    membership = vocab_membership()
    entries, failures = {}, {}
    for set_code in set_codes:
        # ratings.json is forbidden in the new bundle even when rebuilding
        # this particular set later fails for an unrelated reason.
        (out_dir / set_code / "ratings.json").unlink(missing_ok=True)
        try:
            entries[set_code] = build_set(
                set_code,
                out_dir,
                snapshot,
                manifest,
                allow_missing_text,
                run_hint,
                membership,
                arena_ids,
                bonus_sheets,
                draft_names,
                basics,
            )
        except Exception as err:
            cleanup_errors = invalidate_set_output(out_dir, set_code)
            cleanup = (
                f" Failed to remove stale bundle output: {cleanup_errors}"
                if cleanup_errors
                else ""
            )
            failures[set_code] = f"{err}{cleanup}"
    if entries:
        index, stale = update_index(
            out_dir, entries, meta, manifest, requested=set_codes
        )
    else:
        drop_failed_index_entries(out_dir, failures)
        # Do not make a pre-existing index look freshly built when every
        # requested set failed. This value exists only for terminal reporting.
        index = {
            "model_id": meta.get("model_id"),
            "model_manifest_hash": manifest["content_hash"],
            "scryfall_updated_at": snapshot.updated_at,
            "built_at": _now(),
            "sets": {},
        }
        stale = []
    return entries, failures, index, stale


def _report(out_dir, entries, failures, index, stale, snapshot, model_dir):
    out_dir = Path(out_dir)
    print(f"bundle root: {out_dir}")
    print(
        f"model: {index.get('model_id')} ({Path(model_dir).name}), manifest "
        f"{str(index['model_manifest_hash'])[:12]}"
    )
    print(f"scryfall: {snapshot.path} (updated_at {snapshot.updated_at})")
    header = f"{'set':<5} {'names':>6} {'grpIds':>7} {'text_missing':>12} {'KB':>6}  names-from"
    print(header)
    for set_code in sorted(entries):
        entry = entries[set_code]
        size = sum(f.stat().st_size for f in (out_dir / set_code).iterdir()) / 1024
        print(
            f"{set_code:<5} {entry['cards']:>6} {entry['grp_ids']:>7} "
            f"{entry['text_missing']:>12} "
            f"{size:>6.0f}  {entry['names_source']}"
        )
        if entry["_names_without_grp_ids"]:
            missing = entry["_names_without_grp_ids"]
            print(
                f"      {len(missing)} name(s) with no Scryfall arena_id: "
                f"{json.dumps(missing, ensure_ascii=False)}"
            )
    for set_code in sorted(failures):
        print(f"FAILED {set_code}: {failures[set_code]}", file=sys.stderr)
    if stale:
        print(
            f"WARNING: dropped incompatible or malformed index entries: {stale} "
            f"(built against another model manifest, or missing fields; "
            f"rebuild them)",
            file=sys.stderr,
        )


def add_basic_lands_main(set_codes, args):
    """--add-basic-lands: patch each set's bundle in place."""
    if not args.basic_lands:
        raise BundleError("--add-basic-lands needs --basic-lands")
    if args.all or args.scryfall or args.fetch or args.arena_ids:
        raise BundleError(
            "--add-basic-lands changes built bundles only: drop --all, "
            "--scryfall, --fetch and --arena-ids"
        )
    if args.bonus_sheets or args.draft_names:
        raise BundleError("--add-basic-lands takes no --bonus-sheet or --draft-name")
    meta, manifest = load_model(resolve_model_dir(args.model_tag))
    basics = load_basic_lands(args.basic_lands, manifest, args.basic_land_features)
    for set_code in set_codes:
        added = add_basic_lands(set_code, args.out, basics, meta, manifest)
        print(
            f"{set_code}: added {', '.join(added)}"
            if added
            else f"{set_code}: has all five basic lands"
        )
    return 0


def main(argv=None):
    args = create_parser().parse_args(argv)
    if args.data_root and Path(args.data_root).resolve() != paths.DATA_ROOT.resolve():
        # paths freezes DATA_ROOT at import; re-exec with the env var set.
        env = dict(os.environ, MTGA_DATA_ROOT=args.data_root)
        cmd = [sys.executable, str(Path(__file__).resolve())] + list(
            sys.argv[1:] if argv is None else argv
        )
        os.execve(sys.executable, cmd, env)

    try:
        set_codes = selected_sets(args.sets, args.all)
        if not set_codes:
            print(
                "nothing to do: pass --set SET (repeatable) and/or --all",
                file=sys.stderr,
            )
            return 2
        if args.basic_land_features and not args.basic_lands:
            raise BundleError("--basic-land-features needs --basic-lands")
        if args.add_basic_lands:
            return add_basic_lands_main(set_codes, args)
        arena_ids = load_arena_ids(args.arena_ids) if args.arena_ids else None
        bonus_sheets = bonus_sheet_codes(args.bonus_sheets, set_codes)
        draft_names = parse_draft_names(args.draft_names)
        require_one_set(set_codes, bonus_sheets, draft_names)
        run_hint = " ".join(sys.argv[1:] if argv is None else argv)
        model_dir = resolve_model_dir(args.model_tag)
        snap_path, updated_at = ensure_snapshot(
            args.scryfall, args.min_date, args.fetch
        )
        print(f"loading Scryfall snapshot {snap_path} ...", flush=True)
        snapshot = Snapshot(snap_path, updated_at)
        entries, failures, index, stale = build(
            set_codes,
            args.out,
            snapshot,
            model_dir,
            args.allow_missing_text,
            run_hint,
            arena_ids,
            bonus_sheets,
            draft_names,
            args.basic_lands,
            args.basic_land_features,
        )
    except Exception as err:
        print(f"FAILED: {err}", file=sys.stderr)
        return 2
    _report(args.out, entries, failures, index, stale, snapshot, model_dir)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
