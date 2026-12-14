#!/usr/bin/env python
"""Build the card-list input of a first-pick forecast from Scryfall's public API.

PYTHONPATH=. .venv/bin/python scripts/fetch_set_cards.py --set CODE --count
PYTHONPATH=. .venv/bin/python scripts/fetch_set_cards.py --set CODE --out-dir DIR
    [--extra 'LABEL=QUERY']... [--delay SECONDS]
PYTHONPATH=. .venv/bin/python scripts/fetch_set_cards.py --set CODE --out-dir DIR
    --replay SAVED_DIR [--extra 'LABEL=QUERY']...

The main query is `set:CODE lang:en` with unique=prints and order=set. This is
the query that produced the FRA input in data/forecast_20260919/inputs. Each
--extra adds one query for bonus-sheet or guest cards, for example
'spg=set:spg date:2026-10-02'. ` lang:en` is added to every query.

Files written to --out-dir, with CODE in lower case:
  code_set.json               the Scryfall set object
  code_page<N>.json           the pages of the main query, as received
  code_<label>_page<N>.json   the pages of each extra query, as received
  <file>.meta.json            a sidecar per response: url, fetched_at, sha256
  code_cards.json             every card object in request order. This is the
                              --cards input of scripts/score_set_forecast.py.
  code_card_counts.csv        printings and names by set, rarity and booster flag
  code_fetch_summary.json     queries, page digests, counts, this script's sha256

--count makes one request per query and writes nothing. It prints how many
English printings Scryfall lists today.

--replay answers each request from a saved response whose sidecar names the
same URL. No network is used. A replay of the saved pages must rebuild the
same code_cards.json, so it checks a card list that was saved earlier.

Every request goes to api.scryfall.com with a generic client name and no
personal details. Requests are at least 100 ms apart. A folder that already
holds code_cards.json is never overwritten. A new snapshot goes in a new folder.
"""

import argparse
import csv
import datetime
import hashlib
import io
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from mtga.lands.names import norm_17lands

ROOT = Path(__file__).resolve().parents[1]
API = "https://api.scryfall.com"
SEARCH_URL = API + "/cards/search"
USER_AGENT = "card-list-fetch/1.0"
TIMEOUT = 30
MIN_DELAY = 0.1
DEFAULT_DELAY = 0.25
MAX_PAGES = 60
MAIN = "main"
RARITIES = ("common", "uncommon", "rare", "mythic")
BOOSTER = ("yes", "no", "unknown")
COUNT_COLUMNS = ("set", "rarity", "booster", "printings", "names", "scored_names")
# Without these a record cannot be merged or counted.
KEY_FIELDS = ("id", "name", "set", "collector_number")
# scripts/score_set_forecast.py reads these from every record.
REQUIRED_FIELDS = (*KEY_FIELDS, "rarity", "type_line", "released_at")


class FetchError(Exception):
    """A response that cannot be used."""


class NotFound(FetchError):
    """Scryfall answered 404: an unknown set, or a search with no cards."""


@dataclass
class Page:
    """One response, kept as received."""

    url: str
    body: bytes
    payload: dict
    fetched_at: str
    etag: str = None
    last_modified: str = None

    def sidecar(self):
        return {
            "url": self.url,
            "fetched_at": self.fetched_at,
            "sha256": sha256_bytes(self.body),
            "bytes": len(self.body),
            "etag": self.etag,
            "last_modified": self.last_modified,
        }


def sha256_bytes(blob):
    return hashlib.sha256(blob).hexdigest()


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def shown_path(path):
    """Repo-relative when inside the repository, else the bare name."""
    path = Path(path).resolve()
    if path.is_relative_to(ROOT):
        return path.relative_to(ROOT).as_posix()
    return path.name


# ---------------------------------------------------------------------------
# Queries and URLs


