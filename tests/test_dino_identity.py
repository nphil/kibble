"""`dino_identity.py`: the numpy logistic regression (against scikit-learn's own numbers), the
visit-grouped cross-validation that tunes the gate and finds suspects, the model's answers, and
`DinoRecognizer`'s readiness / fallback contract with `ingest.IdentityEngine`."""

from __future__ import annotations

from typing import Any

import numpy as np
import pytest

from kibble import dino_identity as di
from kibble import identity
from kibble.coral_client import HealthStatus
from kibble.coral_identity import CoralFeatures
from kibble.dino_identity import DinoModel, DinoRecognizer, TrainingEmbedding

# --- fit_logreg vs scikit-learn ------------------------------------------------------------------

# Probabilities scikit-learn 1.9.1 `LogisticRegression(C=C, class_weight="balanced", tol=1e-10)`
# gives on the standardised data below, rows 0 / 45 / 80 (one row per class).
_SKLEARN = {
    0.003: [[0.40021, 0.33136, 0.26843], [0.31706, 0.33245, 0.35049], [0.29967, 0.32218, 0.37815]],
    0.5: [[0.88061, 0.1168, 0.00259], [0.10669, 0.5738, 0.31951], [0.0032, 0.05563, 0.94117]],
}


@pytest.mark.parametrize("c", [0.003, 0.5])
def test_fit_logreg_matches_scikit_learn(c: float) -> None:
    rng = np.random.default_rng(7)
    y = np.array([0] * 40 + [1] * 35 + [2] * 15)
    x = rng.normal(size=(90, 12)) + y[:, None] * 0.6 * rng.normal(size=(1, 12))
    xs = (x - x.mean(0)) / x.std(0)
    weights = (len(y) / (3 * np.bincount(y)))[y]

    w, b = di.fit_logreg(xs, y, 3, c, weights)
    p = di._softmax(xs @ w.T + b)

    assert np.abs(p[[0, 45, 80]] - np.array(_SKLEARN[c])).max() < 2e-4


def test_fit_logreg_stops_at_a_stationary_point() -> None:
    """The gradient of the objective is ~0 where the fit stops -- the defining property of the
    minimiser, independent of any reference implementation."""
    rng = np.random.default_rng(3)
    y = rng.integers(0, 2, size=60)
    x = rng.normal(size=(60, 5)) + y[:, None]
    weights = np.ones(60)
    w, b = di.fit_logreg(x, y, 2, 0.5, weights)
    p = di._softmax(x @ w.T + b)
    resid = (p - np.eye(2)[y]) * weights[:, None]
    assert np.abs(0.5 * (resid.T @ x) + w).max() < 1e-5
    assert np.abs(0.5 * resid.sum(0)).max() < 1e-5


# --- helpers: a synthetic gallery ------------------------------------------------------------------


def _gallery(
    *, visits: int = 12, photos: int = 6, dim: int = 24, seed: int = 0, mislabel: str | None = None
) -> list[TrainingEmbedding]:
    """Two cats, day and ir, every visit its own group. Each cat sits around its own direction."""
    rng = np.random.default_rng(seed)
    centres = {c: rng.normal(size=dim) * 2 for c in ("Kitty", "Pancake")}
    out: list[TrainingEmbedding] = []
    for cat in centres:
        for mode in ("day", "ir"):
            for v in range(visits):
                group = f"entry-e{cat[0]}{mode}{v}-1000"
                for k in range(photos):
                    emb = (centres[cat] + rng.normal(size=dim) * 0.8).astype(np.float32)
                    out.append(TrainingEmbedding(f"{group}-s{k}-train", cat, group, mode, emb))
    if mislabel:
        victim = next(t for t in out if t.label == "Kitty" and t.mode == "day")
        out[out.index(victim)] = TrainingEmbedding(
            victim.uid, mislabel, victim.group, victim.mode, victim.emb
        )
    return out


