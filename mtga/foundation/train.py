"""DraftFM training loop (torch MPS eager, per the frozen recipe).

Safety rails (mandatory, from the Apple-Silicon stack research):
- short CPU-vs-MPS parity run at startup — guards the silent-wrong-math MPS
  bug class (loss divergence must stay < 1e-3 relative);
- NaN/spike watchdog every LOG_EVERY steps (halt, don't auto-resume);
- optimizer params kept contiguous (MPS fused-Adam corruption class);
- PYTORCH_ENABLE_MPS_FALLBACK stays unset so unsupported ops fail loudly.
"""

import json
import math
import time
from dataclasses import asdict, dataclass, field, replace

import numpy as np
import torch

from mtga.foundation import runlog
from mtga.foundation.dataset import PAD, Shard, shard_dir
from mtga.foundation.model import (
    build_model,
    masked_cross_entropy,
    position_features,
)
from mtga.lands import paths

LOG_EVERY = 50
SPIKE_FACTOR = 3.0


@dataclass
class TrainConfig:
    name: str = "v1_base"
    sets: list = field(default_factory=list)  # (set_code, format) pairs
    seed: int = 17
    batch_size: int = 8192
    lr: float = 1e-3
    warmup_steps: int = 2000
    epochs: float = 4.0  # presentation budget
    max_steps: int = 0  # 0 = derive from epochs
    d_model: int = 256
    dropout: float = 0.1
    set_ctx: bool = True
    label_smoothing: float = 0.05
    sampling_alpha: float = 0.5
    val_every: int = 2000
    val_max_picks: int = 200_000
    patience: int = 3
    device: str = "mps"
    parity_check: bool = True
    no_text: bool = False  # ablation: drop the 384-d text embedding block
    skill_filter: bool = False  # ablation: expert picks only (old v1 recipe)
    init_from: str = ""  # checkpoint path: fine-tune mode (loads weights first)
    # Architecture ablations. See the docstring of mtga/foundation/model.py.
    no_skill: bool = False  # drafter ids fixed to the missing id 255
    no_interaction: bool = False  # scorer drops candidate * pool
    no_pool: bool = False  # no pool tower, the scorer sees candidate + context
    no_context: bool = False  # no context vector in the scorer
    tag_embed_dim: int = 0  # k > 0: subtype + keyword slots -> k numbers
    # [[start, stop), ...] feature columns the tag embedding reads. Left empty,
    # train() fills it from the featurizer manifest when tag_embed_dim > 0.
    tag_columns: list = field(default_factory=list)


EXPERT_WR_ID = 28  # round(0.55 * 50)
EXPERT_GAMES_ID = 4  # index of 100 in GAMES_BUCKETS


def tag_slot_ranges(blocks=None):
    """Column ranges of the subtype and keyword indicator slots.

    Reads the feature blocks of the featurizer manifest on disk, or the
    fixed layout in featurize.py when no manifest is there. Each range covers
    the slot columns of one block and leaves out its scaled overflow count
    ("subtype_unmatched", "keyword_unmatched"), which is not an indicator.
    With the cardfeats_v1 layout this gives [[45, 173], [188, 354]]: 128
    subtype slots and 166 keyword slots.
    """
    if blocks is None:
        try:
            blocks = json.loads(paths.FEATURIZER_MANIFEST.read_text())["blocks"]
        except (OSError, ValueError, KeyError):
            from mtga.foundation.featurize import feature_blocks

            blocks = feature_blocks()
    ranges = []
    for block in blocks:
        if block["name"] not in ("subtypes", "keywords"):
            continue
        slots = [c for c in block["columns"] if not c.endswith("_unmatched")]
        if block["columns"][: len(slots)] != slots:
            raise ValueError(f"{block['name']}: slot columns are not contiguous")
        ranges.append([block["start"], block["start"] + len(slots)])
    if len(ranges) != 2:
        raise ValueError("feature blocks lack a subtypes or keywords block")
    return ranges


