"""scripts/sets.py: the read-only set lookup (find / list / show).

Everything runs over a synthetic repo tree and data root under tmp_path; the
"online" tests inject a fake opener, so nothing touches the network, and
main() gets a fixed `today`, so no result depends on the clock.
"""

import gzip
import importlib.util
import io
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pandas as pd
import pytest

from mtga.lands import corpus, paths

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "sets.py"

spec = importlib.util.spec_from_file_location("sets_cli", SCRIPT)
sets_cli = importlib.util.module_from_spec(spec)
sys.modules["sets_cli"] = sets_cli  # dataclasses resolve the module by name
spec.loader.exec_module(sets_cli)

MODEL_HASH = "a" * 64
STALE_HASH = "b" * 64
FMT = "PremierDraft"
TODAY = "2026-12-12"

# code -> (name, released, set_type); NON and the list-only codes are left out
SET_ROWS = {
    "old": ("Old Trained Set", "2020-01-01", "expansion"),
    "bun": ("Bundled Only", "2026-02-01", "expansion"),
    "dat": ("Has Data", "2026-03-01", "expansion"),
    "evd": ("Evaluated", "2026-04-01", "expansion"),
    "new": ("Brand New Set", "2026-12-01", "expansion"),
    "datx": ("Has Data Extras", "2026-03-01", "token"),
    "mod": ("Model Only", "2019-01-01", "expansion"),
    "cor": ("Corpus Only", "2018-01-01", "expansion"),
}


def _write_json(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload))


def _bundle(repo, code):
    set_dir = repo / "electron" / "resources" / "draftfm" / "sets" / code
    set_dir.mkdir(parents=True, exist_ok=True)
    (set_dir / "assets.npz").write_bytes(b"npz")
    _write_json(
        set_dir / "cards.json",
        {"set": code, "scryfall_updated_at": "2026-05-05T01:02:03+00:00", "cards": {}},
    )


def _index_entry(manifest_hash=MODEL_HASH, built="2026-05-05T10:00:00"):
    return {
        "built_at": built,
        "cards": 250,
        "grp_ids": 300,
        "manifest_hash": manifest_hash,
        "picks_per_pack": 14,
        "text_missing": 0,
    }


def _model(repo, tag, sets, manifest_hash=MODEL_HASH, scorer=True, **meta):
    """An exported model tag: meta.json plus (by default) scorer.onnx."""
    tag_dir = repo / "electron" / "resources" / "draftfm" / "model" / tag
    _write_json(
        tag_dir / "meta.json",
        {"manifest_hash": manifest_hash, "config": {"sets": sets}, **meta},
    )
    if scorer:
        (tag_dir / "scorer.onnx").write_bytes(b"onnx")
    return tag_dir


def _snapshot(data, cards, date="2026-11-25"):
    """A raw default_cards snapshot, one compact card object per line."""
    (data / "scryfall").mkdir(exist_ok=True)
    path = data / "scryfall" / f"default_cards-{date}.jsonl.gz"
    with gzip.open(path, "wt") as handle:
        handle.write("\n".join(json.dumps(c, separators=(",", ":")) for c in cards))
    return path


def _card(code, set_name, released, set_type="expansion", **extra):
    return {
        "name": "A Card",
        "released_at": released,
        "set": code,
        "set_name": set_name,
        "set_type": set_type,
        **extra,
    }


def _raw(directory, code, fmt=FMT, sidecar=None):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"draft_data_public.{code}.{fmt}.csv.gz"
    path.write_bytes(b"x" * 2048)
    if sidecar is not None:
        _write_json(Path(f"{path}.meta.json"), sidecar)
    return path


@pytest.fixture
def tree(tmp_path):
    """A small repo + data root; returns (repo, data)."""
    repo, data = tmp_path / "repo", tmp_path / "dat"
    overlay = repo / "electron" / "resources" / "draftfm" / "sets"
    _write_json(
        overlay / "index.json",
        {
            "model_id": "_foundation/vtest",
            "model_manifest_hash": MODEL_HASH,
            "sets": {
                "OLD": _index_entry(),
                "BUN": _index_entry(),
                "DAT": _index_entry(),
                "EVD": _index_entry(STALE_HASH),
                "NON": _index_entry(),
            },
        },
    )
    for code in ("OLD", "BUN", "DAT", "EVD", "NON"):
        _bundle(repo, code)
    _model(repo, "vtest", [["OLD", FMT], ["OLD", "TradDraft"], ["MOD", FMT]])
    (repo / "scripts").mkdir()
    (repo / "scripts" / "eval_set_model.py").write_text("")

    results = repo / "docs" / "results"
    for name in ("evd_model_20260410", "evd_model_20260420", "evd_oos_20260501"):
        (results / name).mkdir(parents=True)
    (results / "res_model_20260101").mkdir()
    header = "model,set,format,slice,picks,top1\n"
    (results / "evd_model_20260410" / "metrics.csv").write_text(
        header + f"m,EVD,{FMT},all,all_picks,0.4\n"
    )
    (results / "evd_model_20260420" / "metrics.csv").write_text(
        header
        + f"m,EVD,{FMT},expert,all_picks,0.9\n"
        + f"m,EVD,{FMT},all,non_forced,0.8\n"
        + f"m,EVD,{FMT},all,all_picks,0.625\n"
    )
    grades = repo / "data" / "external" / "creator_grades"
    (grades / "sources" / "someone").mkdir(parents=True)
    (grades / "someone_evd.tsv").write_text("x")
    (grades / "sources" / "someone" / "raw_EVD_1.json").write_text("{}")
    (grades / "prevdx.tsv").write_text("x")  # 'evd' only inside another word

    frame = pd.DataFrame(
        [
            {
                "set": code,
                "set_name": name,
                "set_type": set_type,
                "released_at": released,
                "digital": False,
            }
            for code, (name, released, set_type) in SET_ROWS.items()
        ]
    )
    (data / "processed").mkdir(parents=True)
    frame.to_parquet(data / "processed" / "sets.parquet")

    raw_dir = data / "17lands" / "raw"
    _raw(raw_dir, "DAT", sidecar={"etag": "e", "sha256": "f" * 64})
    _raw(raw_dir, "EVD", sidecar={"etag": "e"})
    _raw(raw_dir, "RAWX")
    curated = data / "17lands" / "curated" / "draft"
    curated.mkdir(parents=True)
    (curated / f"DAT.{FMT}.parquet").write_bytes(b"p")
    _write_json(
        curated / f"DAT.{FMT}.parquet.meta.json",
        {"schema_era": "modern", "p1p1_missing": True, "picks_per_pack": 15},
    )
    return repo, data


