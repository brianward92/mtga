"""Ablation switches of DraftFM: shapes, inputs, learning and reloading.

Each switch is off by default. These tests check that (1) the default model
is unchanged, (2) each switch changes the shapes or the inputs it should and
nothing else, (3) a few optimizer steps on synthetic data lower the loss with
the switch on, and (4) a checkpoint trained with the switch on reloads
through the development evaluator into the same architecture.
"""

import json

import numpy as np
import pytest

torch = pytest.importorskip("torch")

from mtga.foundation import dataset
from mtga.foundation.dataset import PAD, PACK_SLOTS, POOL_SLOTS
from mtga.foundation.model import (
    CTX_DIM,
    DraftFM,
    MISSING_SKILL_ID,
    ablation_config,
    ablation_tag,
    build_model,
    masked_cross_entropy,
    state_feat_dim,
)
from mtga.foundation.train import (
    TrainConfig,
    load_shards,
    make_batch,
    tag_slot_ranges,
    train,
)

VOCAB = 24
FEAT = 32
D = 16
ROWS = 2048
BOMB = 3
TAGS = [[4, 12], [16, 24]]  # 16 synthetic indicator columns

ARMS = {
    "no_skill": {"no_skill": True},
    "no_interaction": {"no_interaction": True},
    "no_pool": {"no_pool": True},
    "no_context": {"no_context": True},
    "tag_embed": {"tag_embed_dim": 4, "tag_columns": TAGS},
}


@pytest.fixture
def shard_dir(data_root):
    """Synthetic shard: the bomb is the pick, plus varied skill and pools."""
    rng = np.random.default_rng(23)
    out = dataset.shard_dir("TST", "PremierDraft")
    out.mkdir(parents=True, exist_ok=True)
    pool_slots = np.full((ROWS, POOL_SLOTS), int(PAD), dtype=np.uint16)
    pool_counts = np.zeros((ROWS, POOL_SLOTS), dtype=np.uint8)
    pack_slots = np.full((ROWS, PACK_SLOTS), int(PAD), dtype=np.uint16)
    pick_pos = np.zeros(ROWS, dtype=np.uint8)
    context = np.zeros((ROWS, 5), dtype=np.uint8)
    for i in range(ROWS):
        n_pool = rng.integers(0, 8)
        pool_slots[i, :n_pool] = rng.choice(VOCAB, size=n_pool, replace=False)
        pool_counts[i, :n_pool] = rng.integers(1, 3, size=n_pool)
        pack = rng.choice(VOCAB, size=6, replace=False)
        if BOMB not in pack:
            pack[0] = BOMB
        pack = np.sort(pack)
        pack_slots[i, :6] = pack
        pick_pos[i] = int(np.flatnonzero(pack == BOMB)[0])
        wr = MISSING_SKILL_ID if i % 50 == 0 else rng.integers(15, 46)
        context[i] = [
            rng.integers(0, 3),
            rng.integers(0, 14),
            wr,
            rng.integers(0, 7),
            0,
        ]
    split = (np.arange(ROWS) % 1000).astype(np.uint16)
    for name, arr in [
        ("pool_slots", pool_slots),
        ("pool_counts", pool_counts),
        ("pack_slots", pack_slots),
        ("pick_pos", pick_pos),
        ("context", context),
        ("split", split),
    ]:
        np.save(out / f"{name}.npy", arr)
    (out / "meta.json").write_text(
        json.dumps(
            {
                "set": "TST",
                "format": "PremierDraft",
                "rows": ROWS,
                "vocab_size": VOCAB,
                "source_etag": "tst",
                "picks_per_pack": 14,
                "p1p1_missing": False,
                "val_permille": 50,
            }
        )
    )
    features = rng.normal(size=(VOCAB, FEAT)).astype(np.float16)
    # Indicator-like tag columns: mostly zero, a few ones.
    tag_cols = [c for a, b in TAGS for c in range(a, b)]
    features[:, tag_cols] = (rng.random((VOCAB, len(tag_cols))) < 0.15).astype(
        np.float16
    )
    np.savez(
        out / "features.npz",
        features=features,
        rarity_ids=rng.integers(0, 5, size=VOCAB).astype(np.uint8),
        names=np.array([f"c{i}" for i in range(VOCAB)], dtype=object),
        manifest_hash="tst",
    )
    return out


@pytest.fixture
def shard(shard_dir):
    return load_shards([("TST", "PremierDraft")])[0]


