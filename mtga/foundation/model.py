"""DraftFM-v1: feature-projected two-tower pick scorer.

Design invariants (the zero-shot contract):
- NO set-identity embedding anywhere. The only way the model can know what
  set it is drafting is through card features — so "UR is spells-matter
  here but artifacts there" must be INFERRED from the set's actual card
  list (set-context module) and from the drafter's accumulating pool
  (pool tower + candidate x pool interaction). That inference transfers to
  a set released tomorrow; a memorized set ID cannot.
- Skill is a conditioning input to the SCORER, never the card encoder:
  card semantics are skill-invariant, the policy is skill-dependent. Every
  training pick is tagged with its drafter's skill bucket ("decision + tag
  by venue"); serving conditions on a top bucket.
- Cards enter as frozen feature vectors (structured + text embedding), so
  a brand-new set is scoreable the moment Scryfall knows its cards.

Per training step the batch is homogeneous in (set, format): the card
encoder runs ONCE over the set's full card list (~[400, feat] matmul) and
everything else gathers rows from that table — the key MPS optimization.

Ablation switches. Each one is off by default. With all of them off the model
is the same, parameter for parameter, as before the switches existed.

- no_skill: the win-rate and games-played ids are replaced by the missing
  id 255 inside forward. So training and scoring both see one constant
  drafter, and the embedding tables keep their shape.
- no_interaction: the scorer input drops candidate * pool. Its width is
  2d + 64 in place of 3d + 64.
- no_pool: the pool tower, the count embedding and the empty-pool token are
  not built. The scorer sees the candidate and the context only, so its
  width is d + 64. Removing the modules is cleaner than zeroing the inputs,
  because zeroed inputs would leave weights that never get a gradient.
- no_context: the context MLP and its embeddings are not built. The scorer
  sees the candidate, the pool and their product (width 3d). This needs
  set_ctx=False, because the set summary only reaches the scorer through
  the context.
- tag_embed_dim=k with tag_columns: the subtype and keyword indicator
  columns pass through a learned map to k numbers (no bias). Those k numbers
  are appended to the other feature columns, and the card encoder's input
  LayerNorm then runs over the joined vector.
"""

import torch
import torch.nn as nn

from mtga.foundation.dataset import PAD, POOL_COUNT_CAP, WR_BUCKET_MISSING

D_MODEL = 256
N_QUERIES = 4
N_HEADS = 4
CTX_DIM = 64

# The missing id of both drafter inputs. dataset.wr_bucket_id uses
# WR_BUCKET_MISSING and dataset.games_bucket_id fills unknown values with 255.
MISSING_SKILL_ID = int(WR_BUCKET_MISSING)

ABLATION_DEFAULTS = {
    "no_skill": False,
    "no_interaction": False,
    "no_pool": False,
    "no_context": False,
    "tag_embed_dim": 0,
    "tag_columns": [],
}


def ablation_config(config):
    """The switch values of a TrainConfig or of its saved dict.

    A key that is absent means the switch is off. That is how a checkpoint
    saved before the switches existed loads.
    """
    out = {}
    for key, default in ABLATION_DEFAULTS.items():
        if isinstance(config, dict):
            value = config.get(key, default)
        else:
            value = getattr(config, key, default)
        if value is None:
            value = default
        out[key] = value
    out["tag_embed_dim"] = int(out["tag_embed_dim"])
    out["tag_columns"] = [[int(a), int(b)] for a, b in out["tag_columns"]]
    for key in ("no_skill", "no_interaction", "no_pool", "no_context"):
        out[key] = bool(out[key])
    return out


def ablation_tag(config):
    """Short label of the switches that are on, '' when all are off.

    Covers no_text as well, the older feature ablation.
    """
    switches = ablation_config(config)
    parts = []
    no_text = (
        config.get("no_text", False)
        if isinstance(config, dict)
        else getattr(config, "no_text", False)
    )
    if no_text:
        parts.append("no_text")
    for key in ("no_skill", "no_interaction", "no_pool", "no_context"):
        if switches[key]:
            parts.append(key)
    if switches["tag_embed_dim"]:
        parts.append(f"tag{switches['tag_embed_dim']}")
    return "-".join(parts)