def _sources(tree, **overrides):
    repo, data = tree
    registry = {
        "corpus": {
            "COR": corpus.SetSpec("COR", (FMT,), "match_buckets"),
            "OLD": corpus.SetSpec("OLD", (FMT, "TradDraft"), "modern"),
        },
        "eval_only": frozenset({"HELD"}),
        "excluded": {"Odd": "two picks per row"},
        "tracked": ("BUN",),
        "formats": (FMT, "TradDraft"),
    }
    registry.update(overrides)
    return sets_cli.sources_for(repo, data, **registry)


def _steps(tree, code, today=None, **overrides):
    catalog = sets_cli.build_catalog(_sources(tree, **overrides), count_code=code)
    facts = sets_cli.set_facts(catalog, code, detail=True, today=today)
    return facts, sets_cli.next_steps(facts, catalog)


def _download(code):
    """The draft-only download command `show` prints for a set."""
    return (
        "PYTHONPATH=. .venv/bin/python scripts/run_17lands_download.py "
        f"--sets {code} --types draft --no-ratings"
    )


def _commands(steps):
    """Commands of the required (numbered) steps."""
    return [step["command"] for step in steps if not step.get("optional")]


def _main(argv, sources, **kwargs):
    return sets_cli.main(argv, sources=sources, today=TODAY, **kwargs)


# -- find --------------------------------------------------------------------


def test_find_exact_code_comes_first(tree):
    catalog = sets_cli.build_catalog(_sources(tree))
    hits = sets_cli.find_sets(catalog, "dat")
    assert [h["code"] for h in hits] == ["DAT", "DATX"]
    assert hits[0]["name"] == "Has Data"
    assert hits[0]["repo"] == ["overlay", "17lands"]
    # an upper-case query for a code that is only a substring elsewhere
    assert [h["code"] for h in sets_cli.find_sets(catalog, "DATX")] == ["DATX"]


def test_find_by_partial_name_is_case_insensitive(tree):
    catalog = sets_cli.build_catalog(_sources(tree))
    hits = sets_cli.find_sets(catalog, "bRaNd n")
    assert [(h["code"], h["released"]) for h in hits] == [("NEW", "2026-12-01")]
    assert hits[0]["repo"] == []
    # sets the repo knows rank ahead of a bare table row; tokens rank last
    names = [h["code"] for h in sets_cli.find_sets(catalog, "data")]
    assert names == ["DAT", "DATX"]


def test_find_code_missing_from_the_table_still_appears(tree):
    catalog = sets_cli.build_catalog(_sources(tree))
    hits = sets_cli.find_sets(catalog, "non")
    assert [(h["code"], h["name"]) for h in hits] == [("NON", None)]
    # registry-only mentions are findable by code too
    assert [h["code"] for h in sets_cli.find_sets(catalog, "held")] == ["HELD"]
    assert sets_cli.find_sets(catalog, "odd")[0]["repo"] == ["excluded"]


def test_find_unknown_text_exits_1(tree, capsys):
    assert _main(["find", "zzzz"], _sources(tree)) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "no set code or name matches 'zzzz'" in captured.err
    assert "--online" in captured.err
    assert "did you mean" not in captured.err


def test_find_offers_near_spellings_when_nothing_matches(tree, capsys):
    # a misspelled word of a name, then a misspelled code
    assert _main(["find", "bundeled"], _sources(tree)) == 1
    assert "did you mean: BUN (Bundled Only)" in capsys.readouterr().err
    assert _main(["find", "evx"], _sources(tree)) == 1
    assert "did you mean: EVD (Evaluated)" in capsys.readouterr().err


def test_find_limit_rejects_negative_numbers(tree, capsys):
    with pytest.raises(SystemExit) as exit_info:
        _main(["find", "dat", "--limit", "-1"], _sources(tree))
    assert exit_info.value.code == 2
    assert "--limit: must be 0" in capsys.readouterr().err
    assert _main(["find", "dat", "--limit", "1"], _sources(tree)) == 0
    out = capsys.readouterr().out
    assert "... 1 more (--limit 0 shows all)" in out


def test_find_prints_a_table_and_the_show_command(tree, capsys):
    assert _main(["find", "evaluated"], _sources(tree)) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].split() == ["code", "name", "released", "type", "repo"]
    assert lines[1].split() == [
        "EVD",
        "Evaluated",
        "2026-04-01",
        "expansion",
        "overlay,17lands,eval",
    ]
    assert lines[-1].endswith("scripts/sets.py show EVD")


