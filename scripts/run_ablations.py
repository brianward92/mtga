#!/usr/bin/env python
"""Train and score the DraftFM ablation arms of a plan, one arm at a time.

The plan is a JSON list of arms. Each arm has a name, its switches, a seed
and a width:

    [
      {"name": "baseline", "switches": {}, "seed": 17, "width": 256},
      {"name": "no_skill", "switches": {"no_skill": true}, "seed": 17, "width": 256},
      {"name": "tag_embed_32", "switches": {"tag_embed_dim": 32}, "seed": 17, "width": 256}
    ]

The switches are no_skill, no_interaction, no_pool, no_context and no_text
(true or false) and tag_embed_dim (a whole number, 0 means off). An arm with
no switch on is a baseline.

For each arm, in plan order, the runner does four things.

1. Train. It calls scripts/train_draftfm.py with the recipe of the August
   d=256 development model (ledger run 20260809_010831_brian_rebuild_20260808_d256,
   launched by scripts/run_draftfm_width_sweep.py). The recipe is read from
   that ledger row. Only the run name, the seed, the width and the switches
   change. After training, the saved config is checked against the recipe
   key by key.
2. Score. It calls scripts/eval_rebuild_dev.py predict on every pick of BRO,
   FDN and MSH. Each pick is scored with the drafter's own skill inputs.
   In the no_skill arm the model replaces them with the missing id itself.
   The per-pick files stay under the data root.
3. Check. It calls scripts/eval_rebuild_dev.py sanity, which scores a sample
   of the training sets' validation drafts through the same path and records
   how close it comes to the trainer's own validation top-1.
4. Measure. It writes the arm's metrics to the results folder. For each set
   and slice these are the pick count, top-1 agreement, mean log loss, and
   their standard errors with drafts as clusters. It also writes the paired
   difference against the baseline arm of the same seed and width. A second
   baseline seed is compared with the first baseline of its width, which
   shows how far two seeds of one recipe land apart.

Only aggregates go to the results folder. When every arm is done, the runner
also runs eval_rebuild_dev.py report over all arms into the data root.

Files under the data root (--data-root, a folder with the rebuilt shards):

    foundation/runs/<stamp>_<name>_<arm>/       checkpoints, written by the trainer
    ablations/<name>/preds/<arm>/<SET>.<FORMAT>.parquet (and .json)
    ablations/<name>/sanity/sanity_<arm>.json
    ablations/<name>/reports/                   eval_rebuild_dev.py report output
    logs/<name>/runner.log                      what the runner did
    logs/<name>/<arm>.<stage>.log               output of each child process
    logs/<name>/status.json                     state of every arm, rewritten often
    logs/<name>/STOP                            create it to stop after this arm

Resuming. Start the same command again. An arm whose metrics file exists is
skipped. A finished training run is kept, and scoring resumes from there. A
run folder without record.json is a cut-off training run: it is deleted and
the arm trains again from step 0, because the trainer cannot resume. The
runner deletes nothing but the cut-off run folders, prediction folder and
sanity file of the arm it is working on.

Stopping. `touch <data root>/logs/<name>/STOP` stops the queue after the arm in
progress. `kill -TERM <runner pid>` stops it at once. The training run in
progress is then lost and repeats on the next start. A lock file stops a
second runner, and a trainer left running by a killed runner, from writing
at the same time.

The smoke options (--max-steps, --eval-limit) are for checking the chain end
to end on a short run. They refuse to write into the default results folder,
append _smoke to the queue name and default to a separate ledger in its logs.
"""

import argparse
import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
import traceback
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

TRAIN_SCRIPT = REPO_ROOT / "scripts" / "train_draftfm.py"
EVAL_SCRIPT = REPO_ROOT / "scripts" / "eval_rebuild_dev.py"
LEDGER = REPO_ROOT / "experiments" / "ledger.jsonl"
DEFAULT_PLAN = REPO_ROOT / "experiments" / "ablation_plan_20261213.json"
DEFAULT_RESULTS = REPO_ROOT / "docs" / "results" / "ablations_20261213"
DEFAULT_NAME = "abl20261213"

AUGUST_RUN_ID = "20260809_010831_brian_rebuild_20260808_d256"
HOLDOUT = ("BRO", "FDN", "MSH")
DEV_SHARDS = (
    ("BRO", "PremierDraft"),
    ("BRO", "TradDraft"),
    ("FDN", "PremierDraft"),
    ("FDN", "TradDraft"),
    ("MSH", "PremierDraft"),
)
MIN_FREE_BYTES = 5 * 1024**3

FLAG_SWITCHES = ("no_skill", "no_interaction", "no_pool", "no_context", "no_text")
SWITCH_FLAGS = {
    "no_skill": "--no-skill",
    "no_interaction": "--no-interaction",
    "no_pool": "--no-pool",
    "no_context": "--no-context",
    "no_text": "--no-text",
}
SWITCH_KEYS = FLAG_SWITCHES + ("tag_embed_dim",)
ARM_KEYS = ("name", "switches", "seed", "width")
NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_]*$")
RUN_DIR_PATTERN = re.compile(r"^\d{8}_\d{6}_(?P<name>.+)$")
VAL_LINE = re.compile(r"^\[val\] step (\d+) ")

# Published d=256 development results (paper, width table and appendix).
# Shown beside the new baseline in summary.md. Top-1 in percent.
PAPER_D256 = {
    "BRO": {"top1_all": 50.83, "top1_nf": 47.33, "ll_all": 1.3135, "ll_nf": 1.4071},
    "FDN": {"top1_all": 60.37, "top1_nf": 57.32, "ll_all": 1.0320, "ll_nf": 1.1115},
    "MSH": {"top1_all": 56.67, "top1_nf": 53.34, "ll_all": 1.1352, "ll_nf": 1.2225},
}

SLICES = ("all", "expert", "first_pick", "expert_first_pick")
POLICIES = ("all_picks", "non_forced")
PROB_FLOOR = 1e-12
PRED_COLUMNS = [
    "draft_id",
    "pack_number",
    "pick_number",
    "n_options",
    "target_rank",
    "pick_prob",
    "wr_bucket",
    "n_games_bucket",
]
ALIGN_COLUMNS = (
    "draft_id",
    "pack_number",
    "pick_number",
    "n_options",
    "n_games_bucket",
)

# Runs train_draftfm.py with the experiment ledger pointed at another file.
# Smoke runs use it so they do not add rows to experiments/ledger.jsonl.
LEDGER_SHIM = (
    "import runpy, sys\n"
    "from pathlib import Path\n"
    "from mtga.foundation import runlog\n"
    "runlog.LEDGER = Path(sys.argv[1])\n"
    "script = sys.argv[2]\n"
    "sys.argv = sys.argv[2:]\n"
    "runpy.run_path(script, run_name='__main__')\n"
)


class PlanError(ValueError):
    """The plan file is not a valid list of arms."""


class ArmFailed(RuntimeError):
    """A stage of one arm failed. The queue stops."""


class Interrupted(RuntimeError):
    """The runner got SIGTERM or SIGINT."""


