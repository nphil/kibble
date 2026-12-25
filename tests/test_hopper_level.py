"""The hopper level a person reports, end to end on Home Assistant's side: `GET /state`'s
`hopper_fill` parsed, and a report sent as `POST /hopper/level` (docs/37-hopper-level.md)."""

from __future__ import annotations

from types import MethodType, SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from kibble.api import FeederState, HopperFill, KibbleClient
from kibble.coordinator import KibbleCoordinator
from kibble.sensor import HOPPER_REMAINING_SENSORS, SENSORS, KibbleHopperRemainingSensor

FILL = {
    "at": 1798003320,
    "percent": 55,
    "portions_since": 3,
    "capacity": 125,
    "capacity_learned": False,
    "shared": False,
    "remaining": 66,
}


def _sensors(state: dict[str, Any]) -> list[KibbleHopperRemainingSensor]:
    coordinator = SimpleNamespace(data=SimpleNamespace(state=FeederState.from_json(state)))
    sensors = []
    for description in HOPPER_REMAINING_SENSORS:
        sensor = KibbleHopperRemainingSensor.__new__(KibbleHopperRemainingSensor)
        sensor.coordinator = coordinator
        sensor.entity_description = description
        sensors.append(sensor)
    return sensors


def test_a_reported_hopper_shows_portions_left_and_what_they_are_counted_from() -> None:
    unreported, kibble = _sensors({"hopper_fill": [None, FILL]})
    assert unreported.native_value is None
    assert unreported.extra_state_attributes is None
    assert kibble.native_value == 66
    assert kibble.extra_state_attributes == {
        "filled_at": "2026-12-23T05:22:00+00:00",
        "filled_percent": 55,
        "portions_since": 3,
        "capacity": 125,
        "capacity_learned": False,
    }


@pytest.mark.parametrize(
    ("state", "portions"), [({"bowl_portions": 3.4}, 3.4), ({"bowl_portions": 0.0}, 0.0), ({"bowl_portions": None}, None), ({}, None)]
)
def test_the_food_in_the_bowl_is_read_in_portions(state: dict[str, Any], portions: float | None) -> None:
    description = next(d for d in SENSORS if d.key == "bowl_portions")
    assert description.value(FeederState.from_json(state)) == portions
    assert description.native_unit_of_measurement == "portions"


@pytest.mark.parametrize("state", [{}, {"hopper_fill": None}, {"hopper_fill": [None, None]}])
def test_a_feeder_that_reports_no_fill_reads_as_unknown(state: dict[str, Any]) -> None:
    """The vendor stack never sends `hopper_fill`."""
    assert FeederState.from_json(state).hopper_fill == (None, None)


@pytest.mark.parametrize(
    ("single", "asked", "sent"),
    [
        (False, "2", {"hopper": "2", "percent": 55, "shared": False}),
        (False, "both", {"hopper": "both", "percent": 55, "shared": False}),
        # Divider out: one bin, and `async_feed` serves it through dispenser 1 alone.
        (True, "both", {"hopper": "1", "percent": 55, "shared": True}),
        (True, "2", {"hopper": "1", "percent": 55, "shared": True}),
    ],
)
async def test_a_report_goes_to_the_hopper_that_counts_it(
    single: bool, asked: str, sent: dict[str, Any]
) -> None:
    client = KibbleClient.__new__(KibbleClient)
    client._request = AsyncMock(return_value={"ok": True})
    coordinator = SimpleNamespace(
        client=client, single_hopper=single, async_request_refresh=AsyncMock()
    )
    await MethodType(KibbleCoordinator.async_set_hopper_level, coordinator)(asked, 55)
    client._request.assert_awaited_once_with("POST", "/hopper/level", sent)
    coordinator.async_request_refresh.assert_awaited_once()


def test_fill_parses_every_field() -> None:
    assert HopperFill.from_json(FILL) == HopperFill(
        at=1798003320, percent=55, portions_since=3, capacity=125, capacity_learned=False, remaining=66
    )