def test_snapshot_only_sets_are_found_and_counted(tree):
    repo, data = tree
    cards = [
        _card("snp", 'Snap "Only" Set', "2027-01-01", name="A", arena_id=7),
        _card("snp", 'Snap "Only" Set', "2027-01-01", name="B", booster=True),
        _card("snp", 'Snap "Only" Set', "2027-01-01", name="C", digital=True),
        _card("bun", "ignored", "2026-02-01", name="D"),
    ]
    snapshot = _snapshot(data, cards)
    older = data / "scryfall" / "default_cards-2026-08-16.jsonl.gz"
    older.write_bytes(b"not gzip: must never be opened")

    catalog = sets_cli.build_catalog(_sources(tree))
    assert catalog.snapshot == snapshot
    assert catalog.names["SNP"]["name"] == 'Snap "Only" Set'
    assert catalog.names["SNP"]["source"] == snapshot.name
    # a row the table already has keeps its name; its date agrees here
    assert catalog.names["BUN"]["name"] == "Bundled Only"
    assert "table_released" not in catalog.names["BUN"]
    hits = sets_cli.find_sets(catalog, "snap")
    assert [(h["code"], h["released"]) for h in hits] == [("SNP", "2027-01-01")]

    table = sets_cli.scan_snapshot(snapshot, count_codes={"snp"})
    assert table["SNP"]["printings"] == 3 and table["BUN"]["printings"] == 1
    assert (table["SNP"]["booster"], table["SNP"]["arena_id"]) == (1, 1)
    assert table["SNP"]["digital_printings"] == 1
    assert "booster" not in table["BUN"]  # counted only when asked for
    # set_facts counts a set even when the catalog was built without it
    facts = sets_cli.set_facts(catalog, "BUN", detail=True)
    assert facts["snapshot"]["printings"] == 1
    assert facts["snapshot"]["arena_id"] == 0


def test_find_merges_the_snapshot_even_when_the_table_has_hits(tree, capsys):
    """The table is older than the snapshot: both sources answer one query."""
    _, data = tree
    _snapshot(
        data,
        [
            _card("dax", "Data Extension", "2027-04-09"),
            _card("tdax", "Data Extension Tokens", "2027-04-09", "token"),
        ],
    )
    assert _main(["find", "data", "--limit", "0"], _sources(tree)) == 0
    rows = [line.split()[0] for line in capsys.readouterr().out.splitlines()[1:5]]
    # the repo's set, then the newest draftable sets, tokens last
    assert rows == ["DAT", "DAX", "TDAX", "DATX"]


def test_snapshot_release_date_wins_over_the_table(tree, capsys):
    """sets.parquet has carried a late digital printing's date for a set."""
    _, data = tree
    cards = [
        _card("dat", "Has Data", "2026-02-20", name="A"),
        _card("dat", "Has Data", "2026-02-20", name="B"),
        _card("dat", "Has Data", "2026-03-01", name="C", digital=True),
        _card("bun", "Bundled Only", "2026-02-01"),
    ]
    snapshot = _snapshot(data, cards)
    catalog = sets_cli.build_catalog(_sources(tree), count_code="DAT")
    assert catalog.names["DAT"]["released"] == "2026-02-20"
    assert catalog.names["DAT"]["table_released"] == "2026-03-01"
    assert catalog.names["DAT"]["released_source"] == snapshot.name
    assert catalog.names["BUN"].get("released_source") is None
    facts = sets_cli.set_facts(catalog, "DAT", detail=True)
    assert facts["released"] == "2026-02-20" and facts["digital"] is False
    # list sorts by the corrected date: DAT (02-20) is still after BUN (02-01)
    codes = [row["code"] for row in sets_cli.list_rows(catalog)]
    assert codes.index("BUN") < codes.index("DAT") < codes.index("EVD")

    assert _main(["show", "DAT"], _sources(tree)) == 0
    out = capsys.readouterr().out
    assert (
        f"released: 2026-02-20 (expansion, most common printing date in "
        f"{snapshot.name}; sets.parquet says 2026-03-01)"
    ) in out
    assert _main(["show", "BUN"], _sources(tree)) == 0
    assert "released: 2026-02-01 (expansion, sets.parquet)" in capsys.readouterr().out


# -- list --------------------------------------------------------------------


def test_list_is_the_union_sorted_by_release(tree):
    catalog = sets_cli.build_catalog(_sources(tree))
    rows = sets_cli.list_rows(catalog)
    # overlay index, corpus, training list, local raw data, *_model_* results;
    # NEW and DATX are only table rows; RAWX/NON have no date and go last.
    # res_model_20260101 is no set: RES is not a known code and the folder
    # has no summary.json naming one.
    assert [row["code"] for row in rows] == [
        "COR",
        "MOD",
        "OLD",
        "BUN",
        "DAT",
        "EVD",
        "NON",
        "RAWX",
    ]
    by_code = {row["code"]: row for row in rows}
    assert by_code["OLD"]["in_model"] is True and by_code["MOD"]["in_model"] is True
    assert by_code["BUN"]["in_model"] is False
    assert by_code["BUN"]["overlay_status"] == "ok"
    assert by_code["BUN"]["overlay_built"] == "2026-05-05"
    assert by_code["EVD"]["overlay_status"] == "stale"
    assert by_code["COR"]["overlay_status"] == "missing"
    assert by_code["BUN"]["raw_draft_date"] is None
    assert by_code["DAT"]["raw_draft_date"] is not None
    assert by_code["EVD"]["eval_folder"] == "evd_model_20260420"  # newest
    assert by_code["EVD"]["eval_top1"] == 0.625  # all players, all picks
    assert by_code["EVD"]["eval_marks"] == []  # no summary.json: nothing to flag
    assert by_code["DAT"]["eval_folder"] is None


def test_list_out_of_sample_drops_trained_sets(tree):
    catalog = sets_cli.build_catalog(_sources(tree))
    codes = [row["code"] for row in sets_cli.list_rows(catalog, out_of_sample=True)]
    assert "OLD" not in codes and "MOD" not in codes
    assert codes == ["COR", "BUN", "DAT", "EVD", "NON", "RAWX"]


def test_list_text_table(tree, capsys):
    assert _main(["list"], _sources(tree)) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].split() == [
        "code",
        "name",
        "released",
        "in-model",
        "overlay",
        "17lands-raw",
        "eval",
    ]
    evd = next(line for line in lines if line.startswith("EVD"))
    assert "Evaluated" in evd and "2026-04-01" in evd
    assert "2026-05-05 stale" in evd
    assert evd.endswith("evd_model_20260420 top1=0.625")
    non = next(line for line in lines if line.startswith("NON"))
    assert non.split()[:4] == ["NON", "?", "?", "no"]
    assert "8 sets; shipped model vtest trained on 2 sets" in lines
    # columns line up: every row starts its name at the same offset
    offset = lines[0].index("name")
    assert all(line[offset - 1] == " " for line in lines[1:9])


