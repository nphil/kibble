"""The fountain's quiet hours as two native `time` entities (`kibble.time`)."""

from __future__ import annotations

from datetime import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.exceptions import HomeAssistantError
from kibble.api import KibbleError
from kibble.time import FOUNTAIN_TIMES, KibbleFountainTime

FROM, UNTIL = FOUNTAIN_TIMES


def _ent(desc, *, from_min=None, till_min=None, ok=True, fail=None):
    ent = object.__new__(KibbleFountainTime)
    ent.entity_description = desc
    ent.coordinator = SimpleNamespace(
        data=SimpleNamespace(fountain=SimpleNamespace(dnd_from_min=from_min, dnd_till_min=till_min)),
        last_update_success=ok,
        async_set_fountain_setting=AsyncMock(side_effect=fail),
    )
    return ent


def test_keys_and_setting_keys() -> None:
    assert (FROM.key, FROM.setting_key) == ("fountain_quiet_from", "dnd_from_min")
    assert (UNTIL.key, UNTIL.setting_key) == ("fountain_quiet_until", "dnd_till_min")


@pytest.mark.parametrize("minutes, expected", [(0, time(0, 0)), (1320, time(22, 0)), (1439, time(23, 59))])
def test_value_maps_minutes_to_time(minutes: int, expected: time) -> None:
    assert _ent(FROM, from_min=minutes).native_value == expected
    assert _ent(UNTIL, till_min=minutes).native_value == expected


def test_each_entity_reads_its_own_half() -> None:
    assert _ent(UNTIL, from_min=1320, till_min=420).native_value == time(7, 0)


def test_unavailable_when_value_missing() -> None:
    assert _ent(FROM, till_min=420).native_value is None
    assert _ent(FROM, till_min=420).available is False
    assert _ent(FROM, from_min=0).available is True


@pytest.mark.asyncio
async def test_write_sends_minutes_under_the_right_key() -> None:
    ent = _ent(FROM, from_min=0)
    await ent.async_set_value(time(22, 30))
    ent.coordinator.async_set_fountain_setting.assert_awaited_once_with("dnd_from_min", 1350)
    ent = _ent(UNTIL, till_min=0)
    await ent.async_set_value(time(23, 59, 30))
    ent.coordinator.async_set_fountain_setting.assert_awaited_once_with("dnd_till_min", 1439)


@pytest.mark.asyncio
async def test_write_failure_is_reported() -> None:
    ent = _ent(FROM, from_min=0, fail=KibbleError("nope"))
    with pytest.raises(HomeAssistantError):
        await ent.async_set_value(time(1, 0))


def test_quiet_switch_carries_quiet_now_attribute() -> None:
    from kibble.switch import FOUNTAIN_CONFIG_SWITCHES, KibbleFountainSettingSwitch

    by_key = {d.key: d for d in FOUNTAIN_CONFIG_SWITCHES}
    for key, expected in (("fountain_do_not_disturb", {"quiet_now": True}), ("fountain_beeps", None)):
        ent = object.__new__(KibbleFountainSettingSwitch)
        ent.entity_description = by_key[key]
        ent.coordinator = SimpleNamespace(data=SimpleNamespace(fountain=SimpleNamespace(quiet_now=True)))
        assert ent.extra_state_attributes == expected
