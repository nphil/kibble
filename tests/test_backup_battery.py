"""Backup-battery reading: `GET /state`'s `battery_mv`/`battery_at` -> sensor + low flag."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from homeassistant.components.sensor import SensorDeviceClass

from kibble.api import FeederState
from kibble.binary_sensor import BACKUP_BATTERY_LOW_V, KibbleBackupBatteryLowSensor
from kibble.sensor import SENSORS

VOLTAGE = next(d for d in SENSORS if d.key == "backup_battery_voltage")


def _state(**extra) -> FeederState:
    return FeederState.from_json(
        {"serial": "S", "firmware": "895", "ble_firmware": 159, "volume": 9, "desiccant_days": 1,
         "feeding": False, "bowl_fill": None, "event_counter": 0, **extra}
    )


def test_absent_or_null_fields_are_none() -> None:
    for s in (_state(), _state(battery_mv=None, battery_at=None)):
        assert (s.battery_mv, s.battery_at) == (None, None)
        assert VOLTAGE.value(s) is None


def test_voltage_is_volts_with_two_decimals_and_iso_time() -> None:
    s = _state(battery_mv=6092, battery_at=1_800_000_000)
    assert (s.battery_mv, s.battery_at) == (6092, 1_800_000_000)
    assert VOLTAGE.value(s) == 6.09
    assert VOLTAGE.device_class is SensorDeviceClass.VOLTAGE
    assert VOLTAGE.attributes(s) == {"measured_at": "2027-01-15T08:00:00+00:00"}
    assert VOLTAGE.entity_registry_enabled_default is True


@pytest.mark.parametrize(
    ("mv", "low"), [(None, None), (5895, False), (4800, False), (4799, True), (3000, True)]
)
def test_low_flag_threshold(mv: int | None, low: bool | None) -> None:
    ent = SimpleNamespace(coordinator=SimpleNamespace(data=SimpleNamespace(state=_state(battery_mv=mv))))
    assert KibbleBackupBatteryLowSensor.is_on.fget(ent) is low
    assert BACKUP_BATTERY_LOW_V == 4.8
