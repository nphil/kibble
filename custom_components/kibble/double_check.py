"""The "double-check these" list: photos a person labelled that the held-out DINOv3 model very
confidently disagrees with, most doubtful first.

The ranking is not computed here. Every relearn already produces it (`dino_identity.DinoModel
.suspects`, one entry per training photo whose own label the other visits' model finds unlikely);
this module only decides which of those entries are still worth asking about, in what order, and
how a page of them is cut -- all pure, so a request never costs a relearn.

An entry is still worth asking about while the person's label stands exactly as the model doubted
it: the training row still carries that label and it came from a person (`source == "label"`), the
photo has not been confirmed (`samples.checked`), and the model's opinion is really another
answer. Re-answering changes the training row's cat (or removes it); confirming sets `checked`;
either way the entry leaves at once, before the next relearn rebuilds the suspect list.

Paging is by key -- `(own_probability, uid)`, the model's own numbers -- never by position, so a
page boundary does not move when entries leave between two requests.
"""

from __future__ import annotations

import base64
import json
from bisect import bisect_right
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

TRAINING_SUFFIX = "-train"


@dataclass(frozen=True, slots=True)
class Doubt:
    """One photo to double-check. `label` is what the person said; `model_says` and
    `model_probability` are the model's top answer for it; `own_probability` is how likely the model
    finds the person's label (the lower, the more doubtful)."""

    sample_uid: str
    label: str
    model_says: str
    model_probability: float
    own_probability: float

    @property
    def key(self) -> tuple[float, str]:
        return (self.own_probability, self.sample_uid)


@dataclass(frozen=True, slots=True)
class DoubtPage:
    """`entries` in order; `remaining` counts the whole list, whatever the cursor."""

    entries: tuple[Doubt, ...]
    remaining: int
    cursor: str | None
    has_more: bool


def sample_uid_of(training_uid: str) -> str | None:
    """The photo a training row was made from (`<sample uid>-train`), `None` for any other row
    (an upload or an import has no photo to show)."""
    if training_uid.endswith(TRAINING_SUFFIX) and len(training_uid) > len(TRAINING_SUFFIX):
        return training_uid[: -len(TRAINING_SUFFIX)]
    return None


def standing_doubts(
    suspects: Sequence[Mapping[str, Any]],
    current: Mapping[str, tuple[str, bool]],
) -> list[Doubt]:
    """The suspects still worth asking about, in key order. `current` maps a sample uid to
    `(training label, checked)` for every photo that can still be shown (a person's own training
    row, with a picture); a suspect with no entry there is gone, answered another way, or never a
    person's answer."""
    out: list[Doubt] = []
    for suspect in suspects:
        sample_uid = sample_uid_of(str(suspect["uid"]))
        if sample_uid is None:
            continue
        known = current.get(sample_uid)
        if known is None:
            continue
        label, checked = known
        if checked or label != suspect["label"] or suspect["model_says"] == label:
            continue
        out.append(
            Doubt(
                sample_uid=sample_uid, label=label, model_says=str(suspect["model_says"]),
                model_probability=float(suspect.get("model_probability", 0.0)),
                own_probability=float(suspect["own_probability"]),
            )
        )
    out.sort(key=lambda doubt: doubt.key)
    return out


def encode_cursor(doubt: Doubt) -> str:
    raw = json.dumps([doubt.own_probability, doubt.sample_uid], separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[float, str]:
    """The key a cursor stands for; `ValueError` for anything `encode_cursor` could not have made."""
    try:
        payload = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
    except ValueError as err:
        raise ValueError("invalid review cursor") from err
    if (
        not isinstance(payload, list)
        or len(payload) != 2
        or isinstance(payload[0], bool)
        or not isinstance(payload[0], (int, float))
        or not isinstance(payload[1], str)
    ):
        raise ValueError("invalid review cursor")
    return (float(payload[0]), payload[1])


def page(doubts: Sequence[Doubt], *, cursor: str | None, limit: int) -> DoubtPage:
    """`limit` entries after `cursor` (the top when there is none); `doubts` must be in key order."""
    after = decode_cursor(cursor) if cursor else None
    first = bisect_right([doubt.key for doubt in doubts], after) if after is not None else 0
    chosen = tuple(doubts[first : first + limit])
    has_more = first + len(chosen) < len(doubts)
    return DoubtPage(
        entries=chosen, remaining=len(doubts),
        cursor=encode_cursor(chosen[-1]) if has_more and chosen else None, has_more=has_more,
    )
