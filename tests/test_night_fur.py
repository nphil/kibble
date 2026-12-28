"""Telling a light and a dark cat apart in a black-and-white picture."""

from __future__ import annotations

import io

import numpy as np
import pytest
from PIL import Image

from custom_components.kibble import night_fur


def _photo(cat: int | None = None, exposure: int = 0, size: tuple[int, int] = (400, 300)) -> bytes:
    pixels = np.tile(np.linspace(50, 100, size[0]), (size[1], 1)) + exposure
    if cat is not None:
        pixels[100:220, 150:280] = cat + exposure
    buf = io.BytesIO()
    Image.fromarray(pixels.astype(np.uint8)).convert("RGB").save(buf, format="JPEG", quality=88)
    return buf.getvalue()


def _view(**kwargs) -> np.ndarray:
    view = night_fur.night_view(_photo(**kwargs))
    assert view is not None
    return view


@pytest.mark.parametrize("exposure", [0, 20, -20])
@pytest.mark.parametrize("fur", [30, 140])
def test_fur_is_measured_whatever_the_exposure(fur: int, exposure: int) -> None:
    measured = night_fur.fur_brightness(_view(cat=fur, exposure=exposure), _view())
    assert measured == pytest.approx(fur, abs=3)


def test_nobody_there_is_nobody_even_when_the_lamp_got_brighter() -> None:
    assert night_fur.fur_brightness(_view(exposure=25), _view()) is None


def test_a_colour_picture_is_not_a_night_picture() -> None:
    buf = io.BytesIO()
    Image.new("RGB", (400, 300), (90, 80, 70)).save(buf, format="JPEG")
    assert night_fur.night_view(buf.getvalue()) is None


def test_one_empty_picture_with_a_cat_in_it_spoils_nothing() -> None:
    views = night_fur.EmptyViews()
    for cat in (None, 30, None):
        views.remember("box", _view(cat=cat))
    usual = views.usual("box", _view())
    assert usual is not None
    assert night_fur.fur_brightness(_view(cat=30), usual) == pytest.approx(30, abs=3)
    assert views.usual("bowl", _view()) is None


def test_a_camera_with_a_new_picture_size_starts_over() -> None:
    views = night_fur.EmptyViews()
    views.remember("box", _view())
    wide = _view(size=(400, 200))
    assert views.usual("box", wide) is None
    views.remember("box", wide)
    assert views.usual("box", wide) is not None


@pytest.mark.parametrize(("brightness", "name", "clear"), [(93, "Kitty", True), (57, "Pancake", True), (75, None, False)])
def test_halfway_between_two_cats_is_not_clear(brightness: float, name: str | None, clear: bool) -> None:
    nearest, confidence = night_fur.nearest_cat(brightness, {"Kitty": 93, "Pancake": 57})
    assert (confidence >= night_fur.MIN_CONFIDENCE) is clear
    assert name in (None, nearest)
