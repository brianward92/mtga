#!/usr/bin/env python
"""Look up what the repo knows about a set, and what to run next for it.

  PYTHONPATH=. .venv/bin/python scripts/sets.py list [--out-of-sample]
  PYTHONPATH=. .venv/bin/python scripts/sets.py show CODE
  PYTHONPATH=. .venv/bin/python scripts/sets.py find TEXT

Read-only: nothing is written and, without --online, nothing is fetched.
PYTHONPATH is optional: the script puts the repository root on sys.path.

Facts come from the overlay bundle index (electron/resources/draftfm/sets),
the shipped model's meta.json (its training list), mtga/lands/corpus.py,
docs/results/, data/external/creator_grades/ and the data root (17Lands
files, the processed Scryfall sets table, the newest raw default_cards
snapshot). When the data root or the sets table is missing the tool falls
back to the repo-only facts and says so in one line.

The shipped model is the last tag (sorted by name) under
electron/resources/draftfm/model/ that holds scorer.onnx: the rule of
electron/main/data/bundle.ts and scripts/eval_set_model.py.

The newest snapshot, when there is one, is read once per run (about half a
second). It adds sets the processed table lacks, and its most common printing
date replaces the table's release date where the two disagree.

Set codes are compared case-insensitively. The local Scryfall table uses the
same codes as Arena/17Lands for every set the repo knows; --online also reads
Scryfall's `arena_code`, so a set whose Arena code differs is still found.

--online makes one request to https://api.scryfall.com/sets (generic
User-Agent, no contact details) to learn sets newer than the local table.
"""

import argparse
import csv
import dataclasses
import datetime
import difflib
import gzip
import io
import json
import re
import shlex
import sys
import urllib.request
import zlib
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:  # `mtga` imports without PYTHONPATH=.
    sys.path.insert(0, str(REPO_ROOT))

ONLINE_URL = "https://api.scryfall.com/sets"
ONLINE_USER_AGENT = "mtga-sets-lookup/1.0"
ONLINE_TIMEOUT = 20

PYTHON = "PYTHONPATH=. .venv/bin/python"
EMBED_PYTHON = "PYTHONPATH=. .venv-embed/bin/python"
DEFAULT_FORMAT = "PremierDraft"
FIND_LIMIT = 25
RUNBOOK = "docs/set_update_runbook.md"
RELEASE_DOC = "electron/docs/RELEASE.md"
# Scryfall set types that are sold as draft boosters. Anything else gets a
# caveat instead of numbered steps unless the repo already has draft data.
DRAFTABLE_TYPES = ("core", "expansion", "masters", "draft_innovation")

RAW_RE = re.compile(r"^([a-z]+)_data_public\.([A-Za-z0-9]+)\.([A-Za-z0-9]+)\.csv\.gz$")
CURATED_RE = re.compile(r"^([A-Za-z0-9]+)\.([A-Za-z0-9]+)\.parquet$")
RESULT_RE = re.compile(r"^([a-z0-9]+)_(.+)_(\d{8})$")
# Same naming rule as scripts/build_app_bundle.py (not imported: it pulls in
# numpy and the featurizer, and this tool must start fast).
SNAPSHOT_RE = re.compile(
    r"^default_cards-(\d{4}-\d{2}-\d{2})\.(jsonl\.gz|jsonl|json\.gz|json)$"
)
_SET_FIELD_RE = re.compile(rb'"set":\s*"([^"]+)"')
_RELEASED_RE = re.compile(rb'"released_at":\s*"([^"\\]*)"')
_SNAPSHOT_FIELDS = {
    "name": re.compile(rb'"set_name":\s*("(?:[^"\\]|\\.)*")'),
    "set_type": re.compile(rb'"set_type":\s*("(?:[^"\\]|\\.)*")'),
}


# ---------------------------------------------------------------------------
# Where the facts live


@dataclass(frozen=True)
class Sources:
    """Every path and registry the tool reads; tests build one over tmp dirs."""

    repo_root: Path
    overlay_dir: Path
    model_root: Path
    results_dir: Path
    creator_dir: Path
    data_root: Path
    sets_parquet: Path
    raw_dir: Path
    curated_draft_dir: Path
    set_assets_dir: Path
    card_ratings_dir: Path
    scryfall_dir: Path
    eval_dir: Path
    extra_raw_dirs: tuple = ()
    corpus: dict = field(default_factory=dict)  # code -> corpus.SetSpec
    eval_only: frozenset = frozenset()
    excluded: dict = field(default_factory=dict)  # code -> reason
    tracked: tuple = ()
    formats: tuple = (DEFAULT_FORMAT, "TradDraft")


def sources_for(repo_root, data_root, **registry):
    """Sources for the standard repo and data-root layout."""
    repo_root, data_root = Path(repo_root), Path(data_root)
    lands = data_root / "17lands"
    extra = registry.pop("extra_raw_dirs", None)
    if extra is None:
        # Draft dumps saved with a sealed forecast live under the repo's
        # git-ignored data/<name>/inputs/ rather than the data root.
        extra = tuple(sorted((repo_root / "data").glob("*/inputs")))
    return Sources(
        repo_root=repo_root,
        overlay_dir=repo_root / "electron" / "resources" / "draftfm" / "sets",
        model_root=repo_root / "electron" / "resources" / "draftfm" / "model",
        results_dir=repo_root / "docs" / "results",
        creator_dir=repo_root / "data" / "external" / "creator_grades",
        data_root=data_root,
        sets_parquet=data_root / "processed" / "sets.parquet",
        raw_dir=lands / "raw",
        curated_draft_dir=lands / "curated" / "draft",
        set_assets_dir=data_root / "foundation" / "set_assets",
        card_ratings_dir=lands / "card_ratings",
        scryfall_dir=data_root / "scryfall",
        eval_dir=data_root / "eval",
        extra_raw_dirs=tuple(Path(p) for p in extra),
        **registry,
    )


def default_sources():
    """The real repo, data root and registries."""
    from mtga.lands import config, corpus, paths

    base = sources_for(
        REPO_ROOT,
        paths.DATA_ROOT,
        corpus=dict(corpus.CORPUS),
        eval_only=frozenset(corpus.EVAL_ONLY),
        excluded=dict(corpus.EXCLUDED),
        tracked=tuple(config.TRACKED_SETS),
        formats=tuple(config.FORMATS),
    )
    # paths.py stays the authority for the data-root layout.
    return dataclasses.replace(
        base,
        sets_parquet=paths.SCRYFALL_SETS_PARQUET,
        raw_dir=paths.RAW_DIR,
        curated_draft_dir=paths.CURATED_DIR / "draft",
        set_assets_dir=paths.set_assets_path("X").parent,
        card_ratings_dir=paths.CARD_RATINGS_DIR,
    )


def raw_draft_path(sources, code, fmt):
    """Same file name as mtga.lands.paths.raw_dataset_path('draft', ...)."""
    return sources.raw_dir / f"draft_data_public.{code}.{fmt}.csv.gz"


# ---------------------------------------------------------------------------
# Small readers


def read_json(path):
    """Parsed JSON, or None when the file is missing or unreadable."""
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


def _mtime_date(path):
    return datetime.date.fromtimestamp(path.stat().st_mtime).isoformat()


def file_fact(path, label):
    """Size, date and download-sidecar facts for one existing file."""
    path = Path(path)
    sidecar = read_json(f"{path}.meta.json")
    return {
        "label": label,
        "path": str(path),
        "bytes": path.stat().st_size,
        "date": _mtime_date(path),
        "sidecar": sidecar is not None,
        "sidecar_sha256": bool(isinstance(sidecar, dict) and sidecar.get("sha256")),
    }


def human_size(count):
    value = float(count)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{int(value)} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024


_INDEX_TEXT_FIELDS = ("built_at", "manifest_hash", "scryfall_updated_at")


