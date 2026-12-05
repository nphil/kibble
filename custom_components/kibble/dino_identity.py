"""DINOv3-backed cat recognizer: frozen DINOv3 ViT-S/16 body-crop embeddings (CoralHub runs the
network on its CPU, `dinov3_vits16_224_v1_cpu`) plus a regularised logistic regression per lighting
mode (day / ir). Design and evidence: `notes/design/catid-experiment-2026-12.md`; the pipeline
is in `docs/36-ai-pipeline.md`, "Recognizers".

Why it replaced the Coral centroids as the primary recognizer: on the same visit-grouped folds it
is right on ~97% of photos when forced to answer (Coral centroids 76%), and in infrared -- where
the two cats are both grey -- 97% against 64%.

The recipe is the report's, numpy only (Home Assistant ships no scikit-learn):

- features: the 768 numbers CoralHub returns (class token + mean patch token), standardised;
- one multinomial logistic regression per lighting mode, L2 strength `C = 0.003`, classes
  balanced, fitted by L-BFGS (`fit_logreg`; deterministic, and checked against scikit-learn's
  `LogisticRegression` in `tests/test_dino_identity.py`);
- a visit is decided by fusing all its photos (mean log-probability, `identity.fuse_log_probs`, as
  every recognizer here does) and answered only above a gate -- top probability plus margin --
  whose cut-off is TUNED on out-of-fold predictions (visit-grouped folds, so a visit is never
  tested by a model that saw it) for >= 98% precision. The cut-off is therefore re-measured on
  every relearn, from the human labels, never a constant someone picked once; the labels the model itself doubts (below) are left out of that
  tuning, so a few wrong labels cannot push the cut-off up and silence correct answers;
- wrong labels are expected (the report found 2-4% of visits): the strong regularisation
  absorbs most of it, and any photo whose OWN label gets an out-of-fold probability < 0.30 is a
  *suspect*: left out of the final fit (at most 10% of a class, lowest first) and kept in
  `DinoModel.suspects`, worst first, for the "double-check these" list (`double_check.py`); a label a
  person has confirmed a second time is never a suspect again.

`not_a_cat` is an ordinary class, exactly as in the other recognizers.

`DinoRecognizer` is the orchestration (embedding cache, rebuild, readiness, fallbacks) and
mirrors `coral_identity.CoralRecognizer`. Until the gallery is (almost) fully embedded it says
"not ready" instead of answering from a handful of photos, and `ingest.IdentityEngine` keeps
using the Coral recognizer; any CoralHub failure does the same, automatically.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import zlib
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import numpy as np

from . import identity
from .coral_client import CoralHubClient
from .coral_identity import CoralFeatures, EmbedStats

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .store import KibbleStore

_LOGGER = logging.getLogger(__name__)

DINO_MODEL_ID = "dinov3_vits16_224_v1_cpu"  # CoralHub's catalogue id (CoralHub `app/catalog.py`)

# --- the report's recipe ------------------------------------------------------------------------
REGULARISATION_C = 0.003
SUSPECT_PROBABILITY = 0.30
MAX_SUSPECT_SHARE = 0.10  # never leave out more than this share of one class from the fit
FOLDS = 5
FOLD_SEED = 20261204  # the report's seed; any fixed value gives the same kind of folds
GATE_PRECISION = 0.98
GATE_MARGIN = 0.15  # the gate's margin, as in every recognizer here (top - runner-up)
GATE_FALLBACK_TOP = 0.95  # used when the labels cannot show a cut-off reaching GATE_PRECISION
GATE_MIN_ANSWERED = 10
LOG_PROB_FLOOR = 0.03  # as `coral_identity.LOG_PROB_FLOOR`
MIN_CLASS_ROWS = 3  # a class needs this many photos in a lighting mode to be learned there
MIN_MODE_ROWS = 20
MIN_LOO_SAMPLES = identity.MIN_LOO_SAMPLES

# The model is "ready" (and may answer) once this share of the eligible gallery is embedded.
READY_SHARE = 0.98
REBUILD_EMBED_LIMIT = 32
BACKFILL_BATCH_LIMIT = 16
BACKFILL_PACE_S = 1.0
BACKFILL_UNREACHABLE_RETRY_S = 300.0
# CoralHub runs DINOv3 on a shared CPU (~0.1-0.25 s per crop): small requests keep each one well
# inside the client's 10 s timeout even while the server is busy.
EMBED_BATCH = 8

_GROUP = re.compile(r"^(.*?-e\d+-\d+)")


def training_group(uid: str) -> str:
    """The VISIT a training row belongs to (its event, without the photo suffix): the unit that is
    never split between training and testing, and the unit whose photos are fused. Uploads and
    imports have no visit and are their own group."""
    match = _GROUP.match(uid)
    return match.group(1) if match else uid


# --- logistic regression (numpy only) -----------------------------------------------------------


def _softmax(z: np.ndarray) -> np.ndarray:
    z = z - z.max(axis=1, keepdims=True)
    e = np.exp(z)
    return e / e.sum(axis=1, keepdims=True)


def fit_logreg(
    x: np.ndarray, y: np.ndarray, n_classes: int, c: float, weights: np.ndarray,
    *, max_iter: int = 300, tol: float = 1e-8,
) -> tuple[np.ndarray, np.ndarray]:
    """Multinomial logistic regression, `minimise c * sum_i w_i * logloss_i + 0.5 * ||W||^2`
    (intercepts unpenalised) -- scikit-learn's `LogisticRegression(C=c)` objective up to a
    constant factor, so the minimiser is the same. L-BFGS with a backtracking line search; the
    objective is strongly convex, so it is deterministic and converges in a few dozen steps.
    Returns `(W [k, d], b [k])`."""
    n, d = x.shape
    onehot = np.zeros((n, n_classes))
    onehot[np.arange(n), y] = 1.0
    size = n_classes * d

    def objective(theta: np.ndarray) -> tuple[float, np.ndarray]:
        w, b = theta[:size].reshape(n_classes, d), theta[size:]
        z = x @ w.T + b
        z = z - z.max(axis=1, keepdims=True)
        logp = z - np.log(np.exp(z).sum(axis=1, keepdims=True))
        loss = c * float(-(weights * (onehot * logp).sum(axis=1)).sum()) + 0.5 * float((w * w).sum())
        resid = (np.exp(logp) - onehot) * weights[:, None]
        grad = np.concatenate([(c * (resid.T @ x) + w).ravel(), c * resid.sum(axis=0)])
        return loss, grad

    theta = np.zeros(size + n_classes)
    f, g = objective(theta)
    history: list[tuple[np.ndarray, np.ndarray, float]] = []
    for _ in range(max_iter):
        if np.abs(g).max() < tol:
            break
        q = g.copy()
        alphas: list[float] = []
        for s, yv, rho in reversed(history):
            a = rho * float(s @ q)
            alphas.append(a)
            q -= a * yv
        if history:
            s, yv, _rho = history[-1]
            q *= float(s @ yv) / float(yv @ yv)
        for (s, yv, rho), a in zip(history, reversed(alphas)):
            q += s * (a - rho * float(yv @ q))
        direction = -q
        slope = float(g @ direction)
        if slope >= 0:  # not a descent direction (numerical noise): restart as steepest descent
            history.clear()
            direction, slope = -g, -float(g @ g)
        step = 1.0 if history else 1.0 / max(1.0, float(np.abs(g).max()))
        for _ in range(40):
            f_new, g_new = objective(theta + step * direction)
            if f_new <= f + 1e-4 * step * slope:
                break
            step *= 0.5
        else:
            break
        s_vec, y_vec = step * direction, g_new - g
        curvature = float(s_vec @ y_vec)
        if curvature > 1e-12:
            history.append((s_vec, y_vec, 1.0 / curvature))
            if len(history) > 10:
                history.pop(0)
        theta, f, g = theta + s_vec, f_new, g_new
    return theta[:size].reshape(n_classes, d), theta[size:]


@dataclass(frozen=True, slots=True)
class _ModeFit:
    """One lighting mode's fitted classifier: standardisation, weights, and which of the model's
    classes (indexes into `DinoModel.classes`) its rows are columns of."""

    class_idx: tuple[int, ...]
    mean: np.ndarray
    scale: np.ndarray
    w: np.ndarray
    b: np.ndarray

    def proba(self, x: np.ndarray, n_classes: int) -> np.ndarray:
        """`[n, n_classes]` probabilities, 0 for a class this mode never learned."""
        p = _softmax(((x - self.mean) / self.scale) @ self.w.T + self.b)
        out = np.zeros((x.shape[0], n_classes))
        out[:, list(self.class_idx)] = p
        return out


def _fit_mode(x: np.ndarray, y: np.ndarray, n_classes: int) -> _ModeFit | None:
    """Fit one lighting mode on rows `x` with global class indexes `y`; `None` when the mode has
    too little data to learn anything (fewer than two classes with `MIN_CLASS_ROWS` photos)."""
    counts = np.bincount(y, minlength=n_classes)
    kept = [k for k in range(n_classes) if counts[k] >= MIN_CLASS_ROWS]
    if len(kept) < 2 or sum(int(counts[k]) for k in kept) < MIN_MODE_ROWS:
        return None
    mask = np.isin(y, kept)
    xs, ys = x[mask], np.searchsorted(kept, y[mask])
    mean = xs.mean(axis=0)
    scale = xs.std(axis=0)
    scale[scale == 0] = 1.0
    class_counts = np.bincount(ys, minlength=len(kept))
    weights = (len(ys) / (len(kept) * class_counts))[ys]  # scikit-learn's class_weight="balanced"
    w, b = fit_logreg((xs - mean) / scale, ys, len(kept), REGULARISATION_C, weights)
    return _ModeFit(tuple(kept), mean, scale, w, b)


# --- gate tuning --------------------------------------------------------------------------------


def _top_two(p: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    order = np.argsort(p, axis=1)
    rows = np.arange(p.shape[0])
    top_idx = order[:, -1]
    second = p[rows, order[:, -2]] if p.shape[1] > 1 else np.zeros(p.shape[0])
    return top_idx, p[rows, top_idx], second


def tune_gate(top: np.ndarray, second: np.ndarray, correct: np.ndarray) -> tuple[float, bool]:
    """The smallest top-probability cut-off whose answers (top >= cut-off AND top - runner-up >=
    `GATE_MARGIN`) reach `GATE_PRECISION` with at least `GATE_MIN_ANSWERED` answers: the most
    coverage the labels can show at the target precision. `(cut-off, reached)`; when no cut-off
    reaches it, `(GATE_FALLBACK_TOP, False)`."""
    if len(top) == 0:
        return GATE_FALLBACK_TOP, False
    margin_ok = (top - second) >= GATE_MARGIN
    for cut in np.unique(np.round(np.maximum(top, 0.5), 3)):
        answered = margin_ok & (top >= cut)
        n = int(answered.sum())
        if n >= GATE_MIN_ANSWERED and float(correct[answered].mean()) >= GATE_PRECISION:
            return float(cut), True
    return GATE_FALLBACK_TOP, False


def _gate_stats(top: np.ndarray, second: np.ndarray, correct: np.ndarray, cut: float) -> dict[str, Any]:
    answered = ((top - second) >= GATE_MARGIN) & (top >= cut)
    n, k = len(top), int(answered.sum())
    return {
        "n": n,
        "forced": round(float(correct.mean()), 4) if n else None,
        "coverage": round(k / n, 4) if n else None,
        "precision": round(float(correct[answered].mean()), 4) if k else None,
        "gated": round(float(correct[answered].sum()) / n, 4) if n else None,  # an abstention counts as wrong
    }


# --- the model ----------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TrainingEmbedding:
    uid: str
    label: str
    group: str
    mode: str | None
    emb: np.ndarray
    # A person has confirmed this label a second time (the "double-check" screen): it is never
    # doubted again, never left out of the fit and counts as clean for the gate calibration.
    checked: bool = False


def _assign_folds(groups: Sequence[str], labels: Sequence[str]) -> dict[str, int]:
    """Deterministic fold per visit, balanced per class: each visit goes with its majority label,
    visits of a class are shuffled by a hash (fixed seed) and dealt out round-robin."""
    votes: dict[str, dict[str, int]] = {}
    for g, lab in zip(groups, labels):
        votes.setdefault(g, {}).setdefault(lab, 0)
        votes[g][lab] += 1
    by_class: dict[str, list[str]] = {}
    for g, v in votes.items():
        by_class.setdefault(max(sorted(v), key=lambda k: v[k]), []).append(g)
    folds: dict[str, int] = {}
    offset = 0
    for lab in sorted(by_class):
        ordered = sorted(by_class[lab], key=lambda g: (zlib.crc32(f"{FOLD_SEED}:{g}".encode()), g))
        for i, g in enumerate(ordered):
            folds[g] = (i + offset) % FOLDS
        offset += len(ordered)
    return folds


class DinoModel:
    """Built once per relearn (in the executor): out-of-fold predictions for the gate, the
    held-out numbers and the suspects, then the final per-mode fit."""

    def __init__(self, training: Sequence[TrainingEmbedding]) -> None:
        self._training = list(training)
        self.classes: list[str] = sorted({t.label for t in self._training})
        self._fits: dict[str, _ModeFit] = {}
        self.gate_top: float = GATE_FALLBACK_TOP
        self.gate_reached: bool = False
        self._photo_gate: dict[str, float] = {}
        self.suspects: list[dict[str, Any]] = []
        self.holdout: dict[str, Any] = {}
        self._loo: dict[str, float | None] = {}
        self.excluded = 0
        self._doubted = np.zeros(0, dtype=bool)
        self.timings: dict[str, int] = {}
        if len(self.classes) >= 2:
            self._build()

    # -- training ------------------------------------------------------------------------------

    def _build(self) -> None:
        started = time.perf_counter()
        rows = [t for t in self._training if t.mode is not None]
        k = len(self.classes)
        index = {c: i for i, c in enumerate(self.classes)}
        x = np.stack([t.emb for t in rows]).astype(np.float64) if rows else np.zeros((0, 1))
        y = np.array([index[t.label] for t in rows], dtype=np.int64)
        modes = np.array([t.mode for t in rows])
        folds_by_group = _assign_folds([t.group for t in rows], [t.label for t in rows])
        fold = np.array([folds_by_group[t.group] for t in rows], dtype=np.int64)

        oof = np.full((len(rows), k), np.nan)
        for f in range(FOLDS):
            test = fold == f
            for mode in np.unique(modes):
                sel = modes == mode
                fit = _fit_mode(x[sel & ~test], y[sel & ~test], k)
                if fit is not None and (sel & test).any():
                    oof[sel & test] = fit.proba(x[sel & test], k)
        folded = time.perf_counter()

        has = ~np.isnan(oof[:, 0]) if len(rows) else np.zeros(0, dtype=bool)
        self._find_suspects(rows, y, oof, has)
        self._tune_and_report(rows, y, modes, oof, has)

        drop = np.zeros(len(rows), dtype=bool)
        for s in self.suspects:
            if s["excluded"]:
                drop[s["row"]] = True
        self.excluded = int(drop.sum())
        for mode in np.unique(modes):
            sel = (modes == mode) & ~drop
            fit = _fit_mode(x[sel], y[sel], k)
            if fit is not None:
                self._fits[str(mode)] = fit
        done = time.perf_counter()
        self.timings = {"folds_ms": round((folded - started) * 1000), "fit_ms": round((done - folded) * 1000)}
        for s in self.suspects:
            del s["row"]

    def _tune_and_report(
        self, rows: list[TrainingEmbedding], y: np.ndarray, modes: np.ndarray, oof: np.ndarray, has: np.ndarray
    ) -> None:
        """Photo gates per mode and the visit gate from the out-of-fold predictions, plus the
        held-out numbers per cat and lighting (what `loo_accuracy` and the card show)."""
        k = len(self.classes)
        report: dict[str, Any] = {"photos": {}, "visits": {}}
        loo_hits: dict[str, list[bool]] = {c: [] for c in self.classes}
        for mode in sorted(set(modes.tolist())):
            sel = (modes == mode) & has
            if not sel.any():
                continue
            top_idx, top, second = _top_two(oof[sel])
            correct = top_idx == y[sel]
            clean = ~self._doubted[sel]
            cut, _ok = tune_gate(top[clean], second[clean], correct[clean])
            self._photo_gate[str(mode)] = cut
            answered = ((top - second) >= GATE_MARGIN) & (top >= cut)
            per_cat: dict[str, Any] = {}
            for ci, cat in enumerate(self.classes):
                m = y[sel] == ci
                if m.any():
                    per_cat[cat] = _gate_stats(top[m], second[m], correct[m], cut)
                    mc = m & clean
                    loo_hits[cat].extend((answered & correct)[mc].tolist())
            report["photos"][str(mode)] = {
                "gate": round(cut, 3), "all": _gate_stats(top, second, correct, cut),
                "without_doubted_labels": _gate_stats(top[clean], second[clean], correct[clean], cut),
                "cats": per_cat,
            }

        # visits: fuse each visit's out-of-fold photo distributions, tune the visit gate
        by_group: dict[str, list[int]] = {}
        for i, t in enumerate(rows):
            if has[i]:
                by_group.setdefault(t.group, []).append(i)
        v_prob, v_true, v_mode, v_clean = [], [], [], []
        for _group, idx in by_group.items():
            logs = [identity.to_log_probs(dict(zip(self.classes, oof[i])), self.classes, LOG_PROB_FLOOR) for i in idx]
            v_prob.append(identity.fuse_log_probs(logs))
            v_true.append(np.bincount(y[idx], minlength=k).argmax())
            v_mode.append(max(set(modes[idx].tolist()), key=modes[idx].tolist().count))
            v_clean.append(self._doubted[idx].mean() <= 0.5)  # a visit mostly made of doubted labels is not evidence
        if v_prob:
            vp, vt, vm, vc = np.stack(v_prob), np.array(v_true), np.array(v_mode), np.array(v_clean)
            top_idx, top, second = _top_two(vp)
            correct = top_idx == vt
            self.gate_top, self.gate_reached = tune_gate(top[vc], second[vc], correct[vc])
            report["visits"]["gate"] = round(self.gate_top, 3)
            report["visits"]["gate_reached_target"] = self.gate_reached
            report["visits"]["all"] = _gate_stats(top, second, correct, self.gate_top)
            report["visits"]["without_doubted_labels"] = _gate_stats(top[vc], second[vc], correct[vc], self.gate_top)
            for mode in sorted(set(vm.tolist())):
                m = vm == mode
                report["visits"][mode] = _gate_stats(top[m], second[m], correct[m], self.gate_top)
        self.holdout = report
        counts = {c: sum(1 for t in self._training if t.label == c) for c in self.classes}
        self._loo = {
            c: (sum(hits) / len(hits) if hits and counts[c] >= MIN_LOO_SAMPLES else None)
            for c, hits in loo_hits.items()
        }

    def _find_suspects(self, rows: list[TrainingEmbedding], y: np.ndarray, oof: np.ndarray, has: np.ndarray) -> None:
        """Photos whose own label the other visits' model finds very unlikely, worst first. A label a
        person confirmed twice is never one of them."""
        checked = np.array([t.checked for t in rows], dtype=bool)
        own = np.where(has & ~checked, oof[np.arange(len(rows)), y], 1.0) if len(rows) else np.zeros(0)
        order = np.argsort(own)
        per_class = np.bincount(y, minlength=len(self.classes)) if len(rows) else np.zeros(0, dtype=int)
        left_out = np.zeros(len(self.classes), dtype=int)
        suspects: list[dict[str, Any]] = []
        self._doubted = own < SUSPECT_PROBABILITY
        for i in order:
            if own[i] >= SUSPECT_PROBABILITY:
                break
            ci = int(y[i])
            exclude = left_out[ci] < int(MAX_SUSPECT_SHARE * per_class[ci])
            left_out[ci] += int(exclude)
            others = np.argsort(-oof[i])
            guess = self.classes[int(others[0])]
            suspects.append({
                "row": int(i), "uid": rows[i].uid, "group": rows[i].group, "label": rows[i].label,
                "model_says": guess, "model_probability": round(float(oof[i, others[0]]), 3), "own_probability": round(float(own[i]), 3), "excluded": bool(exclude),
            })
        self.suspects = suspects

    # -- classifying ---------------------------------------------------------------------------

    def _photo_distribution(self, feat: CoralFeatures) -> np.ndarray | None:
        if feat.body_emb is None or feat.mode is None:
            return None
        fit = self._fits.get(feat.mode)
        if fit is None:
            return None
        return fit.proba(feat.body_emb.astype(np.float64)[None, :], len(self.classes))[0]

    def _decide(self, fused: np.ndarray) -> tuple[str, float] | None:
        order = np.argsort(fused)[::-1]
        top_p = float(fused[order[0]])
        second_p = float(fused[order[1]]) if len(order) > 1 else 0.0
        if top_p >= self.gate_top and (top_p - second_p) >= GATE_MARGIN:
            return self.classes[int(order[0])], top_p
        return None

    def _fuse(self, per_photo: list[np.ndarray]) -> np.ndarray:
        return identity.fuse_log_probs(
            [identity.to_log_probs(dict(zip(self.classes, p)), self.classes, LOG_PROB_FLOOR) for p in per_photo]
        )

    def classify(self, samples: Sequence[CoralFeatures]) -> identity.Verdict:
        """A visit's photos fused into one answer, gated -- same `Verdict` shape every consumer
        already reads; `per_sample` carries each photo's own best guess (ungated, as the other
        recognizers do)."""
        per_sample: list[tuple[str | None, float | None]] = []
        dists: list[np.ndarray] = []
        for feat in samples:
            p = self._photo_distribution(feat)
            if p is None:
                per_sample.append((None, None))
                continue
            dists.append(p)
            idx = int(np.argmax(p))
            per_sample.append((self.classes[idx], float(p[idx])))
        if not self.classes or not dists:
            return identity.Verdict(label=None, confidence=None, per_sample=per_sample)
        decided = self._decide(self._fuse(dists))
        if decided is None:
            return identity.Verdict(label=None, confidence=None, per_sample=per_sample)
        return identity.Verdict(label=decided[0], confidence=decided[1], per_sample=per_sample)

    def class_distribution(self, samples: Sequence[CoralFeatures]) -> list[tuple[str, float]] | None:
        dists = [p for p in (self._photo_distribution(f) for f in samples) if p is not None]
        if not self.classes or not dists:
            return None
        return list(zip(self.classes, (float(v) for v in self._fuse(dists)), strict=True))

    def loo_accuracy(self) -> dict[str, float | None]:
        """What the cat cards show as a cat's accuracy: the share of its photos the OTHER visits'
        model answers correctly through the per-lighting gate (an abstention counts as wrong, as
        it always has here) -- held out by visit, not leave-one-photo-out, so a visit's own
        near-identical photos cannot vouch for it. `None` under `MIN_LOO_SAMPLES` photos."""
        return dict(self._loo)

    @property
    def usable(self) -> bool:
        return bool(self._fits)


# --- orchestration ------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DinoStatus:
    configured: bool
    available: bool
    error: str | None
    embedded: int
    total: int


class DinoRecognizer:
    """Owns the DINOv3-backed half of `ingest.IdentityEngine`: the embedding cache (the same
    `coral_embeddings` table, keyed by `DINO_MODEL_ID`, body crops only), the current
    `DinoModel`, readiness, and the backfill/rebuild orchestration. Like `CoralRecognizer` it
    never raises past its own boundary: every CoralHub failure, a CoralHub without the DINOv3
    model, or a gallery not embedded yet just means "not available right now" (`error` says why,
    the learning status shows it) and the engine falls back to the Coral recognizer."""

    def __init__(self, hass: HomeAssistant, store: KibbleStore, client: CoralHubClient) -> None:
        self._hass = hass
        self._store = store
        self._client = client
        self.on_progress: Callable[[], Awaitable[None]] | None = None
        self.stats = EmbedStats()
        self.timings: dict[str, int] = {}
        self.error: str | None = None
        self._model: DinoModel | None = None
        self._embedded = 0
        self._total = 0

    @property
    def model(self) -> DinoModel | None:
        return self._model

    @property
    def available(self) -> bool:
        return self._model is not None and self._model.usable

    @property
    def status(self) -> DinoStatus:
        return DinoStatus(True, self.available, self.error, self._embedded, self._total)

    def loo_accuracy(self, cat: str) -> float | None:
        return None if self._model is None else self._model.loo_accuracy().get(cat)

    async def async_rebuild(self) -> bool:
        """`True` and a fresh model once CoralHub answers, the gallery is embedded and enough of
        it has two classes to learn from. Otherwise `False`, with `error` saying why; an earlier
        good model is kept through a transient CoralHub failure but dropped when the gallery
        itself changed shape underneath it (nothing left to learn from)."""
        timings: dict[str, int] = {}
        mark = time.perf_counter()

        def lap(stage: str) -> None:
            nonlocal mark
            now = time.perf_counter()
            timings[stage] = round((now - mark) * 1000)
            mark = now

        try:
            health = await self._client.health()
            lap("health_ms")
            if not health.ok:
                self.error = health.error or "CoralHub did not answer its health check"
                return False
            rows = await self._store.async_training_rows_needing_coral(DINO_MODEL_ID, None, REBUILD_EMBED_LIMIT)
            if rows and not await self._embed_rows("training", rows):
                self.error = f"CoralHub could not embed photos with {DINO_MODEL_ID}: {self._client.last_error}"
                return False
            lap("embed_ms")
            have, total = await self._store.async_training_embedding_counts(DINO_MODEL_ID)
            self._embedded, self._total = have, total
            if total and have < total * READY_SHARE:
                self.error = f"still embedding the training photos ({have} of {total})"
                return False
            training = await self._store.async_all_training_dino_embeddings(DINO_MODEL_ID)
            lap("load_ms")
            self.stats.reused += max(0, len(training) - len(rows))
            if not training:
                self._model = None
                self.error = "no training photo has a DINOv3 embedding yet"
                return False
            model = await self._hass.async_add_executor_job(DinoModel, training)
            lap("build_ms")
            timings.update(model.timings)
            if not model.usable:
                self._model = None
                self.error = "the labelled photos are not enough to learn from yet (need two cats)"
                return False
            self._model = model
            self.error = None
            return True
        except Exception as err:  # noqa: BLE001 -- the recognizer must never break a learning pass
            _LOGGER.warning("Building the DINOv3 recognizer failed: %s", err, exc_info=True)
            self.error = str(err) or type(err).__name__
            return False
        finally:
            self.timings = timings

    async def async_classify_event(self, uid: str) -> identity.Verdict | None:
        """Same contract as `CoralRecognizer.async_classify_event`: bare `None` = cannot answer
        at all right now (use the next recognizer); a `Verdict`, even `label=None`, is its own
        answer. Embeds the event's missing photos first, unless CoralHub is known to be down."""
        try:
            rows: list[dict[str, Any]] = []
            if self._client.last_error is None:
                rows = await self._store.async_samples_needing_coral_for_event(uid, DINO_MODEL_ID, None)
                if rows:
                    await self._embed_rows("sample", rows)
            if not self.available or self._client.last_error is not None:
                return None
            feats = await self._store.async_coral_features_for_event(uid, DINO_MODEL_ID, None)
            if not feats:
                return None
            self.stats.reused += max(0, len(feats) - len(rows))
            model = self._model
            assert model is not None  # guarded by `self.available`
            return await self._hass.async_add_executor_job(model.classify, feats)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("DINOv3 classification of %s failed, using the next recognizer: %s", uid, err)
            return None

    async def _embed_rows(self, row_kind: str, rows: list[dict[str, Any]]) -> bool:
        batch = [(r["uid"], r["body_bytes"]) for r in rows if r.get("body_bytes") is not None]
        if not batch:
            return True
        started = time.perf_counter()
        vectors = await self._client.embed(DINO_MODEL_ID, [data for _, data in batch], batch_max=EMBED_BATCH)
        self.stats.calls += 1
        self.stats.ms += (time.perf_counter() - started) * 1000
        if vectors is None:
            return False
        self.stats.crops += len(batch)
        await self._store.async_set_coral_embeddings(row_kind, [
            (uid, "body", DINO_MODEL_ID, identity.pack(np.asarray(v, dtype=np.float32)))
            for (uid, _), v in zip(batch, vectors, strict=True)
        ])
        return True

    async def async_backfill(self) -> None:
        """Catches the embedding cache up in the background (training rows first, then the
        photos of unreviewed visits), a few crops at a time so the shared CPU is never hogged;
        tells the learning job when new training embeddings landed so the model gets built.
        Retries slowly forever while CoralHub or its DINOv3 model is missing."""
        while True:
            training_rows = await self._store.async_training_rows_needing_coral(DINO_MODEL_ID, None, BACKFILL_BATCH_LIMIT)
            sample_rows = (
                [] if training_rows
                else await self._store.async_samples_needing_coral(DINO_MODEL_ID, None, BACKFILL_BATCH_LIMIT)
            )
            if not training_rows and not sample_rows:
                _LOGGER.debug("DINOv3 embedding backfill caught up")
                return
            ok = await self._embed_rows("training" if training_rows else "sample", training_rows or sample_rows)
            if ok and training_rows and self.on_progress is not None:
                have, total = await self._store.async_training_embedding_counts(DINO_MODEL_ID)
                self._embedded, self._total = have, total
                if not self.available and have >= total * READY_SHARE:
                    await self.on_progress()
            await asyncio.sleep(BACKFILL_PACE_S if ok else BACKFILL_UNREACHABLE_RETRY_S)