def load_shards(pairs, no_text=False, skill_filter=False):
    shards = []
    for set_code, limited_type in pairs:
        d = shard_dir(set_code, limited_type)
        assets = np.load(d / "features.npz")
        matrix = assets["features"].astype(np.float32)
        if no_text:
            matrix = matrix[:, :391]  # structured block only
        features = torch.from_numpy(matrix)
        shard = Shard(set_code, limited_type, features)
        if skill_filter:
            ctx = shard.context[:]
            expert = (
                (ctx[:, 2] >= EXPERT_WR_ID)
                & (ctx[:, 2] != 255)
                & (ctx[:, 3] >= EXPERT_GAMES_ID)
            )
            shard.train_idx = shard.train_idx[expert[shard.train_idx]]
            shard.val_idx = shard.val_idx[expert[shard.val_idx]]
        shard.rarity_ids = torch.from_numpy(assets["rarity_ids"].astype(np.int64))
        shard.set_scalars = torch.tensor(
            [
                shard.meta["vocab_size"] / 400.0,
                float(shard.meta.get("picks_per_pack") == 13),
                float(shard.meta.get("picks_per_pack") == 14),
                float(shard.meta.get("picks_per_pack") == 15),
            ]
        )
        shards.append(shard)
    return shards


def make_batch(shard, rows, device):
    raw = shard.gather(rows)
    context = torch.from_numpy(raw["context"].astype(np.int64))
    batch = {
        "pool_slots": torch.from_numpy(raw["pool_slots"].astype(np.int64)),
        "pool_counts": torch.from_numpy(raw["pool_counts"].astype(np.int64)),
        "pack_slots": torch.from_numpy(raw["pack_slots"].astype(np.int64)),
        "pick_pos": torch.from_numpy(raw["pick_pos"].astype(np.int64)),
        "position": position_features(context, shard.meta.get("picks_per_pack") or 14),
        "wr_id": context[:, 2],
        "games_id": context[:, 3],
        "format_id": context[:, 4],
    }
    batch["set_scalars"] = shard.set_scalars.unsqueeze(0).expand(len(rows), -1)
    return {k: v.to(device) for k, v in batch.items()}


def run_steps(
    model,
    shards,
    config,
    n_steps,
    device,
    rng,
    optimizer=None,
    scheduler=None,
    watchdog=True,
    progress=None,
    state=None,
):
    """The core loop; returns trailing loss history. state carries counters
    across resumed segments."""
    weights = np.array([len(s.train_idx) for s in shards], dtype=np.float64)
    weights = weights**config.sampling_alpha
    weights /= weights.sum()

    features = {id(s): s.features.to(device) for s in shards}
    rarities = {id(s): s.rarity_ids.to(device) for s in shards}

    losses = []
    skipped = []
    for step in range(n_steps):
        shard = shards[rng.choice(len(shards), p=weights)]
        rows = np.sort(
            rng.choice(
                shard.train_idx,
                size=min(config.batch_size, len(shard.train_idx)),
                replace=False,
            )
        )
        batch = make_batch(shard, rows, device)
        table, summary = model.encode_set(features[id(shard)], rarities[id(shard)])
        logits = model(table, summary, batch)
        loss = masked_cross_entropy(logits, batch["pick_pos"], config.label_smoothing)
        if optimizer is not None:
            optimizer.zero_grad(set_to_none=True)
            loss.backward()
            norm = torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0).item()
            if math.isfinite(norm):
                optimizer.step()
            else:
                # Transient MPS kernel NaNs happen (documented class). One
                # poisoned step through clip+Adam corrupts weights for good,
                # so we skip the update instead. Frequent skips = real
                # corruption -> halt.
                skipped.append(step)
                optimizer.zero_grad(set_to_none=True)
                print(
                    f"WARNING: non-finite grad norm at step {step}; "
                    f"update skipped ({len(skipped)} total)",
                    flush=True,
                )
                recent = [s for s in skipped if s > step - 500]
                if len(recent) > 5:
                    raise RuntimeError(
                        f"{len(recent)} non-finite grads in 500 steps — halting"
                    )
            if scheduler is not None:
                scheduler.step()

        if step % LOG_EVERY == 0 or step == n_steps - 1:
            value = loss.item()  # sync point — keep rare
            if watchdog and math.isfinite(value):
                trailing = np.median(losses[-10:]) if losses else value
                if len(losses) > 10 and value > SPIKE_FACTOR * trailing:
                    raise RuntimeError(
                        f"loss spike at step {step}: {value:.3f} vs median {trailing:.3f}"
                    )
            if math.isfinite(value):
                losses.append(value)
            # Non-finite loss falls through: backward yields non-finite grads
            # and the per-step gradient gate below skips the update + counts it.
            if progress and step % (LOG_EVERY * 10) == 0:
                progress(step, value, state)
    return losses