def load_overlay_index(overlay_dir):
    """(index, note): index.json reduced to the shapes this tool reads.

    A missing or unparseable file is an empty index. A file with the wrong
    types (sets not an object, an entry not an object, a non-text date or
    hash) keeps its well-formed parts; the note names what was ignored.
    """
    path = Path(overlay_dir) / "index.json"
    payload = read_json(path)
    if payload is None:
        return {}, None
    if not isinstance(payload, dict):
        return {}, f"{path} is not a JSON object: ignored"
    problems = []
    index = dict(payload)
    if not isinstance(index.get("model_id", ""), str):
        problems.append("model_id is not text")
        index["model_id"] = None
    sets = index.get("sets", {})
    if not isinstance(sets, dict):
        problems.append(f"sets is a {type(sets).__name__}, not an object")
        sets = {}
    clean, dropped, fields = {}, [], []
    for code, entry in sets.items():
        if not isinstance(entry, dict):
            dropped.append(code)
            continue
        entry = dict(entry)
        for key in _INDEX_TEXT_FIELDS:
            if not isinstance(entry.get(key, ""), str):
                fields.append(f"{code}.{key}")
                entry[key] = None
        clean[code] = entry
    if dropped:
        problems.append(f"entries that are not objects: {', '.join(sorted(dropped))}")
    if fields:
        problems.append(f"fields that are not text: {', '.join(sorted(fields))}")
    index["sets"] = clean
    note = f"{path} is malformed ({'; '.join(problems)}): those parts are ignored"
    return index, note if problems else None


def model_label(tag):
    """v20260809_final_d256 -> DraftFM-final-d256, as eval_set_model.py names it."""
    return "DraftFM-" + re.sub(r"^v\d+_", "", tag).replace("_", "-")


def load_model(model_root):
    """(model, note): the shipped model's tag, hash and training list.

    The shipped model is the last tag, sorted by name, that holds
    scorer.onnx: the rule of electron/main/data/bundle.ts and of
    scripts/eval_set_model.py default_model(). The training list is its
    meta.json's config.sets: [[set code, format], ...]. model is None, and
    the note says why, when no tag qualifies or its meta.json is unreadable.
    """
    root = Path(model_root)
    tags = []
    if root.is_dir():
        tags = sorted(p.name for p in root.iterdir() if (p / "scorer.onnx").is_file())
    if not tags:
        return None, (
            f"no exported model (a tag folder with scorer.onnx) under {root}: "
            "the training list is unknown"
        )
    tag = tags[-1]
    meta = read_json(root / tag / "meta.json")
    if not isinstance(meta, dict):
        return None, (
            f"{root / tag / 'meta.json'} is missing or unreadable: the "
            "training list is unknown"
        )
    trained = {}
    config = meta.get("config")
    listed = config.get("sets") if isinstance(config, dict) else None
    for item in listed if isinstance(listed, list) else []:
        if isinstance(item, str):
            item = item.split(".")
        if not isinstance(item, (list, tuple)) or not item:
            continue
        formats = trained.setdefault(str(item[0]).upper(), [])
        if len(item) > 1 and str(item[1]) not in formats:
            formats.append(str(item[1]))
    model = {
        "tag": tag,
        "label": model_label(tag),
        "path": str(root / tag),
        "manifest_hash": meta.get("manifest_hash"),
        "checkpoint_sha256": _text(meta.get("checkpoint_sha256")),
        "exported_at": meta.get("exported_at"),
        "trained": trained,
    }
    return model, None


def _clean(value):
    """None for missing/NaN table cells, else the value as a string."""
    if value is None or value != value:
        return None
    return str(value)


def load_sets_table(path):
    """{CODE: {name, released, set_type, digital}} from the processed table.

    Returns (table, note); the table is empty and the note says why when the
    parquet is missing or unreadable.
    """
    path = Path(path)
    if not path.is_file():
        return {}, f"{path} not found: set names and release dates are unavailable"
    try:
        import pandas as pd

        frame = pd.read_parquet(path)
        table = {}
        for row in frame.to_dict("records"):
            code = _clean(row.get("set"))
            if not code:
                continue
            table[code.upper()] = {
                "name": _clean(row.get("set_name")),
                "released": _clean(row.get("released_at")),
                "set_type": _clean(row.get("set_type")),
                "digital": bool(row["digital"]) if "digital" in row else None,
                "source": "sets.parquet",
            }
        return table, None
    except Exception as err:  # noqa: BLE001 - any reader failure degrades
        return {}, f"could not read {path} ({type(err).__name__}: {err})"


def newest_snapshot(scryfall_dir):
    """Path of the newest dated raw default_cards snapshot, or None."""
    directory = Path(scryfall_dir)
    if not directory.is_dir():
        return None
    found = [
        (SNAPSHOT_RE.match(child.name).group(1), child.name, child)
        for child in directory.iterdir()
        if SNAPSHOT_RE.match(child.name) and child.is_file()
    ]
    return max(found)[2] if found else None


def _open_snapshot(path):
    path = Path(path)
    if path.name.endswith(".gz"):
        # the wrapper keeps line iteration out of GzipFile's Python readline
        return io.BufferedReader(gzip.open(path, "rb"), 1 << 20)
    return open(path, "rb")


def scan_snapshot(path, count_codes=()):
    """{CODE: {...}} for every set in a raw default_cards snapshot, one pass.

    Each row has name, set_type, printings and released: the most common
    released_at among the set's printings (the earliest on a tie), which is
    the set's own date even when a few cards were added later. For the codes
    in count_codes the row also counts booster, arena_id and digital
    printings; those lines are parsed as JSON.

    Scryfall writes one card object per line in both the jsonl and the json
    array form, so the other lines are only searched for the set fields.
    """
    wanted = {str(code).lower().encode() for code in count_codes}
    source = Path(path).name
    # raw bytes all the way through the loop: it runs once per card
    dates, first, counted = {}, {}, {}
    with _open_snapshot(path) as handle:
        for line in handle:
            match = _SET_FIELD_RE.search(line)
            if not match:
                continue
            raw = match.group(1)
            found = _RELEASED_RE.search(line)
            key = (raw, found.group(1) if found else None)
            if key in dates:
                dates[key] += 1
            else:
                dates[key] = 1
                first.setdefault(raw, line)
            if raw in wanted:
                counts = counted.setdefault(raw, [0, 0, 0])
                try:
                    card = json.loads(line.strip().rstrip(b","))
                except ValueError:
                    continue
                counts[0] += bool(card.get("booster"))
                counts[1] += card.get("arena_id") is not None
                counts[2] += bool(card.get("digital"))
    table = {}
    for raw, line in first.items():
        row = {"source": source, "digital": None, "printings": 0, "released": None}
        for key, pattern in _SNAPSHOT_FIELDS.items():
            found = pattern.search(line)
            try:
                row[key] = json.loads(found.group(1)) if found else None
            except ValueError:
                row[key] = None
        if raw in counted:
            booster, arena_id, digital = counted[raw]
            row.update(booster=booster, arena_id=arena_id, digital_printings=digital)
        table[raw.decode("utf-8", "replace").upper()] = row
    best = {}
    for (raw, date), count in dates.items():
        row = table[raw.decode("utf-8", "replace").upper()]
        row["printings"] += count
        if date is not None and (-count, date) < best.get(raw, (1, b"")):
            best[raw] = (-count, date)
            row["released"] = date.decode("utf-8", "replace")
    return table


def fetch_online_sets(url=ONLINE_URL, timeout=ONLINE_TIMEOUT, opener=None):
    """{CODE: {...}} from Scryfall's set list: one small JSON request."""
    request = urllib.request.Request(
        url, headers={"User-Agent": ONLINE_USER_AGENT, "Accept": "application/json"}
    )
    with (opener or urllib.request.urlopen)(request, timeout=timeout) as response:
        payload = json.load(response)
    table = {}
    for row in payload.get("data") or []:
        code = _clean(row.get("code"))
        if not code:
            continue
        arena = _clean(row.get("arena_code"))
        table[code.upper()] = {
            "name": _clean(row.get("name")),
            "released": _clean(row.get("released_at")),
            "set_type": _clean(row.get("set_type")),
            "digital": row.get("digital"),
            "arena_code": arena.upper() if arena else None,
            "source": "api.scryfall.com",
        }
    return table


