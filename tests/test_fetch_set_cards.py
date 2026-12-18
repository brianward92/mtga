"""scripts/fetch_set_cards.py: paging, merging and the count report.

Every response is a stub, so nothing touches the network. The last test reads
the private FRA inputs and is skipped on a machine that lacks them.
"""

import hashlib
import importlib
import io
import itertools
import json
import sys
import urllib.error
from pathlib import Path
from urllib.parse import quote_plus

import pytest

from scripts import fetch_set_cards as fetch

REPO = Path(__file__).resolve().parents[1]
FRA_INPUTS = REPO / "data/forecast_20260919/inputs"
# cards_sha256 in paper/data/followup_20260920/forecast_manifest.json
FRA_CARDS_SHA = "b6ec996526299ac0b4ede83b9a28460b5e965102e81d176ba9a3616d9ea487aa"
EXTRA = "spg=set:spg date:2027-02-05"
SPG_QUERY = "set:spg date:2027-02-05 lang:en"


def sha(blob):
    return hashlib.sha256(blob).hexdigest()


def card(name, number, code="tst", rarity="common", **extra):
    return {
        "object": "card",
        "id": f"{code}-{number}",
        "name": name,
        "lang": "en",
        "set": code,
        "collector_number": str(number),
        "rarity": rarity,
        "type_line": "Creature",
        "released_at": "2027-02-05",
        "booster": False,
        **extra,
    }


MAIN_CARDS = [
    card("Alpha", 1, booster=True),
    card("Beta", 2, rarity="uncommon", booster=True),
    card("Gamma", 3, rarity="rare", booster=True),
    card("Delta // Epsilon", 5, rarity="mythic", booster=True),
    # A promo printing of Gamma with a raised rarity and no booster flag.
    card("Gamma", 6, rarity="mythic", booster=None),
]
GUEST_CARDS = [card("Guest", 40, code="spg", rarity="mythic")]
SET_OBJECT = {
    "object": "set",
    "code": "tst",
    "name": "Test Set",
    "set_type": "expansion",
    "released_at": "2027-02-05",
    "card_count": 5,
}


def listing(query, cards, size):
    """{url: payload} for one search, split into pages linked by next_page."""
    chunks = [cards[i : i + size] for i in range(0, len(cards), size)]
    urls = [fetch.search_url(query)] + [
        f"{fetch.SEARCH_URL}?order=set&page={n}&q={quote_plus(query)}&unique=prints"
        for n in range(2, len(chunks) + 1)
    ]
    pages = {}
    for i, chunk in enumerate(chunks):
        more = i + 1 < len(chunks)
        payload = {"object": "list", "total_cards": len(cards), "has_more": more}
        if more:
            payload["next_page"] = urls[i + 1]
        pages[urls[i]] = {**payload, "data": chunk}
    return pages


def replies(main=MAIN_CARDS, guests=GUEST_CARDS, size=2):
    return {
        fetch.set_url("TST"): SET_OBJECT,
        **listing("set:tst lang:en", main, size),
        **listing(SPG_QUERY, guests, size),
    }


class Stub:
    """A transport that answers from a dict and records every URL asked for."""

    def __init__(self, answers):
        self.answers = answers
        self.urls = []

    def __call__(self, url):
        self.urls.append(url)
        if url not in self.answers:
            body = {"object": "error", "status": 404, "details": "No cards found."}
            return {"status": 404, "body": json.dumps(body).encode()}
        answer = self.answers[url]
        if isinstance(answer, int):
            return {"status": answer, "body": b"<html>busy</html>"}
        body = json.dumps(answer, separators=(",", ":")).encode()
        return {"status": 200, "body": body, "etag": 'W/"tag"', "last_modified": None}


def clock():
    ticks = itertools.count()
    return lambda: f"2027-01-20T12:00:{next(ticks):02d}+00:00"


def run(out, stub, *argv, sleeps=None, extra=EXTRA):
    sleeps = [] if sleeps is None else sleeps
    args = ["--set", "tst", "--out-dir", str(out), *argv]
    if extra:
        args += ["--extra", extra]
    return fetch.main(args, get=stub, sleep=sleeps.append, now=clock())


def test_urls_have_the_shape_of_the_fra_sidecars():
    base = "https://api.scryfall.com/cards/search?q="
    assert fetch.build_queries("FRA", ["spg=set:spg date:2026-10-02"]) == [
        ("main", "set:fra lang:en"),
        ("spg", "set:spg date:2026-10-02 lang:en"),
    ]
    assert fetch.search_url("set:fra lang:en") == (
        base + "set%3Afra+lang%3Aen&unique=prints&order=set"
    )
    assert fetch.search_url("set:spg date:2026-10-02 lang:en") == (
        base + "set%3Aspg+date%3A2026-10-02+lang%3Aen&unique=prints&order=set"
    )
    assert fetch.set_url("FRA") == "https://api.scryfall.com/sets/fra"
    assert fetch.page_name("FRA", "main", 2) == "fra_page2.json"
    assert fetch.page_name("FRA", "spg", 1) == "fra_spg_page1.json"


