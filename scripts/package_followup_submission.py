#!/usr/bin/env python3
"""Rebuild the follow-up tables, PDF, metadata, and portable source archive."""

import gzip
import hashlib
import io
import json
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[1]
PAPER = ROOT / "paper"
OUT = PAPER / "submission"


def tex_argument(source, command):
    """Read a balanced braced argument, including nested formatting commands."""
    start = source.index("\\" + command + "{") + len(command) + 2
    depth = 1
    for end in range(start, len(source)):
        if source[end] == "{" and source[end - 1] != "\\":
            depth += 1
        elif source[end] == "}" and source[end - 1] != "\\":
            depth -= 1
            if not depth:
                return source[start:end]
    raise ValueError(f"Unclosed argument for {command}")


def plain_tex(text, numbers=""):
    for name, value in re.findall(r"\\newcommand\{\\(\w+)\}\{([^{}]*)\}", numbers):
        text = re.sub(r"\\" + name + r"(?:\{\})?(?![A-Za-z])", lambda _: value, text)
    text = text.replace(r"\\", " ").replace(r"\%", "%")
    text = re.sub(r"\\(?:emph|textbf|textit|code)\{([^{}]*)\}", r"\1", text)
    text = re.sub(r"~?\\(?:cite|ref)\{[^{}]*\}", "", text)
    text = text.replace("---", "—").replace("--", "–").replace("~", " ")
    if "\\" in text or "{" in text or "}" in text:
        raise ValueError(f"Unsupported LaTeX in submission metadata: {text}")
    return " ".join(text.split())


def source_files(manifest):
    source = (PAPER / manifest["source"]).read_text()
    files = {}
    for original, packaged in manifest["figures"].items():
        if source.count(original) != 1:
            raise ValueError(f"Expected exactly one figure reference: {original}")
        source = source.replace(original, packaged)
        files[packaged] = (PAPER / original).read_bytes()
    files[manifest["source"]] = source.encode()
    for name in manifest["tables"]:
        relative = f"{manifest['data_directory']}/{name}"
        files[relative] = (PAPER / relative).read_bytes()
    for relative in manifest["card_images"]:
        files[relative] = (PAPER / relative).read_bytes()
    # These provenance files travel with the portable source, but contain no
    # individual draft records or third-party grade transcriptions.
    for relative in ("followup_manifest.json", "figs/cards/fra/sources.json"):
        files[relative] = (PAPER / relative).read_bytes()
    for name in (
        "table_inputs.json",
        "forecast_manifest.json",
        "fra_p1p1_forecast.csv",
        "fra_uncommons.csv",
    ):
        relative = f"{manifest['data_directory']}/{name}"
        files[relative] = (PAPER / relative).read_bytes()
    return source, files


def submission_metadata(source, manifest):
    numbers = (PAPER / manifest["data_directory"] / "model_numbers.tex").read_text()
    abstract = source.split(r"\begin{abstract}", 1)[1].split(r"\end{abstract}", 1)[0]
    pdf_info = subprocess.check_output(
        ["pdfinfo", str(PAPER / "draftfm_followup.pdf")], text=True
    )
    pages = int(re.search(r"^Pages:\s+(\d+)", pdf_info, re.MULTILINE)[1])
    figures = source.count(r"\begin{figure}")
    tables = source.count(r"\begin{table}")
    return {
        "title": plain_tex(tex_argument(source, "title")),
        "author": manifest["author"],
        "affiliation": manifest["affiliation"],
        "contact": manifest["contact"],
        "date": plain_tex(tex_argument(source, "date")),
        "abstract": plain_tex(abstract, numbers),
        "pages": pages,
        "figures": figures,
        "tables": tables,
        "status": "Local review copy; manuscript not submitted by this build",
        "original_paper": manifest["original_paper"],
        "arxiv_comments": (
            f"{pages} pages, {figures} figures, {tables} tables. "
            f"Follow-up to {manifest['original_paper']}. "
            "Out-of-sample evaluation of the unchanged DraftFM model on The Hobbit "
            "and its published Reality Fracture forecast. "
            "Code and artifacts: https://github.com/brianward92/mtga"
        ),
    }