def scan_draft_files(sources):
    """Local 17Lands files per set code.

    {CODE: [fact]} where a fact is file_fact() plus kind ('raw'/'curated'),
    data_type, format and standard (False for a raw dump kept outside the
    data root's raw dir).
    """
    found = {}

    def add(code, path, label, **extra):
        fact = file_fact(path, label)
        fact.update(extra)
        found.setdefault(code.upper(), []).append(fact)

    raw_dirs = [(sources.raw_dir, True)]
    raw_dirs += [(Path(p), False) for p in sources.extra_raw_dirs]
    for directory, standard in raw_dirs:
        if not directory.is_dir():
            continue
        for child in sorted(directory.iterdir()):
            match = RAW_RE.match(child.name)
            if match and child.is_file():
                data_type, code, fmt = match.groups()
                add(
                    code,
                    child,
                    f"raw {data_type} {fmt}"
                    + ("" if standard else " (outside the raw dir)"),
                    kind="raw",
                    data_type=data_type,
                    format=fmt,
                    standard=standard,
                )
    if sources.curated_draft_dir.is_dir():
        for child in sorted(sources.curated_draft_dir.iterdir()):
            match = CURATED_RE.match(child.name)
            if match and child.is_file():
                code, fmt = match.groups()
                add(
                    code,
                    child,
                    f"curated draft {fmt}",
                    kind="curated",
                    data_type="draft",
                    format=fmt,
                    standard=True,
                )
    return found


def read_top1(result_dir):
    """All-players, all-picks top-1 from a result folder's metrics.csv."""
    path = Path(result_dir) / "metrics.csv"
    try:
        with open(path, newline="") as handle:
            rows = list(csv.DictReader(handle))
    except (OSError, ValueError, csv.Error):
        return None
    wanted = [r for r in rows if r.get("slice", "all") == "all"]
    wanted = [r for r in wanted if r.get("picks", "all_picks") == "all_picks"]
    premier = [r for r in wanted if r.get("format") == DEFAULT_FORMAT]
    for row in premier or wanted:
        try:
            return float(row["top1"])
        except (KeyError, TypeError, ValueError):
            return None
    return None


def _text(value):
    return value.strip() if isinstance(value, str) and value.strip() else None


def scan_results(results_dir, model=None):
    """{CODE: [result folder facts]} oldest first, from docs/results/.

    A <code>_model_<date> folder also reads summary.json when it has one:
    its 'set' (which then names the set instead of the folder prefix),
    'sample', 'model', 'model_tag' and 'checkpoint_sha256'. Older summaries
    lack some of these, so every one of them may be None. Against the
    shipped model:

      in_sample    True when 'sample' (or the model label) says in-sample,
                   False when it says out-of-sample, None when not recorded
      other_model  True when the result is another model's, False when it is
                   the shipped one's, None when the summary does not say.
                   Judged by the checkpoint hash, else the tag, else the
                   label (which two tags can share).
    """
    found = {}
    directory = Path(results_dir)
    if not directory.is_dir():
        return found
    for child in sorted(directory.iterdir()):
        match = RESULT_RE.match(child.name)
        if not (match and child.is_dir()):
            continue
        code, kind, date = match.groups()
        row = {
            "folder": child.name,
            "path": str(child),
            "kind": kind,
            "date": date,
            "files": sum(1 for p in child.iterdir() if p.is_file()),
            "top1": None,
        }
        if kind == "model":
            summary = read_json(child / "summary.json")
            summary = summary if isinstance(summary, dict) else {}
            named = _text(summary.get("set"))
            sample = _text(summary.get("sample"))
            label = _text(summary.get("model_label") or summary.get("model"))
            tag = _text(summary.get("model_tag"))
            suffix = re.search(r"\s*\(([^()]*)\)$", label or "")
            base = label[: suffix.start()] if suffix else label
            in_sample = None
            if sample or suffix:
                in_sample = (sample or suffix.group(1)).lower() != "out-of-sample"
            checkpoint = _text(summary.get("checkpoint_sha256"))
            other = None
            if model and checkpoint and model["checkpoint_sha256"]:
                other = checkpoint != model["checkpoint_sha256"]
            elif model and tag:
                other = tag != model["tag"]
            elif model and base:
                other = base not in (model["label"], model["tag"])
            row.update(
                top1=read_top1(child),
                summary_set=named.upper() if named else None,
                sample=sample,
                model=base,
                model_tag=tag,
                in_sample=in_sample,
                other_model=other,
            )
            if named:
                code = named
        found.setdefault(code.upper(), []).append(row)
    for rows in found.values():
        rows.sort(key=lambda row: (row["date"], row["folder"]))
    return found


def result_marks(row):
    """Short warnings for a model result: in-sample, or another model's."""
    marks = []
    if row.get("in_sample"):
        marks.append("in-sample")
    if row.get("other_model"):
        marks.append(f"model {row.get('model_tag') or row.get('model')}")
    return marks


def creator_grade_files(creator_dir, code):
    """Files under the creator-grades folder whose name mentions the set."""
    directory = Path(creator_dir)
    if not directory.is_dir():
        return []
    token = code.lower()
    hits = []
    for path in sorted(directory.rglob("*")):
        if not path.is_file() or "__pycache__" in path.parts:
            continue
        if token in re.split(r"[^a-z0-9]+", path.name.lower()):
            hits.append(str(path.relative_to(directory)))
    return hits


# ---------------------------------------------------------------------------
# The catalog: everything loaded once


@dataclass
class Catalog:
    sources: Sources
    index: dict
    model: dict  # or None
    names: dict  # CODE -> {name, released, set_type, digital, source}
    files: dict  # CODE -> [file facts]
    results: dict  # CODE -> [result folder facts]
    snapshot: Path  # newest raw default_cards snapshot, or None
    notes: list
    snapshot_sets: dict = None  # scan_snapshot() rows once it has been read
    snapshot_error: str = None

    def repo_codes(self):
        """Union of every place a set can be known from, upper-case.

        A <x>_model_<date> results folder counts only when X is a set code
        known from somewhere else or its summary.json names its set, so a
        folder such as draftfm_model_20270101 is not a set.
        """
        codes = set(self.index.get("sets") or {})
        codes.update(self.sources.corpus)
        codes.update((self.model or {}).get("trained") or {})
        codes.update(
            code
            for code, facts in self.files.items()
            if any(f["data_type"] == "draft" for f in facts)
        )
        codes = {str(code).upper() for code in codes}
        known = codes | set(self.names) | self.other_codes()
        for code, rows in self.results.items():
            evals = [row for row in rows if row["kind"] == "model"]
            if evals and (code in known or any(r["summary_set"] for r in evals)):
                codes.add(code)
        return codes

    def other_codes(self):
        """Registry mentions that are not rows of `list`."""
        codes = set(self.sources.eval_only) | set(self.sources.tracked)
        codes.update(self.sources.excluded)
        return {str(code).upper() for code in codes}

    def info(self, code):
        """Name row for a code, following an Arena-code alias if needed."""
        row = self.names.get(code)
        if row:
            return row
        for scryfall_code, other in self.names.items():
            if other.get("arena_code") == code:
                return {**other, "scryfall_code": scryfall_code}
        return {}

    def merge_snapshot(self, count_codes=()):
        """Read the newest raw snapshot once and fold it into the names.

        Sets the table lacks are added. For a set the table has, the
        snapshot's most common printing date replaces the table's release
        date when they differ (the table has carried a late digital
        printing's date for a paper set); the row keeps the table's value as
        table_released and names the snapshot as released_source.
        """
        if self.snapshot is None:
            return
        try:
            table = scan_snapshot(self.snapshot, count_codes)
        except (OSError, EOFError, ValueError, zlib.error) as err:
            self.snapshot_error = f"{type(err).__name__}: {err}"
            self.notes.append(f"could not scan {self.snapshot}: {err}")
            return
        self.snapshot_sets = table
        for code, row in table.items():
            mine = self.names.get(code)
            if mine is None:
                keys = ("name", "released", "set_type", "digital", "source")
                self.names[code] = {key: row.get(key) for key in keys}
            elif (
                mine.get("source") == "sets.parquet"
                and row["released"]
                and row["released"] != mine.get("released")
            ):
                mine["table_released"] = mine.get("released")
                mine["released"] = row["released"]
                mine["released_source"] = row["source"]