def test_list_json(tree, capsys):
    assert _main(["list", "--json", "--out-of-sample"], _sources(tree)) == 0
    rows = json.loads(capsys.readouterr().out)
    assert [row["code"] for row in rows][:2] == ["COR", "BUN"]
    dat = next(row for row in rows if row["code"] == "DAT")
    assert dat["name"] == "Has Data" and dat["released"] == "2026-03-01"
    assert dat["in_model"] is False and dat["raw_draft_standard"] is True
    assert dat["raw_draft_path"].endswith(f"draft_data_public.DAT.{FMT}.csv.gz")


# -- show: next steps ---------------------------------------------------------


def test_next_steps_new_set_with_nothing(tree):
    facts, steps = _steps(tree, "NEW")
    assert facts["name"] == "Brand New Set" and facts["overlay"]["status"] == "missing"
    commands = _commands(steps)
    expected_raw = tree[1] / "17lands" / "raw" / f"draft_data_public.NEW.{FMT}.csv.gz"
    assert commands == [
        "PYTHONPATH=. .venv-embed/bin/python scripts/build_app_bundle.py --set NEW",
        _download("NEW"),
        "PYTHONPATH=. .venv/bin/python scripts/eval_set_model.py --set NEW all",
    ]
    # registering the set for training is offered, but not as a required step
    assert steps[3]["optional"] and steps[3]["command"] is None
    assert steps[3]["title"].startswith("Optional, to train on NEW")
    assert any(
        'docs/set_update_runbook.md, section (e) "Update the model"' in line
        for line in steps[3]["lines"]
    )
    assert f"expected local path: {expected_raw}" in steps[1]["lines"]
    # no raw snapshot in this tree: the build step says --fetch is needed
    assert any("--fetch" in line for line in steps[0]["lines"])
    stub = steps[3]["stub"]
    assert stub == [
        '    "NEW": SetSpec("NEW", ("PremierDraft", "TradDraft"), "modern"),'
    ]
    assert any('Insert after "OLD"' in line for line in steps[3]["lines"])
    assert any("assumed" in line for line in steps[3]["lines"])


def test_next_steps_bundled_but_no_data(tree):
    facts, steps = _steps(tree, "BUN")
    assert facts["overlay"]["status"] == "ok" and facts["tracked"] is True
    assert facts["overlay"]["manifest_matches_model"] is True
    assert facts["overlay"]["scryfall_updated_at"] == "2026-05-05T01:02:03+00:00"
    assert _commands(steps) == [
        _download("BUN"),
        "PYTHONPATH=. .venv/bin/python scripts/eval_set_model.py --set BUN all",
    ]


def test_next_steps_data_but_no_eval(tree):
    facts, steps = _steps(tree, "DAT")
    raw = facts["raw_draft"]
    assert [(f["format"], f["standard"], f["sidecar_sha256"]) for f in raw] == [
        (FMT, True, True)
    ]
    assert _commands(steps) == [
        "PYTHONPATH=. .venv/bin/python scripts/eval_set_model.py --set DAT all",
    ]
    private = tree[1] / "eval" / "DAT" / FMT
    assert f"private outputs: {private}" in steps[0]["lines"]
    assert "public outputs:  docs/results/dat_model_<YYYYMMDD>/" in steps[0]["lines"]
    # the plain command stops when the draft file names cards the bundle lacks
    assert any(
        "section (d): --extra-assets and --alias" in line for line in steps[0]["lines"]
    )
    # the stub takes formats from local files and quirks from the curated sidecar
    stub = steps[1]["stub"]
    built = eval("{" + "\n".join(stub) + "}", {"SetSpec": corpus.SetSpec})
    assert built == {
        "DAT": corpus.SetSpec(
            "DAT", (FMT,), "modern", p1p1_missing=True, picks_per_pack=15
        )
    }
    assert all(len(line) <= 88 for line in stub)


def test_next_steps_file_that_is_not_a_draft_format_is_left_out(tree):
    # 17Lands publishes TRK's Premier data as PremierDraftCombined, which also
    # holds ContenderDraft rows. The evaluator refuses that --format name and
    # that file, and corpus.CORPUS has no such format.
    raw_dir = tree[1] / "17lands" / "raw"
    _raw(raw_dir, "BUN", fmt="PremierDraftCombined")
    trad = _raw(raw_dir, "BUN", fmt="TradDraft")
    facts, steps = _steps(tree, "BUN")
    assert [f["format"] for f in facts["raw_draft"]] == [
        "PremierDraftCombined",
        "TradDraft",
    ]
    assert _commands(steps) == [
        "PYTHONPATH=. .venv/bin/python scripts/eval_set_model.py --set BUN "
        "--format TradDraft all",
    ]
    evaluate, train = steps
    left_out = (
        "Left out: the local PremierDraftCombined draft file, whose name is not "
        "a draft format (PremierDraft, TradDraft). See docs/set_update_runbook.md, "
        "section (c)."
    )
    assert left_out in evaluate["lines"] and left_out in train["lines"]
    assert train["stub"] == ['    "BUN": SetSpec("BUN", ("TradDraft",), "modern"),']
    # with only that file the set still has no draft file the tools can take
    trad.unlink()
    _, steps = _steps(tree, "BUN")
    assert _commands(steps) == [
        _download("BUN"),
        "PYTHONPATH=. .venv/bin/python scripts/eval_set_model.py --set BUN all",
    ]
    assert left_out in steps[1]["lines"]
    assert steps[2]["stub"] == [
        '    "BUN": SetSpec("BUN", ("PremierDraft", "TradDraft"), "modern"),'
    ]
    assert any("assumed" in line for line in steps[2]["lines"])