def _feat(model_input: TrainingEmbedding) -> CoralFeatures:
    return CoralFeatures(body_emb=model_input.emb, face_emb=None, mode=model_input.mode)


# --- grouping and folds ----------------------------------------------------------------------------


def test_training_group_is_the_visit_and_an_upload_is_its_own_group() -> None:
    assert di.training_group("abc-e1234-1700000000-s3-train") == "abc-e1234-1700000000"
    assert di.training_group("abc-e1234-1700000000-sub1-s0-train") == "abc-e1234-1700000000"
    assert di.training_group("upload-9f") == "upload-9f"


def test_folds_never_split_a_visit_and_are_deterministic_and_balanced() -> None:
    gallery = _gallery(visits=20)
    groups = [t.group for t in gallery]
    labels = [t.label for t in gallery]
    first = di._assign_folds(groups, labels)
    assert first == di._assign_folds(groups, labels)
    assert set(first.values()) == set(range(di.FOLDS))
    per_fold = {f: sum(1 for g, fo in first.items() if fo == f and g[7] == "K") for f in range(di.FOLDS)}
    assert max(per_fold.values()) - min(per_fold.values()) <= 1


# --- the gate cut-off ---------------------------------------------------------------------------


def test_tune_gate_picks_the_lowest_cutoff_that_reaches_the_target_precision() -> None:
    top = np.array([0.99] * 20 + [0.9] * 20 + [0.6] * 10)
    second = 1.0 - top
    correct = np.array([True] * 20 + [True] * 19 + [False] + [True] * 5 + [False] * 5)
    cut, reached = di.tune_gate(top, second, correct)
    assert (cut, reached) == (0.99, True)  # 0.9 and up is 39/40 = 97.5%: just short of 98%


def test_tune_gate_falls_back_when_the_labels_cannot_reach_the_target() -> None:
    top = np.full(30, 0.9)
    correct = np.array([True, False] * 15)
    assert di.tune_gate(top, 1.0 - top, correct) == (di.GATE_FALLBACK_TOP, False)
    assert di.tune_gate(np.array([]), np.array([]), np.array([], dtype=bool)) == (di.GATE_FALLBACK_TOP, False)


# --- the model ----------------------------------------------------------------------------------------


def test_the_model_tells_two_separated_cats_apart_in_both_lighting_modes() -> None:
    gallery = _gallery(seed=1)
    model = DinoModel(gallery)
    assert model.usable and model.classes == ["Kitty", "Pancake"]
    rng = np.random.default_rng(99)
    probe = _gallery(visits=1, photos=4, seed=1)  # same centres (same seed), fresh draw below
    for t in probe:
        feats = [_feat(TrainingEmbedding(t.uid, t.label, t.group, t.mode, (t.emb + rng.normal(size=t.emb.shape) * 0.1).astype(np.float32)))] * 4
        verdict = model.classify(feats)
        assert verdict.label == t.label, (t.label, t.mode, verdict)
        assert verdict.confidence is not None and verdict.confidence >= model.gate_top


def test_an_ambiguous_visit_gets_no_label_instead_of_a_guess() -> None:
    model = DinoModel(_gallery(seed=2))
    kitty = next(t for t in _gallery(seed=2) if t.label == "Kitty" and t.mode == "day")
    pancake = next(t for t in _gallery(seed=2) if t.label == "Pancake" and t.mode == "day")
    midpoint = (kitty.emb + pancake.emb) / 2
    verdict = model.classify([CoralFeatures(body_emb=midpoint, face_emb=None, mode="day")])
    assert verdict.label is None
    assert verdict.per_sample[0][0] in ("Kitty", "Pancake")  # its per-photo guess is still reported