def test_queries_are_english_and_labels_are_file_safe():
    assert fetch.english_query("  set:spg   date:2027-02-05 ") == SPG_QUERY
    for text in ("set:spg lang:ja", "lang:en set:spg", "(set:spg -lang:de)", " "):
        with pytest.raises(ValueError, match="names a language|empty query"):
            fetch.english_query(text)
    assert fetch.parse_extra("spg = set:spg cn>=5") == ("spg", "set:spg cn>=5")
    for text in ("set:spg", "SPG=set:spg", "a b=set:spg", "main=set:spg", "spg="):
        with pytest.raises(ValueError, match="LABEL=QUERY"):
            fetch.parse_extra(text)
    with pytest.raises(ValueError, match="used twice"):
        fetch.build_queries("TST", ["spg=set:spg", "spg=set:plst"])
    assert fetch.set_code(" nau ") == "NAU"
    for text in ("nau or set:fra", "n", "nau;", ""):
        with pytest.raises(ValueError, match="set code"):
            fetch.set_code(text)


def test_pages_are_followed_saved_and_merged_in_request_order(tmp_path, capsys):
    out, stub, sleeps = tmp_path / "inputs", Stub(replies()), []
    assert run(out, stub, "--delay", "0.5", sleeps=sleeps) == 0

    # One set request, three main pages and one guest page, in that order.
    main_urls = list(listing("set:tst lang:en", MAIN_CARDS, 2))
    assert stub.urls == [
        fetch.set_url("TST"),
        *main_urls,
        fetch.search_url(SPG_QUERY),
    ]
    assert sleeps == [0.5] * 4  # a wait before every request but the first
    names = ["tst_page1.json", "tst_page2.json", "tst_page3.json", "tst_spg_page1.json"]
    saved = ["tst_set.json", *names]
    assert sorted(p.name for p in out.iterdir()) == sorted(
        [*saved, *(n + ".meta.json" for n in saved)]
        + ["tst_cards.json", "tst_card_counts.csv", "tst_fetch_summary.json"]
    )

    # Pages are kept as received, each with a sidecar.
    for index, (name, url) in enumerate(zip(saved, stub.urls)):
        body = (out / name).read_bytes()
        assert json.loads(body) == stub.answers[url]
        assert json.loads((out / f"{name}.meta.json").read_text()) == {
            "url": url,
            "fetched_at": f"2027-01-20T12:00:{index:02d}+00:00",
            "sha256": sha(body),
            "bytes": len(body),
            "etag": 'W/"tag"',
            "last_modified": None,
        }

    # The merged list is every card in request order, in the FRA file's layout.
    merged = (out / "tst_cards.json").read_text()
    assert merged == json.dumps(MAIN_CARDS + GUEST_CARDS, indent=2) + "\n"

    text = (out / "tst_fetch_summary.json").read_text()
    summary = json.loads(text)
    assert str(tmp_path) not in text and str(Path.home()) not in text
    assert summary["set"] == "TST" and summary["set_name"] == "Test Set"
    assert (summary["set_released_at"], summary["set_card_count"]) == ("2027-02-05", 5)
    assert summary["mode"] == "fetch" and summary["delay_seconds"] == 0.5
    assert summary["user_agent"] == fetch.USER_AGENT and summary["requests"] == 5
    assert summary["first_fetched_at"] == "2027-01-20T12:00:00+00:00"
    assert summary["last_fetched_at"] == "2027-01-20T12:00:04+00:00"
    assert summary["cards_sha256"] == sha(merged.encode())
    assert summary["counts_sha256"] == sha((out / "tst_card_counts.csv").read_bytes())
    assert summary["script_sha256"] == sha(Path(fetch.__file__).read_bytes())
    assert (summary["n_records"], summary["n_unique"]) == (6, 5)
    assert summary["n_by_set"] == {"tst": 5, "spg": 1}
    assert summary["scored_names_by_set"] == {"tst": 4, "spg": 1}
    main, guests = summary["queries"]
    assert (main["label"], main["query"]) == ("main", "set:tst lang:en")
    assert (main["total_cards"], main["cards"]) == (5, 5)
    assert [p["file"] for p in main["pages"]] == names[:3]
    assert [p["cards"] for p in main["pages"]] == [2, 2, 1]
    assert [p["url"] for p in main["pages"]] == main_urls
    assert main["pages"][1]["sha256"] == sha((out / "tst_page2.json").read_bytes())
    assert (guests["label"], guests["cards"]) == ("spg", 1)
    assert summary["set_object"]["sha256"] == sha((out / "tst_set.json").read_bytes())

    report = capsys.readouterr().out
    assert "TST  Test Set  released 2027-02-05" in report
    assert "Scryfall's set object counts 5 cards." in report
    assert "tst collector numbers 1 to 6: 1 missing (4)" in report
    assert "booster flag: 4 of 6 printings are marked." in report
    assert f"tst_cards.json holds 6 records, sha256 {summary['cards_sha256']}" in report