# -- plan --------------------------------------------------------------------


@dataclass(frozen=True)
class Arm:
    name: str
    switches: tuple  # sorted (key, value) pairs of the switches that are on
    seed: int
    width: int

    @property
    def is_baseline(self):
        return not self.switches

    def switch_dict(self):
        return dict(self.switches)

    def spec(self):
        return {
            "name": self.name,
            "switches": self.switch_dict(),
            "seed": self.seed,
            "width": self.width,
        }


def _whole_number(value):
    return isinstance(value, int) and not isinstance(value, bool)


def parse_arm(entry, index):
    where = f"arm {index}"
    if not isinstance(entry, dict):
        raise PlanError(f"{where}: an arm must be a JSON object")
    missing = [key for key in ARM_KEYS if key not in entry]
    if missing:
        raise PlanError(f"{where}: missing {missing}")
    extra = sorted(set(entry) - set(ARM_KEYS) - {"note"})
    if extra:
        raise PlanError(f"{where}: unknown keys {extra}")
    name = entry["name"]
    if not isinstance(name, str) or not NAME_PATTERN.match(name):
        raise PlanError(
            f"{where}: name {name!r} must be lowercase letters, digits and _"
        )
    where = f"arm {name!r}"
    seed = entry["seed"]
    if not _whole_number(seed) or seed < 0:
        raise PlanError(f"{where}: seed must be a whole number of 0 or more")
    width = entry["width"]
    if not _whole_number(width) or width <= 0 or width % 4:
        raise PlanError(f"{where}: width must be a positive multiple of 4")
    switches = entry["switches"]
    if not isinstance(switches, dict):
        raise PlanError(f"{where}: switches must be a JSON object")
    unknown = sorted(set(switches) - set(SWITCH_KEYS))
    if unknown:
        raise PlanError(f"{where}: unknown switches {unknown}")
    active = {}
    for key, value in switches.items():
        if key == "tag_embed_dim":
            if not _whole_number(value) or value < 0:
                raise PlanError(f"{where}: tag_embed_dim must be 0 or more")
            if value:
                active[key] = value
        else:
            if not isinstance(value, bool):
                raise PlanError(f"{where}: {key} must be true or false")
            if value:
                active[key] = True
    return Arm(name, tuple(sorted(active.items())), seed, width)


def parse_plan(data):
    """A JSON list of arms (or {"arms": [...]}) -> list of Arm, checked."""
    if isinstance(data, dict) and "arms" in data:
        data = data["arms"]
    if not isinstance(data, list) or not data:
        raise PlanError("the plan must be a non-empty JSON list of arms")
    arms = [parse_arm(entry, index) for index, entry in enumerate(data)]
    names = [arm.name for arm in arms]
    repeated = sorted({n for n in names if names.count(n) > 1})
    if repeated:
        raise PlanError(f"arm names repeat: {repeated}")
    seen = {}
    for arm in arms:
        key = (arm.switches, arm.seed, arm.width)
        if key in seen:
            raise PlanError(
                f"arms {seen[key]!r} and {arm.name!r} have the same switches, "
                f"seed and width"
            )
        seen[key] = arm.name
    return arms


def load_plan(path):
    raw = Path(path).read_bytes()
    try:
        data = json.loads(raw)
    except ValueError as error:
        raise PlanError(f"{path}: not valid JSON ({error})") from error
    return parse_plan(data), hashlib.sha256(raw).hexdigest()


def comparisons(arms):
    """arm name -> (name of the arm it is compared with, kind), or None.

    An ablation arm is compared with the baseline of the same seed and width
    (kind "ablation"). A baseline is compared with the first baseline of its
    width when that one has another seed (kind "seed").
    """
    baselines = {}
    first_baseline = {}
    for arm in arms:
        if arm.is_baseline:
            baselines.setdefault((arm.seed, arm.width), arm.name)
            first_baseline.setdefault(arm.width, arm.name)
    out = {}
    for arm in arms:
        if not arm.is_baseline:
            against = baselines.get((arm.seed, arm.width))
            out[arm.name] = (against, "ablation") if against else None
        else:
            against = first_baseline[arm.width]
            out[arm.name] = (against, "seed") if against != arm.name else None
    return out


# -- recipe ------------------------------------------------------------------


def august_row(ledger=LEDGER):
    """The ledger row of the August d=256 development run."""
    with open(ledger) as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            if row.get("run_id") == AUGUST_RUN_ID:
                return row
    raise SystemExit(f"{ledger}: no row for {AUGUST_RUN_ID}")


def run_name(prefix, arm):
    return f"{prefix}_{arm.name}"


def trainer_command(arm, recipe, name, max_steps=0, python=sys.executable, ledger=None):
    """Command line of scripts/train_draftfm.py for one arm.

    The flags are the ones run_draftfm_width_sweep.py passed (holdout, seed,
    batch size, epochs, learning rate, width, --no-set-ctx). The other
    recipe values with a flag are passed too, so the command does not lean
    on the script's defaults. label_smoothing and val_max_picks have no flag,
    and preflight checks that their defaults equal the recipe.
    """
    command = [
        str(TRAIN_SCRIPT),
        "--name",
        name,
        "--holdout",
        ",".join(HOLDOUT),
        "--seed",
        str(arm.seed),
        "--batch-size",
        str(recipe["batch_size"]),
        "--epochs",
        str(recipe["epochs"]),
        "--lr",
        str(recipe["lr"]),
        "--d-model",
        str(arm.width),
        "--warmup-steps",
        str(recipe["warmup_steps"]),
        "--dropout",
        str(recipe["dropout"]),
        "--sampling-alpha",
        str(recipe["sampling_alpha"]),
        "--val-every",
        str(recipe["val_every"]),
        "--patience",
        str(recipe["patience"]),
        "--device",
        str(recipe["device"]),
    ]
    if not recipe["set_ctx"]:
        command.append("--no-set-ctx")
    if not recipe["parity_check"]:
        command.append("--no-parity-check")
    steps = max_steps or recipe.get("max_steps", 0)
    if steps:
        command += ["--max-steps", str(steps)]
    switches = arm.switch_dict()
    for key in FLAG_SWITCHES:
        if switches.get(key):
            command.append(SWITCH_FLAGS[key])
    if switches.get("tag_embed_dim"):
        command += ["--tag-embed-dim", str(switches["tag_embed_dim"])]
    if ledger is None:
        return [python] + command
    return [python, "-c", LEDGER_SHIM, str(ledger)] + command


def expected_config(arm, recipe, name, max_steps=0):
    """The config a finished run of this arm must have saved."""
    expected = dict(recipe)
    expected.update({"name": name, "seed": arm.seed, "d_model": arm.width})
    switches = arm.switch_dict()
    for key in FLAG_SWITCHES:
        expected[key] = bool(switches.get(key, False))
    expected["tag_embed_dim"] = int(switches.get("tag_embed_dim", 0))
    if max_steps:
        expected["max_steps"] = max_steps
    return expected