def build_catalog(sources, online=False, opener=None, count_code=None):
    """Load everything once. count_code: the set `show` wants card counts for."""
    notes = []
    if not sources.data_root.is_dir():
        notes.append(
            f"data root {sources.data_root} not found: showing repo-only facts "
            "(no set names, release dates or data-root files)"
        )
        names = {}
    else:
        names, note = load_sets_table(sources.sets_parquet)
        if note:
            notes.append(note)
    index, note = load_overlay_index(sources.overlay_dir)
    if note:
        notes.append(note)
    model, note = load_model(sources.model_root)
    if note:
        notes.append(note)
    indexed = str(index.get("model_id") or "").rsplit("/", 1)[-1]
    if model and indexed and indexed != model["tag"]:
        notes.append(
            f"index.json model_id names {indexed}, but the shipped model is "
            f"{model['tag']} (the last tag with scorer.onnx, which the app "
            "loads): bundles built for another model show as stale"
        )
    catalog = Catalog(
        sources=sources,
        index=index,
        model=model,
        names=names,
        files=scan_draft_files(sources),
        results=scan_results(sources.results_dir, model),
        snapshot=newest_snapshot(sources.scryfall_dir),
        notes=notes,
    )
    if online:
        try:
            fetched = fetch_online_sets(opener=opener)
        except Exception as err:  # noqa: BLE001 - offline facts still stand
            notes.append(f"--online lookup failed ({type(err).__name__}: {err})")
        else:
            for code, row in fetched.items():
                if code in names:
                    names[code].setdefault("arena_code", row.get("arena_code"))
                else:
                    names[code] = row
    count_codes = set()
    if count_code:
        # an Arena code can differ from the Scryfall code the snapshot uses
        count_codes = {count_code} | {
            code for code, row in names.items() if row.get("arena_code") == count_code
        }
    catalog.merge_snapshot(count_codes)
    return catalog


# ---------------------------------------------------------------------------
# Facts about one set


def overlay_facts(catalog, code, detail=False):
    sources, index = catalog.sources, catalog.index
    entry = (index.get("sets") or {}).get(code)
    set_dir = sources.overlay_dir / code
    present = [n for n in ("assets.npz", "cards.json") if (set_dir / n).is_file()]
    model_hash = (catalog.model or {}).get("manifest_hash")
    entry_hash = (entry or {}).get("manifest_hash")
    matches = None
    if entry_hash and model_hash:
        matches = entry_hash == model_hash
    if entry and len(present) == 2:
        status = "stale" if matches is False else "ok"
    elif entry:
        status = "index only"
    elif present:
        status = "not in index"
    else:
        status = "missing"
    facts = {
        "status": status,
        "dir": str(set_dir),
        "in_index": bool(entry),
        "built_at": (entry or {}).get("built_at"),
        "cards": (entry or {}).get("cards"),
        "grp_ids": (entry or {}).get("grp_ids"),
        "picks_per_pack": (entry or {}).get("picks_per_pack"),
        "text_missing": (entry or {}).get("text_missing"),
        "manifest_hash": entry_hash,
        "manifest_matches_model": matches,
    }
    if detail:
        stamp, stamp_from = None, None
        cards = read_json(set_dir / "cards.json") if "cards.json" in present else None
        if isinstance(cards, dict) and cards.get("scryfall_updated_at"):
            stamp, stamp_from = cards["scryfall_updated_at"], "cards.json"
        elif (entry or {}).get("scryfall_updated_at"):
            stamp, stamp_from = entry["scryfall_updated_at"], "index.json entry"
        facts["scryfall_updated_at"] = stamp
        facts["scryfall_updated_at_from"] = stamp_from
        facts["files"] = [file_fact(set_dir / n, n) for n in present]
    return facts


def set_facts(catalog, code, detail=False, today=None):
    """Everything known about one (upper-case) set code, as plain data.

    today (a date or YYYY-MM-DD text) marks a later release date as
    unreleased; without it nothing is called unreleased.
    """
    sources = catalog.sources
    info = catalog.info(code)
    model = catalog.model
    trained = (model or {}).get("trained") or {}
    spec = sources.corpus.get(code)
    excluded = {str(k).upper(): v for k, v in sources.excluded.items()}
    files = catalog.files.get(code, [])
    raw_draft = [f for f in files if f["kind"] == "raw" and f["data_type"] == "draft"]
    results = catalog.results.get(code, [])
    evals = [row for row in results if row["kind"] == "model"]
    # a result counts for the shipped model unless it says otherwise
    counted = [r for r in evals if not r["in_sample"] and not r["other_model"]]
    in_model = (code in trained) if model else None
    eval_only = code in {str(c).upper() for c in sources.eval_only}
    released, set_type = info.get("released"), info.get("set_type")
    drafted = bool(spec or in_model or any(f["data_type"] == "draft" for f in files))
    facts = {
        "code": code,
        "name": info.get("name"),
        "released": released,
        "released_source": info.get("released_source") or info.get("source"),
        "table_released": info.get("table_released"),
        "unreleased": bool(today and released and released > str(today)),
        "set_type": set_type,
        # None: no Scryfall type to judge by
        "draftable": (set_type in DRAFTABLE_TYPES or drafted) if set_type else None,
        "digital": info.get("digital"),
        "name_source": info.get("source"),
        "scryfall_code": info.get("scryfall_code", code if info else None),
        "arena_code": info.get("arena_code"),
        "in_model": in_model,
        "model_tag": (model or {}).get("tag"),
        "model_formats": trained.get(code, []),
        "in_corpus": spec is not None,
        "corpus": (
            None
            if spec is None
            else {
                "formats": list(spec.formats),
                "schema_era": spec.schema_era,
                "tar_in_gzip": spec.tar_in_gzip,
                "p1p1_missing": spec.p1p1_missing,
                "picks_per_pack": spec.picks_per_pack,
                "bonus_sheets": list(spec.bonus_sheets),
                "notes": spec.notes,
            }
        ),
        "eval_only": eval_only,
        # the registry holds the set out, yet the shipped model trained on it
        "held_out_conflict": bool(eval_only and in_model),
        "excluded": excluded.get(code),
        "tracked": code in {str(c).upper() for c in sources.tracked},
        "overlay": overlay_facts(catalog, code, detail=detail),
        "raw_draft": raw_draft,
        "results": results,
        "eval": (counted or evals)[-1] if evals else None,
        "eval_counts": bool(counted),
    }
    if detail:
        facts["files"] = files + _other_data_files(sources, code)
        facts["creator_grades"] = creator_grade_files(sources.creator_dir, code)
        facts["snapshot"] = _snapshot_facts(catalog, facts)
    return facts


def _snapshot_facts(catalog, facts):
    """Card counts for one set in the newest raw snapshot (None: no snapshot).

    Also moves facts['digital'] to what most of the set's printings say.
    """
    if catalog.snapshot is None:
        return None
    snapshot = {"path": str(catalog.snapshot)}
    if catalog.snapshot_sets is None:
        snapshot["error"] = catalog.snapshot_error or "not read"
        return snapshot
    code = facts["scryfall_code"] or facts["code"]
    row = catalog.snapshot_sets.get(code)
    if row is not None and "booster" not in row:
        # the catalog was built without count_code for this set: read again
        try:
            row = scan_snapshot(catalog.snapshot, {code}).get(code)
        except (OSError, EOFError, ValueError, zlib.error) as err:
            snapshot["error"] = f"{type(err).__name__}: {err}"
            return snapshot
    row = row or {}
    for key in ("printings", "booster", "arena_id", "digital_printings"):
        snapshot[key] = row.get(key, 0)
    if snapshot["printings"]:
        facts["digital"] = 2 * snapshot["digital_printings"] > snapshot["printings"]
    return snapshot