def test_count_report_separates_printings_names_and_scored_names(tmp_path):
    rows = fetch.count_rows(MAIN_CARDS + GUEST_CARDS, "TST")
    assert [tuple(row[c] for c in fetch.COUNT_COLUMNS) for row in rows] == [
        ("tst", "common", "yes", 1, 1, 1),
        ("tst", "uncommon", "yes", 1, 1, 1),
        ("tst", "rare", "yes", 1, 1, 1),
        ("tst", "mythic", "yes", 1, 1, 1),
        # Gamma's promo is a printing and a name here, but its forecast
        # record is the rare base printing.
        ("tst", "mythic", "unknown", 1, 1, 0),
        ("spg", "mythic", "no", 1, 1, 1),
    ]
    assert sum(row["scored_names"] for row in rows) == 5
    assert fetch.counts_csv(rows).splitlines()[:2] == [
        "set,rarity,booster,printings,names,scored_names",
        "tst,common,yes,1,1,1",
    ]
    assert fetch.missing_numbers(MAIN_CARDS + GUEST_CARDS, "TST") == [4]
    assert fetch.missing_numbers(GUEST_CARDS, "TST") == []
    lettered = card("Zeta", "7a", type_line="", rarity=None)
    assert fetch.missing_numbers([*MAIN_CARDS, lettered], "TST") == [4]
    assert fetch.incomplete_records([*MAIN_CARDS, lettered]) == [
        {"name": "Zeta", "id": "tst-7a", "missing": ["rarity", "type_line"]}
    ]
    assert fetch.count_rows([lettered], "TST")[0]["rarity"] == "unknown"


def test_scored_printings_follow_the_forecast_scripts_rule():
    scripts = str(REPO / "scripts")
    sys.path.insert(0, scripts)  # the forecast script imports its siblings by name
    try:
        scorer = importlib.import_module("score_set_forecast")
    finally:
        sys.path.remove(scripts)
    cards = [
        card("Gamma", 6, rarity="mythic"),
        card("Gamma", 3, rarity="rare"),
        card("Gamma", 30, code="spg", rarity="mythic"),
        card("Lettered", "12s"),
        card("Lettered", 300),
        card("GUEST", 9, code="spg"),
        card("Guest", 2, code="spg"),
        card("Twin", 8, id="b"),
        card("Twin", 8, id="a"),
    ]
    chosen = fetch.scored_printings(cards, "TST")
    assert {name: c["id"] for name, c in chosen.items()} == {
        "gamma": "tst-3",  # the main set's lowest number, not the promo or guest
        "lettered": "tst-300",  # a whole number before a lettered one
        "guest": "spg-2",  # names are compared without case
        "twin": "a",  # the id breaks a tie
    }
    assert [chosen[name] for name in sorted(chosen)] == (
        scorer.canonical_records(cards, "TST")
    )


