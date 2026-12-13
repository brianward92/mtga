#!/usr/bin/env python
"""Build the follow-up paper's tables from the existing frozen results."""

import csv
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def escape(value):
    replacements = {
        "\\": r"\textbackslash{}",
        "&": r"\&",
        "%": r"\%",
        "$": r"\$",
        "#": r"\#",
        "_": r"\_",
        "{": r"\{",
        "}": r"\}",
        "~": r"\textasciitilde{}",
        "^": r"\textasciicircum{}",
    }
    return "".join(replacements.get(c, c) for c in str(value))


def read_csv(path):
    with path.open(newline="") as stream:
        return list(csv.DictReader(stream))


def write_rows(path, columns, header, rows):
    content = [
        r"\begin{tabular}{" + columns + "}",
        r"\toprule",
        " & ".join(escape(x) for x in header) + r" \\",
        r"\midrule",
    ]
    content += [" & ".join(escape(x) for x in row) + r" \\" for row in rows]
    content += [r"\bottomrule", r"\end{tabular}"]
    path.write_text("\n".join(content) + "\n")


def model_tables(out, labels):
    """Carry the introduction paper's metrics into the follow-up verbatim."""
    results = ROOT / "docs/results/hob_model_20260927"
    inputs = [
        results / "metrics.csv",
        results / "creator_stages.csv",
        results / "summary.json",
    ]
    provenance = json.loads(inputs[2].read_text())
    lineage = json.loads((ROOT / "paper/followup_manifest.json").read_text())
    for key in ("checkpoint_sha256", "feature_manifest_content_hash", "drafts_sha256"):
        if provenance[key] != lineage[key]:
            raise ValueError(f"HOB results do not match the recorded lineage: {key}")
    if not provenance["sealed_forecast_identical_ordering"]:
        raise ValueError("HOB inputs did not reproduce the original forecast")
    metrics = read_csv(inputs[0])
    cells = {(r["slice"], r["picks"]): r for r in metrics}
    order = [
        ("all", "all_picks"),
        ("all", "non_forced"),
        ("expert", "all_picks"),
        ("expert", "non_forced"),
    ]
    if len(metrics) != 4 or len(cells) != 4 or set(cells) != set(order):
        raise ValueError("Expected exactly the original four model populations")
    rows = []
    for population, picks in order:
        row = cells[population, picks]
        rows.append(
            [
                "All players" if population == "all" else "Experienced",
                "All" if picks == "all_picks" else "Non-forced",
                f"{int(row['n_picks']):,}",
                f"{100 * float(row['top1']):.2f}",
                f"{100 * float(row['top3']):.2f}",
                f"{float(row['log_loss']):.3f}",
                f"{float(row['ece']):.4f}",
            ]
        )
    write_rows(
        out / "model_metrics.tex",
        "llrrrrr",
        ["Players", "Picks", "Count", "Top-1", "Top-3", "Log loss", "ECE"],
        rows,
    )
    all_picks = cells["all", "all_picks"]
    nonforced = cells["all", "non_forced"]
    numbers = {
        "HobPicks": f"{int(all_picks['n_picks']):,}",
        "HobAllTopOne": f"{100 * float(all_picks['top1']):.2f}",
        "HobNonforcedTopOne": f"{100 * float(nonforced['top1']):.2f}",
        "HobExpertTopOne": f"{100 * float(cells['expert', 'all_picks']['top1']):.2f}",
        "HobExpertNonforcedTopOne": f"{100 * float(cells['expert', 'non_forced']['top1']):.2f}",
        "HobAllRandom": f"{100 * float(all_picks['random_top1']):.2f}",
        "HobNonforcedRandom": f"{100 * float(nonforced['random_top1']):.2f}",
    }
    (out / "model_numbers.tex").write_text(
        "".join(
            rf"\newcommand{{\{name}}}{{{value}}}" + "\n"
            for name, value in numbers.items()
        )
    )
    comparisons = [
        r
        for r in read_csv(inputs[1])
        if r["coverage"] == "shared_full_reviews" and r["decisions"] == "non_forced"
    ]
    columns = [
        ("all", "p1p1"),
        ("all", "later"),
        ("expert", "p1p1"),
        ("expert", "later"),
    ]
    sources = sorted({r["source"] for r in comparisons})
    lookup = {(r["source"], r["population"], r["stage"]): r for r in comparisons}
    expected = {
        (source, population, stage)
        for source in sources
        for population, stage in columns
    }
    if not sources or len(lookup) != len(comparisons) or set(lookup) != expected:
        raise ValueError("Incomplete or duplicate shared creator-stage results")
    model = [lookup[sources[0], *cell] for cell in columns]
    for source in sources[1:]:
        for i, cell in enumerate(columns):
            other = lookup[source, *cell]
            for key in ("draftfm_accuracy", "eligible_picks", "eligible_drafts"):
                if other[key] != model[i][key]:
                    raise ValueError("Creator table populations are not identical")
    stage_rows = [
        ["DraftFM, original model"]
        + [f"{100 * float(r['draftfm_accuracy']):.2f}" for r in model]
    ]
    compact_labels = {
        "limited_level_ups": "Limited Level-Ups",
        "cardgamebase": "Card Game Base",
        "draftsim_review": "Draftsim review",
        "draftsim_pickorder": "Draftsim app",
    }
    for source in sources:
        stage_rows.append(
            [compact_labels.get(source, labels.get(source, source))]
            + [
                f"{100 * float(lookup[source, *cell]['creator_accuracy']):.2f}"
                for cell in columns
            ]
        )
    stage_rows.append(
        ["Uniform random"] + [f"{100 * float(r['random_accuracy']):.2f}" for r in model]
    )
    stage_rows.append(["Choices"] + [f"{int(r['eligible_picks']):,}" for r in model])
    write_rows(
        out / "creator_stages.tex",
        "lrrrr",
        ["Predictor", "All: P1P1", "All: later", "Exp.: P1P1", "Exp.: later"],
        stage_rows,
    )
    return inputs