def _other_data_files(sources, code):
    """Data-root files for a set beyond the raw and curated draft tables."""
    found = []
    for fmt_file in sorted(sources.curated_draft_dir.glob(f"{code}.*.vocab.json")):
        fmt = fmt_file.name.split(".")[1]
        found.append(file_fact(fmt_file, f"curated vocab {fmt}"))
    assets = sources.set_assets_dir / f"{code}.npz"
    if assets.is_file():
        found.append(file_fact(assets, "set assets"))
    ratings = sources.card_ratings_dir / code
    if ratings.is_dir():
        for fmt_dir in sorted(p for p in ratings.iterdir() if p.is_dir()):
            dated = sorted(
                p for p in fmt_dir.glob("*.json") if not p.name.startswith("latest")
            )
            if dated:
                fact = file_fact(dated[-1], f"card ratings {fmt_dir.name}")
                fact["label"] += f" (newest of {len(dated)})"
                found.append(fact)
    eval_dir = sources.eval_dir / code
    if eval_dir.is_dir():
        for path in sorted(p for p in eval_dir.rglob("*") if p.is_file()):
            if not path.name.endswith(".meta.json"):
                found.append(file_fact(path, f"eval {path.parent.name}"))
    return found


# ---------------------------------------------------------------------------
# Next steps


def _draft_formats(facts):
    """Draft formats with any local file (raw or curated), Premier first."""
    formats = []
    for fact in facts["raw_draft"] + [
        f for f in facts.get("files", []) if f.get("kind") == "curated"
    ]:
        if fact["format"] not in formats:
            formats.append(fact["format"])
    return sorted(formats, key=lambda fmt: (fmt != DEFAULT_FORMAT, fmt))


def _other_formats(facts, sources):
    """Names of local draft files that are not a draft format.

    17Lands publishes TRK's Premier data as PremierDraftCombined, which also
    holds ContenderDraft rows. The evaluator refuses that name and that file,
    and corpus.CORPUS has no such format.
    """
    return [f for f in _draft_formats(facts) if f not in sources.formats]


def _other_formats_line(other, sources):
    return (
        f"Left out: the local {' and '.join(other)} draft file, whose name is "
        f"not a draft format ({', '.join(sources.formats)}). See {RUNBOOK}, "
        "section (c)."
    )


def setspec_stub(facts, sources):
    """A ready-to-paste corpus.CORPUS entry, in the registry's layout."""
    code = facts["code"]
    formats = [f for f in _draft_formats(facts) if f in sources.formats]
    formats = formats or list(sources.formats)
    curated_meta = {}
    for fact in facts.get("files", []):
        if fact.get("kind") == "curated":
            curated_meta = read_json(f"{fact['path']}.meta.json") or {}
            if curated_meta:
                break
    recent = list(sources.corpus.values())[-1:] or [None]
    era = curated_meta.get("schema_era") or getattr(recent[0], "schema_era", "modern")
    args = [json.dumps(code), _tuple_literal(formats), json.dumps(era)]
    if curated_meta.get("p1p1_missing"):
        args.append("p1p1_missing=True")
    picks = curated_meta.get("picks_per_pack")
    if picks and int(picks) != 14:
        args.append(f"picks_per_pack={int(picks)}")
    head = f'    "{code}": SetSpec('
    one_line = f"{head}{', '.join(args)}),"
    if len(one_line) <= 88:
        return [one_line]
    inner = f"        {', '.join(args)}"
    if len(inner) <= 88:
        return [head, inner, "    ),"]
    return [head] + [f"        {arg}," for arg in args] + ["    ),"]


def _tuple_literal(values):
    quoted = [json.dumps(v) for v in values]
    return f"({quoted[0]},)" if len(quoted) == 1 else f"({', '.join(quoted)})"


def _insert_after(facts, catalog):
    """The corpus entry this set follows in release order, when dates say."""
    released = facts.get("released")
    if not released:
        return None
    previous = None
    for code in catalog.sources.corpus:
        other = catalog.info(code).get("released")
        if other and other <= released:
            previous = code
    return previous


def step_caveats(facts):
    """One line per reason the generic steps may not fit this set."""
    code = facts["code"]
    caveats = []
    if facts["excluded"]:
        caveats.append(f"{code} is in corpus.EXCLUDED")
    if facts["draftable"] is False:
        caveats.append(
            f"Scryfall lists {code} as a {facts['set_type']} set, not a draft "
            f"set ({', '.join(DRAFTABLE_TYPES)}), and the repo has no draft "
            "data for it"
        )
    if facts["unreleased"]:
        caveats.append(
            f"{code} is not released yet ({facts['released']}): there is no "
            "17Lands data to download or evaluate and the card list may be "
            "incomplete"
        )
    return caveats