def seeded(**switches):
    torch.manual_seed(5)
    return DraftFM(FEAT, D, dropout=0.0, set_ctx=False, **switches).eval()


def logits_for(model, shard, batch):
    table, summary = model.encode_set(shard.features, shard.rarity_ids)
    return model(table, summary, batch)


def shapes(model):
    return {name: tuple(p.shape) for name, p in model.named_parameters()}


def n_params(model):
    return sum(p.numel() for p in model.parameters())


# -- defaults ----------------------------------------------------------------


@pytest.mark.parametrize("set_ctx", [False, True])
def test_switches_off_is_the_old_model(shard, set_ctx):
    batch = make_batch(shard, np.arange(64), "cpu")
    torch.manual_seed(5)
    plain = DraftFM(FEAT, D, 0.0, set_ctx).eval()
    torch.manual_seed(5)
    explicit = DraftFM(
        FEAT,
        D,
        0.0,
        set_ctx,
        no_skill=False,
        no_interaction=False,
        no_pool=False,
        no_context=False,
        tag_embed_dim=0,
        tag_columns=None,
    ).eval()
    assert list(shapes(plain).items()) == list(shapes(explicit).items())
    with torch.no_grad():
        assert torch.equal(
            logits_for(plain, shard, batch), logits_for(explicit, shard, batch)
        )


def test_default_parameter_count_at_d256():
    # The August d=256 recipe (775 features, no set tower), as in the ledger.
    assert n_params(DraftFM(775, 256, set_ctx=False)) == 1_637_999


def test_old_config_dict_means_all_off():
    old = {"d_model": 256, "dropout": 0.1, "set_ctx": False, "no_text": False}
    assert ablation_config(old) == {
        "no_skill": False,
        "no_interaction": False,
        "no_pool": False,
        "no_context": False,
        "tag_embed_dim": 0,
        "tag_columns": [],
    }
    assert ablation_tag(old) == ""
    model = build_model(775, old)
    assert n_params(model) == 1_637_999


def test_train_config_defaults_are_off():
    config = TrainConfig()
    assert ablation_tag(config) == ""
    assert ablation_config(config)["tag_columns"] == []


# -- (a) no_skill -------------------------------------------------------------


def test_no_skill_ignores_drafter_ids(shard):
    batch = make_batch(shard, np.arange(64), "cpu")
    model = seeded(no_skill=True)
    base = seeded()
    # Same parameters: only the inputs change.
    assert shapes(model) == shapes(base)
    base.load_state_dict(model.state_dict())

    other = dict(batch)
    other["wr_id"] = torch.full_like(batch["wr_id"], 40)
    other["games_id"] = torch.zeros_like(batch["games_id"])
    missing = dict(batch)
    missing["wr_id"] = torch.full_like(batch["wr_id"], MISSING_SKILL_ID)
    missing["games_id"] = torch.full_like(batch["games_id"], MISSING_SKILL_ID)
    with torch.no_grad():
        out = logits_for(model, shard, batch)
        assert torch.equal(out, logits_for(model, shard, other))
        # Equal to the plain model told that every drafter is unknown.
        assert torch.equal(out, logits_for(base, shard, missing))
        # The plain model does read the ids.
        assert not torch.equal(
            logits_for(base, shard, batch), logits_for(base, shard, other)
        )


# -- (b) no_interaction --------------------------------------------------------


def test_no_interaction_scorer_width():
    model = seeded(no_interaction=True)
    base = seeded()
    assert shapes(model)["scorer.0.weight"] == (512, 2 * D + CTX_DIM)
    assert shapes(base)["scorer.0.weight"] == (512, 3 * D + CTX_DIM)
    assert n_params(base) - n_params(model) == D * 512
    assert set(shapes(model)) == set(shapes(base))


# -- (c) no_pool --------------------------------------------------------------


def test_no_pool_drops_the_pool_path(shard):
    model = seeded(no_pool=True)
    names = set(shapes(model))
    assert not any(
        n.startswith(("pool_tower.", "count_embedding.", "empty_pool")) for n in names
    )
    assert shapes(model)["scorer.0.weight"] == (512, D + CTX_DIM)

    batch = make_batch(shard, np.arange(64), "cpu")
    emptied = dict(batch)
    emptied["pool_slots"] = torch.full_like(batch["pool_slots"], int(PAD))
    emptied["pool_counts"] = torch.zeros_like(batch["pool_counts"])
    with torch.no_grad():
        assert torch.equal(
            logits_for(model, shard, batch), logits_for(model, shard, emptied)
        )