def set_code(text):
    """An upper-case set code. Anything else could change the query."""
    code = text.strip().upper()
    if not re.fullmatch(r"[A-Z0-9]{2,8}", code):
        raise ValueError(f"set code must be 2 to 8 letters or digits, got {text!r}")
    return code


def english_query(text):
    """The query with ` lang:en` added. A query that names a language is refused."""
    query = " ".join(text.split())
    if not query:
        raise ValueError("empty query")
    if re.search(r"(?:^|[\s(])-?lang(?:uage)?[:=]", query):
        raise ValueError(
            f"query {query!r} names a language: lang:en is added to every query"
        )
    return f"{query} lang:en"


def parse_extra(text):
    """'LABEL=QUERY' -> (label, query). The label names the page files."""
    label, _, query = (part.strip() for part in text.partition("="))
    if not re.fullmatch(r"[a-z0-9]+", label) or label == MAIN or not query:
        raise ValueError(
            "--extra wants 'LABEL=QUERY' with a lower-case label of letters "
            f"and digits other than {MAIN!r}, got {text!r}"
        )
    return label, query


def build_queries(code, extras=()):
    """[(label, query)]: the set's own query first, then each --extra in order."""
    queries = [(MAIN, english_query(f"set:{code.lower()}"))]
    for text in extras:
        label, query = parse_extra(text)
        if label in dict(queries):
            raise ValueError(f"--extra label {label!r} is used twice")
        queries.append((label, english_query(query)))
    return queries


def search_url(query):
    """First-page URL of a search, in the shape recorded by the FRA sidecars."""
    params = {"q": query, "unique": "prints", "order": "set"}
    return SEARCH_URL + "?" + urllib.parse.urlencode(params)


def set_url(code):
    return f"{API}/sets/{code.lower()}"


def page_name(code, label, number):
    stem = code.lower() if label == MAIN else f"{code.lower()}_{label}"
    return f"{stem}_page{number}.json"


# ---------------------------------------------------------------------------
# Transports: each takes a URL and returns the status, the body and its facts.


def http_get(url):
    """One GET with a generic client name."""
    request = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"}
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            status, body, headers = response.status, response.read(), response.headers
    except urllib.error.HTTPError as error:
        status, body, headers = error.code, error.read(), error.headers
    except (urllib.error.URLError, TimeoutError) as error:
        raise FetchError(f"no answer from {url}: {error}") from error
    return {
        "status": status,
        "body": body,
        "etag": headers.get("ETag"),
        "last_modified": headers.get("Last-Modified"),
    }


def spaced(get, delay, sleep=time.sleep):
    """Wrap a transport so that it waits `delay` seconds before each later call."""
    if delay < MIN_DELAY:
        raise ValueError(f"requests must be at least {MIN_DELAY} s apart, got {delay}")
    calls = 0

    def fetch(url):
        nonlocal calls
        if calls:
            sleep(delay)
        calls += 1
        return get(url)

    return fetch


def replay_transport(directory):
    """Answer each URL from the saved response whose sidecar names it.

    The saved bytes must match the sidecar's sha256. The answer keeps the
    saved retrieval time, which the FRA sidecars call retrieved_at_utc.
    """
    saved = {}
    for sidecar in sorted(Path(directory).glob("*.json.meta.json")):
        meta = json.loads(sidecar.read_text())
        if isinstance(meta, dict) and meta.get("url"):
            saved[meta["url"]] = (sidecar.with_name(sidecar.name[:-10]), meta)
    if not saved:
        raise FileNotFoundError(
            f"no saved responses with sidecars in {shown_path(directory)}"
        )

    def get(url):
        if url not in saved:
            raise FetchError(f"no saved response for {url}")
        path, meta = saved[url]
        body = path.read_bytes()
        if meta.get("sha256") != sha256_bytes(body):
            raise FetchError(f"{path.name} differs from the sha256 in its sidecar")
        fetched_at = meta.get("fetched_at") or meta.get("retrieved_at_utc")
        if not fetched_at:
            raise FetchError(f"the sidecar of {path.name} records no retrieval time")
        return {
            "status": 200,
            "body": body,
            "etag": meta.get("etag"),
            "last_modified": meta.get("last_modified"),
            "fetched_at": fetched_at,
        }

    return get