def test_a_listing_that_does_not_add_up_is_refused(tmp_path):
    out = tmp_path / "inputs"

    def attempt(answers, match, error=ValueError, **kwargs):
        with pytest.raises(error, match=match):
            run(out, Stub(answers), **kwargs)
        assert not out.exists()

    first, second, third = listing("set:tst lang:en", MAIN_CARDS, 2)
    good = replies()

    # A page fewer than Scryfall reported, and a count that moved mid-fetch.
    short = {**good, second: {**good[second], "has_more": False}}
    attempt(short, "reported 5 cards and the pages hold 4")
    moved = {**good, third: {**good[third], "total_cards": 6}}
    attempt(moved, "reported 5, 6 cards and the pages hold 5")

    # The same printing in two queries, a foreign record, a record with no id.
    attempt(replies(guests=[MAIN_CARDS[0]]), "tst-1 .Alpha. appears twice")
    attempt(replies(guests=[card("Gast", 41, code="spg", lang="de")]), "non-English")
    attempt(replies(guests=[{**GUEST_CARDS[0], "id": ""}]), "a record without id")

    # Paging that cannot be trusted.
    endless = {**good, third: {**good[third], "has_more": True, "next_page": first}}
    attempt(endless, "does not end", fetch.FetchError)
    blind = {
        **good,
        second: {k: v for k, v in good[second].items() if k != "next_page"},
    }
    attempt(blind, "has_more is set with no next_page", fetch.FetchError)
    away = {**good, first: {**good[first], "next_page": "https://example.com/x?page=2"}}
    attempt(away, "next_page leaves the search endpoint", fetch.FetchError)
    attempt({**good, second: 503}, "HTTP 503 from", fetch.FetchError)
    attempt(
        {**good, second: {"object": "card"}}, "did not return a list", fetch.FetchError
    )

    # No such set, and a query with no cards.
    absent = {k: v for k, v in good.items() if k != fetch.set_url("TST")}
    attempt(absent, "Scryfall has no set TST: No cards found.", fetch.FetchError)
    empty = {k: v for k, v in good.items() if k != fetch.search_url(SPG_QUERY)}
    attempt(empty, "no cards match 'set:spg date:2027-02-05 lang:en'", fetch.FetchError)


def test_requests_stay_on_scryfall_and_at_least_100_ms_apart(tmp_path):
    stub = Stub(replies())
    with pytest.raises(ValueError, match="at least 0.1 s apart, got 0.05"):
        run(tmp_path / "inputs", stub, "--delay", "0.05")
    assert stub.urls == []
    with pytest.raises(fetch.FetchError, match="refusing a request outside"):
        fetch.read_page(stub, "https://example.com/cards/search?q=x")
    assert stub.urls == []
    assert fetch.DEFAULT_DELAY >= fetch.MIN_DELAY == 0.1

    waits, calls = [], []
    get = fetch.spaced(calls.append, 0.1, waits.append)
    for url in ("a", "b", "c"):
        get(url)
    assert calls == ["a", "b", "c"] and waits == [0.1, 0.1]


def test_count_makes_one_request_per_query_and_writes_nothing(tmp_path, capsys):
    stub = Stub(replies())
    args = ["--set", "tst", "--count", "--extra", EXTRA]
    assert fetch.main(args, get=stub, sleep=lambda s: None) == 0
    assert stub.urls == [
        fetch.search_url("set:tst lang:en"),
        fetch.search_url(SPG_QUERY),
    ]
    out = capsys.readouterr().out.splitlines()
    assert out == [
        "TST main: Scryfall lists 5 printings for 'set:tst lang:en'",
        f"TST spg: Scryfall lists 1 printings for {SPG_QUERY!r}",
    ]

    # A set Scryfall does not list yet is a count of zero, from one request.
    stub = Stub({})
    assert fetch.main(["--set", "nau", "--count"], get=stub, sleep=None) == 0
    assert stub.urls == [fetch.search_url("set:nau lang:en")]
    assert capsys.readouterr().out == (
        "NAU main: Scryfall lists 0 printings for 'set:nau lang:en'\n"
    )
    assert list(tmp_path.iterdir()) == []
    with pytest.raises(ValueError, match="--count writes nothing"):
        fetch.main(["--set", "nau", "--count", "--out-dir", str(tmp_path)], get=stub)
    with pytest.raises(ValueError, match="--out-dir is required"):
        fetch.main(["--set", "nau"], get=stub)
    assert len(stub.urls) == 1


def test_a_saved_card_list_is_never_overwritten(tmp_path):
    out = tmp_path / "inputs"
    run(out, Stub(replies()))
    before = {p.name: p.read_bytes() for p in out.iterdir()}
    stub = Stub(replies(main=MAIN_CARDS[:2]))
    with pytest.raises(ValueError, match="already holds tst_cards.json"):
        run(out, stub)
    assert stub.urls == []  # refused before any request
    assert {p.name: p.read_bytes() for p in out.iterdir()} == before


