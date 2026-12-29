"""Turns one poll/push cycle's `events`/`feeds` into the HA store's durable record: fetches
missing evidence, extracts features, classifies tracks, and acknowledges the feeder only after
each asset is durably written -- docs/36-ai-pipeline.md's ingest contract.

Runs off the event loop's critical path: `coordinator.py` schedules `Ingestor.async_ingest` as
a background task, never more than one in flight at a time for the same entry (mirrors the
single-in-flight-task guard the old evidence archiver used) -- see `KibbleCoordinator.
_schedule_ingest`.

Idempotent by construction, not by a separate dirty-check: an event's non-identity columns are
always safely re-upserted, a sample is only ever fetched/archived/inserted once (`store.py`'s
`existing_sample_uids` gate), and an already-durable `before`/`after` bracket photo is never
re-fetched -- so re-processing the same poll twice, or a crash mid-pass, is always safe to just
retry from the top. `scene` is the one deliberate exception: `librefeedd` keeps rewriting it
under a new filename as a better sample supersedes the last one, so a changed filename is
refetched, the superseded copy is cleaned up and that event's vision-judge evidence is
invalidated (`docs/40-vision-judge.md`, Contract 4) -- still idempotent, since an unchanged
filename is still never re-fetched.

After a closed `eat`/`visit` event's evidence lands, `vision_judge.schedule_judge` (when
configured) gets the chance to send it for a second opinion -- see `judge.py`'s own module
docstring for that background arc.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from . import autolearn, coral_identity, crop_geometry, dino_identity, identity, sessions
from .api import DetectionEvent, FeedRecord, KibbleClient, KibbleError, OtherSubjectSample, Sample
from .const import (
    CONF_HOST,
    CONF_STREAM_ENTITY,
    CONF_STREAM_URL,
    DEFAULT_RTSP_PATH,
    DEFAULT_RTSP_PORT,
)
from .store import VENDOR_SCHEDULER_FEED_PREFIX, KibbleStore, _utc_date

if TYPE_CHECKING:
    from .splash import SplashNotifier
    from homeassistant.core import HomeAssistant

    from .coordinator import KibbleCoordinator
    from .eating_clips import ClipLinker as EatingClipLinker, LocalClipRecorder
    from .judge import VisionJudge

_LOGGER = logging.getLogger(__name__)

# `IdentityEngine.async_reclassify_unreviewed` skips an event that fails, but gives up when this
# many fail one after another: that is the store or the models being broken, not one bad row.
RECLASSIFY_MAX_CONSECUTIVE_FAILURES = 3


def event_uid(entry_id: str, event: DetectionEvent) -> str:
    return f"{entry_id}-e{event.event_id}-{event.ts}"


def feed_uid(entry_id: str, feed: FeedRecord) -> str:
    return f"{entry_id}-f{feed.id}-{feed.ts}"


def sample_uid(evt_uid: str, sample: Sample) -> str:
    return f"{evt_uid}-s{sample.k}"


class IdentityEngine:
    """Owns the current classifier -- the histogram `identity.Model`, always built (the
    fallback every install has from day one), and, when CoralHub is configured
    (`const.CONF_CORALHUB_URL`), a `coral_identity.CoralRecognizer` layered in front of it.
    `async_classify_event` prefers Coral whenever it can actually answer (configured, has a
    model, and CoralHub is not currently known to be down) and falls back to the histogram
    model automatically otherwise -- see `CoralRecognizer.async_classify_event`'s own docstring
    for the exact `None`-vs-`Verdict` contract that decision rests on.

    `async_classify_one` (the upload pipeline's own "does this look like a cat at all" gate,
    `views.py`) stays on the histogram model unconditionally, by design: it only ever checks
    `verdict.label == identity.NOT_A_CAT`, and the 2026-09-25 benchmark found essentially no
    body-crop not-a-cat training data for EITHER recognizer (one photo in the whole corpus) --
    switching this one gate's backend would not change its practical behaviour, so it is left
    alone rather than adding a second Coral entry point for no measurable benefit.

    Both the histogram model and its leave-one-out accuracy are read far more often (every
    `kibble/cats` call) than training actually changes, so both are cached alongside the model
    rather than recomputed per read; the Coral side follows the same pattern
    (`CoralRecognizer.available`/`loo_accuracy`)."""

    def __init__(
        self,
        hass: HomeAssistant,
        store: KibbleStore,
        coral: coral_identity.CoralRecognizer | None = None,
        dino: dino_identity.DinoRecognizer | None = None,
    ) -> None:
        self._hass = hass
        self._store = store
        self._coral = coral
        self._dino = dino
        # How often the two recognizers agreed on the visits still waiting for a human
        # (`store.recognizer_agreement_summary`), refreshed whenever a visit is classified.
        self.agreement: dict[str, int] = {}
        self._model: identity.Model | None = None
        self._loo: dict[str, float | None] = {}
        # One build at a time: the learning job, start-up and the Coral backfill can all ask for
        # one, and two interleaved builds would each read the gallery at a different moment.
        self._build_lock = asyncio.Lock()
        # The training generation (`store.py`'s `learning.gen`) the models were last fully
        # rebuilt from. `learning.py` skips the rebuild of a pass whose generation matches.
        self.built_gen: int | None = None
        # Milliseconds the last full rebuild spent in each stage, for `learning.py`'s log line.
        self.timings: dict[str, int] = {}
        self.rebuild_errors: dict[str, str] = {}

    @property
    def backend(self) -> str:
        """Which recognizer is CURRENTLY preferred -- `"coral"` once a Coral model exists
        (`CoralRecognizer.available`), `"histogram"` otherwise (including "Coral is not
        configured at all"). This is an INTENT-level signal, not a live one: like `coordinator.
        feeder_reachable` vs. `last_update_success` (see that module's own docstring), a
        transient CoralHub outage between rebuilds can leave this reporting `"coral"` while one
        specific `async_classify_event` call actually falls back for that one event -- the two
        are allowed to disagree the same way, for the same reason (a momentary blip should not
        flap a device-wide status back and forth)."""
        if self._dino is not None and self._dino.available:
            return "dino"
        return "coral" if (self._coral is not None and self._coral.available) else "histogram"

    @property
    def dino_status(self) -> dino_identity.DinoStatus | None:
        """`None` when CoralHub (and so DINOv3) is not configured for this entry."""
        return None if self._dino is None else self._dino.status

    def recognizer_summary(self, *, detail: bool = False) -> dict[str, Any]:
        """What the learning status shows about the recognizers: which one answers, why DINOv3
        is not answering when it is not, its held-out numbers from the last relearn, the visits
        it asks to double-check, and how often it and the Coral recognizer agree."""
        out: dict[str, Any] = {"primary": self.backend}
        if self._dino is not None:
            status = self._dino.status
            out["dino"] = {
                "available": status.available,
                # DINO's own error is shown even while a stale model still answers
                "reason_unavailable": status.error,
                "photos_embedded": status.embedded,
                "photos_total": status.total,
            }
            model = self._dino.model
            if model is not None and status.available:
                out["dino"].update({
                    "gate": round(model.gate_top, 3),
                    "gate_reached_precision_target": model.gate_reached,
                    "suspect_photos": len(model.suspects),
                    "left_out_of_fit": model.excluded,
                })
                if detail:
                    out["dino"]["holdout"] = model.holdout
        out["agreement"] = dict(self.agreement)
        return out

    @property
    def dino_suspects(self) -> list[dict[str, Any]]:
        """The training photos the DINOv3 model doubts most (worst first); empty until built."""
        model = None if self._dino is None else self._dino.model
        return [] if model is None else list(model.suspects)

    @property
    def coral_status(self) -> coral_identity.CoralStatus | None:
        """`None` when Coral is not configured for this entry at all; otherwise
        `CoralRecognizer.status` -- read by `diagnostics.py`."""
        return None if self._coral is None else self._coral.status

    @property
    def embed_stats(self) -> coral_identity.EmbedStats | None:
        """CoralHub request totals so far; `None` when Coral is not configured."""
        return None if self._coral is None else self._coral.stats

    async def async_rebuild(self, gen: int | None = None) -> str | None:
        """Every recognizer, histogram first, then (if configured) CoralHub's and DINOv3's --
        what a pass of the learning job runs. The stages are isolated from each other: one that
        fails is recorded in `rebuild_errors` (stage -> plain text; shown by
        `recognizer_summary`) and the others still build. The pass counts as built when the
        PRIMARY recognizer did: CoralHub's when configured (its failure is returned, so the
        learning job retries), else the histogram. `gen` is the training generation, remembered
        as `built_gen` then. Returns that primary error, or `None`.
        Start-up calls the halves separately instead (`__init__.py`'s
        `_async_finish_setup`), because they cost very different things."""
        async with self._build_lock:
            errors: dict[str, str] = {}
            started = time.perf_counter()
            try:
                await self._build_histogram()
            except Exception as err:  # noqa: BLE001 -- the legacy fallback must not stop the rest
                _LOGGER.warning("Building the histogram recognizer failed: %s", err, exc_info=True)
                errors["histogram"] = str(err) or type(err).__name__
            timings = {"histogram_ms": round((time.perf_counter() - started) * 1000)}
            try:
                coral_error = await self._build_coral()
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Building the CoralHub recognizer failed: %s", err, exc_info=True)
                coral_error = str(err) or type(err).__name__
            if coral_error is not None:
                errors["coral"] = coral_error
            if self._coral is not None:
                timings.update({f"coral_{stage}": ms for stage, ms in self._coral.timings.items()})
            try:
                await self._build_dino()
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Building the DINOv3 recognizer failed: %s", err, exc_info=True)
                errors["dino"] = str(err) or type(err).__name__
            if self._dino is not None:
                if self._dino.error is not None:
                    errors.setdefault("dino", self._dino.error)
                timings.update({f"dino_{stage}": ms for stage, ms in self._dino.timings.items()})
            self.timings = timings
            self.rebuild_errors = errors
            primary = "coral" if self._coral is not None else "histogram"
            error = errors.get(primary)
            if error is None:
                self.built_gen = gen
            return error

    async def async_rebuild_histogram(self) -> None:
        """The local recognizer only: reads the training set and builds `identity.Model` in the
        executor, no network. Its leave-one-out accuracy -- one fresh model per training row,
        so it grows with the SQUARE of the training set (0.3 s at 160 samples, 3 s at 500,
        close to a minute at 1000) -- is only worked out when CoralHub is not configured: it is
        read only when this recognizer is the one answering, and with Coral configured the
        histogram model is merely the fallback while CoralHub is down."""
        async with self._build_lock:
            await self._build_histogram()

    async def async_rebuild_coral(self) -> str | None:
        """CoralHub's recognizer only (`CoralRecognizer.async_rebuild`), `None` and nothing done
        when Coral is not configured; otherwise why CoralHub could not be reached, or `None`. A
        network round trip: a health check of up to two 10 s attempts, then a bounded batch of
        embedding requests, then its own leave-one-out build -- so it can take tens of seconds
        when CoralHub is slow or off, and must never sit on the setup path."""
        async with self._build_lock:
            return await self._build_coral()

    async def async_rebuild_dino(self) -> None:
        """DINOv3's recognizer only, for start-up (`__init__.py`): never raises, and a failure just
        leaves the Coral recognizer answering (`recognizer_summary` says why)."""
        async with self._build_lock:
            await self._build_dino()

    async def async_dino_startup(self) -> None:
        """Start-up half of DINOv3: a first build attempt, then the unbounded embedding backfill
        (which asks for a relearn once the gallery is embedded). Never raises."""
        if self._dino is None:
            return
        try:
            await self.async_rebuild_dino()
            await self._dino.async_backfill()
        except Exception:  # noqa: BLE001 -- the Coral recognizer keeps answering
            _LOGGER.exception("The DINOv3 start-up work failed; the Coral recognizer stays in charge")

    async def _build_dino(self) -> None:
        if self._dino is None:
            return
        was_primary = self.backend == "dino"
        await self._dino.async_rebuild()
        if was_primary != (self.backend == "dino"):
            _LOGGER.info(
                "Kibble's primary recognizer is now %s%s",
                self.backend,
                "" if self.backend == "dino" else f" ({self._dino.error})",
            )

    async def _build_histogram(self) -> None:
        training = await self._store.async_all_training_features()
        with_loo = self._coral is None

        def _build() -> tuple[identity.Model, dict[str, float | None]]:
            model = identity.Model(training)
            return model, (model.loo_accuracy() if with_loo else {})

        self._model, self._loo = await self._hass.async_add_executor_job(_build)

    async def _build_coral(self) -> str | None:
        if self._coral is None:
            return None
        await self._coral.async_rebuild()
        return self._coral.rebuild_error

    def loo_accuracy(self, cat: str) -> float | None:
        """`None` both when neither model has ever been built and when `cat` has fewer than
        five training samples -- see `identity.Model.loo_accuracy`'s own "not enough data yet"
        note, shared verbatim by `coral_identity.CoralModel.loo_accuracy`. Reads whichever
        backend `self.backend` currently prefers, so the UI's own per-cat accuracy figure
        always reflects the recognizer actually answering classification calls. While CoralHub
        is configured but not answering, the histogram model is only a fallback and its accuracy
        is not worked out (see `async_rebuild_histogram`), so this is `None` for that stretch."""
        if self.backend == "dino":
            assert self._dino is not None
            return self._dino.loo_accuracy(cat)
        if self.backend == "coral":
            assert self._coral is not None
            return self._coral.loo_accuracy(cat)
        return self._loo.get(cat)

    async def _classify(self, samples: list[identity.Features]) -> identity.Verdict | None:
        model = self._model
        if model is None:
            return None
        return await self._hass.async_add_executor_job(model.classify, samples)

    async def async_classify_event(self, uid: str) -> bool:
        """Classifies one event's current samples and persists the verdict. Tries Coral first
        (when configured) via `CoralRecognizer.async_classify_event`: a bare `None` there means
        Coral could not answer this event AT ALL right now (not configured, no model yet, or
        CoralHub is known to be down), so the histogram model answers instead; a real
        `identity.Verdict` (even an inconclusive `label=None` one) is Coral's own answer and is
        used as-is, never re-checked against the histogram model. A safe no-op when NEITHER
        model can produce a verdict (no samples yet), or when the event is already reviewed
        (`store.py`'s own `WHERE reviewed=0` guard) -- a human's word always wins and this never
        overwrites it. `True` when the stored verdict actually changed."""
        verdict: identity.Verdict | None = None
        if self._dino is not None:
            verdict = await self._dino.async_classify_event(uid)
            if verdict is not None and self._coral is not None:
                await self._record_agreement(uid, verdict)
        if verdict is None and self._coral is not None:
            verdict = await self._coral.async_classify_event(uid)
        if verdict is None:
            features = await self._store.async_features_for_event(uid)
            if not features:
                return False
            verdict = await self._classify(features)
            if verdict is None:
                return False
        sample_uids = await self._store.async_sample_uids_ordered(uid)
        if verdict.label is None:
            cat, status = None, "unknown"
        elif verdict.label == identity.NOT_A_CAT:
            cat, status = None, identity.NOT_A_CAT
        else:
            cat, status = verdict.label, "auto"
        return bool(
            await self._store.async_set_event_classification(
                uid,
                cat=cat,
                identity_status=status,
                confidence=verdict.confidence,
                per_sample_uids=sample_uids,
                per_sample=verdict.per_sample,
            )
        )

    async def _record_agreement(self, uid: str, dino: identity.Verdict) -> None:
        """Runs the Coral recognizer on the same visit (it is cheap and its embeddings are
        cached) and stores how often the two named the same cat, photo by photo. Pure
        bookkeeping: never changes the answer, and a failure here is only logged."""
        try:
            assert self._coral is not None
            coral = await self._coral.async_classify_event(uid)
            if coral is None:
                return
            agree = disagree = one_sided = 0
            for (d_label, _dc), (c_label, _cc) in zip(dino.per_sample, coral.per_sample):
                if d_label is not None and c_label is not None:
                    if d_label == c_label:
                        agree += 1
                    else:
                        disagree += 1
                elif d_label is not None or c_label is not None:
                    one_sided += 1
            await self._store.async_record_recognizer_agreement(
                uid, dino.label, coral.label, agree, disagree, one_sided
            )
            self.agreement = await self._store.async_recognizer_agreement_summary()
        except Exception:  # noqa: BLE001 -- bookkeeping must never break classification
            _LOGGER.debug("Recording recognizer agreement for %s failed", uid, exc_info=True)

    async def async_replan_session(self, uid: str) -> bool:
        """Reconcile every part after classification, ingestion, or a human write."""
        scores = await self.async_subject_scores(uid) if sessions.SESSION_SPLIT_ENABLED else {}
        return await self._store.async_replan_session(uid, scores)

    async def async_subject_scores(self, uid: str) -> dict[int, sessions.IdentityScores]:
        """Build one current engine score per subject id in this session family."""
        if not sessions.SESSION_SPLIT_ENABLED:
            return {}
        if self.backend == "dino":
            assert self._dino is not None
            dino_model = self._dino.model
            assert dino_model is not None
            model = dino_model
            by_sid = await self._store.async_coral_features_by_sid_for_family(
                uid, dino_identity.DINO_MODEL_ID, None
            )
            top_threshold, margin = dino_model.gate_top, dino_identity.GATE_MARGIN
        elif self.backend == "coral":
            assert self._coral is not None
            model = self._coral.model
            assert model is not None
            by_sid = await self._store.async_coral_features_by_sid_for_family(
                uid, coral_identity.CORAL_BODY_MODEL_ID, coral_identity.CORAL_FACE_MODEL_ID
            )
            top_threshold, margin = coral_identity.DECISION_TOP_THRESHOLD, coral_identity.DECISION_MARGIN
        else:
            model = self._model
            if model is None:
                return {}
            by_sid = await self._store.async_features_by_sid_for_family(uid)
            top_threshold, margin = identity.DECISION_TOP_THRESHOLD, identity.DECISION_MARGIN

        def _score_all() -> dict[int, sessions.IdentityScores]:
            out: dict[int, sessions.IdentityScores] = {}
            for sid, features in by_sid.items():
                distribution = model.class_distribution(features)
                if distribution is not None:
                    out[sid] = sessions.IdentityScores(
                        probabilities=tuple(distribution), top_threshold=top_threshold, margin=margin
                    )
            return out

        return await self._hass.async_add_executor_job(_score_all)

    async def async_classify_one(self, features: identity.Features) -> identity.Verdict | None:
        """Classifies a single detached sample, not from a stored event -- the upload
        pipeline's "does this look like a cat at all" gate (`views.py`'s training upload view).
        Same model, same executor rule as `async_classify_event`, just with no `samples`/
        `events` row on either side to read from or write back to."""
        return await self._classify([features])

    async def async_maybe_auto_learn(self, uid: str) -> bool:
        """Auto-learn's entry point: called for every event during ingest, idempotent by
        construction (this module's own docstring) so a repeat call for an already-processed
        event is always safe -- a few cheap reads that find nothing left to do. `True` only
        when it actually added at least one training sample (the store itself tells the learning
        job, `learning.py`, so the models are rebuilt a little later). See `autolearn.py`'s module
        docstring for the full five-gate design (confidence+consistency, never contradicted by
        a human, diversity, rolling-accuracy pause/resume, never a judge verdict either)."""
        ctx = await self._store.async_event_training_context(uid)
        if ctx is None or ctx["open"] or ctx["reviewed"] or ctx["identity_status"] != "auto" or not ctx["cat"]:
            return False
        cat = ctx["cat"]
        if autolearn.is_judge_sourced(cat, ctx["judge_cat"], ctx["judge_at"]):
            return False
        if await self._store.async_auto_learn_paused(cat):
            return False
        samples = await self._store.async_sample_guesses(uid)
        untouched = [s for s in samples if s["review"] is None]  # a per-sample override is left alone
        label = autolearn.session_label([(s["guess"], s["guess_confidence"]) for s in untouched])
        if label != cat:
            return False
        qualifying = [
            s for s in untouched
            if s["guess"] == cat and (s["guess_confidence"] or 0.0) >= autolearn.AUTO_LEARN_MIN_CONFIDENCE
        ]
        # docs/40-vision-judge.md's crop-geometry note: a legacy sample whose stored body/face
        # crop is untrustworthy shows mostly unrelated content, not this cat -- it must never
        # become new training data, even though its (likely wrong) guess already counted toward
        # `session_label`'s consistency check above.
        qualifying = [s for s in qualifying if crop_geometry.is_legacy_crop_trustworthy(s["box"], s["t"])]
        if not qualifying:
            return False
        mode = qualifying[0]["mode"]
        existing = await self._store.async_training_feats_for_cat(cat, mode)
        keep_idx = await self._hass.async_add_executor_job(
            autolearn.select_diverse, [s["feat"] for s in qualifying], existing
        )
        added = False
        for i in keep_idx:
            sample = qualifying[i]
            ok = await self._store.async_add_auto_training(
                cat=cat, sample_uid=sample["uid"], confidence=sample["guess_confidence"]
            )
            added = added or ok
        return added

    async def async_reclassify_unreviewed(
        self, retention_cutoff: int, progress: Callable[[int, int], None] | None = None
    ) -> dict[str, int]:
        """Re-runs classification for every unreviewed event inside retention -- the last step
        of a pass of the learning job (`learning.py`), so a name that only became learnable with
        the new data shows up without waiting for that cat's next visit. One event at a time,
        yielding to the event loop in between, and `progress(done, total)` after each so the
        pass can show how far along it is.

        One event that fails is logged and skipped -- it must not cost every other event its
        recheck -- but `RECLASSIFY_MAX_CONSECUTIVE_FAILURES` in a row mean something underneath
        is broken (the store is closing, say), and the last error is raised so the pass is
        retried later instead of grinding through every remaining event.

        Returns how many events were rechecked, how many of those changed (a new name or a new
        session plan), and how many failed."""
        uids = await self._store.async_events_for_reclassify(retention_cutoff)
        total = len(uids)
        if progress is not None:
            progress(0, total)
        changed = failed = streak = 0
        for done, uid in enumerate(uids, start=1):
            try:
                moved = await self.async_classify_event(uid)
                moved = await self.async_replan_session(uid) or moved
            except Exception:  # noqa: BLE001 -- see the docstring: one bad event is skipped
                failed += 1
                streak += 1
                _LOGGER.warning("Could not recheck event %s", uid, exc_info=True)
                if streak >= RECLASSIFY_MAX_CONSECUTIVE_FAILURES:
                    raise
            else:
                streak = 0
                changed += moved
            if progress is not None:
                progress(done, total)
            await asyncio.sleep(0)
        return {"rechecked": total - failed, "renamed": changed, "failed": failed}


class Ingestor:
    """Consumes one poll/push cycle's `events`/`feeds` for one config entry."""

    _local_recorder: LocalClipRecorder | None = None
    #: One phone notice per splash session (`splash.py`); wired by `__init__.py`, `None` in tests.
    splash_notifier: SplashNotifier | None = None
    #: Every event of the feeder's list exactly as it was last taken in; replaced, never mutated.
    _taken: Mapping[int, DetectionEvent] = {}

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        client: KibbleClient,
        store: KibbleStore,
        engine: IdentityEngine,
        clip_linker: EatingClipLinker | None = None,
        vision_judge: VisionJudge | None = None,
        local_recorder: LocalClipRecorder | None = None,
    ) -> None:
        self._hass = hass
        self._entry_id = entry_id
        self._client = client
        self._store = store
        self._engine = engine
        # `None` in every test that has no reason to exercise eating-clip linking (see
        # `tests/test_ingest.py`'s bare `Ingestor.__new__` fixtures) and in any install that
        # never wires one up; real setup (`__init__.py`) always passes a real instance, whose
        # own `enabled` gates every call here on whether a Scrypted clips server is configured
        # at all (`docs/39-eating-clips.md`).
        self._clip_linker = clip_linker
        # Fallback local RTSP clip recorder used only when Scrypted `clip_linker` is disabled.
        self._local_recorder = local_recorder
        # Same `None`-in-tests, `enabled`-gated shape as `_clip_linker` above, but public:
        # unlike the clip linker, `diagnostics.py` reads this instance directly through
        # `coordinator.ingestor.vision_judge` (docs/40-vision-judge.md).
        self.vision_judge = vision_judge
        # Wired by `__init__.py` right after both objects exist: `KibbleCoordinator.__init__`
        # itself takes this `Ingestor`, so the reverse reference cannot be a constructor
        # parameter here without a chicken-and-egg problem. Always set before any ingest can
        # actually run -- the first one is scheduled from the coordinator's own first refresh,
        # strictly after `__init__.py` makes this assignment.
        self.coordinator: KibbleCoordinator | None = None

    def _use_local_recorder(self) -> bool:
        return self._local_recorder is not None and (
            self._clip_linker is None or not self._clip_linker.enabled
        )

    async def _resolve_rtsp_url(self) -> str | None:
        entry = getattr(self.coordinator, "entry", None) if self.coordinator is not None else None
        if entry is None:
            return None
        delegate = (entry.options.get(CONF_STREAM_ENTITY) or "").strip()
        if delegate and self._hass is not None:
            try:
                from homeassistant.components.camera import async_get_stream_source

                source = await async_get_stream_source(self._hass, delegate)
                if source:
                    return source
            except Exception:  # noqa: BLE001
                pass
        configured = (entry.options.get(CONF_STREAM_URL) or "").strip()
        if configured:
            return configured
        host = entry.data.get(CONF_HOST)
        if host:
            return f"rtsp://{host}:{DEFAULT_RTSP_PORT}{DEFAULT_RTSP_PATH}"
        return None

    async def _ingest_events(
        self, events: Sequence[DetectionEvent], superseded: Callable[[], bool]
    ) -> None:
        """Takes in `events` until a newer list is waiting (`superseded`), always at least one of
        them so a busy feeder cannot keep a pass from getting anywhere."""
        for done, event in enumerate(events):
            if done and superseded():
                return
            try:
                await self._ingest_event(event)
            except Exception:  # noqa: BLE001 -- one bad row must never abort the whole batch
                _LOGGER.exception("Failed to ingest event %s", event.event_id)
            else:
                self._taken = {**self._taken, event.event_id: event}

    async def async_ingest(
        self,
        events: Sequence[DetectionEvent],
        feeds: Sequence[FeedRecord],
        *,
        superseded: Callable[[], bool] = lambda: False,
        publish: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """One pass over the feeder's whole current list. What changed since it was last taken in
        goes first and is shown at once (`publish`); only then is the rest looked at again, for
        photos that failed to arrive. That second part takes about a second per event, so in the
        old order "Pancake is here" appeared some 50 s after she had left (2026-12-28).
        `superseded` says that a newer list is waiting: the pass then ends early."""
        assert self.coordinator is not None  # wired by `__init__.py` before any ingest can run
        # Only LibreFeed numbers its tracks (ids start at 1) and keeps their pictures: a row with no
        # `event_id` comes from the vendor stack's own `/events` (`DetectionEvent.from_json` reads
        # the missing id as 0). Ingesting it made a pictureless "Who is this cat?" row, under the
        # same `<entry>-e0-<ts>` shape, for every visit during the 2026-12-15 fallback.
        events = [event for event in events if event.event_id > 0]
        listed = {event.event_id for event in events}
        self._taken = {k: event for k, event in self._taken.items() if k in listed}
        changed = [event for event in events if self._taken.get(event.event_id) != event]
        unchanged = [event for event in events if self._taken.get(event.event_id) == event]
        await self._ingest_events(changed, superseded)
        # `events` is the feeder's whole current list, so a row still open in the store that it
        # does not list as open has lost its track for good -- see `close_orphaned_open`.
        live_open_uids = {event_uid(self._entry_id, event) for event in events if event.open}
        try:
            closed = await self._store.async_close_orphaned_open(live_open_uids)
            if closed:
                _LOGGER.warning("Closed %d visit(s) the feeder no longer reports as open", closed)
        except Exception:  # noqa: BLE001 -- must never abort the ingest pass
            _LOGGER.exception("Failed to close orphaned open events")
        if self._use_local_recorder() and self._local_recorder is not None:
            active_uid = self._local_recorder.active_uid
            if active_uid is not None and active_uid not in live_open_uids:
                await self._local_recorder.finish_recording(active_uid, keep=False)
        if changed and publish is not None:
            await publish()
        # The device keeps feeds longer than retention; the purge deletes them hourly, so
        # anything older than the cutoff would be re-inserted as "new" every time.
        feed_cutoff = self.coordinator.retention_cutoff() if feeds and self.coordinator is not None else 0
        for feed in feeds:
            if feed.ts < feed_cutoff:
                continue
            try:
                await self._ingest_feed(feed)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Failed to ingest feed %s", feed.id)
        if not superseded():
            await self._ingest_events(unchanged, superseded)
        # Auto-learn may have added training photos while ingesting: the store itself tells the
        # learning job (`learning.py`), which rebuilds the models and rechecks unreviewed events
        # once things have been quiet for a while, off this ingest path.

    # --- events ------------------------------------------------------------------------------

    async def _ingest_event(self, event: DetectionEvent) -> None:
        uid = event_uid(self._entry_id, event)
        date = _utc_date(event.ts)

        # Check the DB *before* touching the network: once a field is durably recorded it has
        # already been fetched and acknowledged (or, on the rare crash between the two, the
        # ack was still already attempted), so re-processing it here would either waste a
        # round trip or, worse, the device may have already nulled it out on its own next
        # response -- never regress an already-durable reference back to null either way.
        existing = await self._store.async_event_asset_fields(uid) or {}
        scene = existing.get("scene")
        # Contract 4 (docs/40-vision-judge.md): `librefeedd` rewrites `scene` under a NEW
        # filename whenever a better sample supersedes it, unlike `before`/`after` (one-shot
        # brackets, never revisited below). A changed filename is a replacement, not a first
        # fetch -- refetch it, and remember the superseded asset id so it can be cleaned up and
        # this event's judge evidence invalidated once the new value is durably written.
        superseded_scene: str | None = None
        if event.scene and (scene is None or scene.rsplit("/", 1)[-1] != event.scene):
            new_scene, _data = await self._fetch_event_asset(event.scene, date)
            if new_scene is not None:
                superseded_scene = scene
                scene = new_scene
        before = existing.get("before")
        if before is None and event.image_before:
            before, _data = await self._fetch_event_asset(event.image_before, date)
        after = existing.get("after")
        if after is None and event.image_after:
            after, _data = await self._fetch_event_asset(event.image_after, date)

        bowl_s: float | None = None
        if event.subjects:
            total_bowl_s = sum(subject.bowl_s for subject in event.subjects)
            if total_bowl_s > 0:
                bowl_s = round(total_bowl_s, 2)

        # The device reports a visit in which a cat played in the fountain's tray water as class
        # "play". It is stored as a visit (never an eat, so no drink is counted) flagged `played`.
        played = event.kind == "play"
        await self._store.async_upsert_event(
            uid=uid,
            device_event_id=event.event_id,
            kind="visit" if played else event.kind,
            played=played,
            start=event.ts,
            end=event.end,
            open_=event.open,
            eat_start=None if played else event.eat_start,
            scene=scene,
            scene_k=event.scene_k,
            subjects=[subject.as_json() for subject in event.subjects] if event.subjects is not None else None,
            bowl_s=bowl_s,
            before=before,
            after=after,
        )
        if self._clip_linker is not None and self._clip_linker.enabled:
            if event.kind in ("eat", "drink") and not event.open and event.end is not None:
                # A closing "eat"/"drink" -- start (or leave running) the background clip-lookup
                # arc for this session (`docs/39-eating-clips.md`). `schedule_link` is its own
                # dedup: a device that keeps re-reporting the same closed, still-unlinked event on
                # later polls never restarts the retry schedule from the top.
                self._clip_linker.schedule_link(uid, event.ts, event.end)
        elif self._use_local_recorder() and self._local_recorder is not None:
            if event.open:
                if not self._local_recorder.is_recording(uid):
                    rtsp_url = await self._resolve_rtsp_url()
                    if rtsp_url:
                        await self._local_recorder.start_recording(uid, rtsp_url)
            elif self._local_recorder.is_recording(uid):
                keep = event.kind in ("eat", "drink")
                recorded = await self._local_recorder.finish_recording(uid, keep=keep)
                if recorded is not None:
                    clip_id, start_ms, end_ms = recorded
                    await self._store.async_set_event_clip(
                        uid, clip_id=clip_id, clip_start_ms=start_ms, clip_end_ms=end_ms
                    )

        existing_samples = await self._store.async_existing_sample_uids(uid)
        new_samples = False
        # A sample whose own frame the feeder names but that has none stored yet: stored before
        # the feeder kept one per sample, or its first fetch failed. Retried on every pass.
        wanted_scenes: dict[str, str] = {}
        for sample in event.samples:
            frame_boxes = []
            if sample.box is not None:
                frame_boxes.append([sample.sid, *sample.box])
            frame_boxes.extend(
                [other.sid, *other.box] for other in sample.others if other.box is not None
            )
            s_uid = sample_uid(uid, sample)
            if s_uid not in existing_samples:
                await self._ingest_sample(uid, s_uid, date, sample, frame_boxes)
                existing_samples.add(s_uid)
                new_samples = True
            elif sample.scene:
                wanted_scenes[s_uid] = sample.scene
            for other in sample.others:
                if other.sid is None:
                    continue
                other_uid = f"{uid}-s{sample.k}-o{other.sid}"
                if other_uid in existing_samples:
                    if other.scene:
                        wanted_scenes[other_uid] = other.scene
                    continue
                added = await self._ingest_other_sample(uid, other_uid, date, sample, other, frame_boxes)
                if added:
                    existing_samples.add(other_uid)
                    new_samples = True
        if wanted_scenes:
            await self._fill_missing_sample_scenes(uid, date, wanted_scenes)
        # Only now that every sample has had its chance to claim it: a superseded visit scene is
        # often a sample's own frame, and `invalidate_scene_asset` keeps what a sample references.
        if superseded_scene is not None:
            await self._store.async_invalidate_scene_asset(uid, superseded_scene)

        if new_samples:
            await self._engine.async_classify_event(uid)
        await self._engine.async_replan_session(uid)
        if played and self.splash_notifier is not None:
            self.splash_notifier.observe(uid, event.end or event.ts)
        if self.vision_judge is not None and not event.open and event.kind in ("eat", "visit"):
            # Debounced (docs/40-vision-judge.md): scheduling again on every poll of the same
            # closed event is a cheap restart, so a late-arriving `after` frame or a scene
            # replacement that just landed above is included in whichever run actually fires.
            self.vision_judge.schedule_judge(uid)
        if self.coordinator is not None and not self.coordinator.auto_learn_enabled:
            return
        await self._engine.async_maybe_auto_learn(uid)

    async def _ingest_sample(
        self,
        event_uid_: str,
        s_uid: str,
        date: str,
        sample: Sample,
        frame_boxes: Sequence[Sequence[int | float | None]],
    ) -> None:
        scene_id, _scene_bytes = await self._fetch_event_asset(sample.scene, date, keep_bytes=False)
        body_id, body_bytes = await self._fetch_event_asset(sample.body, date)
        face_name = sample.face.jpeg if sample.face else None
        emb_name = sample.face.emb if sample.face else None
        face_id, face_bytes = await self._fetch_event_asset(face_name, date)
        _emb_id, emb_bytes = await self._fetch_event_asset(emb_name, date)
        features = await self._hass.async_add_executor_job(
            identity.features_from, body_bytes, face_bytes, emb_bytes
        )
        await self._store.async_insert_sample(
            uid=s_uid, event_uid=event_uid_, t=sample.t, body=body_id, face=face_id,
            features=features, box=sample.box, score=sample.score, sid=sample.sid,
            frame_k=sample.k, is_primary=True, bowl=sample.bowl, frame_boxes=frame_boxes,
            scene=scene_id,
        )

    async def _ingest_other_sample(
        self,
        event_uid_: str,
        s_uid: str,
        date: str,
        sample: Sample,
        other: OtherSubjectSample,
        frame_boxes: Sequence[Sequence[int | float | None]],
    ) -> bool:
        scene_id, _scene_bytes = await self._fetch_event_asset(other.scene, date, keep_bytes=False)
        body_id, body_bytes = await self._fetch_event_asset(other.body, date)
        face_name = other.face.jpeg if other.face else None
        emb_name = other.face.emb if other.face else None
        face_id, face_bytes = await self._fetch_event_asset(face_name, date)
        _emb_id, emb_bytes = await self._fetch_event_asset(emb_name, date)
        if body_bytes is None and face_bytes is None and emb_bytes is None:
            return False
        features = await self._hass.async_add_executor_job(
            identity.features_from, body_bytes, face_bytes, emb_bytes
        )
        await self._store.async_insert_sample(
            uid=s_uid, event_uid=event_uid_, t=sample.t, body=body_id, face=face_id,
            features=features, box=other.box, score=other.score, sid=other.sid,
            frame_k=sample.k, is_primary=False, bowl=other.bowl, frame_boxes=frame_boxes,
            scene=scene_id,
        )
        return True

    async def _fill_missing_sample_scenes(self, event_uid_: str, date: str, wanted: dict[str, str]) -> None:
        """Store the own frame of every sample in `wanted` (uid -> frame name) that has none yet."""
        missing = await self._store.async_samples_missing_scene(event_uid_)
        for s_uid, name in wanted.items():
            if s_uid in missing:
                scene_id, _data = await self._fetch_event_asset(name, date, keep_bytes=False)
                if scene_id is not None:
                    await self._store.async_set_sample_scene(s_uid, scene_id)

    async def _fetch_event_asset(
        self, name: str | None, date: str, *, keep_bytes: bool = True
    ) -> tuple[str | None, bytes | None]:
        """One evidence asset from the feeder's `/events/<name>` spool: fetched (or, if already
        durable locally, read back) and acknowledged. Returns `(None, None)` for a null name or
        a failed fetch -- never raises, so one missing/evicted asset never aborts the sample or
        event it belongs to. `keep_bytes=False` skips reading an already-local file back when the
        caller only needs the asset id (a scene frame)."""
        if not name:
            return None, None
        if await self._store.async_media_exists(date, name):
            data = await self._read_local(date, name) if keep_bytes else None
        else:
            try:
                data = await self._client.asset_bytes(name)
            except KibbleError as err:
                _LOGGER.debug("Could not fetch evidence asset %s: %s", name, err)
                return None, None
            await self._store.async_write_media(date, name, data)
        try:
            await self._client.delete_asset(name)
        except KibbleError as err:
            _LOGGER.debug("Could not acknowledge evidence asset %s: %s", name, err)
        return f"{date}/{name}", data

    async def _read_local(self, date: str, name: str) -> bytes:
        path = self._store.asset_path(f"{date}/{name}")
        assert path is not None  # `date`/`name` are both server-generated, never unsafe
        return await self._hass.async_add_executor_job(path.read_bytes)

    # --- feeds -------------------------------------------------------------------------------

    async def _ingest_feed(self, feed: FeedRecord) -> None:
        uid = feed_uid(self._entry_id, feed)
        date = _utc_date(feed.ts)
        assert self.coordinator is not None  # wired by `__init__.py` before any ingest can run

        existing_raw = await self._store.async_feed_asset_fields(uid)
        vendor_copy = feed.id.startswith(VENDOR_SCHEDULER_FEED_PREFIX) and not feed.before and not feed.after
        if (
            existing_raw is None
            and vendor_copy
            and await self._store.async_has_vendor_clock_twin(feed.ts, feed.amount1, feed.amount2)
        ):
            # The feeder controller's own copy of a feed the backup stack ran, stamped 12 hours
            # early by the clock that stack keeps (`store.VENDOR_SCHEDULER_FEED_PREFIX`): the
            # real feed is already on record.
            return
        existing = existing_raw or {}
        before = existing.get("before")
        if before is None and feed.before:
            before = await self._archive_feed_asset(feed.before, date)
        after = existing.get("after")
        if after is None and feed.after:
            after = await self._archive_feed_asset(feed.after, date)

        portions: float | None = None
        if feed.amount1 is not None or feed.amount2 is not None:
            portions = float((feed.amount1 or 0) + (feed.amount2 or 0))

        # `amount1`/`amount2`/`food1`/`food2`/`single` are recorded once, at first insert, from
        # the device record and the coordinator's state at this exact moment -- historical
        # accuracy (docs/37-hopper-level.md): `store.upsert_feed` freezes them and ignores these
        # arguments on every later re-upsert of the same `uid`, so a divider flip or a food
        # rename afterward never rewrites what already happened.
        await self._store.async_upsert_feed(
            uid=uid,
            device_feed_id=feed.id,
            ts=feed.ts,
            portions=portions,
            scheduled=not feed.manual,
            confirmed=feed.confirmed,
            before=before,
            after=after,
            amount1=feed.amount1,
            amount2=feed.amount2,
            food1=self.coordinator.hopper_food(1),
            food2=self.coordinator.hopper_food(2),
            single=self.coordinator.single_hopper,
        )
        if existing_raw is None and not vendor_copy:
            # This new feed may be the twin a copy stored before it was waiting for.
            await self._store.async_remove_vendor_clock_copies()

    async def _archive_feed_asset(self, name: str | None, date: str) -> str | None:
        """A feed's before/after photo. LibreFeed spools it like any other evidence, so it is
        fetched and acknowledged through `/events/<name>`; the vendor stack keeps it at
        `/feeds/<name>` with no acknowledgement route, which is only tried when the spool route
        does not have it."""
        if not name:
            return None
        asset_id, _data = await self._fetch_event_asset(name, date)
        if asset_id is not None:
            return asset_id
        try:
            data = await self._client.feed_bytes(name)
        except KibbleError as err:
            _LOGGER.debug("Could not fetch feed evidence %s: %s", name, err)
            return None
        await self._store.async_write_media(date, name, data)
        return f"{date}/{name}"