# ---------------------------------------------------------------------------
# Paging and merging


def read_page(get, url, now=utc_now):
    """Fetch and parse one response. A 404 raises NotFound."""
    if not url.startswith(API + "/"):
        raise FetchError(f"refusing a request outside {API}: {url}")
    reply = get(url)
    try:
        payload = json.loads(reply["body"])
    except ValueError:
        payload = None
    details = payload.get("details") if isinstance(payload, dict) else None
    if reply["status"] == 404:
        raise NotFound(details or f"HTTP 404 from {url}")
    if reply["status"] != 200 or not isinstance(payload, dict):
        raise FetchError(
            f"HTTP {reply['status']} from {url}" + (f": {details}" if details else "")
        )
    return Page(
        url=url,
        body=reply["body"],
        payload=payload,
        fetched_at=reply.get("fetched_at") or now(),
        etag=reply.get("etag"),
        last_modified=reply.get("last_modified"),
    )


def read_list(get, url, now=utc_now):
    """One page of a card search."""
    page = read_page(get, url, now)
    payload = page.payload
    if payload.get("object") != "list" or not isinstance(payload.get("data"), list):
        raise FetchError(f"{url} did not return a list of cards")
    return page


def search_pages(get, query, now=utc_now):
    """Every page of one search, in order, following has_more and next_page."""
    pages, seen = [], set()
    url = search_url(query)
    while url:
        if url in seen or len(pages) >= MAX_PAGES:
            raise FetchError(f"paging of {query!r} does not end")
        seen.add(url)
        page = read_list(get, url, now)
        pages.append(page)
        url = None
        if page.payload.get("has_more"):
            url = page.payload.get("next_page")
            if not url:
                raise FetchError(f"{query!r}: has_more is set with no next_page")
            if not url.startswith(SEARCH_URL + "?"):
                raise FetchError(f"next_page leaves the search endpoint: {url}")
    return pages


def count_listed(get, query, now=utc_now):
    """How many printings a search lists, from its first page alone."""
    try:
        page = read_list(get, search_url(query), now)
    except NotFound:
        return 0
    return int(page.payload.get("total_cards", len(page.payload["data"])))


def merge_cards(results):
    """Card objects of every query in request order.

    `results` is [(label, query, [page payload])]. Each query must hold as
    many cards as Scryfall reported on every page. Every record must be
    English with an id, a name, a set and a collector number, and no printing
    may appear twice.
    """
    cards, seen = [], {}
    for label, query, payloads in results:
        got = [card for payload in payloads for card in payload["data"]]
        totals = {payload.get("total_cards") for payload in payloads}
        if totals != {len(got)}:
            reported = ", ".join(str(t) for t in sorted(totals, key=str))
            raise ValueError(
                f"{query!r}: Scryfall reported {reported} cards and the pages "
                f"hold {len(got)}. The listing changed or a page is missing."
            )
        for card in got:
            lacking = [field for field in KEY_FIELDS if not card.get(field)]
            if lacking:
                raise ValueError(
                    f"{query!r} returned a record without {', '.join(lacking)}"
                )
            if card.get("lang") != "en":
                raise ValueError(
                    f"{query!r} returned a non-English record: {card['name']}"
                )
            if card["id"] in seen:
                raise ValueError(
                    f"printing {card['id']} ({card['name']}) appears twice: "
                    f"in {seen[card['id']]!r} and {label!r}"
                )
            seen[card["id"]] = label
        cards += got
    return cards


def cards_text(cards):
    """The merged file's text, in the layout of the FRA input."""
    return json.dumps(cards, indent=2) + "\n"


