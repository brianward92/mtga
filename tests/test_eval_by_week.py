"""Contracts for the by-week tables of the frozen model (synthetic, offline)."""

import datetime
import gzip
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from scripts import eval_by_week as bw

REPO = Path(__file__).resolve().parents[1]
CHECKPOINT = "c" * 64
QUOTED = "Delta, the Quoted"
CARDS = ["Alpha", "Beta", "Gamma", QUOTED]
# The stand-in model always prefers the earlier card.
LOGITS = dict(zip(CARDS, (3.0, 2.0, 1.0, 0.0)))


def sha1_int(draft_id):
    return int(hashlib.sha1(draft_id.encode()).hexdigest(), 16)


def offers(number, week):
    """The four picks of a synthetic draft: (pack, pick, offered counts, chosen).

    Even drafts open on Alpha, Beta and Gamma. Odd drafts open on Beta and
    Gamma. In week 1 the drafter takes Alpha when it is offered and Beta
    otherwise. From week 2 on the drafter always takes Beta. The second pick is
    Gamma in week 1 and the quoted card later.
    """
    first = {"Beta": 1, "Gamma": 1}
    if number % 2 == 0:
        first = {"Alpha": 1, **first}
    opener = "Alpha" if week == 1 and number % 2 == 0 else "Beta"
    second = {"Gamma": 2 if number % 5 == 0 else 1, QUOTED: 1}
    return [
        (0, 0, first, opener),
        (0, 1, second, "Gamma" if week == 1 else QUOTED),
        (0, 2, {QUOTED: 1}, QUOTED),
        (1, 0, {"Alpha": 1, "Gamma": 1}, "Alpha"),
    ]