def tag_column_index(tag_columns):
    """[[start, stop), ...] ranges -> sorted list of column indices."""
    index = sorted({c for start, stop in tag_columns for c in range(start, stop)})
    return index


def build_model(feat_dim, config, dropout=None):
    """DraftFM from a TrainConfig or its saved dict, switches included.

    feat_dim is the width of the card feature rows the model reads, before
    any tag embedding.
    """
    get = config.get if isinstance(config, dict) else lambda k: getattr(config, k)
    switches = ablation_config(config)
    return DraftFM(
        feat_dim,
        get("d_model"),
        get("dropout") if dropout is None else dropout,
        get("set_ctx"),
        **switches,
    )


def state_feat_dim(state_dict):
    """Width of the card feature rows a saved state dict was trained on.

    Without a tag embedding this is the input LayerNorm width. With one, the
    encoder input holds the other columns plus k numbers, so the tag columns
    are added back and the k numbers taken off.
    """
    width = state_dict["card_encoder.net.0.weight"].shape[0]
    tag = state_dict.get("card_encoder.tag_embed.weight")
    if tag is not None:
        width = width - tag.shape[0] + tag.shape[1]
    return int(width)


class ManualLayerNorm(nn.Module):
    """LayerNorm composed from primitive ops.

    torch's fused native_layer_norm_backward on MPS returns wrong gradients
    on some chip/OS combinations (measured 3500x off on M4 Max/macOS 26.3,
    correct on M3 Ultra/26.5 — caught by the parity rail). Composing the
    math lets autograd derive the backward from elementwise/reduction
    primitives that are correct everywhere. State-dict compatible with
    nn.LayerNorm (weight/bias).
    """

    def __init__(self, dim, eps=1e-5):
        super().__init__()
        self.weight = nn.Parameter(torch.ones(dim))
        self.bias = nn.Parameter(torch.zeros(dim))
        self.eps = eps

    def forward(self, x):
        mean = x.mean(dim=-1, keepdim=True)
        centered = x - mean
        var = (centered * centered).mean(dim=-1, keepdim=True)
        return centered / torch.sqrt(var + self.eps) * self.weight + self.bias


class CardEncoder(nn.Module):
    def __init__(self, feat_dim, d=D_MODEL, tag_embed_dim=0, tag_columns=None):
        super().__init__()
        self.feat_dim = feat_dim
        in_dim = feat_dim
        self.tag_embed_dim = tag_embed_dim
        if tag_embed_dim:
            tag = tag_column_index(tag_columns or [])
            if not tag:
                raise ValueError("tag_embed_dim > 0 needs tag_columns")
            if tag[0] < 0 or tag[-1] >= feat_dim:
                raise ValueError(
                    f"tag columns {tag[0]}..{tag[-1]} fall outside the "
                    f"{feat_dim} feature columns"
                )
            tag_set = set(tag)
            rest = [c for c in range(feat_dim) if c not in tag_set]
            # Index lists move with .to(device) but stay out of the state dict.
            self.register_buffer("tag_index", torch.tensor(tag), persistent=False)
            self.register_buffer(
                "rest_index", torch.tensor(rest, dtype=torch.long), persistent=False
            )
            self.tag_embed = nn.Linear(len(tag), tag_embed_dim, bias=False)
            in_dim = len(rest) + tag_embed_dim
        self.net = nn.Sequential(
            ManualLayerNorm(in_dim),
            nn.Linear(in_dim, 512),
            nn.GELU(),
            nn.Linear(512, d),
            nn.GELU(),
            ManualLayerNorm(d),
        )

    def forward(self, features):  # [N, feat] -> [N, d]
        if self.tag_embed_dim:
            features = torch.cat(
                [
                    features.index_select(1, self.rest_index),
                    self.tag_embed(features.index_select(1, self.tag_index)),
                ],
                dim=1,
            )
        return self.net(features)