def test_next_steps_evaluated_set_with_stale_bundle(tree):
    facts, steps = _steps(tree, "EVD")
    assert facts["overlay"]["manifest_matches_model"] is False
    assert [r["folder"] for r in facts["results"]] == [
        "evd_model_20260410",
        "evd_model_20260420",
        "evd_oos_20260501",
    ]
    assert facts["creator_grades"] == [
        "someone_evd.tsv",
        "sources/someone/raw_EVD_1.json",
    ]
    assert (
        facts["raw_draft"][0]["sidecar"] and not facts["raw_draft"][0]["sidecar_sha256"]
    )
    # rebuild for the manifest mismatch; data and results exist, so no more
    assert _commands(steps) == [
        "PYTHONPATH=. .venv-embed/bin/python scripts/build_app_bundle.py --set EVD",
    ]
    assert "manifest hash does not match" in steps[0]["title"]


def test_next_steps_in_model_set_needs_nothing(tree):
    facts, steps = _steps(tree, "OLD")
    assert facts["in_model"] is True and facts["model_formats"] == [FMT, "TradDraft"]
    assert facts["in_corpus"] is True
    assert _commands(steps) == []
    assert [s["command"] for s in steps] == [_download("OLD")]
    assert steps[0]["title"].startswith("Optional")


def test_next_steps_draft_file_kept_elsewhere(tree, tmp_path):
    extra = tmp_path / "kept elsewhere"  # a space: the command must quote it
    path = _raw(extra, "BUN", fmt="TradDraft")
    facts, steps = _steps(tree, "BUN", extra_raw_dirs=(extra,))
    assert facts["raw_draft"][0]["standard"] is False
    command = _commands(steps)[0]
    assert command == (
        "PYTHONPATH=. .venv/bin/python scripts/eval_set_model.py --set BUN "
        f"--format TradDraft all --drafts '{path}'"
    )
    assert shlex.split(command)[-2:] == ["--drafts", str(path)]
    assert not any("run_17lands_download" in (s["command"] or "") for s in steps)


def test_held_out_and_excluded_sets_get_no_stub(tree):
    facts, steps = _steps(tree, "HELD")
    assert facts["eval_only"] is True
    assert "stub" not in steps[-1] and "EVAL_ONLY" in steps[-1]["title"]
    facts, steps = _steps(tree, "ODD")
    assert facts["excluded"] == "two picks per row"
    assert "stub" not in steps[-1] and "EXCLUDED" in steps[-1]["title"]


def test_held_out_set_the_shipped_model_trained_on_says_so(tree, capsys):
    """corpus.EVAL_ONLY and the model's training list can disagree (MSH)."""
    sources = _sources(tree, eval_only=frozenset({"HELD", "MOD"}))
    catalog = sets_cli.build_catalog(sources)
    facts = sets_cli.set_facts(catalog, "MOD", detail=True)
    assert facts["eval_only"] and facts["in_model"] and facts["held_out_conflict"]
    steps = sets_cli.next_steps(facts, catalog)
    assert "in-sample for the shipped model" in steps[-1]["title"]
    assert not any("eval_set_model" in (s["command"] or "") for s in steps)

    assert _main(["show", "MOD"], sources) == 0
    out = capsys.readouterr().out
    lines = [line for line in out.splitlines() if "EVAL_ONLY: yes" in line]
    assert lines == [
        "  corpus.EVAL_ONLY: yes. The registry marks MOD held out, but the "
        "shipped model was trained on it, so MOD is in-sample for the shipped "
        "model."
    ]
    assert "held out from training" not in out and "(held out)" not in out

    # a held-out set the model did not train on keeps the plain wording
    assert _main(["show", "HELD"], sources) == 0
    out = capsys.readouterr().out
    assert "corpus.EVAL_ONLY: yes (held out from training)" in out
    assert "in-sample" not in out


def test_shipped_model_is_the_last_tag_with_a_scorer(tree, capsys):
    """Between exporting a new tag and removing the old one, as the app picks."""
    repo, _ = tree
    # index.json still names vtest; v2_new trained on BUN as well
    _model(repo, "w2_new", [["OLD", FMT], ["BUN", FMT]], manifest_hash=STALE_HASH)
    # sorts last but has no scorer.onnx: not an exported model
    _model(repo, "x3_partial", [["DAT", FMT]], scorer=False)
    catalog = sets_cli.build_catalog(_sources(tree))
    assert catalog.model["tag"] == "w2_new"
    assert sorted(catalog.model["trained"]) == ["BUN", "OLD"]
    notes = [n for n in catalog.notes if "model_id" in n]
    assert len(notes) == 1
    assert "names vtest, but the shipped model is w2_new" in notes[0]

    facts, steps = _steps(tree, "BUN")
    assert facts["in_model"] is True and facts["model_tag"] == "w2_new"
    # in-sample for the shipped model: no out-of-sample evaluation is offered
    assert not any("eval_set_model" in (s["command"] or "") for s in steps)
    # its bundle was built for vtest's manifest, so it reads as stale
    assert facts["overlay"]["status"] == "stale"
    assert sets_cli.set_facts(catalog, "MOD")["in_model"] is False

    assert _main(["list"], _sources(tree)) == 0
    out = capsys.readouterr().out
    assert "shipped model w2_new trained on 2 sets" in out
    assert out.count("note:") == 1 and "names vtest" in out


def test_no_tag_with_a_scorer_means_no_model(tree):
    repo, _ = tree
    (repo / "electron/resources/draftfm/model/vtest/scorer.onnx").unlink()
    catalog = sets_cli.build_catalog(_sources(tree))
    assert catalog.model is None
    assert any("scorer.onnx" in note for note in catalog.notes)
    assert sets_cli.set_facts(catalog, "OLD")["in_model"] is None


def _summary(repo, folder, **payload):
    _write_json(repo / "docs" / "results" / folder / "summary.json", payload)