def next_steps(facts, catalog):
    """Ordered steps still open for a set: [{title, lines, command}].

    A step with optional=True is not needed for the overlay or for an
    out-of-sample evaluation of the shipped model.
    """
    sources = catalog.sources
    code = facts["code"]
    steps = []

    if facts["unreleased"] and facts["in_model"] is False:
        steps.append(
            {
                "title": (
                    "Optional, before release: seal a first-pick forecast "
                    "(network: api.scryfall.com)"
                ),
                "command": f"{PYTHON} scripts/fetch_set_cards.py --set {code} --count",
                "lines": [
                    "When Scryfall lists the whole set, follow "
                    f'{RUNBOOK}, section (g) "Seal a forecast before release".',
                    "The forecast counts from the moment it is public. A local "
                    "file or hash is not a publication.",
                ],
                "optional": True,
            }
        )

    overlay = facts["overlay"]
    if overlay["status"] != "ok":
        reason = {
            "missing": "no overlay bundle for this set",
            "index only": "index.json lists the set but its bundle files are missing",
            "not in index": "bundle files exist but index.json does not list the set",
            "stale": "the bundle's manifest hash does not match the shipped model",
        }[overlay["status"]]
        lines = []
        arena_ids = ""
        snapshot = facts.get("snapshot")
        if snapshot is None:
            lines.append(
                f"no raw Scryfall snapshot under {sources.scryfall_dir}: add "
                "--fetch to download the current one (network)"
            )
        elif not snapshot.get("printings"):
            lines.append(
                f"{Path(snapshot['path']).name} has no {code} cards: add --fetch "
                "to download the current snapshot (network)"
            )
        elif not snapshot.get("arena_id"):
            arena_ids = " --arena-ids PATH"
            lines.append(
                f"{Path(snapshot['path']).name} has no Arena id for any {code} "
                "card, so the build needs --arena-ids PATH: a JSON object of "
                f"card name to grpId list ({RELEASE_DOC}, 'Star Trek'). Drop "
                "the flag once Scryfall publishes the ids."
            )
        steps.append(
            {
                "title": f"Build the overlay bundle ({reason})",
                "command": (
                    f"{EMBED_PYTHON} scripts/build_app_bundle.py --set {code}"
                    f"{arena_ids}"
                ),
                "lines": lines,
            }
        )

    other = _other_formats(facts, sources)
    usable = [f for f in facts["raw_draft"] if f["format"] in sources.formats]
    standard = [f for f in usable if f["standard"]]
    elsewhere = [f for f in usable if not f["standard"]]
    drafts_arg = ""
    if standard:
        formats = [f["format"] for f in standard]
        eval_format = DEFAULT_FORMAT if DEFAULT_FORMAT in formats else formats[0]
    elif elsewhere:
        premier = [f for f in elsewhere if f["format"] == DEFAULT_FORMAT]
        chosen = (premier or elsewhere)[0]
        eval_format = chosen["format"]
        drafts_arg = f" --drafts {shlex.quote(chosen['path'])}"
    else:
        eval_format = DEFAULT_FORMAT
        expected = raw_draft_path(sources, code, DEFAULT_FORMAT)
        title = "Get the 17Lands draft file (network: 17Lands public data)"
        if facts["in_model"]:
            title = (
                "Optional: get the 17Lands draft file (only to retrain or "
                "re-evaluate; the shipped model already trained on this set)"
            )
        steps.append(
            {
                "title": title,
                # draft files only: without these flags the script also syncs
                # game data and the once-a-day site ratings
                "command": (
                    f"{PYTHON} scripts/run_17lands_download.py --sets {code} "
                    "--types draft --no-ratings"
                ),
                "lines": [f"expected local path: {expected}"],
                "optional": bool(facts["in_model"]),
            }
        )

    if facts["in_model"] is False and not facts["eval_counts"]:
        format_arg = "" if eval_format == DEFAULT_FORMAT else f" --format {eval_format}"
        lines = [
            f"private outputs: {sources.eval_dir / code / eval_format}",
            f"public outputs:  docs/results/{code.lower()}_model_<YYYYMMDD>/",
        ]
        if facts["eval"]:
            lines.append(
                f"{facts['eval']['folder']} does not count: it is "
                f"{' and '.join(_mark_text(facts['eval']))}"
            )
        lines.append(
            "if it stops on draft-file cards with no features, see "
            f"{RUNBOOK}, section (d): --extra-assets and --alias"
        )
        if other:
            lines.append(_other_formats_line(other, sources))
        if not (sources.repo_root / "scripts" / "eval_set_model.py").is_file():
            lines.append("scripts/eval_set_model.py is not in this checkout yet")
        steps.append(
            {
                "title": "Run the out-of-sample evaluation of the shipped model",
                "command": (
                    f"{PYTHON} scripts/eval_set_model.py --set {code}"
                    f"{format_arg} all{drafts_arg}"
                ),
                "lines": lines,
            }
        )

    if not facts["in_corpus"]:
        if facts["excluded"]:
            steps.append(
                {
                    "title": f"Training: {code} is in corpus.EXCLUDED on purpose",
                    "command": None,
                    "lines": [
                        f"reason: {facts['excluded']}",
                        "no SetSpec stub offered",
                    ],
                    "optional": True,
                }
            )
        elif facts["eval_only"]:
            held = "held out"
            if facts["held_out_conflict"]:
                held = "registry hold-out, but in-sample for the shipped model"
            steps.append(
                {
                    "title": f"Training: {code} is in corpus.EVAL_ONLY ({held})",
                    "command": None,
                    "lines": [
                        "corpus_jobs() refuses it, so it has no SetSpec on purpose; "
                        "no stub offered"
                    ],
                    "optional": True,
                }
            )
        else:
            lines = [
                "Only needed to retrain: the shipped model stays as it is, and "
                "neither the overlay nor the evaluation reads CORPUS.",
                f"The retraining steps are in {RUNBOOK}, section (e) "
                '"Update the model".',
            ]
            after = _insert_after(facts, catalog)
            if after:
                lines.append(
                    f'Insert after "{after}": CORPUS order is release order and '
                    "is the scaling-curve order."
                )
            if other:
                lines.append(_other_formats_line(other, sources))
            if set(_draft_formats(facts)) - set(other):
                lines.append(
                    "Formats are the ones with local draft files: add any other "
                    "draft file 17Lands publishes."
                )
            else:
                lines.append(
                    "Formats are assumed (no local draft files): check which "
                    "draft files 17Lands publishes."
                )
            lines.append(
                "Check p1p1_missing, picks_per_pack (default 14) and "
                "bonus_sheets against the data; tests/test_corpus.py pins the "
                "set and shard counts."
            )
            steps.append(
                {
                    "title": (
                        f"Optional, to train on {code}: add a SetSpec to "
                        "mtga/lands/corpus.py (not in CORPUS)"
                    ),
                    "command": None,
                    "lines": lines,
                    "stub": setspec_stub(facts, sources),
                    "optional": True,
                }
            )
    return steps


def _mark_text(row):
    """Why a model result is not the shipped model's out-of-sample result."""
    reasons = []
    if row.get("in_sample"):
        reasons.append("an in-sample result")
    if row.get("other_model"):
        reasons.append(f"from model {row.get('model_tag') or row.get('model')}")
    return reasons


# ---------------------------------------------------------------------------
# find / list


def find_sets(catalog, text):
    """Matches for a set code or name fragment, best first.

    Exact code match first, then sets the repo already knows, then set types
    the repo's known sets have, then the rest; newest first within a group.
    """
    needle = text.strip().lower()
    if not needle:
        return []
    repo_codes = catalog.repo_codes()
    known_types = {
        catalog.names[c].get("set_type") for c in repo_codes if c in catalog.names
    }
    candidates = set(catalog.names) | repo_codes | catalog.other_codes()
    hits = []
    for code in candidates:
        row = catalog.names.get(code) or catalog.info(code)
        name = row.get("name") or ""
        arena = row.get("arena_code") or ""
        exact = needle in (code.lower(), arena.lower())
        if not (
            exact
            or needle in code.lower()
            or needle in name.lower()
            or (arena and needle in arena.lower())
        ):
            continue
        released = row.get("released") or ""
        if exact:
            rank = 0
        elif code in repo_codes:
            rank = 1
        else:
            rank = 2 if row.get("set_type") in known_types else 3
        hits.append((rank, _descending(released), code, row))
    hits.sort(key=lambda item: item[:3])
    return [
        {
            "code": code,
            "name": row.get("name"),
            "released": row.get("released"),
            "set_type": row.get("set_type"),
            "arena_code": row.get("arena_code"),
            "repo": repo_tags(catalog, code),
        }
        for _, _, code, row in hits
    ]


def _descending(date):
    """Sort key: newest date first, unknown last."""
    return "".join(chr(255 - ord(c)) for c in date) if date else "￿"


def repo_tags(catalog, code):
    """Short labels for where the repo knows a code from."""
    sources = catalog.sources
    tags = []
    if code in ((catalog.model or {}).get("trained") or {}):
        tags.append("model")
    if code in (catalog.index.get("sets") or {}):
        tags.append("overlay")
    if code in sources.corpus:
        tags.append("corpus")
    if any(f["data_type"] == "draft" for f in catalog.files.get(code, [])):
        tags.append("17lands")
    if any(row["kind"] == "model" for row in catalog.results.get(code, [])):
        tags.append("eval")
    if code in {str(c).upper() for c in sources.eval_only}:
        tags.append("eval-only")
    if code in {str(c).upper() for c in sources.excluded}:
        tags.append("excluded")
    return tags


def list_rows(catalog, out_of_sample=False):
    """One row per known set code, oldest release first, unknown dates last."""
    rows = []
    for code in catalog.repo_codes():
        facts = set_facts(catalog, code)
        if out_of_sample and facts["in_model"]:
            continue
        raw = facts["raw_draft"]
        # the copy under the data root wins over one kept elsewhere
        newest = max(raw, key=lambda f: (f["standard"], f["date"])) if raw else None
        overlay = facts["overlay"]
        rows.append(
            {
                "code": code,
                "name": facts["name"],
                "released": facts["released"],
                "set_type": facts["set_type"],
                "in_model": facts["in_model"],
                "in_corpus": facts["in_corpus"],
                "overlay_status": overlay["status"],
                "overlay_built": (overlay["built_at"] or "")[:10] or None,
                "raw_draft_date": newest["date"] if newest else None,
                "raw_draft_path": newest["path"] if newest else None,
                "raw_draft_standard": newest["standard"] if newest else None,
                "eval_folder": facts["eval"]["folder"] if facts["eval"] else None,
                "eval_top1": facts["eval"]["top1"] if facts["eval"] else None,
                "eval_sample": facts["eval"]["sample"] if facts["eval"] else None,
                "eval_model": facts["eval"]["model"] if facts["eval"] else None,
                "eval_marks": result_marks(facts["eval"]) if facts["eval"] else [],
            }
        )
    rows.sort(key=lambda row: (row["released"] or "9999-99-99", row["code"]))
    return rows


