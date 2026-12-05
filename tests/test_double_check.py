"""The "double-check these" list: which doubted labels are still worth asking about, how they are
paged, and what answering one does. The pure rules run on plain dicts; the store half runs on a
real `_SyncStore` in `tmp_path` and pins the promises a person relies on: an item leaves when it
is re-answered or kept, a kept label is never offered (or doubted) again, undo brings it back, and
the page has the review queue's item shape."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import numpy as np
import pytest
from kibble import dino_identity, double_check, identity
from kibble.store import _SyncStore

from test_dino_identity import _gallery

T0 = 1_800_000_000  # after the crop fix, so every photo's crop is trusted


def _suspect(sample: str, label: str, says: str, own: float, top: float = 0.9) -> dict:
    return {
        "uid": f"{sample}-train", "group": sample, "label": label, "model_says": says,
        "model_probability": top, "own_probability": own, "excluded": True,
    }


# --- the pure rules ----------------------------------------------------------------------------


def test_standing_doubts_drop_what_is_answered_confirmed_or_not_a_person_photo() -> None:
    suspects = [
        _suspect("a", "Pancake", "Kitty", 0.02),
        _suspect("b", "Pancake", "Kitty", 0.05),  # re-answered since: now Kitty
        _suspect("c", "Pancake", "Kitty", 0.07),  # kept: checked
        _suspect("d", "Pancake", "Kitty", 0.09),  # gone (no entry)
        {**_suspect("e", "Pancake", "Kitty", 0.10), "uid": "upload-7"},  # no photo behind it
        _suspect("f", "Pancake", "Pancake", 0.11),  # the model agrees with the person
        _suspect("g", "Kitty", "Pancake", 0.01),
    ]
    current = {
        "a": ("Pancake", False), "b": ("Kitty", False), "c": ("Pancake", True),
        "e": ("Pancake", False), "f": ("Pancake", False), "g": ("Kitty", False),
    }
    doubts = double_check.standing_doubts(suspects, current)
    assert [d.sample_uid for d in doubts] == ["g", "a"]  # most doubtful first
    assert doubts[1] == double_check.Doubt("a", "Pancake", "Kitty", 0.9, 0.02)


def test_pages_follow_a_cursor_that_survives_entries_leaving() -> None:
    doubts = [double_check.Doubt(f"p{i}", "Pancake", "Kitty", 0.9, 0.01 * (i + 1)) for i in range(5)]
    first = double_check.page(doubts, cursor=None, limit=2)
    assert [d.sample_uid for d in first.entries] == ["p0", "p1"]
    assert first.has_more and first.remaining == 5
    # the person answered p0 and p1 meanwhile (and p2 elsewhere): the next page still starts at p3
    left = [d for d in doubts if d.sample_uid not in ("p0", "p1", "p2")]
    second = double_check.page(left, cursor=first.cursor, limit=2)
    assert [d.sample_uid for d in second.entries] == ["p3", "p4"]
    assert not second.has_more and second.cursor is None and second.remaining == 2


@pytest.mark.parametrize("cursor", ["!!!", "e30", "WzEsMl0", "W3RydWUsImEiXQ"])
def test_a_foreign_cursor_is_rejected(cursor: str) -> None:
    with pytest.raises(ValueError, match="invalid review cursor"):
        double_check.page([], cursor=cursor, limit=3)


# --- a label a person confirmed is never doubted again -----------------------------------------


def test_a_checked_label_is_not_a_suspect() -> None:
    gallery = _gallery(seed=5, mislabel="Pancake")
    first = dino_identity.DinoModel(gallery)
    victim = first.suspects[0]
    assert victim["label"] == "Pancake" and victim["model_says"] == "Kitty"
    assert 0.5 < victim["model_probability"] <= 1.0

    kept = [
        dino_identity.TrainingEmbedding(t.uid, t.label, t.group, t.mode, t.emb, checked=True) if t.uid == victim["uid"] else t
        for t in gallery
    ]
    model = dino_identity.DinoModel(kept)
    assert victim["uid"] not in {s["uid"] for s in model.suspects}
    assert model.excluded == 0  # it stays in the fit, and the gate is tuned with it


# --- the store ---------------------------------------------------------------------------------


@pytest.fixture
def store(tmp_path: Path) -> Iterator[_SyncStore]:
    sync = _SyncStore(tmp_path, "entry1")
    sync.add_cat("Kitty")
    sync.add_cat("Pancake")
    yield sync
    sync.close()


def _seed(store: _SyncStore, uid: str, start: int, scene: str | None = "own.jpg") -> str:
    store.upsert_event(
        uid=uid, device_event_id=1, kind="eat", start=start, end=start + 10, open_=False,
        eat_start=start + 4, scene="visit-scene.jpg", before=None, after=None,
    )
    sample = f"{uid}-s0"
    (store.media_root / f"{sample}.jpg").write_bytes(b"crop")
    store.insert_sample(
        uid=sample, event_uid=uid, t=start, body=f"{sample}.jpg", face=None,
        features=identity.Features(face_emb=None, body_feat=None, face_feat=None, mode=None),
        box=(0.1, 0.1, 0.5, 0.5), score=0.9, frame_k=start, scene=scene,
    )
    return sample


def _page(store: _SyncStore, suspects: list[dict], **kw) -> dict:
    return store.double_check_page(suspects, limit=kw.get("limit", 10), cursor=kw.get("cursor"))


def test_page_has_the_review_item_shape_and_leaves_when_answered_or_kept(store: _SyncStore) -> None:
    a = _seed(store, "e1", T0 + 1000)
    b = _seed(store, "e2", T0 + 2000, scene=None)
    for sample in (a, b):
        store.label_sample(sample, "Pancake")
    suspects = [_suspect(a, "Pancake", "Kitty", 0.02, 0.93), _suspect(b, "Pancake", "Kitty", 0.05, 0.8)]

    page = _page(store, suspects)
    assert page["remaining"] == 2 and not page["has_more"] and page["visits"] == 2
    first, second = page["items"]
    assert first["sample"]["uid"] == a and first["sample"]["label"] == "Pancake"
    assert first["doubt"] == {"label": "Pancake", "model_says": "Kitty", "model_probability": 0.93}
    assert first["visit"]["uid"] == "e1" and first["visit"]["kind"] == "eat"
    assert first["visit"]["scene_exact"] is True and first["visit"]["in_scene"] is True
    assert second["visit"]["scene_exact"] is False and second["visit"]["in_scene"] is False
    assert second["visit"]["scene"] is not None  # falls back to the visit's own scene

    # re-answered: leaves at once, without any relearn
    store.label_sample(a, "Kitty", checked=True)
    assert [i["sample"]["uid"] for i in _page(store, suspects)["items"]] == [b]
    # kept: the same label, checked
    generation = store.learning_state()["gen"]
    store.label_sample(b, "Pancake", checked=True)
    assert _page(store, suspects)["remaining"] == 0
    assert store.learning_state()["gen"] == generation + 1  # the model is told to relearn
    # the answer itself did not move
    assert store.conn.execute("SELECT cat FROM training WHERE uid=?", (f"{b}-train",)).fetchone()["cat"] == "Pancake"
    # a retry costs nothing
    store.label_sample(b, "Pancake", checked=True)
    assert store.learning_state()["gen"] == generation + 1

    # undo: the old answer back, the mark off: it is offered again
    store.label_sample(b, "Pancake", checked=False)
    assert [i["sample"]["uid"] for i in _page(store, suspects)["items"]] == [b]


def test_checked_labels_reach_the_recognizer(store: _SyncStore) -> None:
    a = _seed(store, "e1", T0 + 1000)
    store.label_sample(a, "Pancake")
    store.set_coral_embeddings("training", [(f"{a}-train", "body", "m", identity.pack(np.ones(4, dtype=np.float32)))])
    store.label_sample(a, "Pancake", checked=True)
    rows = store.all_training_dino_embeddings("m")
    assert [(r.uid, r.checked) for r in rows] == [(f"{a}-train", True)]


def test_auto_learned_photos_are_never_listed(store: _SyncStore) -> None:
    a = _seed(store, "e1", T0 + 1000)
    store.label_sample(a, "Pancake")
    store.conn.execute("UPDATE training SET source='auto' WHERE uid=?", (f"{a}-train",))
    assert _page(store, [_suspect(a, "Pancake", "Kitty", 0.02)])["remaining"] == 0