def test_results_are_tied_to_their_model_and_sample(tree, capsys):
    repo, _ = tree
    # eval_set_model.py labels a tag by dropping its v<date>_ prefix
    assert sets_cli.model_label("vtest") == "DraftFM-vtest"
    assert sets_cli.model_label("v20260809_final_d256") == "DraftFM-final-d256"
    _summary(repo, "evd_model_20260410", set="EVD", model="DraftFM-vtest")
    catalog = sets_cli.build_catalog(_sources(tree))
    first, second = [r for r in catalog.results["EVD"] if r["kind"] == "model"]
    # an old summary: model named, sample not recorded
    assert (first["model"], first["sample"]) == ("DraftFM-vtest", None)
    assert (first["in_sample"], first["other_model"]) == (None, False)
    # no summary.json at all
    assert (second["model"], second["in_sample"], second["other_model"]) == (
        None,
        None,
        None,
    )
    assert sets_cli.set_facts(catalog, "EVD")["eval_counts"] is True

    # the newest result is another model's, and in-sample for that model
    _summary(
        repo,
        "evd_model_20260420",
        set="EVD",
        format=FMT,
        sample="in-sample",
        model="DraftFM-old (in-sample)",
        model_tag="v1_old",
    )
    # the older one is the shipped model's and says out-of-sample
    _summary(
        repo,
        "evd_model_20260410",
        set="EVD",
        sample="out-of-sample",
        model="DraftFM-vtest",
        model_tag="vtest",
    )
    catalog = sets_cli.build_catalog(_sources(tree))
    facts = sets_cli.set_facts(catalog, "EVD", detail=True)
    assert facts["eval"]["folder"] == "evd_model_20260410"  # the one that counts
    assert facts["eval_counts"] is True
    assert sets_cli.result_marks(facts["results"][1]) == ["in-sample", "model v1_old"]
    assert _main(["show", "EVD"], _sources(tree)) == 0
    out = capsys.readouterr().out
    assert "[DraftFM-vtest (vtest); out-of-sample]" in out
    assert (
        "[DraftFM-old (v1_old): NOT the shipped model; "
        "in-sample: NOT an out-of-sample result]"
    ) in out

    # with only the other model's result left, the evaluation is offered again
    _summary(repo, "evd_model_20260410", set="EVD", model="DraftFM-old")
    facts, steps = _steps(tree, "EVD")
    assert facts["eval_counts"] is False
    evaluate = next(s for s in steps if "eval_set_model" in (s["command"] or ""))
    assert any("evd_model_20260420 does not count" in x for x in evaluate["lines"])
    assert _main(["list"], _sources(tree)) == 0
    evd = next(x for x in capsys.readouterr().out.splitlines() if x.startswith("EVD"))
    assert evd.endswith("evd_model_20260420 top1=0.625 [in-sample, model v1_old]")

    # a checkpoint hash decides when both sides record one: two exports can
    # share a label, and a tag folder can be re-exported under the same name
    _model(repo, "vtest", [["OLD", FMT]], checkpoint_sha256="c" * 64)
    _summary(repo, "evd_model_20260420", model="DraftFM-vtest", model_tag="vtest")
    _summary(
        repo,
        "evd_model_20260410",
        model="DraftFM-vtest",
        model_tag="vtest",
        checkpoint_sha256="d" * 64,
    )
    catalog = sets_cli.build_catalog(_sources(tree))
    first, second = [r for r in catalog.results["EVD"] if r["kind"] == "model"]
    assert (first["other_model"], second["other_model"]) == (True, False)


def test_results_folder_is_a_set_only_when_something_says_so(tree):
    repo, _ = tree
    results = repo / "docs" / "results"
    (results / "draftfm_model_20270101").mkdir()  # not a set code
    (results / "new_model_20270102").mkdir()  # NEW is a known set code
    _summary(repo, "anything_model_20270103", set="sum", sample="out-of-sample")
    catalog = sets_cli.build_catalog(_sources(tree))
    codes = catalog.repo_codes()
    assert "DRAFTFM" not in codes and "RES" not in codes and "ANYTHING" not in codes
    assert {"NEW", "SUM"} <= codes
    assert sets_cli.set_facts(catalog, "SUM")["eval"]["folder"] == (
        "anything_model_20270103"
    )
    assert _main(["show", "draftfm"], _sources(tree)) == 2


def test_non_draft_and_unreleased_sets_get_a_caveat_not_numbers(tree, capsys):
    # NEW released 2026-12-01: out today, not yet out on an earlier day
    facts, steps = _steps(tree, "NEW", today="2026-11-30")
    assert facts["unreleased"] is True
    (caveat,) = sets_cli.step_caveats(facts)
    assert "NEW is not released yet (2026-12-01)" in caveat
    catalog = sets_cli.build_catalog(_sources(tree))
    assert sets_cli.set_facts(catalog, "NEW", today=TODAY)["unreleased"] is False
    # no clock is read below main(): without a date nothing is unreleased
    assert _steps(tree, "NEW")[0]["unreleased"] is False

    # before release, sealing a forecast is offered first and is optional
    seal = steps[0]
    assert seal["optional"] and seal["title"].startswith("Optional, before release")
    assert seal["command"] == (
        "PYTHONPATH=. .venv/bin/python scripts/fetch_set_cards.py --set NEW --count"
    )
    assert any(
        'section (g) "Seal a forecast before release"' in x for x in seal["lines"]
    )
    assert _commands(steps) == _commands(_steps(tree, "NEW")[1])
    released = _steps(tree, "NEW", today=TODAY)[1]
    assert not any("fetch_set_cards" in (s["command"] or "") for s in released)

    # DATX is a token set with no draft data; DAT's type does not matter
    # once the repo holds draft files for it
    facts, _ = _steps(tree, "DATX")
    assert facts["draftable"] is False
    (caveat,) = sets_cli.step_caveats(facts)
    assert "DATX as a token set, not a draft set" in caveat
    assert _steps(tree, "DAT")[0]["draftable"] is True
    assert _steps(tree, "NON")[0]["draftable"] is None  # no Scryfall type known
    assert sets_cli.step_caveats(_steps(tree, "NON")[0]) == []

    early = "2026-11-30"
    assert sets_cli.main(["show", "NEW"], sources=_sources(tree), today=early) == 0
    steps = capsys.readouterr().out.split("\nNext steps\n")[1]
    assert steps.startswith("  note: NEW is not released yet (2026-12-01)")
    assert "1. " not in steps and "nothing required" not in steps
    assert "  - Build the overlay bundle" in steps
    assert _main(["show", "NEW"], _sources(tree)) == 0
    steps = capsys.readouterr().out.split("\nNext steps\n")[1]
    assert "note:" not in steps and "  1. Build the overlay bundle" in steps

    assert _main(["show", "DATX", "--json"], _sources(tree)) == 0
    payload = json.loads(capsys.readouterr().out)
    assert len(payload["caveats"]) == 1 and payload["draftable"] is False