class QueryPool(nn.Module):
    """K learned queries cross-attend over a set of card embeddings."""

    def __init__(self, d=D_MODEL, n_queries=N_QUERIES, n_heads=N_HEADS):
        super().__init__()
        self.queries = nn.Parameter(torch.randn(n_queries, d) * 0.02)
        self.attention = nn.MultiheadAttention(d, n_heads, batch_first=True)
        self.project = nn.Linear(n_queries * d, d)

    def forward(self, keys, key_padding_mask=None):
        # keys: [B, L, d] -> [B, d]
        batch = keys.shape[0]
        queries = self.queries.unsqueeze(0).expand(batch, -1, -1)
        attended, _ = self.attention(
            queries,
            keys,
            keys,
            key_padding_mask=key_padding_mask,
            need_weights=False,
        )
        return self.project(attended.flatten(1))


class DraftFM(nn.Module):
    def __init__(
        self,
        feat_dim,
        d=D_MODEL,
        dropout=0.1,
        set_ctx=True,
        no_skill=False,
        no_interaction=False,
        no_pool=False,
        no_context=False,
        tag_embed_dim=0,
        tag_columns=None,
    ):
        super().__init__()
        if no_context and set_ctx:
            raise ValueError(
                "no_context needs set_ctx=False: the set summary reaches the "
                "scorer only through the context"
            )
        self.d = d
        self.set_ctx = set_ctx
        self.no_skill = no_skill
        self.no_interaction = no_interaction
        self.no_pool = no_pool
        self.no_context = no_context
        self.card_encoder = CardEncoder(feat_dim, d, tag_embed_dim, tag_columns)

        # Pool tower
        if not no_pool:
            self.count_embedding = nn.Embedding(POOL_COUNT_CAP + 1, d)
            self.pool_tower = QueryPool(d)
            self.empty_pool = nn.Parameter(torch.zeros(d))

        # Set-context tower (reads the whole set's card list)
        if set_ctx:
            self.rarity_embedding = nn.Embedding(6, d)  # via feature rarity id
            self.set_tower = QueryPool(d)

        # Context: skill/games/format embeddings + position floats
        if not no_context:
            self.wr_embedding = nn.Embedding(256, 16)  # ids 15..45 + 255 missing
            self.games_embedding = nn.Embedding(256, 8)
            self.format_embedding = nn.Embedding(4, 8)
            ctx_in = 16 + 8 + 8 + 7 + 4 + (d if set_ctx else 0)
            self.context_mlp = nn.Sequential(
                nn.Linear(ctx_in, 128),
                nn.GELU(),
                nn.Linear(128, CTX_DIM),
            )

        n_card_vectors = 1
        if not no_pool:
            n_card_vectors += 1 if no_interaction else 2
        scorer_in = n_card_vectors * d + (0 if no_context else CTX_DIM)
        self.scorer = nn.Sequential(
            nn.Linear(scorer_in, 512),
            nn.GELU(),
            nn.Dropout(dropout),
            nn.Linear(512, 256),
            nn.GELU(),
            nn.Linear(256, 1),
        )

    def encode_set(self, features, rarity_ids=None):
        """Card table T [N, d] and (optionally) the set summary [d]."""
        table = self.card_encoder(features)
        summary = None
        if self.set_ctx:
            keys = table
            if rarity_ids is not None:
                keys = keys + self.rarity_embedding(rarity_ids)
            summary = self.set_tower(keys.unsqueeze(0)).squeeze(0)
        return table, summary

    def forward(self, table, set_summary, batch):
        """Score a homogeneous-set batch.

        table: [N_set, d] from encode_set (same graph when training)
        batch dict tensors:
          pool_slots  [B, 46] long (PAD = padding)
          pool_counts [B, 46] long
          pack_slots  [B, 16] long
          position    [B, 7]  float (pack#/pick# encodings, pool size, ...)
          set_scalars [B, 4]  float
          wr_id/games_id/format_id [B] long
        Returns logits [B, 16] with -inf at pack padding.
        """
        n_rows = batch["pack_slots"].shape[0]
        if not self.no_pool:
            pool_mask = batch["pool_slots"].eq(int(PAD))
            pool_slots = batch["pool_slots"].masked_fill(pool_mask, 0)
            pool_emb = table[pool_slots] + self.count_embedding(batch["pool_counts"])
            # Fully-empty pools (P1P1) attend over a learned null token instead.
            empty = pool_mask.all(dim=1)
            if empty.any():
                pool_emb[empty, 0] = self.empty_pool
                pool_mask = pool_mask.clone()
                pool_mask[empty, 0] = False
            pool_summary = self.pool_tower(pool_emb, key_padding_mask=pool_mask)

        if not self.no_context:
            wr_id, games_id = batch["wr_id"], batch["games_id"]
            if self.no_skill:
                wr_id = torch.full_like(wr_id, MISSING_SKILL_ID)
                games_id = torch.full_like(games_id, MISSING_SKILL_ID)
            parts = [
                self.wr_embedding(wr_id),
                self.games_embedding(games_id),
                self.format_embedding(batch["format_id"]),
                batch["position"],
                batch["set_scalars"],
            ]
            if self.set_ctx:
                parts.append(set_summary.unsqueeze(0).expand(n_rows, -1))
            context = self.context_mlp(torch.cat(parts, dim=1))

        pack_mask = batch["pack_slots"].eq(int(PAD))
        pack_slots = batch["pack_slots"].masked_fill(pack_mask, 0)
        candidates = table[pack_slots]  # [B, 16, d]
        pieces = [candidates]
        if not self.no_pool:
            pool_b = pool_summary.unsqueeze(1).expand_as(candidates)
            pieces.append(pool_b)
            if not self.no_interaction:
                pieces.append(candidates * pool_b)
        if not self.no_context:
            pieces.append(context.unsqueeze(1).expand(-1, candidates.shape[1], -1))
        h = torch.cat(pieces, dim=2)
        logits = self.scorer(h).squeeze(-1)  # [B, 16]
        return logits.masked_fill(pack_mask, float("-inf"))


