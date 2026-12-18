"""Formatting helpers and forecast-interval arithmetic of the OOS paper build (offline)."""

import math

import numpy as np
import pandas as pd
import pytest

from mtga.foundation import evalproto
from scripts import build_oos_paper as bp


def test_fmt_fixed_rounds_signs_and_drops_negative_zero():
    assert bp.fmt_fixed(1.23456, 2) == "1.23"
    assert bp.fmt_fixed(-1.23456, 2) == "$-$1.23"
    assert bp.fmt_fixed(-1.23456, 2, tex=False) == "-1.23"
    assert bp.fmt_fixed(1.2, 1, sign=True) == "+1.2"
    assert bp.fmt_fixed(-0.0004, 2) == "0.00"
    assert bp.fmt_fixed(-0.0004, 2, sign=True) == "0.00"
    assert bp.fmt_fixed(float("nan"), 2) == "--"
    assert bp.fmt_fixed(None, 2) == "--"


def test_fmt_pct_and_ci():
    assert bp.fmt_pct(0.5733885928514272) == "57.34"
    assert bp.fmt_pct(0.5733885928514272, 1) == "57.3"
    assert bp.fmt_pct(-0.028872, 2, sign=True) == "$-$2.89"
    assert bp.fmt_pct(0.0536570523760093, 2, sign=True) == "+5.37"
    assert bp.fmt_ci(0.5733885928514272, 0.572613349320868, 0.5741792268373946) == (
        "57.34 [57.26, 57.42]"
    )


def test_fmt_int_uses_thousands_separators_and_refuses_fractions():
    assert bp.fmt_int(1833289) == "1,833,289"
    assert bp.fmt_int(19) == "19"
    assert bp.fmt_int(np.int64(43650)) == "43,650"
    assert bp.fmt_int(81674.0) == "81,674"
    with pytest.raises(ValueError):
        bp.fmt_int(1.5)


def test_tex_escape_and_names():
    assert bp.tex_escape("A & B 50% $1 #2 x_y") == r"A \& B 50\% \$1 \#2 x\_y"
    assert bp.tex_escape("Dáin Ironfoot") == "Dáin Ironfoot"
    assert bp.camel("limited_level_ups") == "LimitedLevelUps"
    assert bp.camel("hob_fitted") == "HobFitted"
    assert bp.join_words(["A"]) == "A"
    assert bp.join_words(["A", "B"]) == "A and B"
    assert bp.join_words(["A", "B", "C"]) == "A, B and C"
    assert bp.value_range([0.0714, 0.0715]) == "7.1"
    assert bp.value_range([0.0714, 0.0748]) == "7.1 to 7.5"
    assert bp.week_word(1) == "One" and bp.week_word(6) == "Six"


def test_http_date():
    assert bp.http_date("Sun, 22 Nov 2026 18:50:11 GMT") == "2026-11-22"
    assert bp.http_date("Thu, 03 Sep 2026 11:52:05 GMT") == "2026-09-03"


def test_long_date_and_utc_time():
    assert bp.long_date("2026-08-09") == "August 9, 2026"
    assert bp.long_date("2026-08-09T19:09:49") == "August 9, 2026"
    assert bp.long_date("2027-02-05") == "February 5, 2027"
    assert bp.utc_time("2026-09-20T16:47:20.540572+00:00") == "2026-09-20 16:47:20 UTC"
    assert bp.utc_time("2026-08-09T19:33:45-04:00") == "2026-08-09 23:33:45 UTC"
    with pytest.raises(ValueError):
        bp.utc_time("2026-08-09T19:09:49")


def test_or_words_and_breakable_names():
    assert bp.or_words(["2"]) == "2"
    assert bp.or_words(["2", "3"]) == "2 or 3"
    assert bp.or_words(["1", "2", "3"]) == "1, 2 or 3"
    digest = "a16c34767aa382e7703f480207f8480484e29ad22bbab2142aa2195e9b9a94a9"
    assert bp.tex_digest(digest) == (
        r"\texttt{a16c34767aa382e7\allowbreak 703f480207f84804\allowbreak "
        r"84e29ad22bbab214\allowbreak 2aa2195e9b9a94a9}"
    )
    with pytest.raises(ValueError):
        bp.tex_digest("a16c")
    assert bp.tex_file("a_b.csv") == r"\texttt{a\_\allowbreak{}b.\allowbreak{}csv}"


def test_prediction_interval_worked_example():
    # Round numbers: mean 2, s = 1, t(0.90, 2) = 1.885618, sqrt(4/3) = 1.154701.
    out = bp.prediction_interval([1.0, 2.0, 3.0])
    assert out["n"] == 3
    assert out["mean"] == pytest.approx(2.0)
    assert out["sd"] == pytest.approx(1.0)
    assert out["t"] == pytest.approx(1.8856180831641267, abs=1e-12)
    assert out["inflation"] == pytest.approx(math.sqrt(4.0 / 3.0))
    assert out["half_width"] == pytest.approx(1.8856180831641267 * math.sqrt(4.0 / 3.0))
    assert out["lo"] == pytest.approx(2.0 - 2.177324, abs=1e-6)
    assert out["hi"] == pytest.approx(2.0 + 2.177324, abs=1e-6)