def test_replay_rebuilds_the_list_from_saved_pages(tmp_path, capsys):
    first, again = tmp_path / "inputs", tmp_path / "again"
    run(first, Stub(replies()))

    def replay(target, extra=EXTRA):
        args = ["--set", "TST", "--out-dir", str(target), "--replay", str(first)]
        return fetch.main(args + (["--extra", extra] if extra else []), get=None)

    assert replay(again) == 0
    names = [p.name for p in first.iterdir() if p.name != "tst_fetch_summary.json"]
    assert len(names) == 12
    for name in names:
        assert (again / name).read_bytes() == (first / name).read_bytes(), name
    summary = json.loads((again / "tst_fetch_summary.json").read_text())
    assert (summary["mode"], summary["replayed_from"]) == ("replay", "inputs")
    assert "user_agent" not in summary and "delay_seconds" not in summary
    assert summary["first_fetched_at"] == "2027-01-20T12:00:00+00:00"

    # The FRA sidecars name the retrieval time retrieved_at_utc.
    sidecar = first / "tst_page2.json.meta.json"
    meta = json.loads(sidecar.read_text())
    meta["retrieved_at_utc"] = meta.pop("fetched_at")
    sidecar.write_text(json.dumps(meta))
    assert replay(tmp_path / "old_style") == 0
    old = tmp_path / "old_style" / "tst_page2.json.meta.json"
    assert json.loads(old.read_text())["fetched_at"] == "2027-01-20T12:00:02+00:00"

    # A request with no saved answer, a changed page, a sidecar with no time.
    with pytest.raises(fetch.FetchError, match="no saved response for .*set%3Aplst"):
        replay(tmp_path / "b", extra="plst=set:plst")
    with pytest.raises(fetch.FetchError, match="no saved response for .*sets/nau"):
        fetch.main(
            ["--set", "nau", "--out-dir", str(tmp_path / "c"), "--replay", str(first)]
        )
    sidecar.write_text(json.dumps({k: v for k, v in meta.items() if "_at" not in k}))
    with pytest.raises(fetch.FetchError, match="tst_page2.json records no retrieval"):
        replay(tmp_path / "d")
    sidecar.write_text(json.dumps(meta))
    (first / "tst_page3.json").write_bytes(b'{"object":"list","data":[]}')
    with pytest.raises(
        fetch.FetchError, match="tst_page3.json differs from the sha256"
    ):
        replay(tmp_path / "e")
    with pytest.raises(FileNotFoundError, match="no saved responses"):
        fetch.main(
            [
                "--set",
                "tst",
                "--out-dir",
                str(tmp_path / "f"),
                "--replay",
                str(again / "x"),
            ]
        )
    for name in "bcdef":
        assert not (tmp_path / name).exists()


def test_http_get_sends_a_generic_client_name_and_reads_errors(monkeypatch):
    seen = []

    class Answer(io.BytesIO):
        status = 200
        headers = {"ETag": 'W/"abc"'}

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def urlopen(request, timeout):
        seen.append((request, timeout))
        if "missing" in request.full_url:
            raise urllib.error.HTTPError(
                request.full_url,
                404,
                "Not Found",
                {},
                io.BytesIO(b'{"details":"none"}'),
            )
        if "down" in request.full_url:
            raise urllib.error.URLError("no route")
        return Answer(b'{"object":"list"}')

    monkeypatch.setattr(fetch.urllib.request, "urlopen", urlopen)
    reply = fetch.http_get(fetch.search_url("set:tst lang:en"))
    assert reply == {
        "status": 200,
        "body": b'{"object":"list"}',
        "etag": 'W/"abc"',
        "last_modified": None,
    }
    request, timeout = seen[0]
    assert request.get_method() == "GET" and timeout == fetch.TIMEOUT
    # Only these two headers, and nothing in them names a person or a project.
    assert dict(request.header_items()) == {
        "User-agent": "card-list-fetch/1.0",
        "Accept": "application/json",
    }
    assert fetch.http_get(f"{fetch.API}/sets/missing")["status"] == 404
    with pytest.raises(fetch.NotFound, match="none"):
        fetch.read_page(fetch.http_get, f"{fetch.API}/sets/missing")
    with pytest.raises(fetch.FetchError, match="no answer from .*down"):
        fetch.http_get(f"{fetch.API}/sets/down")


@pytest.mark.skipif(
    not (FRA_INPUTS / "fra_page1.json.meta.json").exists(),
    reason="the private FRA forecast inputs are not on this machine",
)
def test_replay_of_the_archived_fra_pages_rebuilds_the_sealed_card_list(tmp_path):
    out = tmp_path / "fra"
    args = ["--set", "FRA", "--out-dir", str(out), "--replay", str(FRA_INPUTS)]
    assert fetch.main([*args, "--extra", "spg=set:spg date:2026-10-02"]) == 0
    assert sha((out / "fra_cards.json").read_bytes()) == FRA_CARDS_SHA
    summary = json.loads((out / "fra_fetch_summary.json").read_text())
    assert (summary["n_records"], summary["n_unique"]) == (471, 295)
    assert summary["scored_names_by_set"] == {"fra": 285, "spg": 10}
    assert summary["missing_collector_numbers"] == []
    assert summary["replayed_from"] == "data/forecast_20260919/inputs"
