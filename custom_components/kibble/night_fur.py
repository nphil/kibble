"""Which of the owner's cats a black-and-white night picture shows, by how light its fur is.

Infrared takes away the coat colours the vision judge goes by, and it then says "a cat, unknown
which" on nearly every picture. What is left differs a lot between a dark and a light cat: how
bright the fur is compared with the same place when nobody is there. docs/40-vision-judge.md,
"Other cameras", has the measurements behind the numbers here.

Synchronous numpy and Pillow work: call it through `hass.async_add_executor_job`.
"""

from __future__ import annotations

import io
from collections import deque
from collections.abc import Hashable, Mapping

import numpy as np
from PIL import Image

# Compared this small, single hot pixels and grains of litter no longer matter.
_EDGE = 192
# Infrared pictures are grey but for JPEG rounding; the dimmest colour picture is far above this.
_MAX_COLOUR_SPREAD = 3.0
# A pixel belongs to the cat when it changed more than this (0-255)...
_MIN_CHANGE = 14.0
# ...and there is a cat when that many of them did: a tail in the corner is less.
_MIN_CAT_SHARE = 0.04
# The usual look is the middle of several pictures, so one with somebody in it spoils nothing.
_EMPTY_VIEWS = 5
# Halfway between two cats is 0.5, exactly one cat's brightness is 1.0.
MIN_CONFIDENCE = 0.7


def night_view(photo: bytes) -> np.ndarray | None:
    """The picture as brightness values, or `None` when it is a colour picture."""
    with Image.open(io.BytesIO(photo)) as image:
        image = image.convert("RGB")
        image.thumbnail((_EDGE, _EDGE), Image.Resampling.BOX)
        pixels = np.asarray(image, dtype=np.float32)
    if float(np.ptp(pixels, axis=2).mean()) > _MAX_COLOUR_SPREAD:
        return None
    return pixels.mean(axis=2)


class EmptyViews:
    """How each watched place looks at night when nobody is there."""

    def __init__(self) -> None:
        self._views: dict[Hashable, deque[np.ndarray]] = {}

    def remember(self, place: Hashable, view: np.ndarray) -> None:
        views = self._views.setdefault(place, deque(maxlen=_EMPTY_VIEWS))
        if views and views[0].shape != view.shape:
            views.clear()
        views.append(view)

    def usual(self, place: Hashable, view: np.ndarray) -> np.ndarray | None:
        """The usual look of `place`, or `None` when there is none to compare `view` with."""
        views = self._views.get(place)
        if not views or views[0].shape != view.shape:
            return None
        return np.median(np.stack(views), axis=0)


def fur_brightness(view: np.ndarray, empty: np.ndarray) -> float | None:
    """How bright (0-255) what was not there before is, or `None` when nothing much changed."""
    change = view - empty
    exposure = float(np.median(change))
    cat = np.abs(change - exposure) > _MIN_CHANGE
    if float(cat.mean()) < _MIN_CAT_SHARE:
        return None
    return float(np.median(view[cat])) - exposure


def nearest_cat(brightness: float, cats: Mapping[str, float]) -> tuple[str, float]:
    """The cat whose fur is closest to `brightness`, and how clear that is (0.5 to 1)."""
    (distance, name), (runner_up, _name) = sorted(
        (abs(brightness - usual), name) for name, usual in cats.items()
    )[:2]
    return name, runner_up / (distance + runner_up) if runner_up else 0.5