def test_a_photo_without_body_embedding_or_lighting_mode_contributes_nothing() -> None:
    model = DinoModel(_gallery(seed=3))
    verdict = model.classify([
        CoralFeatures(body_emb=None, face_emb=np.zeros(3, dtype=np.float32), mode="day"),
        CoralFeatures(body_emb=np.zeros(24, dtype=np.float32), face_emb=None, mode=None),
    ])
    assert verdict.label is None and verdict.per_sample == [(None, None), (None, None)]
    assert model.class_distribution([CoralFeatures(body_emb=None, face_emb=None, mode="day")]) is None


def test_day_and_ir_are_separate_classifiers() -> None:
    """Rows in only one lighting mode never teach the other one."""
    gallery = [t for t in _gallery(seed=4) if t.mode == "day"]
    model = DinoModel(gallery)
    assert set(model._fits) == {"day"}
    ir = CoralFeatures(body_emb=gallery[0].emb, face_emb=None, mode="ir")
    assert model.classify([ir]).label is None


def test_a_wrong_label_is_found_as_a_suspect_and_left_out_of_the_fit() -> None:
    model = DinoModel(_gallery(seed=5, mislabel="Pancake"))
    assert model.suspects, "a Kitty photo labelled Pancake must be doubted"
    worst = model.suspects[0]
    assert worst["label"] == "Pancake" and worst["model_says"] == "Kitty"
    assert worst["own_probability"] < di.SUSPECT_PROBABILITY and worst["excluded"] is True
    assert model.excluded == 1
    # the answer cut-off is tuned without the doubted label, so one wrong label cannot raise it
    day = model.holdout["photos"]["day"]
    assert day["without_doubted_labels"]["n"] == day["all"]["n"] - 1
    assert day["without_doubted_labels"]["precision"] >= day["all"]["precision"]
    assert all("row" not in s for s in model.suspects)


def test_a_clean_gallery_has_no_suspects_and_a_gate_that_reached_the_target() -> None:
    model = DinoModel(_gallery(seed=6))
    assert model.suspects == [] and model.gate_reached
    accuracy = model.loo_accuracy()
    assert accuracy["Kitty"] is not None and accuracy["Kitty"] > 0.9
    assert model.holdout["visits"]["all"]["precision"] >= di.GATE_PRECISION


def test_suspects_are_never_more_than_a_tenth_of_a_class_left_out() -> None:
    gallery = _gallery(seed=7, visits=3, photos=4)
    flipped = [
        TrainingEmbedding(t.uid, "Pancake", t.group, t.mode, t.emb) if t.label == "Kitty" and i % 2 == 0 else t
        for i, t in enumerate(gallery)
    ]
    model = DinoModel(flipped)
    per_class = {c: sum(1 for t in flipped if t.label == c) for c in model.classes}
    assert model.excluded <= sum(int(di.MAX_SUSPECT_SHARE * n) for n in per_class.values())


def test_one_cat_only_is_not_a_model() -> None:
    model = DinoModel([t for t in _gallery(seed=8) if t.label == "Kitty"])
    assert not model.usable
    assert model.classify([CoralFeatures(body_emb=np.zeros(24, dtype=np.float32), face_emb=None, mode="day")]).label is None


def test_the_fit_is_deterministic() -> None:
    gallery = _gallery(seed=9)
    a, b = DinoModel(gallery), DinoModel(gallery)
    assert a.gate_top == b.gate_top and a.holdout == b.holdout
    probe = [_feat(gallery[0])]
    assert a.class_distribution(probe) == b.class_distribution(probe)


# --- DinoRecognizer ----------------------------------------------------------------------------------


class _Client:
    def __init__(self, *, ok: bool = True) -> None:
        self.ok = ok
        self.last_error: str | None = None if ok else "down"
        self.embedded: list[tuple[str, int, int]] = []

    async def health(self) -> HealthStatus:
        return HealthStatus(ok=self.ok, error=None if self.ok else "down")

    async def embed(self, model: str, images: list[bytes], *, batch_max: int = 32):
        self.embedded.append((model, len(images), batch_max))
        return [[0.0] * 24 for _ in images]