def config_problems(saved, arm, recipe, name, max_steps=0):
    """Differences between a saved run config and the arm's recipe."""
    expected = expected_config(arm, recipe, name, max_steps)
    problems = []
    for key, value in expected.items():
        if key == "sets":
            got = [list(pair) for pair in saved.get("sets", [])]
            if got != [list(pair) for pair in value]:
                problems.append("sets differ from the August run")
            continue
        default = (
            False if key in FLAG_SWITCHES else (0 if key == "tag_embed_dim" else None)
        )
        got = saved.get(key, default)
        if got != value:
            problems.append(f"{key}: saved {got!r}, expected {value!r}")
    columns = saved.get("tag_columns") or []
    if expected["tag_embed_dim"] and not columns:
        problems.append("tag_embed_dim is on but tag_columns is empty")
    if not expected["tag_embed_dim"] and columns:
        problems.append("tag_columns is set without tag_embed_dim")
    return problems


# -- files of one arm ----------------------------------------------------------


def arm_run_dirs(runs_root, name):
    """Run folders the trainer made for this run name, oldest first."""
    runs_root = Path(runs_root)
    if not runs_root.exists():
        return []
    found = []
    for path in runs_root.iterdir():
        match = RUN_DIR_PATTERN.match(path.name)
        if path.is_dir() and match and match["name"] == name:
            found.append(path)
    return sorted(found)


def file_sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def predictions_problem(pred_dir, run_id, limit):
    """'' when every development file of the arm is complete, else why not."""
    pred_dir = Path(pred_dir)
    for set_code, limited_type in DEV_SHARDS:
        path = pred_dir / f"{set_code}.{limited_type}.parquet"
        meta_path = path.with_suffix(".json")
        if not path.exists() or not meta_path.exists():
            return f"{path.name} or its .json is missing"
        try:
            meta = json.loads(meta_path.read_text())
        except ValueError:
            return f"{meta_path.name} is not valid JSON"
        if meta.get("run_id") != run_id:
            return f"{path.name} comes from run {meta.get('run_id')}"
        if (meta.get("limit_rows") or 0) != (limit or 0):
            return f"{path.name} was scored with limit {meta.get('limit_rows')}"
        if meta.get("parquet_sha256") != file_sha256(path):
            return f"{path.name} does not match the sha256 in its .json"
    return ""