# ---------------------------------------------------------------------------
# Text output


def format_table(headers, rows):
    """Plain left-aligned columns, two spaces apart."""
    cells = [list(headers)] + [[str(v) for v in row] for row in rows]
    widths = [max(len(line[i]) for line in cells) for i in range(len(headers))]
    return "\n".join(
        "  ".join(cell.ljust(width) for cell, width in zip(line, widths)).rstrip()
        for line in cells
    )


def _yes_no(value):
    return "?" if value is None else "yes" if value else "no"


def _overlay_cell(row):
    status, built = row["overlay_status"], row["overlay_built"]
    if status == "missing":
        return "-"
    if status == "ok":
        return built or "yes"
    return f"{built} {status}" if built else status


def render_list(rows, catalog):
    table = []
    starred = False
    for row in rows:
        raw = row["raw_draft_date"] or "-"
        if row["raw_draft_date"] and not row["raw_draft_standard"]:
            raw, starred = f"{raw}*", True
        evaluation = row["eval_folder"] or "-"
        if row["eval_top1"] is not None:
            evaluation += f" top1={row['eval_top1']:.3f}"
        if row["eval_marks"]:
            evaluation += f" [{', '.join(row['eval_marks'])}]"
        table.append(
            [
                row["code"],
                row["name"] or "?",
                row["released"] or "?",
                _yes_no(row["in_model"]),
                _overlay_cell(row),
                raw,
                evaluation,
            ]
        )
    headers = ["code", "name", "released", "in-model", "overlay", "17lands-raw", "eval"]
    lines = [format_table(headers, table), ""]
    model = catalog.model
    summary = f"{len(rows)} sets"
    if model:
        summary += (
            f"; shipped model {model['tag']} trained on "
            f"{len(model['trained'])} sets"
        )
    lines.append(summary)
    if starred:
        lines.append(
            f"* draft file kept outside {catalog.sources.raw_dir} (see `show CODE`)"
        )
    return "\n".join(lines)


def render_find(hits, limit=FIND_LIMIT):
    shown = hits[:limit] if limit else hits
    table = [
        [
            hit["code"]
            + (
                f" (Arena {hit['arena_code']})"
                if hit["arena_code"] and hit["arena_code"] != hit["code"]
                else ""
            ),
            hit["name"] or "?",
            hit["released"] or "?",
            hit["set_type"] or "?",
            ",".join(hit["repo"]) or "-",
        ]
        for hit in shown
    ]
    lines = [format_table(["code", "name", "released", "type", "repo"], table)]
    if len(shown) < len(hits):
        lines.append(f"... {len(hits) - len(shown)} more (--limit 0 shows all)")
    lines.append("")
    lines.append(f"details: {PYTHON} scripts/sets.py show {hits[0]['code']}")
    return "\n".join(lines)


def _file_line(fact):
    sidecar = "no .meta.json sidecar"
    if fact["sidecar"]:
        sidecar = ".meta.json sidecar " + (
            "with sha256" if fact["sidecar_sha256"] else "without sha256"
        )
    return (
        f"  {fact['label']}: {fact['path']}  "
        f"{human_size(fact['bytes'])}  {fact['date']}  {sidecar}"
    )


def _result_note(row):
    """What a model result's summary.json says about its model and sample."""
    model = row["model"] or "model not recorded"
    if row["model"] and row["model_tag"] and row["model"] != row["model_tag"]:
        model += f" ({row['model_tag']})"
    if row["other_model"]:
        model += ": NOT the shipped model"
    sample = row["sample"] or ("in-sample" if row["in_sample"] else None)
    if row["in_sample"]:
        sample = f"{sample}: NOT an out-of-sample result"
    return f"{model}; {sample or 'sample not recorded'}"


def render_show(facts, steps, catalog):
    sources = catalog.sources
    code = facts["code"]
    out = [f"{code}  {facts['name'] or '(name unknown)'}"]

    released = facts["released"] or "unknown"
    detail = [facts["set_type"]] if facts["set_type"] else []
    snapshot = facts.get("snapshot") or {}
    if facts["digital"] and snapshot.get("printings"):
        detail.append(
            f"digital on {snapshot['digital_printings']} of "
            f"{snapshot['printings']} printings"
        )
    elif facts["digital"]:
        detail.append("digital flag set")
    if facts["table_released"] and facts["released_source"]:
        # the two sources disagree: say which one the date is from
        detail.append(
            f"most common printing date in {facts['released_source']}; "
            f"sets.parquet says {facts['table_released']}"
        )
    elif facts["released_source"]:
        detail.append(facts["released_source"])
    out.append(
        f"  released: {released}" + (f" ({', '.join(detail)})" if detail else "")
    )
    if facts["scryfall_code"] and facts["scryfall_code"] != code:
        out.append(f"  Scryfall code: {facts['scryfall_code']}")
    if facts["arena_code"] and facts["arena_code"] != code:
        out.append(f"  Arena code: {facts['arena_code']}")
    if facts["in_model"] is None:
        out.append("  shipped model: unknown (no model meta.json)")
    elif facts["in_model"]:
        out.append(
            f"  shipped model {facts['model_tag']}: trained on {code} "
            f"({', '.join(facts['model_formats']) or 'formats not recorded'})"
        )
    else:
        out.append(
            f"  shipped model {facts['model_tag']}: NOT trained on {code} "
            "(out of sample)"
        )
    spec = facts["corpus"]
    if spec:
        parts = [
            f"formats {', '.join(spec['formats'])}",
            f"schema {spec['schema_era']}",
            f"picks/pack {spec['picks_per_pack']}",
        ]
        if spec["p1p1_missing"]:
            parts.append("P1P1 missing")
        if spec["tar_in_gzip"]:
            parts.append("tar inside gzip")
        if spec["bonus_sheets"]:
            parts.append(f"bonus sheets {', '.join(spec['bonus_sheets'])}")
        out.append(f"  corpus.CORPUS: yes ({'; '.join(parts)})")
        if spec["notes"]:
            out.append(f"    notes: {spec['notes']}")
    else:
        out.append("  corpus.CORPUS: no")
    if facts["held_out_conflict"]:
        out.append(
            f"  corpus.EVAL_ONLY: yes. The registry marks {code} held out, but "
            f"the shipped model was trained on it, so {code} is in-sample for "
            "the shipped model."
        )
    elif facts["eval_only"]:
        out.append("  corpus.EVAL_ONLY: yes (held out from training)")
    if facts["excluded"]:
        out.append(f"  corpus.EXCLUDED: {facts['excluded']}")
    out.append(f"  config.TRACKED_SETS (serving list): {_yes_no(facts['tracked'])}")

    overlay = facts["overlay"]
    out += ["", f"Overlay bundle ({overlay['dir']})"]
    if overlay["status"] == "missing":
        out.append("  none")
    else:
        out.append(f"  status: {overlay['status']}")
        if overlay["in_index"]:
            out.append(f"  built: {overlay['built_at']}")
            out.append(
                f"  cards: {overlay['cards']} ({overlay['grp_ids']} Arena grpIds), "
                f"picks per pack: {overlay['picks_per_pack']}, "
                f"text_missing: {overlay['text_missing']}"
            )
            out.append(
                f"  manifest hash {str(overlay['manifest_hash'])[:12]} matches "
                f"model: {_yes_no(overlay['manifest_matches_model'])}"
            )
        stamp = overlay.get("scryfall_updated_at")
        out.append(
            f"  Scryfall stamp: {stamp} ({overlay['scryfall_updated_at_from']})"
            if stamp
            else "  Scryfall stamp: not recorded"
        )
        out += [_file_line(f) for f in overlay.get("files", [])]

    snapshot = facts.get("snapshot")
    out += ["", f"Raw Scryfall snapshot ({sources.scryfall_dir})"]
    if snapshot is None:
        out.append("  none")
    elif "error" in snapshot:
        out.append(f"  {snapshot['path']}: unreadable ({snapshot['error']})")
    else:
        out.append(
            f"  newest: {snapshot['path']}: {snapshot['printings']} {code} "
            f"printings ({snapshot['booster']} booster, "
            f"{snapshot['arena_id']} with an Arena id)"
        )

    out += ["", f"Local data ({sources.data_root})"]
    files = facts.get("files", [])
    out += [_file_line(f) for f in files]
    for fmt in sources.formats:
        if not any(f["standard"] and f["format"] == fmt for f in facts["raw_draft"]):
            out.append(
                f"  raw draft {fmt}: missing ({raw_draft_path(sources, code, fmt)})"
            )

    out += ["", f"Results ({sources.results_dir})"]
    for row in facts["results"]:
        line = f"  {row['folder']}  ({row['files']} files)"
        if row["top1"] is not None:
            line += f"  all-players top-1 {row['top1']:.4f}"
        if row["kind"] == "model":
            line += f"  [{_result_note(row)}]"
        out.append(line)
    if not facts["results"]:
        out.append("  none")

    grades = facts.get("creator_grades", [])
    out += ["", f"Creator grades ({sources.creator_dir})"]
    out += [f"  {name}" for name in grades[:20]] or ["  none"]
    if len(grades) > 20:
        out.append(f"  ... {len(grades) - 20} more")

    out += ["", "Next steps"]
    caveats = step_caveats(facts)
    for caveat in caveats:
        out.append(
            f"  note: {caveat}; the generic steps below are unnumbered and "
            "may not apply"
        )
    if facts["in_model"] is None:
        out.append(
            "  note: the model's training list is unknown, so no evaluation "
            "step is offered"
        )
    required = [s for s in steps if not s.get("optional")]
    if not required and not caveats:
        out.append("  nothing required")
    number = 0
    for step in steps:
        if step.get("optional") or caveats:
            out.append(f"  - {step['title']}")
        else:
            number += 1
            out.append(f"  {number}. {step['title']}")
        if step["command"]:
            out.append(f"       {step['command']}")
        out += [f"     {line}" for line in step["lines"]]
        out += [f"     {line}" for line in step.get("stub", [])]
    return "\n".join(out)