def position_features(context_ints, picks_per_pack):
    """uint8 context columns -> the 7 float position features (torch)."""
    pack_number = context_ints[:, 0].float()
    pick_number = context_ints[:, 1].float()
    ppp = float(picks_per_pack)
    pool_size = pack_number * ppp + pick_number
    return torch.stack(
        [
            (pack_number == 0).float(),
            (pack_number == 1).float(),
            (pack_number == 2).float(),
            pick_number / ppp,
            (ppp - 1 - pick_number).clamp(min=0) / ppp,
            pool_size / 45.0,
            (pool_size / (3 * ppp)).clamp(max=1.0),
        ],
        dim=1,
    )


def masked_cross_entropy(logits, pick_pos, label_smoothing=0.05):
    """Cross-entropy with label smoothing over VALID pack slots only.

    Standard label smoothing would place mass on the -inf padded slots and
    make the loss infinite; smoothing is renormalized over real candidates.
    """
    logp = torch.log_softmax(logits, dim=1)
    valid = torch.isfinite(logits)
    n_valid = valid.sum(dim=1).clamp(min=1)
    target_lp = logp.gather(1, pick_pos.unsqueeze(1)).squeeze(1)
    smooth_lp = logp.masked_fill(~valid, 0).sum(dim=1) / n_valid
    loss = -(1 - label_smoothing) * target_lp - label_smoothing * smooth_lp
    return loss.mean()