def atomic_write(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(text)
    os.replace(temporary, path)


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def last_val_step(log_path):
    """Last '[val] step N' in the latest training attempt of a log, or None.

    The trainer validates every val_every steps, so this is the number of
    steps the run took.
    """
    log_path = Path(log_path)
    if not log_path.exists():
        return None
    text = log_path.read_text()
    attempt = text[text.rfind("start train:") :]
    last = None
    for line in attempt.splitlines():
        match = VAL_LINE.match(line)
        if match:
            last = int(match.group(1))
    return last


# -- statistics ----------------------------------------------------------------


def cluster_mean_se(values, clusters):
    """Mean of `values` and its standard error with clusters as the unit.

    This is the sandwich (Liang-Zeger) variance of a sample mean with the
    usual G/(G-1) correction, where G is the number of clusters:
    var = G/(G-1) * sum_g (S_g - n_g * mean)^2 / N^2, with S_g the sum and
    n_g the count of cluster g. With one value per cluster it equals the
    ordinary s/sqrt(N).
    """
    values = np.asarray(values, dtype=np.float64)
    n = len(values)
    if n == 0:
        return float("nan"), float("nan")
    mean = float(values.mean())
    codes, uniques = pd.factorize(np.asarray(clusters), sort=False)
    groups = len(uniques)
    if groups < 2:
        return mean, float("nan")
    centered = np.bincount(codes, weights=values - mean, minlength=groups)
    variance = groups / (groups - 1) * float(np.sum(centered**2)) / n**2
    return mean, float(np.sqrt(variance))


def pick_values(frame):
    rank = frame["target_rank"].to_numpy()
    prob = frame["pick_prob"].to_numpy(dtype=np.float64)
    return {
        "top1": (rank == 1).astype(np.float64),
        "log_loss": -np.log(np.clip(prob, PROB_FLOOR, 1.0)),
    }


def slice_masks(frame):
    """Boolean row masks of each (slice, policy) cell.

    The expert slice is the evalproto one: win-rate bucket at least 0.55 and
    games bucket at least 100 (unknown values are excluded). The first pick is
    pack 0, pick 0. A pick is forced when its pack has one real card.
    """
    from mtga.foundation import evalproto

    wr = frame["wr_bucket"].to_numpy(dtype=np.float64)
    games = frame["n_games_bucket"].to_numpy()
    with np.errstate(invalid="ignore"):
        expert = (wr >= evalproto.EXPERT_WR_BUCKET) & (
            games >= evalproto.EXPERT_GAMES_BUCKET
        )
    first = (frame["pack_number"].to_numpy() == 0) & (
        frame["pick_number"].to_numpy() == 0
    )
    everyone = np.ones(len(frame), dtype=bool)
    slices = {
        "all": everyone,
        "expert": expert,
        "first_pick": first,
        "expert_first_pick": expert & first,
    }
    policies = {
        "all_picks": everyone,
        "non_forced": frame["n_options"].to_numpy() >= 2,
    }
    return {
        (slice_name, policy): slices[slice_name] & policies[policy]
        for slice_name in SLICES
        for policy in POLICIES
    }


def load_set_predictions(pred_dir, set_code):
    """All formats of one set from one arm, draft keys made unique.

    Files are read in name order and each file's draft keys are offset past
    the previous file's, the same rule eval_rebuild_dev.py report uses.
    """
    frames = []
    offset = 0
    files = sorted(Path(pred_dir).glob(f"{set_code}.*.parquet"))
    for path in files:
        frame = pd.read_parquet(path, columns=PRED_COLUMNS)
        frame["draft_id"] = frame["draft_id"].to_numpy().astype(np.int64) + offset
        offset = int(frame["draft_id"].max()) + 1 if len(frame) else offset
        frames.append(frame)
    if not frames:
        return None, []
    return pd.concat(frames, ignore_index=True), [p.name for p in files]


def level_rows(frame, set_code):
    """Per (slice, policy): picks, drafts, top-1 and log loss with SEs."""
    values = pick_values(frame)
    drafts = frame["draft_id"].to_numpy()
    rows = []
    for (slice_name, policy), mask in slice_masks(frame).items():
        if not mask.any():
            continue
        top1, top1_se = cluster_mean_se(values["top1"][mask], drafts[mask])
        loss, loss_se = cluster_mean_se(values["log_loss"][mask], drafts[mask])
        rows.append(
            {
                "set": set_code,
                "slice": slice_name,
                "picks": policy,
                "n_picks": int(mask.sum()),
                "n_drafts": int(pd.unique(drafts[mask]).size),
                "top1": top1,
                "top1_se": top1_se,
                "log_loss": loss,
                "log_loss_se": loss_se,
            }
        )
    return rows


def check_aligned(frame_a, frame_b):
    """Both frames must hold the same picks in the same order."""
    if len(frame_a) != len(frame_b):
        raise ValueError(f"row counts differ: {len(frame_a)} and {len(frame_b)}")
    for column in ALIGN_COLUMNS:
        if not np.array_equal(frame_a[column].to_numpy(), frame_b[column].to_numpy()):
            raise ValueError(f"column {column} differs between the two arms")
    wr_a = frame_a["wr_bucket"].to_numpy(dtype=np.float64)
    wr_b = frame_b["wr_bucket"].to_numpy(dtype=np.float64)
    if not np.array_equal(wr_a, wr_b, equal_nan=True):
        raise ValueError("column wr_bucket differs between the two arms")


def paired_rows(frame_a, frame_b, set_code):
    """Paired difference A minus B per (slice, policy), drafts as clusters."""
    check_aligned(frame_a, frame_b)
    values_a = pick_values(frame_a)
    values_b = pick_values(frame_b)
    drafts = frame_a["draft_id"].to_numpy()
    diff_top1 = values_a["top1"] - values_b["top1"]
    diff_loss = values_a["log_loss"] - values_b["log_loss"]
    rows = []
    for (slice_name, policy), mask in slice_masks(frame_a).items():
        if not mask.any():
            continue
        d_top1, d_top1_se = cluster_mean_se(diff_top1[mask], drafts[mask])
        d_loss, d_loss_se = cluster_mean_se(diff_loss[mask], drafts[mask])
        rows.append(
            {
                "set": set_code,
                "slice": slice_name,
                "picks": policy,
                "n_picks": int(mask.sum()),
                "n_drafts": int(pd.unique(drafts[mask]).size),
                "top1_diff": d_top1,
                "top1_diff_se": d_top1_se,
                "log_loss_diff": d_loss,
                "log_loss_diff_se": d_loss_se,
            }
        )
    return rows


def add_mean_rows(rows, value_keys):
    """Unweighted three-set mean per (slice, policy), with SE.

    The sets share no drafts, so their estimates are independent and the
    SE of the mean is sqrt(sum of squared SEs) / 3.
    """
    out = list(rows)
    cells = {}
    for row in rows:
        if row["set"] in HOLDOUT:
            cells.setdefault((row["slice"], row["picks"]), []).append(row)
    for (slice_name, policy), group in cells.items():
        if sorted(r["set"] for r in group) != sorted(HOLDOUT):
            continue
        mean = {
            "set": "MEAN",
            "slice": slice_name,
            "picks": policy,
            "n_picks": int(sum(r["n_picks"] for r in group)),
            "n_drafts": int(sum(r["n_drafts"] for r in group)),
        }
        for key in value_keys:
            mean[key] = float(np.mean([r[key] for r in group]))
            mean[f"{key}_se"] = float(
                np.sqrt(sum(r[f"{key}_se"] ** 2 for r in group)) / len(group)
            )
        out.append(mean)
    return out


# -- runner --------------------------------------------------------------------


class Runner:
    def __init__(
        self,
        arms,
        plan_path,
        plan_sha,
        data_root,
        results,
        name=DEFAULT_NAME,
        max_steps=0,
        eval_limit=0,
        ledger=None,
        device="mps",
        final_report=True,
        python=sys.executable,
        recipe_row=None,
    ):
        self.arms = arms
        self.plan_path = Path(plan_path)
        self.plan_sha = plan_sha
        self.data_root = Path(data_root)
        self.results = Path(results)
        self.name = name
        self.max_steps = max_steps
        self.eval_limit = eval_limit
        self.ledger = ledger
        self.device = device
        self.final_report = final_report
        self.python = python
        self.recipe_row = recipe_row if recipe_row is not None else august_row()
        self.recipe = dict(self.recipe_row["config"])
        self.manifest_sha = self.recipe_row["featurizer_manifest_sha"]
        self.compare = comparisons(arms)

        self.runs_root = self.data_root / "foundation" / "runs"
        self.work = self.data_root / "ablations" / name
        self.preds_root = self.work / "preds"
        self.sanity_root = self.work / "sanity"
        self.log_dir = self.data_root / "logs" / name
        self.status_path = self.log_dir / "status.json"
        self.stop_path = self.log_dir / "STOP"
        self.lock_path = self.log_dir / "queue.lock"

        self.env = os.environ.copy()
        self.env["MTGA_DATA_ROOT"] = str(self.data_root)
        self.env["PYTHONPATH"] = os.pathsep.join(
            [str(REPO_ROOT)] + [p for p in [self.env.get("PYTHONPATH", "")] if p]
        )
        self.env.setdefault("PYTHONDONTWRITEBYTECODE", "1")

        self.lock_fd = None
        self.child = None
        self.interrupted = False
        self.status = None
        self.write_files = True

    # -- logging and status --

    def log(self, message):
        line = f"{utc_now()} {message}"
        print(line, flush=True)
        if not self.write_files:
            return
        self.log_dir.mkdir(parents=True, exist_ok=True)
        with open(self.log_dir / "runner.log", "a") as handle:
            handle.write(line + "\n")

    def init_status(self):
        previous = {}
        if self.status_path.exists():
            try:
                previous = json.loads(self.status_path.read_text()).get("arms", {})
            except ValueError:
                previous = {}
        self.status = {
            "plan": str(self.plan_path),
            "plan_sha256": self.plan_sha,
            "name": self.name,
            "data_root": str(self.data_root),
            "results": str(self.results),
            "work_dir": str(self.work),
            "log_dir": str(self.log_dir),
            "smoke": {"max_steps": self.max_steps, "eval_limit": self.eval_limit},
            "pid": os.getpid(),
            "host": socket.gethostname(),
            "started_utc": utc_now(),
            "updated_utc": utc_now(),
            "state": "running",
            "current": None,
            "arms": {},
        }
        for arm in self.arms:
            entry = {"state": "pending"}
            old = previous.get(arm.name) or {}
            for key in ("run_id", "train_wall_clock_s", "steps_run", "finished_utc"):
                if key in old:
                    entry[key] = old[key]
            self.status["arms"][arm.name] = entry
        self.write_status()

    def write_status(self):
        if self.status is None:
            return
        self.status["updated_utc"] = utc_now()
        atomic_write(self.status_path, json.dumps(self.status, indent=2) + "\n")

    def set_arm(self, arm, state, **fields):
        entry = self.status["arms"].setdefault(arm.name, {})
        entry["state"] = state
        entry.update(fields)
        if state in ("done", "skipped", "failed", "interrupted"):
            self.status["current"] = None
        else:
            self.status["current"] = {
                "arm": arm.name,
                "stage": state,
                "since_utc": utc_now(),
            }
        self.write_status()

    # -- lock and signals --

    def acquire_lock(self):
        self.log_dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise SystemExit(
                f"{self.lock_path} is held by another runner, or by a trainer "
                f"that a killed runner left behind (pgrep -fl train_draftfm)"
            )
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
        self.lock_fd = fd

    def on_signal(self, signum, frame):
        if self.interrupted and self.child is not None:
            self.child.kill()
            return
        self.interrupted = True
        if self.child is not None:
            self.child.send_signal(signal.SIGTERM)

    # -- children --

    def execute(self, command, log_path, stage):
        """Run one child process with its output in log_path."""
        log_path = Path(log_path)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        started = time.time()
        with open(log_path, "a") as handle:
            offset = handle.tell()
            handle.write(f"\n# {utc_now()} start {stage}: {shlex.join(command)}\n")
            handle.flush()
            pass_fds = (self.lock_fd,) if self.lock_fd is not None else ()
            self.child = subprocess.Popen(
                command,
                cwd=REPO_ROOT,
                env=self.env,
                stdout=handle,
                stderr=subprocess.STDOUT,
                pass_fds=pass_fds,
            )
            status = self.child.wait()
            self.child = None
            elapsed = time.time() - started
            handle.write(f"# {utc_now()} exit {status} after {elapsed:.1f} s\n")
        if self.interrupted:
            raise Interrupted(f"stopped by signal during {stage}")
        return status, elapsed, offset

    def remove_arm_path(self, path, arm):
        """Delete a file or folder that belongs to the arm in progress only."""
        path = Path(path)
        match = RUN_DIR_PATTERN.match(path.name)
        own = bool(
            path.parent == self.runs_root
            and match
            and match["name"] == run_name(self.name, arm)
        )
        own = own or path == self.preds_root / arm.name
        own = own or path == self.sanity_root / f"sanity_{arm.name}.json"
        if not own:
            raise RuntimeError(f"refusing to delete {path}: not a file of {arm.name}")
        self.log(f"[{arm.name}] deleting {path}")
        if path.is_dir():
            shutil.rmtree(path)
        elif path.exists():
            path.unlink()

    # -- preflight --

    def preflight(self):
        from scripts.run_draftfm_width_sweep import validate_assets

        from mtga.foundation.train import TrainConfig
        from mtga.lands import corpus

        manifest = validate_assets(self.data_root, HOLDOUT)
        if manifest["content_hash"] != self.manifest_sha:
            raise SystemExit(
                f"feature manifest {manifest['content_hash']} differs from the "
                f"August run's {self.manifest_sha}"
            )
        defaults = TrainConfig()
        for key in ("label_smoothing", "val_max_picks"):
            if getattr(defaults, key) != self.recipe[key]:
                raise SystemExit(
                    f"TrainConfig.{key} default {getattr(defaults, key)} differs "
                    f"from the August value {self.recipe[key]} and has no flag"
                )
        pairs = [(s, f) for s, f in corpus.corpus_jobs(None) if s not in HOLDOUT]
        pairs = [list(p) for p in dict.fromkeys(pairs)]
        if pairs != [list(p) for p in self.recipe["sets"]]:
            raise SystemExit("the training shard list differs from the August run")
        shards = self.data_root / "foundation" / "shards"
        for set_code, limited_type in DEV_SHARDS:
            if not (shards / f"{set_code}.{limited_type}" / "meta.json").exists():
                raise SystemExit(f"missing development shard {set_code}.{limited_type}")
        free = shutil.disk_usage(self.data_root).free
        if free < MIN_FREE_BYTES:
            raise SystemExit(
                f"only {free / 1024**3:.1f} GiB free under {self.data_root}"
            )
        self.log(
            f"preflight ok: manifest {self.manifest_sha[:12]}, "
            f"{len(pairs)} training shards, {free / 1024**3:.0f} GiB free"
        )

    # -- stages --

    def arm_result_path(self, arm):
        return self.results / "arms" / f"{arm.name}.json"

    def finished_result(self, arm):
        """The arm's metrics file when it exists, after checking it fits."""
        path = self.arm_result_path(arm)
        if not path.exists():
            return None
        result = json.loads(path.read_text())
        same = (
            result.get("arm") == arm.spec()
            and result.get("max_steps", 0) == self.max_steps
            and result.get("eval_limit", 0) == self.eval_limit
            and result.get("run_name") == run_name(self.name, arm)
        )
        if not same:
            raise SystemExit(
                f"{path} was made for another spec or setting of {arm.name}. "
                f"Move it away to rerun the arm."
            )
        return result

    def check_run(self, run_dir, arm):
        record = json.loads((run_dir / "record.json").read_text())
        name = run_name(self.name, arm)
        problems = config_problems(
            record["config"], arm, self.recipe, name, self.max_steps
        )
        if record.get("featurizer_manifest_sha") != self.manifest_sha:
            problems.append("featurizer manifest differs from the August run")
        best = run_dir / "best.pt"
        recorded = (record.get("artifacts") or {}).get("best_sha256")
        if not best.exists():
            problems.append("best.pt is missing")
        elif recorded != file_sha256(best):
            problems.append("best.pt sha256 differs from record.json")
        if problems:
            raise ArmFailed(f"{run_dir.name}: " + ". ".join(problems))
        return record

    def train_stage(self, arm):
        name = run_name(self.name, arm)
        found = arm_run_dirs(self.runs_root, name)
        complete = [d for d in found if (d / "record.json").exists()]
        for partial in [d for d in found if d not in complete]:
            self.log(f"[{arm.name}] {partial.name} has no record.json: cut-off run")
            self.remove_arm_path(partial, arm)
        if len(complete) > 1:
            raise ArmFailed(
                f"{len(complete)} finished runs named {name}. Keep one and rerun."
            )
        log_path = self.log_dir / f"{arm.name}.train.log"
        if complete:
            run_dir = complete[0]
            self.log(f"[{arm.name}] training already finished: {run_dir.name}")
            return run_dir, self.check_run(run_dir, arm), None
        command = trainer_command(
            arm, self.recipe, name, self.max_steps, self.python, self.ledger
        )
        self.set_arm(arm, "training")
        self.log(f"[{arm.name}] training, log {log_path}")
        status, elapsed, _ = self.execute(command, log_path, "train")
        if status:
            raise ArmFailed(f"trainer exited with status {status}, see {log_path}")
        complete = [
            d
            for d in arm_run_dirs(self.runs_root, name)
            if (d / "record.json").exists()
        ]
        if len(complete) != 1:
            raise ArmFailed(f"expected one finished run named {name}, found {complete}")
        run_dir = complete[0]
        return run_dir, self.check_run(run_dir, arm), elapsed

    def predict_stage(self, arm, run_dir, run_id):
        pred_dir = self.preds_root / arm.name
        problem = predictions_problem(pred_dir, run_id, self.eval_limit)
        if not problem:
            self.log(f"[{arm.name}] predictions already complete")
            return None
        if pred_dir.exists():
            self.log(f"[{arm.name}] predictions incomplete: {problem}")
            self.remove_arm_path(pred_dir, arm)
        command = [
            self.python,
            str(EVAL_SCRIPT),
            "predict",
            "--runs",
            str(run_dir),
            "--sets",
            ",".join(HOLDOUT),
            "--device",
            self.device,
            "--out",
            str(self.preds_root),
            "--model-ids",
            arm.name,
        ]
        if self.eval_limit:
            command += ["--limit", str(self.eval_limit)]
        log_path = self.log_dir / f"{arm.name}.predict.log"
        self.set_arm(arm, "predicting")
        self.log(f"[{arm.name}] scoring BRO, FDN, MSH, log {log_path}")
        status, elapsed, _ = self.execute(command, log_path, "predict")
        if status:
            raise ArmFailed(f"predict exited with status {status}, see {log_path}")
        problem = predictions_problem(pred_dir, run_id, self.eval_limit)
        if problem:
            raise ArmFailed(f"predictions still incomplete after scoring: {problem}")
        return elapsed

    def sanity_stage(self, arm, run_dir, run_id):
        path = self.sanity_root / f"sanity_{arm.name}.json"
        if path.exists():
            try:
                if json.loads(path.read_text()).get("run_id") == run_id:
                    self.log(f"[{arm.name}] sanity check already done")
                    return json.loads(path.read_text()), None
            except ValueError:
                pass
            self.remove_arm_path(path, arm)
        # The trainer draws its validation rows with seed + 1. The same seed
        # here makes the first draw match, so a one-segment run reproduces
        # the trainer's number exactly. A longer run picks its best segment
        # from a later draw, so the two then differ by sampling noise.
        command = [
            self.python,
            str(EVAL_SCRIPT),
            "sanity",
            "--run",
            str(run_dir),
            "--device",
            self.device,
            "--seed",
            str(arm.seed + 1),
            "--out",
            str(self.sanity_root),
            "--model-id",
            arm.name,
        ]
        log_path = self.log_dir / f"{arm.name}.sanity.log"
        self.set_arm(arm, "sanity")
        self.log(f"[{arm.name}] harness check on training-set validation drafts")
        status, elapsed, _ = self.execute(command, log_path, "sanity")
        if status or not path.exists():
            raise ArmFailed(f"sanity exited with status {status}, see {log_path}")
        return json.loads(path.read_text()), elapsed

    def metrics_stage(self, arm, run_dir, record, timings, sanity):
        self.set_arm(arm, "metrics")
        pred_dir = self.preds_root / arm.name
        rows = []
        files = {}
        for set_code in HOLDOUT:
            frame, names = load_set_predictions(pred_dir, set_code)
            if frame is None:
                raise ArmFailed(f"no predictions for {set_code}")
            files[set_code] = names
            rows.extend(level_rows(frame, set_code))
            del frame
        metas = [
            json.loads((pred_dir / f"{s}.{f}.json").read_text()) for s, f in DEV_SHARDS
        ]
        result = {
            "arm": arm.spec(),
            "run_name": run_name(self.name, arm),
            "plan": self.plan_path.name,
            "plan_sha256": self.plan_sha,
            "max_steps": self.max_steps,
            "eval_limit": self.eval_limit,
            "smoke": bool(self.max_steps or self.eval_limit),
            "protocol": "eval-protocol-rebuild-v1",
            "recipe_from": AUGUST_RUN_ID,
            "run": {
                "run_id": record["run_id"],
                "checkpoint_sha256": record["artifacts"]["best_sha256"],
                "featurizer_manifest_sha": record["featurizer_manifest_sha"],
                "torch_version": record.get("torch_version"),
                "n_params": record.get("n_params"),
                "n_train_picks": record.get("n_train_picks"),
                "n_shards": record.get("n_shards"),
                "planned_steps": record.get("planned_steps"),
                "steps_run": timings.get("steps_run"),
                "best_step": record.get("best_step"),
                "best_val_top1": record.get("best_val_top1"),
                "wall_clock_s": record.get("wall_clock_s"),
                "examples_per_s": record.get("examples_per_s"),
                "ablation": {
                    key: record["config"].get(key)
                    for key in SWITCH_KEYS + ("tag_columns",)
                },
            },
            "timings_s": timings,
            "predict": {
                "files": files,
                "picks": int(sum(m["picks"] for m in metas)),
                "picks_per_s": round(
                    sum(m["picks"] for m in metas)
                    / max(sum(m["elapsed_s"] for m in metas), 1e-9)
                ),
                "git_sha": metas[0].get("git_sha"),
                "device": metas[0].get("device"),
                "parquet_sha256": {
                    f"{m['set']}.{m['format']}": m["parquet_sha256"] for m in metas
                },
            },
            "sanity": {
                key: sanity.get(key)
                for key in (
                    "n_picks",
                    "harness_top1",
                    "training_argmax_top1",
                    "recorded_best_val_top1",
                    "delta_pp",
                )
            },
            "metrics": rows,
            "written_utc": utc_now(),
        }
        atomic_write(self.arm_result_path(arm), json.dumps(result, indent=2) + "\n")
        return result

    def steps_run(self, arm, record):
        """Optimizer steps of the arm's latest training attempt.

        The trainer labels each validation with a multiple of val_every, also
        when max_steps cuts the last segment short, so the label is capped at
        the planned steps.
        """
        last = last_val_step(self.log_dir / f"{arm.name}.train.log")
        planned = record.get("planned_steps")
        if last is None or not planned:
            return last
        return min(last, planned)

    def run_arm(self, arm):
        if self.finished_result(arm) is not None:
            self.log(f"[{arm.name}] metrics exist, skipping")
            self.set_arm(arm, "skipped")
            return
        self.log(f"[{arm.name}] start: switches {arm.switch_dict()}, seed {arm.seed}")
        run_dir, record, train_s = self.train_stage(arm)
        self.status["arms"][arm.name].update(
            {
                "run_id": record["run_id"],
                "train_wall_clock_s": record.get("wall_clock_s"),
                "steps_run": self.steps_run(arm, record),
                "best_val_top1": record.get("best_val_top1"),
            }
        )
        self.write_status()
        predict_s = self.predict_stage(arm, run_dir, record["run_id"])
        sanity, sanity_s = self.sanity_stage(arm, run_dir, record["run_id"])
        timings = {
            "train_child": round(train_s, 1) if train_s is not None else None,
            "predict_child": round(predict_s, 1) if predict_s is not None else None,
            "sanity_child": round(sanity_s, 1) if sanity_s is not None else None,
            "steps_run": self.steps_run(arm, record),
        }
        started = time.time()
        self.metrics_stage(arm, run_dir, record, timings, sanity)
        self.log(f"[{arm.name}] metrics written in {time.time() - started:.1f} s")
        self.set_arm(arm, "done", finished_utc=utc_now())

    # -- comparisons and aggregates --

    def update_comparisons(self):
        for arm in self.arms:
            target = self.compare.get(arm.name)
            if not target:
                continue
            against, kind = target
            mine = self.results / "arms" / f"{arm.name}.json"
            theirs = self.results / "arms" / f"{against}.json"
            if not mine.exists() or not theirs.exists():
                continue
            mine_run = json.loads(mine.read_text())["run"]["run_id"]
            their_run = json.loads(theirs.read_text())["run"]["run_id"]
            path = self.results / "paired" / f"{arm.name}.json"
            if path.exists():
                old = json.loads(path.read_text())
                if (old.get("run_id"), old.get("against_run_id")) == (
                    mine_run,
                    their_run,
                ):
                    continue
            for name, run_id in ((arm.name, mine_run), (against, their_run)):
                problem = predictions_problem(
                    self.preds_root / name, run_id, self.eval_limit
                )
                if problem:
                    self.log(f"[{arm.name}] no paired result yet: {name}: {problem}")
                    break
            else:
                started = time.time()
                rows = []
                for set_code in HOLDOUT:
                    frame_a, _ = load_set_predictions(
                        self.preds_root / arm.name, set_code
                    )
                    frame_b, _ = load_set_predictions(
                        self.preds_root / against, set_code
                    )
                    rows.extend(paired_rows(frame_a, frame_b, set_code))
                    del frame_a, frame_b
                payload = {
                    "arm": arm.name,
                    "against": against,
                    "kind": kind,
                    "run_id": mine_run,
                    "against_run_id": their_run,
                    "difference": "arm minus the arm it is compared with",
                    "rows": rows,
                    "written_utc": utc_now(),
                }
                atomic_write(path, json.dumps(payload, indent=2) + "\n")
                self.log(
                    f"[{arm.name}] paired against {against} "
                    f"in {time.time() - started:.1f} s"
                )

    def write_aggregates(self):
        order = [arm.name for arm in self.arms]
        results = {}
        for path in sorted((self.results / "arms").glob("*.json")):
            results[path.stem] = json.loads(path.read_text())
        names = [n for n in order if n in results] + sorted(
            n for n in results if n not in order
        )
        level = []
        for name in names:
            result = results[name]
            spec = result["arm"]
            for row in add_mean_rows(result["metrics"], ("top1", "log_loss")):
                level.append(
                    {
                        "arm": name,
                        "seed": spec["seed"],
                        "width": spec["width"],
                        "switches": json.dumps(spec["switches"], sort_keys=True),
                        "smoke": result.get("smoke", False),
                        **row,
                    }
                )
        paired = []
        paired_by_arm = {}
        for name in names:
            path = self.results / "paired" / f"{name}.json"
            if not path.exists():
                continue
            payload = json.loads(path.read_text())
            rows = add_mean_rows(payload["rows"], ("top1_diff", "log_loss_diff"))
            paired_by_arm[name] = (payload, rows)
            for row in rows:
                paired.append(
                    {
                        "arm": name,
                        "against": payload["against"],
                        "kind": payload["kind"],
                        **{k: v for k, v in row.items()},
                    }
                )
        self.results.mkdir(parents=True, exist_ok=True)
        pd.DataFrame(level).to_csv(self.results / "metrics.csv", index=False)
        pd.DataFrame(paired).to_csv(self.results / "paired.csv", index=False)
        atomic_write(
            self.results / "summary.md",
            summary_markdown(names, results, paired_by_arm, self.plan_path.name),
        )

    def run_final_report(self):
        done = [a.name for a in self.arms if self.arm_result_path(a).exists()]
        if len(done) != len(self.arms):
            return
        reports = self.work / "reports"
        if (reports / "summary.csv").exists():
            newest = max(self.arm_result_path(a).stat().st_mtime for a in self.arms)
            if (reports / "summary.csv").stat().st_mtime > newest:
                return
        command = [
            self.python,
            str(EVAL_SCRIPT),
            "report",
            "--preds",
            str(self.preds_root),
            "--out",
            str(reports),
            "--sets",
            ",".join(HOLDOUT),
            "--models",
            ",".join(done),
        ]
        log_path = self.log_dir / "report.log"
        self.status["current"] = {
            "arm": None,
            "stage": "report",
            "since_utc": utc_now(),
        }
        self.write_status()
        self.log(f"eval_rebuild_dev.py report over {len(done)} arms, log {log_path}")
        status, elapsed, _ = self.execute(command, log_path, "report")
        self.status["current"] = None
        self.status["report"] = {"exit": status, "seconds": round(elapsed, 1)}
        self.log(f"report exit {status} after {elapsed:.0f} s (not fatal)")

    # -- main loop --

    def check(self):
        """Run the preflight and print the plan. Nothing is written."""
        self.write_files = False
        self.preflight()
        for arm in self.arms:
            target = self.compare.get(arm.name)
            state = "metrics exist" if self.arm_result_path(arm).exists() else "to run"
            print(
                f"{arm.name}: switches {arm.switch_dict()}, seed {arm.seed}, "
                f"width {arm.width}, compared with "
                f"{target[0] if target else 'nothing'}, {state}"
            )
            command = trainer_command(
                arm,
                self.recipe,
                run_name(self.name, arm),
                self.max_steps,
                self.python,
                self.ledger,
            )
            start = command.index(str(TRAIN_SCRIPT))  # leave out a ledger shim
            print("  " + shlex.join(command[start:]))
        print(f"logs and status: {self.log_dir}")
        print(f"per-pick files: {self.preds_root}")
        print(f"results: {self.results}")
        return 0

    def run(self):
        if self.stop_path.exists():
            raise SystemExit(f"{self.stop_path} exists. Remove it to start the queue.")
        self.acquire_lock()
        handlers = {
            signum: signal.signal(signum, self.on_signal)
            for signum in (signal.SIGTERM, signal.SIGINT)
        }
        try:
            return self.run_queue()
        finally:
            for signum, handler in handlers.items():
                signal.signal(signum, handler)
            os.close(self.lock_fd)
            self.lock_fd = None

    def run_queue(self):
        self.log(
            f"queue {self.name}: {len(self.arms)} arms from {self.plan_path} "
            f"(sha256 {self.plan_sha[:12]}), pid {os.getpid()}"
        )
        self.preflight()
        self.init_status()
        exit_code = 0
        for arm in self.arms:
            if self.stop_path.exists():
                self.log(f"{self.stop_path} found: stopping before {arm.name}")
                self.status["state"] = "stopped"
                break
            try:
                self.run_arm(arm)
            except Interrupted as error:
                self.log(f"[{arm.name}] {error}")
                self.set_arm(arm, "interrupted", error=str(error))
                self.status["state"] = "interrupted"
                exit_code = 143
                break
            except Exception as error:  # noqa: BLE001  ArmFailed and anything else
                self.log(f"[{arm.name}] FAILED: {error}")
                self.log(traceback.format_exc().rstrip())
                self.set_arm(arm, "failed", error=str(error))
                self.status["state"] = "failed"
                exit_code = 1
                break
            self.update_comparisons()
            self.write_aggregates()
            self.write_status()
        else:
            self.status["state"] = "finished"
            if self.final_report:
                try:
                    self.run_final_report()
                except Interrupted as error:
                    self.log(f"report {error}")
                    self.status["state"] = "interrupted"
                    exit_code = 143
        self.write_status()
        self.log(f"queue {self.name} {self.status['state']}")
        return exit_code


def create_parser():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--plan", type=Path, default=DEFAULT_PLAN)
    parser.add_argument(
        "--data-root",
        type=Path,
        required=True,
        help="data root that holds foundation/shards, as built for the ablations",
    )
    parser.add_argument("--results", type=Path, default=DEFAULT_RESULTS)
    parser.add_argument(
        "--name", default=DEFAULT_NAME, help="queue name: run names, log folder"
    )
    parser.add_argument("--device", default="mps", help="device for scoring")
    parser.add_argument(
        "--max-steps", type=int, default=0, help="smoke: stop training here"
    )
    parser.add_argument(
        "--eval-limit", type=int, default=0, help="smoke: score the first N rows"
    )
    parser.add_argument(
        "--ledger",
        type=Path,
        default=None,
        help="write the trainer's ledger rows here, not to experiments/ledger.jsonl",
    )
    parser.add_argument("--no-final-report", dest="final_report", action="store_false")
    parser.add_argument(
        "--check",
        action="store_true",
        help="run the preflight and print each arm's trainer command, then exit",
    )
    return parser


def main(argv=None):
    args = create_parser().parse_args(argv)
    data_root = args.data_root.expanduser().absolute()
    results = args.results.expanduser().absolute()
    if args.max_steps or args.eval_limit:
        if results.resolve().is_relative_to(DEFAULT_RESULTS.resolve()):
            raise SystemExit("smoke options need --results outside the tracked folder")
        args.name += "_smoke"
        if args.ledger is None:
            args.ledger = data_root / "logs" / args.name / "ledger.jsonl"
    if args.max_steps < 0 or args.eval_limit < 0:
        raise SystemExit("--max-steps and --eval-limit must be 0 or more")
    if not NAME_PATTERN.match(args.name):
        raise SystemExit("--name must be lowercase letters, digits and _")
    # mtga.lands.paths reads MTGA_DATA_ROOT once, at import. Set it before
    # any project module is imported, here and in every child.
    os.environ["MTGA_DATA_ROOT"] = str(data_root)
    try:
        arms, plan_sha = load_plan(args.plan)
    except PlanError as error:
        raise SystemExit(f"{args.plan}: {error}") from error
    runner = Runner(
        arms,
        args.plan,
        plan_sha,
        data_root,
        results,
        name=args.name,
        max_steps=args.max_steps,
        eval_limit=args.eval_limit,
        ledger=args.ledger,
        device=args.device,
        final_report=args.final_report,
    )
    return runner.check() if args.check else runner.run()


# -- summary -------------------------------------------------------------------


def _pct(value, se=None):
    if value is None or not np.isfinite(value):
        return ""
    text = f"{value * 100:.2f}"
    return f"{text} ({se * 100:.2f})" if se is not None and np.isfinite(se) else text


def _signed_pct(value, se):
    if value is None or not np.isfinite(value):
        return ""
    return f"{value * 100:+.2f} ({se * 100:.2f})"


def _signed_nats(value, se):
    if value is None or not np.isfinite(value):
        return ""
    return f"{value:+.4f} ({se:.4f})"


def summary_markdown(names, results, paired_by_arm, plan_name):
    lines = [
        "# DraftFM ablations on BRO, FDN and MSH",
        "",
        f"Written by scripts/run_ablations.py from {plan_name}. Do not edit by hand.",
        "",
    ]
    if any(results[n].get("smoke") for n in names):
        lines += [
            "**SMOKE TEST.** These models trained for a few hundred steps and were "
            "scored on the first rows of each file. The numbers check the chain "
            "and say nothing about the ablations.",
            "",
        ]
    lines += [
        "Top-1 is the share of picks where the model's best card is the drafter's "
        "pick, in percent. Log loss is the mean of -log p(pick) in nats. Standard "
        "errors are in parentheses, with drafts as clusters. A difference is the "
        "arm minus the arm it is compared with, on the same picks. Experienced "
        "drafters have a win-rate bucket of at least 0.55 and a games bucket of at "
        "least 100.",
        "",
    ]

    def cell(name, set_code, slice_name, policy):
        source = results[name]["metrics"]
        if set_code == "MEAN":
            source = add_mean_rows(source, ("top1", "log_loss"))
        for row in source:
            if (row["set"], row["slice"], row["picks"]) == (
                set_code,
                slice_name,
                policy,
            ):
                return row
        return None

    def pcell(name, set_code, slice_name, policy):
        if name not in paired_by_arm:
            return None
        for row in paired_by_arm[name][1]:
            if (row["set"], row["slice"], row["picks"]) == (
                set_code,
                slice_name,
                policy,
            ):
                return row
        return None

    for set_code in HOLDOUT + ("MEAN",):
        title = "Three-set mean (unweighted)" if set_code == "MEAN" else set_code
        lines += [
            f"## {title}",
            "",
            "| Arm | Seed | Params | Picks | Top-1 | Top-1 non-forced | Log loss "
            "| Top-1 experienced | Compared with | Diff top-1 | Diff log loss "
            "| Diff top-1 experienced | Diff top-1 first pick |",
            "|---|---|---|---|---|---|---|---|---|---|---|---|---|",
        ]
        for name in names:
            result = results[name]
            every = cell(name, set_code, "all", "all_picks")
            if every is None:
                continue
            nf = cell(name, set_code, "all", "non_forced")
            ex = cell(name, set_code, "expert", "all_picks")
            diff = pcell(name, set_code, "all", "all_picks")
            diff_ex = pcell(name, set_code, "expert", "all_picks")
            diff_fp = pcell(name, set_code, "first_pick", "all_picks")
            against = paired_by_arm[name][0]["against"] if name in paired_by_arm else ""
            params = result["run"].get("n_params")
            lines.append(
                "| "
                + " | ".join(
                    [
                        name,
                        str(result["arm"]["seed"]),
                        f"{params:,}" if params else "",
                        f"{every['n_picks']:,}",
                        _pct(every["top1"], every["top1_se"]),
                        _pct(nf["top1"], nf["top1_se"]) if nf else "",
                        f"{every['log_loss']:.4f}",
                        _pct(ex["top1"], ex["top1_se"]) if ex else "",
                        against,
                        (
                            _signed_pct(diff["top1_diff"], diff["top1_diff_se"])
                            if diff
                            else ""
                        ),
                        (
                            _signed_nats(
                                diff["log_loss_diff"], diff["log_loss_diff_se"]
                            )
                            if diff
                            else ""
                        ),
                        (
                            _signed_pct(diff_ex["top1_diff"], diff_ex["top1_diff_se"])
                            if diff_ex
                            else ""
                        ),
                        (
                            _signed_pct(diff_fp["top1_diff"], diff_fp["top1_diff_se"])
                            if diff_fp
                            else ""
                        ),
                    ]
                )
                + " |"
            )
        if set_code in PAPER_D256:
            paper = PAPER_D256[set_code]
            lines += [
                "",
                f"Published August d=256 on {set_code}: top-1 {paper['top1_all']:.2f}, "
                f"non-forced {paper['top1_nf']:.2f}, log loss {paper['ll_all']:.4f}.",
            ]
        lines.append("")
    return "\n".join(lines)


if __name__ == "__main__":
    raise SystemExit(main())