def test_bundle_step_asks_for_arena_ids_when_the_snapshot_has_none(tree):
    _, data = tree
    cards = [
        _card("new", "Brand New Set", "2026-12-01", name="A"),
        _card("new", "Brand New Set", "2026-12-01", name="B"),
        _card("has", "Has Arena Ids", "2026-12-01", arena_id=5),
    ]
    snapshot = _snapshot(data, cards)
    facts, steps = _steps(tree, "NEW")
    assert facts["snapshot"]["printings"] == 2 and facts["snapshot"]["arena_id"] == 0
    assert steps[0]["command"] == (
        "PYTHONPATH=. .venv-embed/bin/python scripts/build_app_bundle.py "
        "--set NEW --arena-ids PATH"
    )
    (line,) = steps[0]["lines"]
    assert f"{snapshot.name} has no Arena id for any NEW card" in line
    assert "electron/docs/RELEASE.md" in line
    _, steps = _steps(tree, "HAS")
    assert steps[0]["command"].endswith("build_app_bundle.py --set HAS")
    assert steps[0]["lines"] == []


def test_download_command_matches_the_downloader_parser(tree):
    """The printed flags are the downloader's own, and ask for drafts only."""
    path = REPO / "scripts" / "run_17lands_download.py"
    spec = importlib.util.spec_from_file_location("run_17lands_download", path)
    downloader = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(downloader)
    _, steps = _steps(tree, "NEW")
    command = next(s["command"] for s in steps if "download" in (s["command"] or ""))
    words = shlex.split(command)
    script = str(path.relative_to(REPO))
    assert words[:3] == ["PYTHONPATH=.", ".venv/bin/python", script]
    args = downloader.create_parser().parse_args(words[3:])
    assert args.sets == ["NEW"] and args.types == ["draft"]
    assert args.ratings is False and not args.corpus and not args.dry_run


def test_show_text_output(tree, capsys):
    assert _main(["show", "dat"], _sources(tree)) == 0
    out = capsys.readouterr().out
    assert out.startswith("DAT  Has Data\n")
    assert "released: 2026-03-01 (expansion, sets.parquet)" in out
    assert "shipped model vtest: NOT trained on DAT (out of sample)" in out
    assert "cards: 250 (300 Arena grpIds), picks per pack: 14" in out
    assert f"manifest hash {MODEL_HASH[:12]} matches model: yes" in out
    assert "Scryfall stamp: 2026-05-05T01:02:03+00:00 (cards.json)" in out
    assert "2.0 KB" in out and ".meta.json sidecar with sha256" in out
    assert f"raw draft TradDraft: missing ({tree[1]}" in out
    steps = out.split("\nNext steps\n")[1]
    assert steps.index("1. Run the out-of-sample evaluation") < steps.index(
        "- Optional, to train on DAT"
    )
    assert "2. " not in steps and "note:" not in steps
    assert '"DAT": SetSpec(' in steps


def test_show_json(tree, capsys):
    assert _main(["show", "BUN", "--json"], _sources(tree)) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["code"] == "BUN" and payload["in_model"] is False
    assert len(payload["next_steps"]) == 3


def test_show_unknown_code_exits_2_with_did_you_mean(tree, capsys):
    assert _main(["show", "brand"], _sources(tree)) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "unknown set code 'BRAND'" in captured.err
    assert "did you mean: NEW" in captured.err

    # no substring match: fall back to near spellings of known codes
    assert _main(["show", "DAY"], _sources(tree)) == 2
    assert "did you mean: DAT" in capsys.readouterr().err

    assert _main(["show", "QQQQ"], _sources(tree)) == 2
    err = capsys.readouterr().err
    assert "did you mean" not in err and "find TEXT" in err


# -- degraded inputs ----------------------------------------------------------


def test_missing_data_root_degrades_to_repo_facts(tree, tmp_path, capsys):
    repo, _ = tree
    sources = sets_cli.sources_for(repo, tmp_path / "no-such-root")
    assert _main(["list"], sources) == 0
    out = capsys.readouterr().out
    rows = [line.split() for line in out.splitlines()]
    assert ["BUN", "?", "?", "no", "2026-05-05", "-", "-"] in rows
    notes = [line for line in out.splitlines() if line.startswith("note:")]
    assert len(notes) == 1 and "no-such-root not found" in notes[0]

    assert _main(["show", "BUN"], sources) == 0
    out = capsys.readouterr().out
    assert out.startswith("BUN  (name unknown)\n")
    assert "run_17lands_download.py --sets BUN" in out
    assert _main(["find", "bun"], sources) == 0
    assert capsys.readouterr().out.splitlines()[1].split()[:2] == ["BUN", "?"]


def test_missing_or_broken_parquet_is_one_note(tree, capsys):
    repo, data = tree
    parquet = data / "processed" / "sets.parquet"
    parquet.write_bytes(b"not a parquet file")
    assert _main(["list", "--json"], _sources(tree)) == 0
    captured = capsys.readouterr()
    assert {row["name"] for row in json.loads(captured.out)} == {None}
    assert captured.err.count("note:") == 1 and "could not read" in captured.err
    parquet.unlink()
    table, note = sets_cli.load_sets_table(parquet)
    assert table == {} and "not found" in note


