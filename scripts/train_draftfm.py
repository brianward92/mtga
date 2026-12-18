#!/usr/bin/env python
"""Train a DraftFM foundation model over corpus shards.

train_draftfm.py --name f_dev --holdout BRO,TMT,SOS
train_draftfm.py --name s1 --sets NEO
train_draftfm.py --name a_notext --holdout BRO,TMT,SOS --no-text
train_draftfm.py --name a_extras --holdout BRO,TMT,SOS --extras VOW.QuickDraft
train_draftfm.py --name a_noskill --holdout BRO,FDN,MSH --no-set-ctx --no-skill

Architecture ablations (all off by default, each saved in the run config):
--no-skill, --no-interaction, --no-pool, --no-context, --tag-embed-dim K.
mtga/foundation/model.py says what each one removes.
"""

import argparse

from mtga.foundation.dataset import shard_dir
from mtga.foundation.train import TrainConfig, train
from mtga.lands import corpus


def create_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--name", required=True)
    parser.add_argument(
        "--sets", default=None, help="comma set codes (default: full training corpus)"
    )
    parser.add_argument(
        "--extras",
        default="",
        help="comma-separated corpus.EXTRAS keys to append "
        "(opt-in ablation, e.g. VOW.QuickDraft; never "
        "included by default)",
    )
    parser.add_argument(
        "--holdout", default="", help="comma set codes excluded from training"
    )
    parser.add_argument(
        "--include-eval-only",
        default="",
        metavar="SETS",
        help="comma-separated corpus.EVAL_ONLY set codes to ADD to the "
        "training corpus, from their existing shard dirs. FINAL all-data "
        "models only: it spends the zero-shot holdout for good.",
    )
    parser.add_argument("--seed", type=int, default=17)
    parser.add_argument("--batch-size", type=int, default=8192)
    parser.add_argument("--lr", type=float, default=1e-3)
    parser.add_argument("--epochs", type=float, default=4.0)
    parser.add_argument("--max-steps", type=int, default=0)
    parser.add_argument("--warmup-steps", type=int, default=2000)
    parser.add_argument("--d-model", type=int, default=256)
    parser.add_argument("--dropout", type=float, default=0.1)
    parser.add_argument("--no-set-ctx", dest="set_ctx", action="store_false")
    parser.add_argument(
        "--no-text",
        action="store_true",
        help="ablation: structured features only (391-d)",
    )
    parser.add_argument(
        "--skill-filter",
        action="store_true",
        help="ablation: train on expert picks only",
    )
    parser.add_argument(
        "--no-skill",
        action="store_true",
        help="ablation: win-rate and games ids fixed to the missing id 255",
    )
    parser.add_argument(
        "--no-interaction",
        action="store_true",
        help="ablation: scorer drops the candidate * pool product",
    )
    parser.add_argument(
        "--no-pool",
        action="store_true",
        help="ablation: no pool tower, the scorer sees candidate and context",
    )
    parser.add_argument(
        "--no-context",
        action="store_true",
        help="ablation: no context vector in the scorer (needs --no-set-ctx)",
    )
    parser.add_argument(
        "--tag-embed-dim",
        type=int,
        default=0,
        metavar="K",
        help="ablation: subtype and keyword slots pass through a learned "
        "map to K numbers (0 = off)",
    )
    parser.add_argument(
        "--init-from", default="", help="checkpoint path: fine-tune from these weights"
    )
    parser.add_argument("--sampling-alpha", type=float, default=0.5)
    parser.add_argument("--val-every", type=int, default=2000)
    parser.add_argument("--patience", type=int, default=3)
    parser.add_argument("--device", default="mps")
    parser.add_argument("--no-parity-check", dest="parity_check", action="store_false")
    return parser


def main():
    parser = create_parser()
    args = parser.parse_args()
    if args.no_context and args.set_ctx:
        parser.error("--no-context needs --no-set-ctx")
    if args.tag_embed_dim < 0:
        parser.error("--tag-embed-dim must be 0 or more")
    if args.sets:
        requested = [s.strip().upper() for s in args.sets.split(",")]
        pairs = corpus.corpus_jobs(requested)
    else:
        pairs = corpus.corpus_jobs(None)
    if args.extras:
        extra_keys = [e.strip() for e in args.extras.split(",") if e.strip()]
        pairs += corpus.extras_jobs(extra_keys)
    requested_eval_only = [
        s.strip().upper() for s in args.include_eval_only.split(",") if s.strip()
    ]
    for code in requested_eval_only:
        if code not in corpus.EVAL_ONLY:
            raise SystemExit(
                f"--include-eval-only takes EVAL_ONLY codes only, not {code}"
            )
        found = sorted(p for p in shard_dir(code, "*").parent.glob(f"{code}.*"))
        if not found:
            raise SystemExit(f"no existing shard directories found for {code}")
        pairs += [(code, p.name[len(code) + 1 :]) for p in found if p.is_dir()]
    holdout = {s.strip().upper() for s in args.holdout.split(",") if s.strip()}
    pairs = [(s, f) for s, f in pairs if s not in holdout]
    pairs = list(dict.fromkeys(pairs))

    config = TrainConfig(
        name=args.name,
        sets=pairs,
        seed=args.seed,
        batch_size=args.batch_size,
        lr=args.lr,
        epochs=args.epochs,
        max_steps=args.max_steps,
        warmup_steps=args.warmup_steps,
        d_model=args.d_model,
        dropout=args.dropout,
        set_ctx=args.set_ctx,
        sampling_alpha=args.sampling_alpha,
        val_every=args.val_every,
        patience=args.patience,
        device=args.device,
        parity_check=args.parity_check,
        no_text=args.no_text,
        skill_filter=args.skill_filter,
        init_from=args.init_from,
        no_skill=args.no_skill,
        no_interaction=args.no_interaction,
        no_pool=args.no_pool,
        no_context=args.no_context,
        tag_embed_dim=args.tag_embed_dim,
    )
    record = train(config)
    print(
        f"run {record['run_id']}: best val top1 {record['best_val_top1']:.4f} "
        f"at step {record['best_step']} "
        f"({record['n_params']:,} params, {record['wall_clock_s']}s)"
    )


if __name__ == "__main__":
    main()