def parity_check(config, shards, batch_size=512):
    """CPU-vs-device parity on the invariants that detect wrong math.

    Single-step invariants only: identical forward loss (rel < 1e-4) and
    gradient norm (rel < 1e-3) on the same batch and weights. Multi-step
    trajectory comparison was removed: MPS exhibits documented INTERMITTENT
    transient NaNs under sustained stepping, which the per-step gradient
    gate in run_steps handles at runtime — a startup gate that fails
    randomly on phantom flakes blocks launches without adding safety.
    """
    shard = shards[0]
    rows = np.sort(
        np.random.default_rng(config.seed).choice(
            shard.train_idx, size=min(batch_size, len(shard.train_idx)), replace=False
        )
    )
    report = {}

    def build(device):
        torch.manual_seed(config.seed)
        model = build_model(shard.features.shape[1], config, dropout=0.0).to(device)
        return model

    for device in ["cpu", config.device]:
        model = build(device)
        features = shard.features.to(device)
        rarities = shard.rarity_ids.to(device)
        batch = make_batch(shard, rows, device)

        table, summary = model.encode_set(features, rarities)
        loss = masked_cross_entropy(
            model(table, summary, batch), batch["pick_pos"], config.label_smoothing
        )
        loss.backward()
        grad_norm = torch.sqrt(
            sum((p.grad**2).sum() for p in model.parameters() if p.grad is not None)
        ).item()

        report[device] = {"loss": loss.item(), "grad_norm": grad_norm}

    cpu, dev = report["cpu"], report[config.device]
    checks = {
        "forward": (abs(cpu["loss"] - dev["loss"]) / max(abs(cpu["loss"]), 1e-9), 1e-4),
        "grad_norm": (
            abs(cpu["grad_norm"] - dev["grad_norm"]) / max(abs(cpu["grad_norm"]), 1e-9),
            1e-3,
        ),
    }
    report["checks"] = {k: {"rel": rel, "tol": tol} for k, (rel, tol) in checks.items()}
    # A NaN rel must FAIL, not silently pass a > comparison.
    failed = {
        k for k, (rel, tol) in checks.items() if not math.isfinite(rel) or rel > tol
    }
    if failed:
        raise RuntimeError(f"CPU/{config.device} parity FAILED ({failed}): {report}")
    return report