def test_no_pool_with_no_interaction_is_the_same_model():
    a = seeded(no_pool=True)
    b = seeded(no_pool=True, no_interaction=True)
    assert shapes(a) == shapes(b)


# -- (f) no_context -----------------------------------------------------------


def test_no_context_drops_the_context_path(shard):
    model = seeded(no_context=True)
    names = set(shapes(model))
    assert not any(
        n.startswith(("context_mlp.", "wr_embedding.", "games_embedding."))
        or n.startswith("format_embedding.")
        for n in names
    )
    assert shapes(model)["scorer.0.weight"] == (512, 3 * D)

    batch = make_batch(shard, np.arange(64), "cpu")
    changed = dict(batch)
    changed["wr_id"] = torch.full_like(batch["wr_id"], 40)
    changed["format_id"] = torch.ones_like(batch["format_id"])
    changed["position"] = torch.rand_like(batch["position"])
    changed["set_scalars"] = torch.zeros_like(batch["set_scalars"])
    with torch.no_grad():
        assert torch.equal(
            logits_for(model, shard, batch), logits_for(model, shard, changed)
        )


def test_no_context_refuses_the_set_tower():
    with pytest.raises(ValueError, match="set_ctx"):
        DraftFM(FEAT, D, set_ctx=True, no_context=True)


# -- (e) tag_embed_dim ----------------------------------------------------------


def test_tag_embed_shapes_and_width(shard):
    k = 4
    model = seeded(tag_embed_dim=k, tag_columns=TAGS)
    n_tag = sum(b - a for a, b in TAGS)
    s = shapes(model)
    assert s["card_encoder.tag_embed.weight"] == (k, n_tag)
    assert s["card_encoder.net.0.weight"] == (FEAT - n_tag + k,)
    assert s["card_encoder.net.1.weight"] == (512, FEAT - n_tag + k)
    assert state_feat_dim(model.state_dict()) == FEAT
    assert state_feat_dim(seeded().state_dict()) == FEAT
    # The index lists are not saved.
    assert not any("index" in key for key in model.state_dict())

    # A tag column reaches the output only through the learned map.
    features = shard.features.clone()
    features[:, TAGS[0][0]] = 1 - features[:, TAGS[0][0]]
    with torch.no_grad():
        model.card_encoder.tag_embed.weight[:, 0] = 0.0
        same = model.card_encoder(features)
        assert torch.equal(same, model.card_encoder(shard.features))


def test_tag_embed_rejects_bad_columns():
    with pytest.raises(ValueError, match="outside"):
        DraftFM(FEAT, D, set_ctx=False, tag_embed_dim=4, tag_columns=[[20, 40]])
    with pytest.raises(ValueError, match="tag_columns"):
        DraftFM(FEAT, D, set_ctx=False, tag_embed_dim=4, tag_columns=[])


def test_tag_slot_ranges_from_featurizer_layout(data_root):
    # No manifest on disk in the test root: the featurize.py layout is used.
    assert tag_slot_ranges() == [[45, 173], [188, 354]]


# -- learning: a few steps lower the loss --------------------------------------


@pytest.mark.parametrize("arm", list(ARMS))
def test_few_steps_reduce_loss(shard, arm):
    batch = make_batch(shard, shard.train_idx[:512], "cpu")
    torch.manual_seed(3)
    model = DraftFM(FEAT, D, dropout=0.0, set_ctx=False, **ARMS[arm])
    optimizer = torch.optim.AdamW(model.parameters(), lr=3e-3)

    def loss_now():
        return masked_cross_entropy(
            logits_for(model, shard, batch), batch["pick_pos"], 0.05
        )

    with torch.no_grad():
        start = loss_now().item()
    for _ in range(25):
        optimizer.zero_grad()
        loss = loss_now()
        loss.backward()
        optimizer.step()
    with torch.no_grad():
        end = loss_now().item()
    assert np.isfinite(end)
    assert end < start - 0.1, (start, end)


# -- checkpoints reload through the evaluator -------------------------------------


def tiny_config(name, **switches):
    return TrainConfig(
        name=name,
        sets=[("TST", "PremierDraft")],
        seed=17,
        batch_size=256,
        lr=3e-3,
        max_steps=20,
        d_model=D,
        val_every=20,
        patience=10,
        device="cpu",
        parity_check=False,
        warmup_steps=5,
        set_ctx=False,
        **switches,
    )


