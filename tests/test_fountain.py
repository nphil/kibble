"""Pure unit tests for Petkit Eversweet Ultra AI (W7H) water fountain support.

Runs directly without needing a full Home Assistant runtime by exercising `fountain.py`,
`api.FeederState`, and `strings.json` / `translations/en.json` directly.
"""

from __future__ import annotations

import importlib.util
import json
import pathlib
import sys

_COMP_DIR = pathlib.Path(__file__).resolve().parent.parent / "custom_components" / "kibble"


def _load_module(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, _COMP_DIR / filename)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


fountain = _load_module("_kibble_fountain_test", "fountain.py")


def test_fountain_state_parses_w7h_mcu_corpus_snapshot() -> None:
    """Real `board-w7h` `/state` payload from `librefeed/daemon/src/fountain.rs` + `w7h/state.rs`."""
    raw = {
        "stack": "librefeed",
        "board": "w7h",
        "serial": "W7H001234",
        "firmware": "0.1.0",
        "ble_firmware": 0,
        "drinking": False,
        "soc_temp_c": 46.7,
        "uptime_s": 3600,
        "mcu": {
            "hall": [1, 1, 1, 1, 0, 1, 1, 0, 0, 1],
            "water_lvl_low": 1,
            "water_lvl_high": 1,
            "water_lvl_min": 1,
            "adc_valve": 0,
            "adc_cyc": 260,
            "adc_rep": 0,
            "adc_ptc": 0,
            "cyc_running": True,
            "water_temp_c": 21.4,
            "heat_state": 0,
            "heat_install": 0,
            "heat_left_s": 0,
        },
    }
    state = fountain.FountainState.from_raw(raw, {"flow_mode": "smart", "child_lock": 0})

    assert state.clean_level == "full"
    assert state.clean_percent == 88
    assert state.clean_liters == 4.4
    assert state.waste_level == "empty"
    assert state.waste_percent == 8
    assert state.waste_liters == 0.1
    assert state.water_temp_c == 21.4
    assert state.activity == "circulating"
    assert state.flow_mode == "smart"
    assert state.drinking is False
    assert state.tray_installed is True
    assert state.clean_tank_installed is True
    assert state.waste_tank_installed is True
    assert state.child_lock is False
    assert state.heater_installed is False
    assert state.heating is False
    assert state.soc_temp_c == 46.7


def test_fountain_state_detects_all_activities_and_interlocks() -> None:
    draining = fountain.FountainState.from_raw(
        {"drinking": False, "mcu": {"adc_valve": 180, "adc_rep": 0, "hall": [0, 1, 1, 1, 1, 1, 1, 0, 0, 0]}}
    )
    assert draining.activity == "draining"
    assert draining.clean_level == "ok"
    assert draining.waste_level == "full"
    assert draining.tray_installed is False

    flushing = fountain.FountainState.from_raw(
        {"drinking": False, "mcu": {"adc_valve": 180, "adc_rep": 210}}
    )
    assert flushing.activity == "flushing"

    refilling = fountain.FountainState.from_raw(
        {"drinking": False, "mcu": {"adc_valve": 0, "adc_rep": 220}}
    )
    assert refilling.activity == "refilling"

    drinking = fountain.FountainState.from_raw(
        {"drinking": True, "mcu": {"cyc_running": True, "adc_cyc": 260}}
    )
    assert drinking.activity == "drinking"
    assert drinking.drinking is True


def test_fountain_state_empty_clean_tank_and_optional_heater() -> None:
    raw = {
        "mcu": {
            "water_lvl_min": 0,
            "water_lvl_low": 0,
            "water_lvl_high": 0,
            "water_temp_c": 26.8,
            "heat_install": 1,
            "heat_state": 1,
            "adc_ptc": 120,
            "hall": [0, 0, 0, 1, 0, 1, 0, 0, 0, 1],
        },
        "cube_days_left": 18,
    }
    state = fountain.FountainState.from_raw(raw, {"heater_enabled": True, "target_temp_c": 27})
    assert state.clean_level == "empty"
    assert state.clean_percent == 0
    assert state.clean_liters == 0.0
    assert state.clean_tank_installed is False
    assert state.waste_tank_installed is False
    assert state.heater_installed is True
    assert state.heater_enabled is True
    assert state.heating is True
    assert state.target_temp_c == 27
    assert state.cube_days_left == 18


def test_fountain_translations_present_and_synced() -> None:
    strings = json.loads((_COMP_DIR / "strings.json").read_text())
    en = json.loads((_COMP_DIR / "translations" / "en.json").read_text())
    assert strings == en

    expected = {
        "sensor": [
            "fountain_clean_level",
            "fountain_waste_level",
            "fountain_water_temperature",
            "fountain_activity",
            "fountain_cube_days",
            "fountain_soc_temperature",
            "fountain_dc_voltage",
        ],
        "binary_sensor": [
            "fountain_drinking",
            "fountain_tray_installed",
            "fountain_clean_tank_installed",
            "fountain_waste_tank_installed",
            "fountain_heating",
        ],
        "button": [
            "fountain_flush",
            "fountain_turbo_flush",
            "fountain_drain",
            "fountain_refill",
            "fountain_reset_cube",
            "fountain_reset_lift",
            "fountain_reset_pump",
        ],
        "select": ["fountain_flow_mode", "fountain_flush_intensity"],
        "switch": [
            "fountain_child_lock",
            "fountain_heater",
            "fountain_auto_flush",
            "fountain_auto_refill",
            "fountain_light_assist",
            "fountain_do_not_disturb",
            "fountain_drink_detection",
        ],
        "number": [
            "fountain_target_temp",
            "fountain_flush_interval",
            "fountain_water_change_cycle",
        ],
    }
    for domain, keys in expected.items():
        for key in keys:
            entry = strings["entity"][domain][key]
            name = entry["name"]
            assert name and name[0].isupper(), f"{domain}.{key} name must be capitalized: {name!r}"

    assert "name" in strings["config"]["step"]["user"]["data"]