def main():
    hob = ROOT / "docs/results/hob_oos_20260920"
    fra = ROOT / "data/forecast_20260919/fra"
    out = ROOT / "paper/data/followup_20260920"
    out.mkdir(parents=True, exist_ok=True)
    # The included forecast lets a checkout rebuild the paper without private
    # feature caches or the original local scoring directory.
    if not (fra / "fra_p1p1_forecast.csv").exists():
        fra = out
    inputs = [
        hob / "headline.csv",
        hob / "shared_p1p1.csv",
        hob / "fitted_comparisons.csv",
        fra / "fra_p1p1_forecast.csv",
        fra / "fra_uncommons.csv",
        fra / "forecast_manifest.json",
    ]
    manifest = json.loads(inputs[-1].read_text())
    forecast_hash = hashlib.sha256(inputs[3].read_bytes()).hexdigest()
    if forecast_hash != manifest["outputs"]["fra_p1p1_forecast.csv"]:
        raise ValueError("FRA forecast differs from its recorded manifest")
    headline = read_csv(inputs[0])
    labels = {r["source"]: r["label"] for r in headline}
    model_inputs = model_tables(out, labels)
    write_rows(
        out / "headline.tex",
        "lrr",
        ["Predictor", "Experienced", "All players"],
        [
            [
                r["label"],
                f"{100 * float(r['expert']):.2f}%",
                f"{100 * float(r['all_players']):.2f}%",
            ]
            for r in headline
        ],
    )
    paired = [r for r in read_csv(inputs[1]) if r["population"] == "expert"]
    rows = [
        [
            labels[r["source"]],
            f"{100 * float(r['delta']):+.2f}",
            f"[{100 * float(r['delta_ci_low']):+.2f}, {100 * float(r['delta_ci_high']):+.2f}]",
        ]
        for r in paired
    ]
    b = next(
        r
        for r in read_csv(inputs[2])
        if r["population"] == "expert" and r["source"] == "draftfm"
    )
    rows.append(
        [
            "HOB-trained choice model",
            f"{-100 * float(b['hob_fitted_minus_source']):+.2f}",
            f"[{-100 * float(b['delta_ci_high']):+.2f}, {-100 * float(b['delta_ci_low']):+.2f}]",
        ]
    )
    write_rows(
        out / "paired.tex",
        "lrr",
        ["Comparator", "DraftFM minus comparator", "95% interval"],
        rows,
    )
    forecast = read_csv(inputs[3])
    write_rows(
        out / "fra_top10.tex",
        "rlcc",
        ["Rank", "Card", "Rarity", "Grade"],
        [
            [r["rank"], r["name"], r["rarity"].title(), r["letter"]]
            for r in forecast[:10]
        ],
    )
    uncommons = [r for r in forecast if r["set"] == "FRA" and r["rarity"] == "uncommon"]
    assert len(uncommons) == 109
    write_rows(
        out / "fra_uncommons10.tex",
        "rlrc",
        ["U rank", "Card", "Overall rank", "Grade"],
        [
            [i, r["name"], r["rank"], r["letter"]]
            for i, r in enumerate(uncommons[:10], 1)
        ],
    )
    for name in [
        "fra_p1p1_forecast.csv",
        "fra_uncommons.csv",
        "forecast_manifest.json",
    ]:
        (out / name).write_bytes((fra / name).read_bytes())
    # Record the forecast's canonical source paths even when a clean checkout
    # reads the identical included copies instead of the local scoring cache.
    canonical_inputs = inputs[:3] + [
        ROOT / "data/forecast_20260919/fra" / path.name for path in inputs[3:]
    ]
    provenance = {
        str(canonical.relative_to(ROOT)): hashlib.sha256(
            actual.read_bytes()
        ).hexdigest()
        for canonical, actual in zip(canonical_inputs, inputs)
    }
    provenance.update(
        {
            str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in model_inputs
        }
    )
    (out / "table_inputs.json").write_text(json.dumps(provenance, indent=2) + "\n")
    print(out)


if __name__ == "__main__":
    main()