def write_handoff(metadata):
    content = f"""# DraftFM follow-up submission handoff

{metadata['status']}. These files reflect the manuscript dated
**{metadata['date']}**. The FRA forecast already has its separate
[September 25 public release](https://github.com/brianward92/draftfm/releases/tag/fra-p1p1-2026-09-25).

Regenerate this handoff, its metadata, all tables, the PDF, and the portable
source archive after any manuscript change:

```bash
python3 scripts/package_followup_submission.py
```

## Submission metadata

- Title: {metadata['title']}
- Author: {metadata['author']}
- Affiliation: {metadata['affiliation']}
- Contact: {metadata['contact']}
- Original paper: {metadata['original_paper']}
- Keywords: machine learning; draft recommendation; prerelease forecasting; Magic: The Gathering; out-of-sample evaluation
- Suggested arXiv categories: cs.LG primary, cs.AI cross-list, as in the original paper.
- arXiv comments: `{metadata['arxiv_comments']}`

Abstract generated from the current manuscript:

> {metadata['abstract']}

## Files

- `draftfm_followup_ssrn.pdf`: {metadata['pages']}-page review PDF.
- `draftfm_followup_arxiv_source.tar.gz`: portable LaTeX source, generated
  tables, figures, forecast CSVs, and provenance manifests.
- `metadata.json`: title, abstract, date, and counts generated from this manuscript.
- `sha256.json`: source and submission-file hashes.
- `verification.json`: independent source-archive compilation and PDF-text check.

The source dependency list is in `../followup_manifest.json`. Building the
package consumes saved evaluation aggregates; it does not score, train, or
publish a model. Inspect the submission service's rendered PDF before
finalizing a submission. The six card images retain their Wizards of the
Coast attribution and source records in the archive.
"""
    (OUT / "README.md").write_text(content)


def verify_archive(archive, source_name):
    """Compile only the distributed files and compare the rendered text."""
    with tempfile.TemporaryDirectory(prefix="draftfm-followup-") as directory:
        target = Path(directory)
        with tarfile.open(archive) as packed:
            packed.extractall(target, filter="data")
        result = subprocess.run(
            [
                "latexmk",
                "-pdf",
                "-interaction=nonstopmode",
                "-halt-on-error",
                source_name,
            ],
            cwd=target,
            capture_output=True,
            text=True,
        )
        if result.returncode:
            raise RuntimeError(
                "Portable source archive failed to compile:\n"
                + result.stdout
                + result.stderr
            )
        filename = Path(source_name).with_suffix(".pdf").name
        expected = subprocess.check_output(["pdftotext", str(PAPER / filename), "-"])
        actual = subprocess.check_output(["pdftotext", str(target / filename), "-"])
        if actual != expected:
            raise ValueError("Portable source PDF text differs from the review PDF")
    return {
        "source_archive_sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
        "review_pdf_sha256": hashlib.sha256(
            (PAPER / filename).read_bytes()
        ).hexdigest(),
        "standalone_compile": True,
        "rendered_text_identical": True,
    }


def main():
    manifest = json.loads((PAPER / "followup_manifest.json").read_text())
    subprocess.run(
        [sys.executable, str(ROOT / "scripts/build_followup_tables.py")],
        check=True,
        cwd=ROOT,
    )
    subprocess.run(
        [
            "latexmk",
            "-cd",
            "-pdf",
            "-interaction=nonstopmode",
            "-halt-on-error",
            str(PAPER / manifest["source"]),
        ],
        check=True,
        cwd=ROOT,
    )
    OUT.mkdir(parents=True, exist_ok=True)
    source, files = source_files(manifest)
    archive = OUT / "draftfm_followup_arxiv_source.tar.gz"
    with archive.open("wb") as stream:
        with gzip.GzipFile(fileobj=stream, mode="wb", filename="", mtime=0) as zipped:
            with tarfile.open(fileobj=zipped, mode="w|") as tar:
                for name, content in sorted(files.items()):
                    info = tarfile.TarInfo(name)
                    info.size = len(content)
                    info.mode = 0o644
                    info.mtime = 0
                    tar.addfile(info, io.BytesIO(content))
    pdf = (PAPER / "draftfm_followup.pdf").read_bytes()
    (OUT / "draftfm_followup_ssrn.pdf").write_bytes(pdf)
    metadata = submission_metadata(source, manifest)
    (OUT / "metadata.json").write_text(
        json.dumps(metadata, indent=2, ensure_ascii=False) + "\n"
    )
    write_handoff(metadata)
    verification = verify_archive(archive, manifest["source"])
    (OUT / "verification.json").write_text(json.dumps(verification, indent=2) + "\n")
    hashes = {
        name: hashlib.sha256(content).hexdigest()
        for name, content in sorted(files.items())
    }
    for path in (
        archive,
        OUT / "draftfm_followup_ssrn.pdf",
        OUT / "metadata.json",
        OUT / "verification.json",
    ):
        hashes[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    (OUT / "sha256.json").write_text(json.dumps(hashes, indent=2) + "\n")
    print(f"SSRN PDF: {OUT / 'draftfm_followup_ssrn.pdf'}")
    print(f"arXiv source: {archive}")


if __name__ == "__main__":
    main()