class _Store:
    def __init__(self, gallery: list[TrainingEmbedding], *, embedded: int | None = None) -> None:
        self.gallery = gallery
        self.embedded = len(gallery) if embedded is None else embedded
        self.total = len(gallery)
        self.event_feats: list[CoralFeatures] = []
        self.event_missing: list[dict[str, Any]] = []
        self.written: list[Any] = []

    async def async_training_rows_needing_coral(self, body_model, face_model, limit):
        assert face_model is None  # DINOv3 is body-only
        return []

    async def async_samples_needing_coral(self, body_model, face_model, limit):
        return []

    async def async_samples_needing_coral_for_event(self, uid, body_model, face_model):
        assert body_model == di.DINO_MODEL_ID and face_model is None
        return self.event_missing

    async def async_training_embedding_counts(self, model_id):
        return self.embedded, self.total

    async def async_all_training_dino_embeddings(self, model_id):
        return self.gallery

    async def async_coral_features_for_event(self, uid, body_model, face_model):
        return self.event_feats

    async def async_set_coral_embeddings(self, row_kind, items):
        self.written.append((row_kind, items))


class _Hass:
    async def async_add_executor_job(self, fn, *args):
        return fn(*args)


async def test_it_does_not_answer_until_nearly_the_whole_gallery_is_embedded() -> None:
    gallery = _gallery(seed=10)
    store = _Store(gallery, embedded=len(gallery) // 2)
    recognizer = DinoRecognizer(_Hass(), store, _Client())

    assert await recognizer.async_rebuild() is False
    assert not recognizer.available
    assert "still embedding" in (recognizer.error or "")
    assert recognizer.status.embedded < recognizer.status.total

    store.embedded = len(gallery)
    assert await recognizer.async_rebuild() is True
    assert recognizer.available and recognizer.error is None


async def test_rebuild_reports_an_unreachable_coralhub_instead_of_raising() -> None:
    recognizer = DinoRecognizer(_Hass(), _Store(_gallery(seed=11)), _Client(ok=False))
    assert await recognizer.async_rebuild() is False
    assert recognizer.error == "down"


async def test_classify_is_bare_none_until_built_and_a_real_verdict_afterwards() -> None:
    gallery = _gallery(seed=12)
    store = _Store(gallery)
    store.event_feats = [_feat(gallery[0])] * 3
    recognizer = DinoRecognizer(_Hass(), store, _Client())

    assert await recognizer.async_classify_event("e1") is None

    await recognizer.async_rebuild()
    verdict = await recognizer.async_classify_event("e1")
    assert isinstance(verdict, identity.Verdict) and verdict.label == gallery[0].label


async def test_classify_falls_back_to_none_when_coralhub_is_known_to_be_down() -> None:
    gallery = _gallery(seed=13)
    store = _Store(gallery)
    store.event_feats = [_feat(gallery[0])]
    client = _Client()
    recognizer = DinoRecognizer(_Hass(), store, client)
    await recognizer.async_rebuild()

    client.last_error = "timed out"
    assert await recognizer.async_classify_event("e1") is None


async def test_missing_event_photos_are_embedded_in_small_requests_and_cached() -> None:
    gallery = _gallery(seed=14)
    store = _Store(gallery)
    store.event_feats = [_feat(gallery[0])]
    store.event_missing = [{"uid": f"s{i}", "body_bytes": b"jpg", "face_bytes": None} for i in range(3)]
    client = _Client()
    recognizer = DinoRecognizer(_Hass(), store, client)
    await recognizer.async_rebuild()

    await recognizer.async_classify_event("e1")

    assert client.embedded == [(di.DINO_MODEL_ID, 3, di.EMBED_BATCH)]
    (row_kind, items), = store.written
    assert row_kind == "sample" and [i[0] for i in items] == ["s0", "s1", "s2"]
    assert all(i[1] == "body" and i[2] == di.DINO_MODEL_ID for i in items)