def near_matches(catalog, text, limit=5):
    """Set codes whose code, name or a word of the name is spelled like text.

    Best match first; sets the repo knows win ties.
    """
    needle = text.strip().lower()
    if not needle:
        return []
    repo_codes = catalog.repo_codes()
    spellings = {}  # lower-case code, name or name word -> codes
    for code in set(catalog.names) | repo_codes | catalog.other_codes():
        name = ((catalog.names.get(code) or {}).get("name") or "").lower()
        words = [w for w in re.split(r"[^a-z0-9']+", name) if len(w) > 3]
        for spelling in {code.lower(), name, *words} - {""}:
            spellings.setdefault(spelling, []).append(code)
    close = difflib.get_close_matches(needle, list(spellings), n=12, cutoff=0.6)
    scored = {}
    for spelling in close:
        # a code may differ in one letter of three; a name has to be closer
        score = difflib.SequenceMatcher(None, needle, spelling).ratio()
        for code in spellings[spelling]:
            if spelling == code.lower() or score >= 0.7:
                scored[code] = max(score, scored.get(code, 0.0))
    ranked = sorted(scored, key=lambda c: (-scored[c], c not in repo_codes, c))
    return ranked[:limit]


def suggest(catalog, text):
    """Codes to offer for an unknown code: find() hits, else near spellings."""
    hits = [hit["code"] for hit in find_sets(catalog, text)[:5]]
    return hits or near_matches(catalog, text)


def _named(catalog, codes):
    """'HOB (The Hobbit), ...' for a did-you-mean line."""
    parts = []
    for code in codes:
        name = catalog.info(code).get("name")
        parts.append(f"{code} ({name})" if name else code)
    return ", ".join(parts)


# ---------------------------------------------------------------------------
# Commands


def _print_notes(catalog, as_json):
    for note in catalog.notes:
        print(f"note: {note}", file=sys.stderr if as_json else sys.stdout)


def cmd_list(args, sources, opener=None, today=None):
    catalog = build_catalog(sources, online=args.online, opener=opener)
    rows = list_rows(catalog, out_of_sample=args.out_of_sample)
    if args.out_of_sample and catalog.model is None:
        catalog.notes.append("--out-of-sample: no training list, so every set is shown")
    if args.json:
        print(json.dumps(rows, indent=2))
    else:
        print(render_list(rows, catalog))
    _print_notes(catalog, args.json)
    return 0


def cmd_find(args, sources, opener=None, today=None):
    # build_catalog has already merged the newest local snapshot's sets
    catalog = build_catalog(sources, online=args.online, opener=opener)
    hits = find_sets(catalog, args.text)
    if args.json:
        print(json.dumps(hits, indent=2))
    elif hits:
        print(render_find(hits, limit=args.limit))
    _print_notes(catalog, args.json)
    if not hits:
        hint = "" if args.online else " (--online asks Scryfall for newer sets)"
        print(f"no set code or name matches {args.text!r}{hint}", file=sys.stderr)
        near = near_matches(catalog, args.text)
        if near:
            print(f"did you mean: {_named(catalog, near)}", file=sys.stderr)
        return 1
    return 0


def cmd_show(args, sources, opener=None, today=None):
    code = args.code.strip().upper()
    catalog = build_catalog(sources, online=args.online, opener=opener, count_code=code)
    known = (
        code in catalog.repo_codes()
        or code in catalog.other_codes()
        or bool(catalog.info(code))
    )
    if not known:
        print(f"unknown set code {code!r}", file=sys.stderr)
        offers = suggest(catalog, args.code)
        if offers:
            print(f"did you mean: {_named(catalog, offers)}", file=sys.stderr)
        else:
            hint = "" if args.online else " [--online]"
            print(
                f"no similar set code or name; try: {PYTHON} scripts/sets.py "
                f"find TEXT{hint}",
                file=sys.stderr,
            )
        _print_notes(catalog, True)
        return 2
    facts = set_facts(catalog, code, detail=True, today=today)
    steps = next_steps(facts, catalog)
    if args.json:
        payload = {**facts, "caveats": step_caveats(facts), "next_steps": steps}
        print(json.dumps(payload, indent=2))
    else:
        print(render_show(facts, steps, catalog))
    _print_notes(catalog, args.json)
    return 0


def _row_limit(value):
    limit = int(value)
    if limit < 0:
        raise argparse.ArgumentTypeError("must be 0 (all rows) or a positive number")
    return limit


def create_parser():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="machine-readable output")
    common.add_argument(
        "--online",
        action="store_true",
        help=f"also ask {ONLINE_URL} for sets newer than the local table "
        "(one request)",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    listing = commands.add_parser(
        "list", parents=[common], help="one row per known set code"
    )
    listing.add_argument(
        "--out-of-sample",
        action="store_true",
        help="only sets the shipped model was not trained on",
    )
    listing.set_defaults(run=cmd_list)
    show = commands.add_parser(
        "show", parents=[common], help="everything known about one set + next commands"
    )
    show.add_argument("code", metavar="CODE")
    show.set_defaults(run=cmd_show)
    find = commands.add_parser(
        "find", parents=[common], help="look up set codes by (partial) name or code"
    )
    find.add_argument("text", metavar="TEXT")
    find.add_argument(
        "--limit",
        type=_row_limit,
        default=FIND_LIMIT,
        help=f"rows to print, 0 for all (default {FIND_LIMIT})",
    )
    find.set_defaults(run=cmd_find)
    return parser


def main(argv=None, sources=None, opener=None, today=None):
    """today (a date) decides which sets count as unreleased; tests pin it."""
    args = create_parser().parse_args(argv)
    today = today or datetime.date.today()
    return args.run(args, sources or default_sources(), opener=opener, today=today)


if __name__ == "__main__":
    sys.exit(main())