def build_set(code, first_date, days, per_day, first_pick=True):
    """Draft-file rows and the stand-in model's predictions for a synthetic set."""
    start = datetime.date.fromisoformat(first_date)
    raw, scored = [], []
    number = 0
    for day in days:
        for slot in range(per_day):
            draft_id = f"{code.lower()}-{number:05d}"
            stamp = f"{start + datetime.timedelta(days=day)} {slot % 24:02d}:30:00"
            # One draft in four is experienced and one in four has no win rate.
            wr, games = ((0.6, 500), (np.nan, 0), (0.5, 10), (0.5, 10))[number % 4]
            for pack, pick, offered, chosen in offers(number, day // 7 + 1):
                if (pack, pick) == (0, 0) and not first_pick:
                    continue
                keys = {
                    "draft_id": draft_id,
                    "draft_time": stamp,
                    "pack_number": pack,
                    "pick_number": pick,
                    "pick": chosen,
                }
                raw.append(
                    {
                        "expansion": code,
                        "event_type": "PremierDraft",
                        **{k: keys[k] for k in ("draft_id", "draft_time")},
                        "rank": "gold",
                        "event_match_wins": 0,
                        "event_match_losses": 3,
                        **{k: keys[k] for k in ("pack_number", "pick_number", "pick")},
                        "pick_maindeck_rate": 1.0,
                        **{f"pack_card_{c}": offered.get(c, 0) for c in CARDS},
                        **{f"pool_{c}": 0 for c in CARDS},
                        "user_n_games_bucket": games,
                        "user_game_win_rate_bucket": wr,
                    }
                )
                weights = np.exp([LOGITS[c] for c in offered])
                prob = dict(zip(offered, (weights / weights.sum()).astype(np.float32)))
                scored.append(
                    {
                        **keys,
                        "wr_bucket": wr,
                        "n_games_bucket": games,
                        "pack_size": len(offered),
                        "target_rank": 1
                        + sum(LOGITS[c] > LOGITS[chosen] for c in offered),
                        "pick_prob": prob[chosen],
                        "top_prob": max(prob.values()),
                        "log_loss": np.float32(-np.log(prob[chosen])),
                        "day": day,
                        "week": day // 7 + 1,
                        "number": number,
                    }
                )
            number += 1
    return pd.DataFrame(raw), pd.DataFrame(scored)


def write_set(folder, code, raw, scored, checkpoint=CHECKPOINT):
    """Write a set's draft file, predictions and scoring record. Returns both paths."""
    drafts = folder / "raw" / f"draft_data_public.{code}.PremierDraft.csv.gz"
    private = folder / "eval" / code
    drafts.parent.mkdir(parents=True, exist_ok=True)
    private.mkdir(parents=True, exist_ok=True)
    raw.to_csv(drafts, index=False)
    # The helper columns stay in the file: columns the script does not need are ignored.
    scored.to_parquet(private / "predictions.parquet", index=False)
    record = {
        "set": code,
        "format": "PremierDraft",
        "checkpoint_sha256": checkpoint,
        "drafts_sha256": bw.base.hob.sha(drafts),
        "predictions_sha256": bw.base.hob.sha(private / "predictions.parquet"),
        "scored_rows": len(scored),
        "smoke_limit": 0,
    }
    (private / "prediction_summary.json").write_text(json.dumps(record))
    return private / "predictions.parquet", drafts


@pytest.fixture
def model_dir(tmp_path):
    model = tmp_path / "model" / "v20260101_tiny_d4"
    model.mkdir(parents=True)
    meta = {
        "model_id": "_foundation/v20260101_tiny_d4",
        "checkpoint": "/somewhere/private/best.pt",
        "checkpoint_sha256": CHECKPOINT,
        "config": {"sets": [["OLD", "PremierDraft"], ["OLD", "TradDraft"]]},
    }
    (model / "meta.json").write_text(json.dumps(meta))
    return model


@pytest.fixture
def world(tmp_path, model_dir):
    """Three synthetic sets, their inputs file and a results folder.

    OLD is in the model's training list and its file holds no first-pick rows.
    NEW has two weeks of seven dates and a third week of one date. GAP has no
    rows on day 3, so its first week has six dates.
    """
    private = tmp_path / "private"
    sets = {
        "OLD": build_set("OLD", "2025-11-03", range(14), 20, first_pick=False),
        "NEW": build_set("NEW", "2026-01-05", range(15), 16),
        "GAP": build_set("GAP", "2026-02-01", [0, 1, 2, *range(4, 14)], 20),
    }
    entries = []
    for code, (raw, scored) in sets.items():
        predictions, drafts = write_set(private, code, raw, scored)
        entries.append(
            {
                "set": code,
                "sample": "in" if code == "OLD" else "out",
                # A relative path is read from the folder of the inputs file.
                "predictions": str(predictions.relative_to(private)),
                "drafts": str(drafts),
            }
        )
    inputs = private / "inputs.json"
    inputs.write_text(json.dumps(entries))
    return SimpleNamespace(
        private=private,
        inputs=inputs,
        entries=entries,
        out=tmp_path / "results",
        model=model_dir,
        scored={code: scored for code, (_, scored) in sets.items()},
    )


def run(world, *argv, jobs="1"):
    where = ("--inputs", str(world.inputs), "--results", str(world.out))
    fixed = ("--model", str(world.model), "--date", "20260301", "--jobs", jobs)
    bw.main([*where, *fixed, *argv])
    return {name: pd.read_csv(world.out / name) for name in bw.TABLES}


def of(table, code):
    return table[table["set"] == code].reset_index(drop=True)


def test_weeks_count_from_the_first_date_in_the_draft_file():
    assert bw.day_index("2026-08-11", "2026-08-11") == 0
    assert bw.day_index("2026-08-29", "2026-08-11") == 18
    assert bw.day_index("2026-01-02", "2025-12-30") == 3
    assert [bw.week_of(day) for day in (0, 6, 7, 13, 14, 18)] == [1, 1, 2, 2, 3, 3]
    with pytest.raises(ValueError):
        bw.day_index("2026-13-01", "2026-01-01")

    stamps = ["2026-03-31 23:59:59", "2026-04-01 00:00:00", "2026-04-07 12:00:00"]
    frame = pd.DataFrame({"draft_id": ["a", "b", "c"], "draft_time": stamps})
    counted = {"2026-03-31": 1, "2026-04-01": 1, "2026-04-07": 1}
    assert bw.add_weeks(frame, counted, "TST") == "2026-03-31"
    assert frame["date"].tolist() == list(counted)
    assert frame["day"].tolist() == [0, 1, 7]
    assert frame["week"].tolist() == [1, 1, 2]

    # The predictions must hold the draft file's rows on every date.
    for other in ({**counted, "2026-03-30": 1}, {**counted, "2026-04-07": 2}, {}):
        with pytest.raises(ValueError, match="rows per date differ|has no rows"):
            bw.add_weeks(frame.copy(), other, "TST")
    split = pd.DataFrame({"draft_id": ["a", "a"], "draft_time": stamps[:2]})
    with pytest.raises(ValueError, match="more than one date"):
        bw.add_weeks(split, {"2026-03-31": 1, "2026-04-01": 1}, "TST")


def test_a_week_is_partial_below_seven_dates_or_twenty_thousand_picks():
    assert (bw.MIN_DATES, bw.MIN_PICKS) == (7, 20_000)
    assert bw.is_partial(7, 20_000) is False
    assert bw.is_partial(6, 1_000_000) is True
    assert bw.is_partial(7, 19_999) is True
    assert bw.is_partial(1, 1) is True


def test_pick_rates_have_a_floor_of_twenty_fit_appearances():
    assert bw.MIN_APPEARANCES == 20
    # 20 packs hold cards 0 and 2, and 19 packs hold cards 1 and 2.
    pack = np.array([[True, False, True]] * 20 + [[False, True, True]] * 19)
    target = np.array([0] * 5 + [2] * 15 + [1] * 19)
    rates = bw.fit_rates(pack, target)
    # Card 1 was taken every time, but from 19 packs: it gets rate 0.
    np.testing.assert_allclose(rates, [5 / 20, 0.0, 15 / 39])
    # One more appearance lifts it over the floor.
    pack = np.vstack([pack, [False, True, True]])
    rates = bw.fit_rates(pack, np.append(target, 2))
    np.testing.assert_allclose(rates, [5 / 20, 19 / 20, 16 / 40])
    # A card that never appears has rate 0, and no rows give all zeros.
    assert bw.fit_rates(pack[:0], target[:0]).tolist() == [0.0, 0.0, 0.0]


def test_baseline_takes_the_highest_rate_in_the_pack_and_splits_ties():
    rates = np.array([0.5, 0.5, 0.2, 0.0])
    pack = np.array(
        [
            [1, 1, 1, 0],  # cards 0 and 1 tie at the top
            [1, 1, 1, 0],
            [0, 0, 1, 1],
            [0, 0, 0, 1],  # a forced pick
            [0, 1, 1, 1],
        ],
        dtype=bool,
    )
    hits = bw.baseline_hits(rates, pack, np.array([0, 2, 2, 3, 3]))
    np.testing.assert_allclose(hits, [1 / 2, 0, 1, 1, 0])
    # A card outside the pack never wins, however high its rate.
    assert bw.baseline_hits(np.array([0.9, 0.1]), np.array([[False, True]]), [1]) == 1
    # With every rate at 0 the baseline is a uniform pick from the pack.
    flat = bw.baseline_hits(np.zeros(4), pack, np.array([1, 2, 3, 3, 1]))
    np.testing.assert_allclose(flat, 1 / pack.sum(1))


def test_drafts_split_on_the_parity_of_their_sha1():
    # Published SHA-1 test vectors: "a" ends in 8, "abc" in d and "" in 9.
    assert bw.sha1_value("abc") == 0xA9993E364706816ABA3E25717850C26C9CD0D89D
    assert [bw.half_of(text) for text in ("a", "abc", "")] == [0, 1, 1]
    ids = [f"draft-{i}" for i in range(400)]
    halves = [bw.half_of(i) for i in ids]
    assert halves == [sha1_int(i) % 2 for i in ids]
    assert 150 < sum(halves) < 250
    # The equal-N control takes the smallest sha1 values first.
    values = [bw.sha1_value(text) for text in ("", "abc", "a")]
    assert bw.first_by_sha1(values, 2) == [2, 1]
    assert bw.first_by_sha1(values, 5) == [2, 1, 0]


def test_standard_errors_treat_drafts_as_the_sampling_unit():
    frame = pd.DataFrame(
        {
            "draft_id": ["a"] * 3 + ["b"] * 3 + ["c"] * 3,
            "target_rank": [1, 1, 2, 1, 3, 2, 1, 1, 1],
        }
    )
    # Hits per draft are 2, 1 and 3 of 3 picks, so the residuals are 0, -1 and 1.
    assert bw.draft_se(frame) == pytest.approx(np.sqrt(3 / 2 * 2) / 9)
    assert np.isnan(bw.draft_se(frame[frame.draft_id == "a"]))
    assert bw.mean_se(np.array([0.0, 1.0, 1.0, 0.0])) == pytest.approx(
        np.sqrt(1 / 3 / 4)
    )
    assert np.isnan(bw.mean_se(np.array([1.0]))) and np.isnan(bw.mean(np.array([])))


def test_one_pass_over_a_draft_file_keeps_the_first_two_picks(tmp_path):
    raw, _ = build_set("TST", "2026-01-05", range(9), 2)
    path = tmp_path / "drafts.csv.gz"
    raw.to_csv(path, index=False)
    # One line per chunk exercises every chunk boundary.
    for chunk_lines in (1, 20_000):
        early = bw.read_early_picks(path, chunk_lines=chunk_lines)
        assert early["names"] == CARDS
        assert early["date_rows"] == {f"2026-01-{5 + day:02d}": 8 for day in range(9)}
        assert early["pick_number"].tolist() == [0, 1] * 18
        assert early["draft_id"].tolist()[:4] == ["tst-00000"] * 2 + ["tst-00001"] * 2
        assert early["draft_time"][0] == "2026-01-05 00:30:00"
        # Week 2 starts at draft 14, and its second pick is the quoted card.
        assert early["pick"].tolist()[:2] == ["Alpha", "Gamma"]
        assert early["pick"].tolist()[28:30] == ["Beta", QUOTED]
        # Two copies of Gamma in a pack count once.
        assert early["pack"].dtype == bool
        assert early["pack"][:4].tolist() == [
            [True, True, True, False],
            [False, False, True, True],
            [False, True, True, False],
            [False, False, True, True],
        ]

    # A file with no early pick gives empty rows and still counts its dates.
    late = raw[raw.pick_number == 2]
    late.to_csv(path, index=False)
    early = bw.read_early_picks(path)
    assert len(early["draft_id"]) == 0 and early["pack"].shape == (0, 4)
    assert sum(early["date_rows"].values()) == len(late)

    moved = raw[["pick", *[c for c in raw.columns if c != "pick"]]]
    moved.to_csv(path, index=False)
    with pytest.raises(ValueError, match="unexpected column order"):
        bw.read_early_picks(path)
    raw.drop(columns="draft_time").to_csv(path, index=False)
    with pytest.raises(ValueError, match="no draft_time column"):
        bw.read_early_picks(path)
    with gzip.open(path, "wt") as handle:
        handle.write(",".join(raw.columns[:12]) + ",pack_card_Alpha\n")
        handle.write(
            "TST,PremierDraft,d0,2026-01-05 00:00:00,gold,0,3,0,0,Alpha,1.0,\n"
        )
    with pytest.raises(ValueError, match="missing or negative pack counts"):
        bw.read_early_picks(path)


def test_equal_n_control_uses_the_first_fit_drafts_in_sha1_order(monkeypatch):
    monkeypatch.setattr(bw, "MIN_APPEARANCES", 1)
    names = [f"draft-{i}" for i in range(60)]
    fit = sorted((n for n in names if sha1_int(n) % 2 == 0), key=sha1_int)
    score = [n for n in names if sha1_int(n) % 2 == 1]
    # Week 1 has six fit drafts. The three with the smallest sha1 took Xa and
    # the other three took Yb. Week 2 has three fit drafts, so N is 3.
    picked = {**dict.fromkeys(fit[:3], "Xa"), **dict.fromkeys(fit[3:6], "Yb")}
    week = {**dict.fromkeys(fit[:6], 1), **dict.fromkeys(fit[6:9], 2)}
    for name in score[:8]:
        picked[name], week[name] = "Xa", 1 + (name in score[4:8])
    picked.update(dict.fromkeys(fit[6:9], "Yb"))
    # File order is not sha1 order.
    ids = sorted(week)
    frame = pd.DataFrame(
        {
            "draft_id": ids,
            "draft_time": [
                f"2026-01-{1 + 7 * (week[i] - 1):02d} 00:00:00" for i in ids
            ],
            "pack_number": 0,
            "pick_number": 0,
            "pick": [picked[i] for i in ids],
            "pack_size": 2,
            # The stand-in model always says Xa.
            "target_rank": [1 if picked[i] == "Xa" else 2 for i in ids],
            "date": [f"2026-01-{1 + 7 * (week[i] - 1):02d}" for i in ids],
            "week": [week[i] for i in ids],
        }
    )
    early = {
        "draft_id": np.array(ids),
        "draft_time": frame["draft_time"].to_numpy(str),
        "pick_number": np.zeros(len(ids), dtype=np.int8),
        "pick": frame["pick"].to_numpy(str),
        "pack": np.ones((len(ids), 2), dtype=bool),
        "names": ["Xa", "Yb"],
    }
    rows, held = bw.pick_rows("TST", "out", frame, early, {1: False, 2: False}, 0)
    assert held == len(ids) == 17
    first, second = rows
    assert (first["fit_picks"], first["score_picks"]) == (6, 4)
    assert (second["fit_picks"], second["score_picks"]) == (3, 4)
    assert first["equal_n_fit_picks"] == second["equal_n_fit_picks"] == 3
    # All six fit drafts: both cards have rate 1/2, so the tie splits.
    assert first["own_week_top1"] == 0.5
    # The three smallest sha1 values all took Xa, as the score half did.
    assert first["own_week_equal_n_top1"] == 1.0
    # Week 2 fits on all three of its drafts, which took Yb.
    assert second["own_week_top1"] == second["own_week_equal_n_top1"] == 0.0
    assert second["week1_frozen_top1"] == 0.5
    assert first["draftfm_top1"] == pytest.approx(7 / 10)
    assert first["draftfm_top1_score_half"] == second["draftfm_top1_score_half"] == 1.0
    assert second["draftfm_top1"] == pytest.approx(4 / 7)
    assert first["cards_with_20_fit_appearances"] == 2

    # With no full week there is no N and no equal-N value.
    rows, _ = bw.pick_rows("TST", "out", frame, early, {1: True, 2: True}, 0)
    assert [row["equal_n_fit_picks"] for row in rows] == [0, 0]
    assert all(np.isnan(row["own_week_equal_n_top1"]) for row in rows)
    # A partial week with fewer than N fit drafts has no value either.
    rows, _ = bw.pick_rows("TST", "out", frame, early, {1: False, 2: True}, 0)
    assert [row["equal_n_fit_picks"] for row in rows] == [6, 6]
    assert rows[0]["own_week_equal_n_top1"] == 0.5
    assert np.isnan(rows[1]["own_week_equal_n_top1"])

    # The draft file and the predictions must hold the same rows there.
    with pytest.raises(ValueError, match="holds 17 rows at .* predictions 16"):
        bw.pick_rows("TST", "out", frame.iloc[1:], early, {1: False, 2: False}, 0)
    other = frame.assign(pick=["Yb", *frame["pick"][1:]])
    with pytest.raises(ValueError, match="picks at .* differ from the predictions"):
        bw.pick_rows("TST", "out", other, early, {1: False, 2: False}, 0)


def test_by_week_tables_flag_partial_weeks_and_follow_the_published_columns(
    world, monkeypatch
):
    monkeypatch.setattr(bw, "MIN_PICKS", 400)
    tables = run(world)
    assert sorted(p.name for p in world.out.iterdir()) == sorted(
        [*bw.TABLES, "summary.json"]
    )
    for name, columns in bw.TABLES.items():
        assert list(tables[name].columns) == columns
        # The published folder holds the same tables with the same columns.
        assert list(pd.read_csv(bw.RESULTS / name, nrows=0).columns) == columns
    assert bw.RESULTS == REPO / "docs/results/by_week_20261213"

    weeks = tables["top1_by_week.csv"]
    assert weeks["set"].tolist() == ["OLD"] * 2 + ["NEW"] * 3 + ["GAP"] * 2
    assert weeks["sample"].tolist() == ["in"] * 2 + ["out"] * 5
    new = of(weeks, "NEW")
    assert new["week"].tolist() == [1, 2, 3]
    assert new["first_date"].tolist() == ["2026-01-05", "2026-01-12", "2026-01-19"]
    assert new["last_date"].tolist() == ["2026-01-11", "2026-01-18", "2026-01-19"]
    assert new["n_dates"].tolist() == [7, 7, 1]
    assert new["partial"].tolist() == [False, False, True]
    assert new["picks"].tolist() == [448, 448, 64]
    assert new["drafts"].tolist() == [112, 112, 16]
    # In week 1 the model agrees with every pick. Later an even draft agrees on
    # 2 of 4 picks and an odd draft on 3 of 4.
    np.testing.assert_allclose(new["top1"], [1.0, 0.625, 0.625])
    np.testing.assert_allclose(
        new["top1_se"], [0.0, 0.125 / np.sqrt(111), 0.125 / np.sqrt(15)], atol=1e-15
    )
    np.testing.assert_allclose(new["uniform_chance"], 29 / 48)
    assert new["experienced_picks"].tolist() == [112, 112, 16]
    np.testing.assert_allclose(new["experienced_top1"], [1.0, 0.5, 0.5])
    scored = world.scored["NEW"]
    for week in (1, 2, 3):
        cell = scored[scored["week"] == week]
        row = new[new["week"] == week].iloc[0]
        assert row["log_loss"] == pytest.approx(cell["log_loss"].astype(float).mean())
        assert row["mean_top_prob"] == pytest.approx(
            cell["top_prob"].astype(float).mean()
        )

    # Six dates make a week partial, whatever its picks.
    gap = of(weeks, "GAP")
    assert gap["n_dates"].tolist() == [6, 7]
    assert gap["picks"].tolist() == [480, 560]
    assert gap["partial"].tolist() == [True, False]
    assert gap["last_date"].tolist() == ["2026-02-07", "2026-02-14"]
    old = of(weeks, "OLD")
    assert old["picks"].tolist() == [420, 420] and not old["partial"].any()
    np.testing.assert_allclose(old["top1"], [1.0, 2 / 3])

    # The non-forced table carries the flag of all picks, not of its own count.
    nonforced = tables["top1_by_week_nonforced.csv"]
    new = of(nonforced, "NEW")
    assert new["picks"].tolist() == [336, 336, 48]
    assert new["partial"].tolist() == [False, False, True]
    np.testing.assert_allclose(new["top1"], [1.0, 0.5, 0.5])
    assert new["experienced_picks"].tolist() == [84, 84, 12]
    np.testing.assert_allclose(new["experienced_top1"], [1.0, 1 / 3, 1 / 3])
    assert weeks[bw.WEEK_KEYS].equals(nonforced[bw.WEEK_KEYS])


def test_pick_tables_score_own_week_and_week_one_rates_on_the_score_half(
    world, monkeypatch
):
    monkeypatch.setattr(bw, "MIN_PICKS", 400)
    tables = run(world)
    first = tables["first_pick_by_week.csv"]
    # OLD's file holds no first-pick rows, so it has no first-pick table.
    assert first["set"].tolist() == ["NEW"] * 3 + ["GAP"] * 2
    assert (first["pack_number"] == 0).all() and (first["pick_number"] == 0).all()
    openers = world.scored["NEW"].query("pack_number == 0 and pick_number == 0")
    openers = openers.assign(
        half=[sha1_int(i) % 2 for i in openers["draft_id"]],
        odd=openers["number"] % 2,
    )
    new = of(first, "NEW")
    for row in new.itertuples():
        cell = openers[openers["week"] == row.week]
        fit, score = cell[cell["half"] == 0], cell[cell["half"] == 1]
        assert (row.picks, row.fit_picks, row.score_picks) == (
            len(cell),
            len(fit),
            len(score),
        )
        assert row.uniform_chance_score_half == pytest.approx(
            (1 / score["pack_size"]).mean()
        )
        if row.week == 3:
            continue
        # Alpha is offered to even drafts only. It must clear the floor.
        assert (fit["odd"] == 0).sum() >= bw.MIN_APPEARANCES
        assert row.cards_with_20_fit_appearances == 3
        # The drafter is fully predictable within a week.
        assert row.own_week_top1 == 1.0 and row.own_week_se == 0.0
    assert new["partial"].tolist() == [False, False, True]
    assert new["n_dates"].tolist() == [7, 7, 1]
    # The stand-in model says Alpha to even drafts, who take Beta from week 2.
    np.testing.assert_allclose(new["draftfm_top1"], [1.0, 0.5, 0.5])
    # Week-1 rates say Alpha to even drafts too.
    late = openers[(openers["week"] > 1) & (openers["half"] == 1)]
    odd_share = late.groupby("week")["odd"].mean()
    np.testing.assert_allclose(new["week1_frozen_top1"], [1.0, *odd_share])
    np.testing.assert_allclose(new["draftfm_top1_score_half"], [1.0, *odd_share])
    share = odd_share[2]
    assert new["week1_frozen_se"][1] == pytest.approx(
        np.sqrt(share * (1 - share) / (new["score_picks"][1] - 1))
    )
    # Week 3 has 16 drafts, so no card reaches 20 fit appearances there. Every
    # rate is 0 and the own-week baseline is a uniform pick.
    assert new["cards_with_20_fit_appearances"][2] == 0
    assert new["own_week_top1"][2] == pytest.approx(new["uniform_chance_score_half"][2])
    # N is the smaller fit half of the two full weeks. Week 3 has fewer drafts.
    n = int(new["fit_picks"][:2].min())
    assert new["equal_n_fit_picks"].tolist() == [n, n, n]
    assert new["own_week_equal_n_top1"][:2].tolist() == [1.0, 1.0]
    assert np.isnan(new["own_week_equal_n_top1"][2])

    second = tables["second_pick_by_week.csv"]
    assert second["set"].tolist() == ["OLD"] * 2 + ["NEW"] * 3 + ["GAP"] * 2
    assert (second["pick_number"] == 1).all()
    old = of(second, "OLD")
    assert old["sample"].tolist() == ["in", "in"]
    assert old["picks"].tolist() == [140, 140]
    # Gamma in week 1 and the quoted card in week 2: week-1 rates never hit later.
    np.testing.assert_allclose(old["draftfm_top1"], [1.0, 0.0])
    np.testing.assert_allclose(old["own_week_top1"], [1.0, 1.0])
    np.testing.assert_allclose(old["week1_frozen_top1"], [1.0, 0.0])
    np.testing.assert_allclose(old["uniform_chance_score_half"], [0.5, 0.5])
    assert old["cards_with_20_fit_appearances"].tolist() == [2, 2]


def test_same_window_covers_the_first_days_of_out_of_sample_sets(world, monkeypatch):
    monkeypatch.setattr(bw, "MIN_PICKS", 400)
    window = run(world, "--window-days", "10")["same_window.csv"]
    assert window["set"].tolist() == ["NEW", "GAP"]
    assert window["sample"].tolist() == ["out", "out"]
    assert window["days"].tolist() == [10, 10]
    assert window["first_date"].tolist() == ["2026-01-05", "2026-02-01"]
    assert window["last_date"].tolist() == ["2026-01-14", "2026-02-10"]
    # GAP has no rows on day 3.
    assert window["n_dates"].tolist() == [10, 9]
    assert window["drafts"].tolist() == [160, 180]
    assert window["picks"].tolist() == [640, 720]
    # Every pick of week 1 agrees, then 5 of 8 do.
    np.testing.assert_allclose(window["top1"], [(448 + 120) / 640, (480 + 150) / 720])
    assert window["nonforced_picks"].tolist() == [480, 540]
    np.testing.assert_allclose(
        window["nonforced_top1"], [(336 + 72) / 480, (360 + 90) / 540]
    )
    for row in window.itertuples():
        cell = world.scored[row.set].query("day < 10")
        expert = cell[(cell["wr_bucket"] >= 0.55) & (cell["n_games_bucket"] >= 100)]
        assert row.experienced_picks == len(expert) == row.picks / 4
        assert row.experienced_top1 == pytest.approx(
            (expert["target_rank"] == 1).mean()
        )
        assert row.log_loss == pytest.approx(cell["log_loss"].astype(float).mean())
        assert row.mean_top_prob == pytest.approx(cell["top_prob"].astype(float).mean())
        per_draft = (
            (cell["target_rank"] == 1).groupby(cell["draft_id"]).agg(["sum", "size"])
        )
        resid = per_draft["sum"] - row.top1 * per_draft["size"]
        n = len(per_draft)
        assert row.top1_se == pytest.approx(
            np.sqrt(n / (n - 1) * (resid**2).sum()) / row.picks
        )

    # The default window is the 19 days of the HOB file.
    assert bw.WINDOW_DAYS == 19
    window = run(world)["same_window.csv"]
    assert window["days"].tolist() == [19, 19]
    assert window["picks"].tolist() == [960, 1040]
    with pytest.raises(ValueError, match="at least 1"):
        run(world, "--window-days", "0")


def test_summary_records_definitions_digests_and_row_counts(world, monkeypatch):
    monkeypatch.setattr(bw, "MIN_PICKS", 400)
    metrics = world.private / "new_metrics.csv"
    scored = world.scored["NEW"]
    expert = scored[(scored["wr_bucket"] >= 0.55) & (scored["n_games_bucket"] >= 100)]
    cells = {
        ("all", "all_picks"): scored,
        ("all", "non_forced"): scored[scored["pack_size"] >= 2],
        ("expert", "all_picks"): expert,
        ("expert", "non_forced"): expert[expert["pack_size"] >= 2],
    }
    published = pd.DataFrame(
        [
            {
                "model": "DraftFM-tiny-d4",
                "set": "NEW",
                "slice": label,
                "picks": policy,
                "n_picks": len(cell),
                "top1": (cell["target_rank"] == 1).mean(),
            }
            for (label, policy), cell in cells.items()
        ]
    )
    published.to_csv(metrics, index=False)
    world.entries[1]["published_metrics"] = str(metrics)
    world.inputs.write_text(json.dumps(world.entries))
    tables = run(world)

    text = (world.out / "summary.json").read_text()
    for private_text in (str(world.private), str(Path.home()), "/somewhere/private"):
        assert private_text not in text
    summary = json.loads(text)
    assert summary["result_date"] == "20260301"
    assert summary["script"] == "scripts/eval_by_week.py"
    assert summary["script_sha256"] == bw.base.hob.sha(bw.__file__)
    assert summary["evalproto_sha256"] == bw.base.hob.sha(bw.evalproto.__file__)
    assert summary["model"] == world.model.name
    assert summary["checkpoint_sha256"] == CHECKPOINT
    assert (summary["min_dates"], summary["min_picks"]) == (7, 400)
    assert (summary["min_appearances"], summary["window_days"]) == (20, 19)
    assert summary["rows"] == {name: len(table) for name, table in tables.items()}
    assert summary["rows"]["first_pick_by_week.csv"] == 5
    for name in bw.TABLES:
        assert summary["outputs_sha256"][name] == bw.base.hob.sha(world.out / name)
    definitions = summary["definitions"]
    assert definitions == bw.definitions(19)
    assert "fewer than 400 picks" in definitions["partial"]
    assert "increasing order of int(sha1(draft_id).hexdigest(), 16)" in (
        definitions["own_week_equal_n_top1"]
    )
    assert "smallest fit half among the set's full weeks" in (
        definitions["own_week_equal_n_top1"]
    )
    assert "day indices 0 to 18" in definitions["same_window"]
    # Prose rules of the repo: no semicolons and no dashes used as punctuation.
    assert not any(mark in text for mark in (";", "—", "–"))

    assert [info["set"] for info in summary["sets"]] == ["OLD", "NEW", "GAP"]
    old, new, gap = summary["sets"]
    for info, entry in zip(summary["sets"], world.entries):
        predictions = world.private / entry["predictions"]
        assert info["predictions_file"] == "predictions.parquet"
        assert info["predictions_sha256"] == bw.base.hob.sha(predictions)
        assert info["drafts_file"] == Path(entry["drafts"]).name
        assert info["drafts_sha256"] == bw.base.hob.sha(entry["drafts"])
        assert (
            info["n_picks"] == info["draft_file_rows"] == len(world.scored[info["set"]])
        )
        assert info["format"] == "PremierDraft"
    assert (old["sample"], new["sample"], gap["sample"]) == ("in", "out", "out")
    assert (new["n_picks"], new["n_drafts"]) == (960, 240)
    assert (new["first_date"], new["last_date"]) == ("2026-01-05", "2026-01-19")
    assert (new["n_dates"], new["day_span"], new["weeks"]) == (15, 15, 3)
    assert new["full_weeks"] == [1, 2] and new["dates_without_rows"] == []
    assert (new["first_pick_rows"], new["second_pick_rows"]) == (240, 240)
    assert (old["first_pick_rows"], old["second_pick_rows"]) == (0, 280)
    assert gap["dates_without_rows"] == ["2026-02-04"]
    assert (gap["n_dates"], gap["day_span"], gap["full_weeks"]) == (13, 14, [2])
    assert new["overall"] == [
        {
            "slice": label,
            "picks": policy,
            "n_picks": len(cell),
            "top1": pytest.approx((cell["target_rank"] == 1).mean()),
        }
        for (label, policy), cell in cells.items()
    ]
    assert new["published_metrics"] == "new_metrics.csv"
    assert new["published_metrics_sha256"] == bw.base.hob.sha(metrics)
    assert old["published_metrics"] is None

    # The same inputs and date rewrite the same bytes.
    before = {p.name: p.read_bytes() for p in world.out.iterdir()}
    run(world)
    assert {p.name: p.read_bytes() for p in world.out.iterdir()} == before

    # A published file that disagrees stops the run and leaves the folder alone.
    published.loc[0, "top1"] += 1e-6
    published.to_csv(metrics, index=False)
    with pytest.raises(ValueError, match="NEW all/all_picks: computed top-1"):
        run(world)
    published.loc[0, "top1"] -= 1e-6
    published.assign(set="GAP").to_csv(metrics, index=False)
    with pytest.raises(ValueError, match="new_metrics.csv is for another set"):
        run(world)
    assert {p.name: p.read_bytes() for p in world.out.iterdir()} == before


def test_inputs_must_match_the_record_made_when_they_were_scored(world, model_dir):
    def rewrite(index, **changed):
        entries = [dict(entry) for entry in world.entries]
        entries[index].update(changed)
        world.inputs.write_text(json.dumps(entries))

    def record(code, **changed):
        path = world.private / "eval" / code / "prediction_summary.json"
        original = path.read_text()
        path.write_text(json.dumps({**json.loads(original), **changed}))
        return lambda: path.write_text(original)

    # A sample label must agree with the model's training list.
    for index, label in ((0, "out"), (1, "in")):
        rewrite(index, sample=label)
        with pytest.raises(ValueError, match="training list of _foundation/v2026"):
            run(world)
    rewrite(1, sample="held-out")
    with pytest.raises(ValueError, match="sample must be one of"):
        run(world)
    rewrite(1, set="old")
    with pytest.raises(ValueError, match="lists OLD twice"):
        run(world)
    rewrite(1, note="extra")
    with pytest.raises(ValueError, match=r"unknown keys \['note'\]"):
        run(world)
    world.inputs.write_text(json.dumps([{"set": "NEW", "sample": "out"}]))
    with pytest.raises(ValueError, match="every entry needs set, sample, predictions"):
        run(world)
    world.inputs.write_text("{}")
    with pytest.raises(ValueError, match="must be a non-empty json list"):
        run(world)

    # The scoring record names the set, the checkpoint and both digests.
    rewrite(0)
    for changed, message in (
        ({"set": "GAP"}, "NEW: the scoring record has set GAP"),
        ({"checkpoint_sha256": "d" * 64}, "has checkpoint_sha256 d"),
        ({"predictions_sha256": "0" * 64}, "has predictions_sha256 0"),
        ({"drafts_sha256": "0" * 64}, "has drafts_sha256 0"),
        ({"smoke_limit": 9}, "from a smoke run"),
        ({"scored_rows": 959}, "counts other rows"),
    ):
        restore = record("NEW", **changed)
        with pytest.raises(ValueError, match=message):
            run(world)
        restore()
    drafts = Path(world.entries[1]["drafts"])
    sidecar = Path(f"{drafts}.meta.json")
    sidecar.write_text(json.dumps({"sha256": "0" * 64}))
    with pytest.raises(ValueError, match="differs from its .meta.json sidecar"):
        run(world)
    sidecar.write_text(json.dumps({"sha256": bw.base.hob.sha(drafts), "etag": "e"}))
    record_path = world.private / "eval" / "NEW" / "prediction_summary.json"
    moved = record_path.with_suffix(".away")
    record_path.rename(moved)
    with pytest.raises(FileNotFoundError, match="no prediction_summary.json beside"):
        run(world)
    moved.rename(record_path)
    rewrite(2, drafts=str(drafts) + ".absent")
    with pytest.raises(FileNotFoundError, match="GAP: no drafts at"):
        run(world)
    assert not world.out.exists()

    # Predictions that lack a draft-file row stop the run, even with a
    # scoring record that agrees with them.
    raw, scored = build_set("NEW", "2026-01-05", range(15), 16)
    write_set(world.private, "NEW", raw, scored.iloc[:-1])
    rewrite(0)
    with pytest.raises(ValueError, match="NEW: rows per date differ"):
        run(world)
    write_set(world.private, "NEW", raw, scored.drop(columns="log_loss"))
    with pytest.raises(ValueError, match=r"lack columns \['log_loss'\]"):
        run(world)
    wrong = scored.assign(log_loss=scored["log_loss"] + np.float32(0.01))
    write_set(world.private, "NEW", raw, wrong)
    with pytest.raises(ValueError, match="log_loss column is not"):
        run(world)
    assert not world.out.exists()
    write_set(world.private, "NEW", raw, scored)
    run(world)
    assert (world.out / "summary.json").exists()


def test_sets_read_in_parallel_give_the_same_files(world, tmp_path):
    inline = run(world)
    kept = {p.name: p.read_bytes() for p in world.out.iterdir()}
    world.out = tmp_path / "pooled"
    pooled = run(world, jobs="3")
    assert {p.name: p.read_bytes() for p in world.out.iterdir()} == kept
    # Without the test's lower threshold every synthetic week is partial.
    assert inline["top1_by_week.csv"]["partial"].all()
    assert pooled["first_pick_by_week.csv"]["equal_n_fit_picks"].eq(0).all()