@pytest.mark.parametrize(
    "payload, problem",
    [
        ({"sets": ["OLD", "BUN"]}, "sets is a list, not an object"),
        ({"sets": {"OLD": "yes", "BUN": {}}}, "entries that are not objects: OLD"),
        (
            {"sets": {"BUN": {"built_at": 20260505, "manifest_hash": 7}}},
            "fields that are not text: BUN.built_at, BUN.manifest_hash",
        ),
        ({"model_id": 3, "sets": {}}, "model_id is not text"),
        (["not", "an", "object"], "is not a JSON object"),
    ],
)
def test_malformed_index_json_is_one_note(tree, capsys, payload, problem):
    repo, _ = tree
    index = repo / "electron" / "resources" / "draftfm" / "sets" / "index.json"
    index.write_text(json.dumps(payload))
    for argv in (["list"], ["show", "BUN"], ["find", "bun"], ["show", "OLD"]):
        assert _main(argv, _sources(tree)) == 0
        notes = [x for x in capsys.readouterr().out.splitlines() if "note:" in x]
        assert len(notes) == 1 and "index.json" in notes[0] and problem in notes[0]
    # the bundle files are still on disk, so the set reads as not indexed
    catalog = sets_cli.build_catalog(_sources(tree))
    assert sets_cli.set_facts(catalog, "OLD")["overlay"]["status"] == "not in index"


def test_invalid_json_index_degrades_without_a_note(tree, capsys):
    repo, _ = tree
    index = repo / "electron" / "resources" / "draftfm" / "sets" / "index.json"
    index.write_text("{not json")
    assert _main(["list"], _sources(tree)) == 0
    assert "note:" not in capsys.readouterr().out


def test_missing_model_meta_means_unknown_training_list(tree, capsys):
    repo, _ = tree
    (repo / "electron/resources/draftfm/model/vtest/meta.json").unlink()
    facts, steps = _steps(tree, "BUN")
    assert facts["in_model"] is None
    assert not any("eval_set_model" in (s["command"] or "") for s in steps)
    assert _main(["list"], _sources(tree)) == 0
    out = capsys.readouterr().out
    lines = out.splitlines()
    bun = next(line for line in lines if line.startswith("BUN"))
    assert bun[lines[0].index("in-model") :].split()[0] == "?"
    assert "training list is unknown" in out


# -- online, wiring, startup ---------------------------------------------------


def test_online_adds_newer_sets_and_arena_codes(tree, capsys):
    seen = []

    def opener(request, timeout):
        seen.append((request.full_url, dict(request.header_items()), timeout))
        payload = {
            "data": [
                {"code": "fut", "name": "Future Set", "released_at": "2027-05-01"},
                {"code": "sfx", "name": "Scryfall Name", "arena_code": "non"},
                {"code": "bun", "name": "must not replace the local row"},
            ]
        }
        return io.BytesIO(json.dumps(payload).encode())

    sources = _sources(tree)
    assert _main(["find", "future", "--online"], sources, opener=opener) == 0
    assert capsys.readouterr().out.splitlines()[1].split()[0] == "FUT"
    ((url, headers, _),) = seen
    assert url == "https://api.scryfall.com/sets"
    assert headers == {
        "User-agent": "mtga-sets-lookup/1.0",
        "Accept": "application/json",
    }

    catalog = sets_cli.build_catalog(sources, online=True, opener=opener)
    assert catalog.names["BUN"]["name"] == "Bundled Only"
    # the overlay's NON is Scryfall's SFX: found through the Arena code
    facts = sets_cli.set_facts(catalog, "NON")
    assert (facts["name"], facts["scryfall_code"]) == ("Scryfall Name", "SFX")
    assert sets_cli.find_sets(catalog, "non")[0]["code"] == "NON"


def test_online_failure_is_a_note_not_a_crash(tree, capsys):
    def opener(request, timeout):
        raise OSError("offline")

    assert _main(["find", "bun", "--online"], _sources(tree), opener=opener) == 0
    assert "note: --online lookup failed (OSError: offline)" in capsys.readouterr().out


def test_default_sources_follow_paths_and_registries():
    sources = sets_cli.default_sources()
    assert sources.repo_root == REPO
    assert sources.data_root == paths.DATA_ROOT
    assert sources.sets_parquet == paths.SCRYFALL_SETS_PARQUET
    assert sets_cli.raw_draft_path(sources, "TRK", FMT) == paths.raw_dataset_path(
        "draft", "TRK", FMT
    )
    assert sources.set_assets_dir / "TRK.npz" == paths.set_assets_path("TRK")
    assert sources.curated_draft_dir == paths.curated_path("draft", "X", FMT).parent
    assert sources.corpus == corpus.CORPUS
    assert sources.eval_only == corpus.EVAL_ONLY
    # the standard-layout helper and paths.py agree on everything else too
    assert (
        sets_cli.sources_for(
            REPO,
            paths.DATA_ROOT,
            **{
                key: getattr(sources, key)
                for key in ("corpus", "eval_only", "excluded", "tracked", "formats")
            },
        )
        == sources
    )


def test_real_repo_smoke_and_no_heavy_imports(tmp_path):
    """The real registries load without PYTHONPATH, torch or onnxruntime."""
    code = (
        "import importlib.util, sys\n"
        f"spec = importlib.util.spec_from_file_location('sets_cli', {str(SCRIPT)!r})\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "sys.modules['sets_cli'] = mod\n"
        "spec.loader.exec_module(mod)\n"
        "status = mod.main(['list', '--out-of-sample'])\n"
        "heavy = {'torch', 'onnxruntime'} & set(sys.modules)\n"
        "sys.exit(status or (3 if heavy else 0))\n"
    )
    env = {**os.environ, "MTGA_DATA_ROOT": str(tmp_path)}
    env.pop("PYTHONPATH", None)  # the script puts the repo root on sys.path
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        cwd=tmp_path,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[0].split()[0] == "code"
    assert "not found" in result.stdout  # tmp data root has no sets table