# ---------------------------------------------------------------------------
# The count report


def scored_printings(cards, code):
    """{normalized name: the record the forecast uses for that name}.

    The rule of canonical_records in scripts/score_set_forecast.py: the main
    set first, then the lowest whole collector number, then the id.
    """

    def key(card):
        number = card["collector_number"]
        return (
            card["set"].upper() != code,
            not number.isdigit(),
            int(number) if number.isdigit() else 999999,
            number,
            card["id"],
        )

    chosen = {}
    for card in sorted(cards, key=key):
        chosen.setdefault(norm_17lands(card["name"]), card)
    return chosen


def booster_label(card):
    value = card.get("booster")
    return "unknown" if value is None else ("yes" if value else "no")


def _cell(card):
    return (card["set"].lower(), card.get("rarity") or "unknown", booster_label(card))


def count_rows(cards, code):
    """One row per set, rarity and booster flag.

    printings     records in the row
    names         distinct names with a printing in the row
    scored_names  names whose forecast record is in the row. These sum to
                  the number of cards the forecast will score.
    """
    cells = {}
    for card in cards:
        cell = cells.setdefault(_cell(card), {"printings": 0, "names": set(), "n": 0})
        cell["printings"] += 1
        cell["names"].add(norm_17lands(card["name"]))
    for card in scored_printings(cards, code).values():
        cells[_cell(card)]["n"] += 1

    def order(key):
        name, rarity, booster = key
        rank = RARITIES.index(rarity) if rarity in RARITIES else len(RARITIES)
        return (name != code.lower(), name, rank, rarity, BOOSTER.index(booster))

    return [
        {
            "set": key[0],
            "rarity": key[1],
            "booster": key[2],
            "printings": cells[key]["printings"],
            "names": len(cells[key]["names"]),
            "scored_names": cells[key]["n"],
        }
        for key in sorted(cells, key=order)
    ]


def main_set_numbers(cards, code):
    """Whole collector numbers of the main set's printings."""
    return {
        int(card["collector_number"])
        for card in cards
        if card["set"].upper() == code and card["collector_number"].isdigit()
    }


def missing_numbers(cards, code):
    """Whole collector numbers the main set lacks below its highest one."""
    numbers = main_set_numbers(cards, code)
    return sorted(set(range(1, max(numbers, default=0) + 1)) - numbers)


def incomplete_records(cards):
    """[{name, id, missing}] for records that lack a field the forecast reads."""
    found = []
    for card in cards:
        missing = [field for field in REQUIRED_FIELDS if not card.get(field)]
        if missing:
            found.append({"name": card["name"], "id": card["id"], "missing": missing})
    return found