def reload_and_score(record, feat_width):
    """Load the run through the evaluator and score 300 rows like phase A."""
    from scripts import eval_rebuild_dev as ev

    run_dir = ev.Path(record["artifacts"]["best"]).parent
    verified, _ = ev.verify_run(run_dir, None)
    model, checkpoint, feat_dim = ev.load_model(run_dir, None, "cpu")
    assert feat_dim == feat_width
    assert ablation_config(checkpoint["config"]) == ablation_config(record["config"])
    assert set(model.state_dict()) == set(checkpoint["model"])
    for key, value in checkpoint["model"].items():
        assert torch.equal(model.state_dict()[key], value)
    assert n_params(model) == record["n_params"]

    prepared = ev.prepare_shard("TST", "PremierDraft", feat_dim)
    frame, diagnostics = ev.score_rows(model, prepared, "cpu", rows=np.arange(300))
    assert diagnostics["picks"] == 300
    assert frame["top1"].mean() > 0.5  # the bomb is learnable in 20 steps
    return ev, verified, model


@pytest.mark.parametrize("arm", list(ARMS))
def test_checkpoint_reloads_through_evaluator(shard_dir, arm):
    from mtga.foundation.export import export_graphs
    from scripts import eval_draftfm

    config = tiny_config(f"abl_{arm}", **ARMS[arm])
    record = train(config)
    for key, value in ARMS[arm].items():
        assert record["config"][key] == value
    ev, verified, model = reload_and_score(record, FEAT)
    run_dir = ev.Path(record["artifacts"]["best"]).parent
    restored, _ = eval_draftfm.load_model(run_dir)
    assert restored.card_encoder.feat_dim == FEAT
    assert shapes(restored) == shapes(model)
    assert restored.no_skill == model.no_skill
    with pytest.raises(ValueError, match="architecture ablations"):
        export_graphs(restored, run_dir / "onnx")
    for key in ("no_skill", "no_interaction", "no_pool", "no_context"):
        assert getattr(model, key) == ARMS[arm].get(key, False)
    assert ev.model_id(verified) == f"d16-{ablation_tag(config)}"
    assert ev.model_id(verified, "d16-seed18") == "d16-seed18"


def test_no_text_checkpoint_reloads_through_evaluator(shard_dir):
    """(d) no_text: the trainer keeps the first 391 columns, the structured
    block, and drops the 384-d text embedding. The evaluator cuts the same
    384 columns when the model is 391 wide."""
    rng = np.random.default_rng(4)
    assets = dict(np.load(shard_dir / "features.npz", allow_pickle=True))
    wide = rng.normal(size=(VOCAB, 391 + 384)).astype(np.float16)
    wide[:, 0] = 0.0  # column 0 is a flag that only the bomb carries
    wide[BOMB, 0] = 1.0
    assets["features"] = wide
    np.savez(shard_dir / "features.npz", **assets)

    shards = load_shards([("TST", "PremierDraft")], no_text=True)
    assert shards[0].features.shape == (VOCAB, 391)
    assert torch.equal(
        shards[0].features, torch.from_numpy(wide[:, :391].astype(np.float32))
    )

    config = tiny_config("abl_no_text", no_text=True)
    record = train(config)
    assert record["config"]["no_text"] is True
    ev, verified, model = reload_and_score(record, 391)
    assert model.card_encoder.net[1].weight.shape == (512, 391)
    assert ev.model_id(verified) == "d16-no_text"


def test_tag_embed_uses_manifest_ranges_when_none_given(shard_dir):
    """With tag_embed_dim set and no columns, train() reads the layout and
    records the ranges it used in the saved config."""
    rng = np.random.default_rng(6)
    assets = dict(np.load(shard_dir / "features.npz", allow_pickle=True))
    assets["features"] = rng.normal(size=(VOCAB, 391)).astype(np.float16)
    np.savez(shard_dir / "features.npz", **assets)

    config = tiny_config("abl_tag_layout", tag_embed_dim=8)
    record = train(config)
    assert record["config"]["tag_columns"] == [[45, 173], [188, 354]]
    assert config.tag_columns == []  # the caller's config is not changed
    _, _, model = reload_and_score(record, 391)
    assert model.card_encoder.tag_embed.weight.shape == (8, 128 + 166)


def test_report_orders_ids_by_width():
    from scripts import eval_rebuild_dev as ev

    names = ["d512", "d256-no_skill", "d128", "d256"]
    assert sorted(names, key=ev.width_order) == [
        "d128",
        "d256",
        "d256-no_skill",
        "d512",
    ]