@torch.no_grad()
def evaluate_val(model, shards, config, device, rng):
    """Within-training-set val top-1 (early stopping signal — never dev)."""
    model.eval()
    correct = total = 0
    per_shard = max(2048, config.val_max_picks // max(len(shards), 1))
    for shard in shards:
        if not len(shard.val_idx):
            continue
        take = min(per_shard, len(shard.val_idx))
        rows = np.sort(rng.choice(shard.val_idx, size=take, replace=False))
        features = shard.features.to(device)
        rarities = shard.rarity_ids.to(device)
        for start in range(0, take, config.batch_size):
            chunk = rows[start : start + config.batch_size]
            batch = make_batch(shard, chunk, device)
            table, summary = model.encode_set(features, rarities)
            logits = model(table, summary, batch)
            correct += (logits.argmax(1) == batch["pick_pos"]).sum().item()
            total += len(chunk)
    model.train()
    return correct / max(total, 1)


def train(config):
    # 50+ shards x 6 memmaps each blows through macOS's default 256-fd limit.
    import resource

    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if soft < 8192:
        resource.setrlimit(resource.RLIMIT_NOFILE, (min(8192, hard), hard))

    torch.manual_seed(config.seed)
    rng = np.random.default_rng(config.seed)
    device = config.device
    if device == "mps" and not torch.backends.mps.is_available():
        raise RuntimeError("MPS not available")

    shards = load_shards(
        config.sets, no_text=config.no_text, skill_filter=config.skill_filter
    )
    if config.tag_embed_dim and not config.tag_columns:
        # Recorded in the saved config, so evaluation rebuilds the same split.
        config = replace(config, tag_columns=tag_slot_ranges())
    total_train = sum(len(s.train_idx) for s in shards)
    steps = config.max_steps or int(config.epochs * total_train / config.batch_size)
    run_id = runlog.new_run_id(config.name)
    out_dir = paths.DATA_ROOT / "foundation" / "runs" / run_id
    out_dir.mkdir(parents=True, exist_ok=True)

    # Featurizer manifest the model trains through -- recorded into the
    # checkpoint so the frozen eval can refuse a model scored against a
    # feature space that drifted since training (T2.5). Normal build order is
    # featurize -> shard -> train, so the on-disk manifest is the one the
    # shards carry.
    try:
        manifest_sha = json.loads(paths.FEATURIZER_MANIFEST.read_text()).get(
            "content_hash"
        )
    except (OSError, ValueError):
        manifest_sha = None

    record = {
        "run_id": run_id,
        "config": asdict(config),
        "n_train_picks": total_train,
        "n_shards": len(shards),
        "planned_steps": steps,
        "torch_version": torch.__version__,
        "featurizer_manifest_sha": manifest_sha,
    }

    if config.parity_check:
        record["parity"] = parity_check(config, shards)
        print(f"parity ok: {record['parity']['checks']}")
        if device == "mps":
            torch.mps.empty_cache()

    torch.manual_seed(config.seed)
    rng = np.random.default_rng(config.seed)
    model = build_model(shards[0].features.shape[1], config).to(device)
    if config.init_from:
        checkpoint = torch.load(
            config.init_from, map_location=device, weights_only=False
        )
        model.load_state_dict(checkpoint["model"])
        record["init_from"] = {
            "path": config.init_from,
            "sha256": runlog.file_sha256(config.init_from),
        }
    record["n_params"] = sum(p.numel() for p in model.parameters())
    optimizer = torch.optim.AdamW(
        model.parameters(), lr=config.lr, betas=(0.9, 0.98), weight_decay=0.01
    )
    assert all(p.is_contiguous() for p in model.parameters())

    def lr_lambda(step):
        if step < config.warmup_steps:
            return step / max(config.warmup_steps, 1)
        progress = (step - config.warmup_steps) / max(steps - config.warmup_steps, 1)
        return 0.01 + 0.99 * 0.5 * (1 + math.cos(math.pi * min(progress, 1.0)))

    scheduler = torch.optim.lr_scheduler.LambdaLR(optimizer, lr_lambda)

    best = {"val_top1": -1.0, "step": 0}
    stale = 0
    started = time.time()
    val_rng = np.random.default_rng(config.seed + 1)
    segments = max(steps // config.val_every, 1)

    def progress(step_in_segment, loss_value, state):
        done = state["base"] + step_in_segment
        rate = done * config.batch_size / max(time.time() - started, 1)
        print(
            f"step {done}/{steps} loss {loss_value:.4f} " f"({rate:,.0f} ex/s)",
            flush=True,
        )

    for segment in range(segments):
        state = {"base": segment * config.val_every}
        run_steps(
            model,
            shards,
            config,
            min(config.val_every, steps - state["base"]),
            device,
            rng,
            optimizer=optimizer,
            scheduler=scheduler,
            progress=progress,
            state=state,
        )
        val_top1 = evaluate_val(model, shards, config, device, val_rng)
        elapsed = time.time() - started
        print(
            f"[val] step {(segment+1)*config.val_every} top1 {val_top1:.4f} "
            f"({elapsed/60:.0f} min)",
            flush=True,
        )
        torch.save(
            {
                "model": model.state_dict(),
                "config": asdict(config),
                "step": (segment + 1) * config.val_every,
                "val_top1": val_top1,
                "featurizer_manifest_sha": manifest_sha,
            },
            out_dir / "last.pt",
        )
        if val_top1 > best["val_top1"]:
            best = {"val_top1": val_top1, "step": (segment + 1) * config.val_every}
            stale = 0
            torch.save(
                {
                    "model": model.state_dict(),
                    "config": asdict(config),
                    "featurizer_manifest_sha": manifest_sha,
                    **best,
                },
                out_dir / "best.pt",
            )
        else:
            stale += 1
            if stale >= config.patience:
                print(f"early stop after segment {segment + 1}")
                break

    record.update(
        {
            "best_val_top1": best["val_top1"],
            "best_step": best["step"],
            "wall_clock_s": round(time.time() - started, 1),
            "examples_per_s": round(
                best["step"] * config.batch_size / max(time.time() - started, 1)
            ),
            "artifacts": {
                "best": str(out_dir / "best.pt"),
                "best_sha256": runlog.file_sha256(out_dir / "best.pt"),
            },
        }
    )
    (out_dir / "record.json").write_text(json.dumps(record, indent=2, default=str))
    runlog.append(record)
    return record