def counts_csv(rows):
    handle = io.StringIO()
    writer = csv.DictWriter(handle, fieldnames=COUNT_COLUMNS, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return handle.getvalue()


def format_table(headers, rows, left):
    """Aligned text lines. The first `left` columns are left-aligned."""
    table = [[str(cell) for cell in row] for row in [headers, *rows]]
    widths = [max(len(row[i]) for row in table) for i in range(len(headers))]
    return [
        "  ".join(
            cell.ljust(width) if i < left else cell.rjust(width)
            for i, (cell, width) in enumerate(zip(row, widths))
        ).rstrip()
        for row in table
    ]


def render_report(summary):
    """The count report a person reads to judge whether the list is complete."""
    code = summary["set"]
    lines = [
        f"{code}  {summary['set_name'] or '(name unknown)'}  "
        f"released {summary['set_released_at'] or 'unknown'}"
    ]
    if summary["set_card_count"] is not None:
        lines.append(f"Scryfall's set object counts {summary['set_card_count']} cards.")
    lines.append("")
    lines += format_table(
        ["label", "query", "listed", "fetched", "pages"],
        [
            [q["label"], q["query"], q["total_cards"], q["cards"], len(q["pages"])]
            for q in summary["queries"]
        ],
        left=2,
    )
    lines.append("")
    total = ["all", "", "", summary["n_records"], summary["n_unique"]]
    lines += format_table(
        COUNT_COLUMNS,
        [[row[c] for c in COUNT_COLUMNS] for row in summary["counts"]]
        + [[*total, summary["n_unique"]]],
        left=3,
    )
    lines += [
        "",
        "names: distinct names with a printing in the row.",
        "scored_names: names whose forecast record is in the row.",
    ]
    if summary["highest_collector_number"]:
        gaps = summary["missing_collector_numbers"]
        listed = ", ".join(str(n) for n in gaps[:20]) + (" ..." if gaps[20:] else "")
        lines.append(
            f"{code.lower()} collector numbers 1 to "
            f"{summary['highest_collector_number']}: "
            + (f"{len(gaps)} missing ({listed})" if gaps else "none missing")
        )
    lines.append(
        f"booster flag: {summary['booster_printings']} of {summary['n_records']} "
        "printings are marked. Scryfall may set it only near release."
    )
    for record in summary["incomplete_records"]:
        lines.append(
            f"incomplete record: {record['name']} lacks {', '.join(record['missing'])}"
        )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Assembling and writing


def fetch_all(get, code, queries, now=utc_now):
    """The set object and every page of every query. A query with no cards stops."""
    try:
        set_page = read_page(get, set_url(code), now)
    except NotFound as error:
        raise FetchError(f"Scryfall has no set {code}: {error}") from error
    results = []
    for label, query in queries:
        try:
            pages = search_pages(get, query, now)
        except NotFound as error:
            raise FetchError(f"no cards match {query!r}: {error}") from error
        results.append((label, query, pages))
    return set_page, results


def build_outputs(code, set_page, results, settings):
    """({file name: bytes}, summary) for one fetched set. Nothing is written."""
    cards = merge_cards(
        [(label, query, [p.payload for p in pages]) for label, query, pages in results]
    )
    low = code.lower()
    set_name = f"{low}_set.json"
    saved, queries = [(set_name, set_page)], []
    for label, query, pages in results:
        listed = []
        for number, page in enumerate(pages, 1):
            name = page_name(code, label, number)
            saved.append((name, page))
            listed.append(
                {"file": name, **page.sidecar(), "cards": len(page.payload["data"])}
            )
        queries.append(
            {
                "label": label,
                "query": query,
                "total_cards": pages[0].payload["total_cards"],
                "cards": sum(entry["cards"] for entry in listed),
                "pages": listed,
            }
        )
    files = {}
    for name, page in saved:
        files[name] = page.body
        sidecar = json.dumps(page.sidecar(), indent=2) + "\n"
        files[name + ".meta.json"] = sidecar.encode()
    cards_name, counts_name = f"{low}_cards.json", f"{low}_card_counts.csv"
    files[cards_name] = cards_text(cards).encode()
    rows = count_rows(cards, code)
    files[counts_name] = counts_csv(rows).encode()
    scored = scored_printings(cards, code)
    stamps = sorted(page.fetched_at for _, page in saved)
    by_set, scored_by_set = {}, {}
    for card in cards:
        by_set[card["set"]] = by_set.get(card["set"], 0) + 1
    for card in scored.values():
        scored_by_set[card["set"]] = scored_by_set.get(card["set"], 0) + 1
    info = set_page.payload
    summary = {
        "set": code,
        "set_name": info.get("name"),
        "set_type": info.get("set_type"),
        "set_released_at": info.get("released_at"),
        "set_card_count": info.get("card_count"),
        "set_printed_size": info.get("printed_size"),
        "source": API,
        **settings,
        "requests": len(saved),
        "first_fetched_at": stamps[0],
        "last_fetched_at": stamps[-1],
        "set_object": {"file": set_name, **set_page.sidecar()},
        "queries": queries,
        "cards_file": cards_name,
        "cards_sha256": sha256_bytes(files[cards_name]),
        "cards_bytes": len(files[cards_name]),
        "n_records": len(cards),
        "n_unique": len(scored),
        "n_by_set": by_set,
        "scored_names_by_set": scored_by_set,
        "counts_file": counts_name,
        "counts_sha256": sha256_bytes(files[counts_name]),
        "counts": rows,
        "highest_collector_number": max(main_set_numbers(cards, code), default=0),
        "missing_collector_numbers": missing_numbers(cards, code),
        "booster_printings": sum(booster_label(card) == "yes" for card in cards),
        "incomplete_records": incomplete_records(cards),
        "script_sha256": sha256_bytes(Path(__file__).read_bytes()),
    }
    text = json.dumps(summary, indent=2) + "\n"
    files[f"{low}_fetch_summary.json"] = text.encode()
    return files, summary


def refuse_existing(out_dir, cards_name):
    """A saved card list is an input of a forecast, so it is never replaced."""
    if (Path(out_dir) / cards_name).exists():
        raise ValueError(
            f"{shown_path(out_dir)} already holds {cards_name}: a card list is "
            "never overwritten. Use a new folder for a new snapshot."
        )


def write_outputs(out_dir, files, cards_name):
    refuse_existing(out_dir, cards_name)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    for name, blob in files.items():
        (out_dir / name).write_bytes(blob)


def create_parser():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--set", required=True, metavar="CODE")
    parser.add_argument("--out-dir", type=Path, help="folder for the pages and list")
    parser.add_argument(
        "--extra",
        action="append",
        default=[],
        metavar="'LABEL=QUERY'",
        help="one more search for bonus-sheet or guest cards (repeatable, in order)",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=DEFAULT_DELAY,
        help=f"seconds between requests, at least {MIN_DELAY} "
        f"(default {DEFAULT_DELAY})",
    )
    parser.add_argument(
        "--count",
        action="store_true",
        help="print how many printings Scryfall lists and write nothing",
    )
    parser.add_argument(
        "--replay",
        type=Path,
        metavar="SAVED_DIR",
        help="answer requests from saved responses in this folder, with no network",
    )
    return parser


def main(argv=None, get=None, sleep=time.sleep, now=utc_now):
    """`get` replaces the network in tests, and `sleep` and `now` the clock."""
    args = create_parser().parse_args(argv)
    code = set_code(args.set)
    queries = build_queries(code, args.extra)
    if args.count and (args.out_dir or args.replay):
        raise ValueError("--count writes nothing: drop --out-dir and --replay")
    if not args.count and not args.out_dir:
        raise ValueError("--out-dir is required unless --count is given")
    if args.replay:
        transport = replay_transport(args.replay)
        settings = {"mode": "replay", "replayed_from": shown_path(args.replay)}
    else:
        transport = spaced(get or http_get, args.delay, sleep)
        settings = {
            "mode": "fetch",
            "user_agent": USER_AGENT,
            "delay_seconds": args.delay,
        }
    if args.count:
        for label, query in queries:
            listed = count_listed(transport, query, now)
            print(f"{code} {label}: Scryfall lists {listed} printings for {query!r}")
        return 0
    cards_name = f"{code.lower()}_cards.json"
    refuse_existing(args.out_dir, cards_name)  # before any request is made
    set_page, results = fetch_all(transport, code, queries, now)
    files, summary = build_outputs(code, set_page, results, settings)
    write_outputs(args.out_dir, files, cards_name)
    print(render_report(summary))
    print(
        f"wrote {len(files)} files to {shown_path(args.out_dir)}: {cards_name} "
        f"holds {summary['n_records']} records, sha256 {summary['cards_sha256']}"
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, FileNotFoundError, FetchError) as error:
        raise SystemExit(f"error: {error}")