def test_prediction_interval_known_t_quantiles_and_level():
    # t(0.90, 1) = 3.077684, t(0.90, 4) = 1.533206; t(0.975, 2) = 4.302653.
    assert bp.prediction_interval([0.0, 1.0])["t"] == pytest.approx(3.077684, abs=1e-6)
    assert bp.prediction_interval([0, 1, 2, 3, 4])["t"] == pytest.approx(
        1.533206, abs=1e-6
    )
    assert bp.prediction_interval([1, 2, 3], level=0.95)["t"] == pytest.approx(
        4.302653, abs=1e-6
    )


def test_prediction_interval_on_the_first_window_values():
    # Table 9 row (a): top-1 over the first 19 days of HOB, FRA and TRK.
    values = [0.5733885928514272, 0.5409577272851086, 0.5612760563448036]
    out = bp.prediction_interval(values)
    mean = sum(values) / 3
    sd = math.sqrt(sum((v - mean) ** 2 for v in values) / 2)
    half = 1.8856180831641267 * sd * math.sqrt(1 + 1 / 3)
    assert out["mean"] == pytest.approx(mean, abs=1e-15)
    assert out["sd"] == pytest.approx(sd, abs=1e-15)
    assert out["lo"] == pytest.approx(mean - half, abs=1e-12)
    assert out["hi"] == pytest.approx(mean + half, abs=1e-12)
    assert bp.fmt_pct(out["lo"]) == "52.29" and bp.fmt_pct(out["hi"]) == "59.42"


def test_prediction_interval_refuses_too_few_or_nonfinite():
    with pytest.raises(ValueError):
        bp.prediction_interval([1.0])
    with pytest.raises(ValueError):
        bp.prediction_interval([1.0, float("nan"), 2.0])


def test_sign_pattern():
    assert bp.sign_pattern([0.1, 0.2, 0.3]) == "positive"
    assert bp.sign_pattern([-0.1, -0.2]) == "negative"
    assert bp.sign_pattern([-0.1, 0.2, 0.3]) == "mixed"
    assert bp.sign_pattern([0.0, 0.2]) == "mixed"


def test_dodge_spreads_crowded_labels_and_keeps_order():
    assert bp.dodge([1.0, 5.0], 0.5) == [1.0, 5.0]
    placed = bp.dodge([0.70, 0.701, 0.69], 0.01)
    assert placed[2] < placed[0] < placed[1]
    ordered = sorted(placed)
    assert all(b - a >= 0.01 - 1e-12 for a, b in zip(ordered, ordered[1:]))
    assert np.mean(placed) == pytest.approx(np.mean([0.70, 0.701, 0.69]))


def test_tabular_layout_and_row_check():
    body = bp.tabular(
        "lr", ["Set", "Top-1"], [["HOB", "57.34"], bp.MIDRULE, ["FRA", "53.22"]]
    )
    assert body == (
        "% colspec: lr\n\\toprule\nSet & Top-1 \\\\\n\\midrule\nHOB & 57.34 \\\\\n"
        "\\midrule\nFRA & 53.22 \\\\\n\\bottomrule\n"
    )
    with pytest.raises(ValueError):
        bp.tabular("lr", ["Set", "Top-1"], [["HOB"]])


def test_calibration_bins_match_evalproto_ece():
    rng = np.random.default_rng(7)
    n = 10_007
    confidence = rng.uniform(0.2, 1.0, n)
    confidence[:50] = 0.5  # ties exercise the stable sort
    correct = rng.uniform(size=n) < confidence - 0.05
    frame = pd.DataFrame(
        {"top_prob": confidence, "target_rank": np.where(correct, 1, 2)}
    )
    bins, ece = bp.calibration_bins(confidence, correct)
    assert len(bins) == evalproto.ECE_BINS
    assert bins["picks"].sum() == n
    assert ece == pytest.approx(evalproto.ece(frame), abs=1e-15)
    assert bins["mean_confidence"].is_monotonic_increasing


def test_macros_check_names_and_render():
    macros = bp.Macros()
    macros.add("oosHOBTopOne", "57.34", "HOB top-1")
    with pytest.raises(ValueError):
        macros.add("oosHOBTopOne", "1", "again")
    with pytest.raises(ValueError):
        macros.add("oosTop1", "1", "digits are not allowed in a macro name")
    with pytest.raises(ValueError):
        macros.add("HOBTopOne", "1", "missing prefix")
    assert macros.render().endswith("\\newcommand{\\oosHOBTopOne}{57.34} % HOB top-1\n")


def test_sources_fail_loudly_and_record_digests(tmp_path):
    src = bp.Sources()
    with pytest.raises(FileNotFoundError):
        src.path(tmp_path / "absent.csv", "test input")
    path = tmp_path / "x.csv"
    path.write_text("a\n1\n")
    assert src.csv(path, "test input")["a"].tolist() == [1]
    (entry,) = src.files.values()
    assert entry["sha256"] == bp.sha256_file(path) and entry["bytes"] == 4
    with pytest.raises(ValueError):
        src.path(path, "test input", expect_sha256="0" * 64)


def test_one_row_and_parse_predictions(tmp_path):
    frame = pd.DataFrame({"set": ["HOB", "FRA"], "v": [1, 2]})
    assert bp.one_row(frame, set="FRA")["v"] == 2
    with pytest.raises(ValueError):
        bp.one_row(frame, set="TRK")
    out = bp.parse_predictions([f"fra={tmp_path / 'p.parquet'}"])
    assert out["FRA"] == tmp_path / "p.parquet" and set(out) == set(bp.UNSEEN)
    with pytest.raises(ValueError):
        bp.parse_predictions(["NAU=x"])
