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
    # No hardware tells whether the clean tank is seated; hall[2]/[3] are the waste tank's lock.
    assert state.clean_tank_installed is None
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


def test_fountain_state_drained_tray_does_not_report_clean_tank_empty() -> None:
    """When the drinking tray drains during a flush, water_lvl_min/low/high all drop to 0
    while hall[0]/hall[1] (the 5 L clean tank floats) remain 1."""
    drained_tray = fountain.FountainState.from_raw(
        {
            "mcu": {
                "hall": [1, 1, 1, 1, 1, 1, 0, 0, 1, 1],
                "water_lvl_min": 0,
                "water_lvl_low": 0,
                "water_lvl_high": 0,
            }
        }
    )
    assert drained_tray.clean_level == "full"
    assert drained_tray.clean_tank_installed is None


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
    assert state.clean_tank_installed is None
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
            "fountain_next_flush",
            "fountain_last_refill",
        ],
        "binary_sensor": [
            "fountain_drinking",
            "fountain_tray_installed",
            "fountain_clean_tank_installed",
            "fountain_waste_tank_installed",
            "fountain_heating",
            "fountain_problem",
        ],
        "button": [
            "fountain_flush",
            "fountain_turbo_flush",
            "fountain_drain",
            "fountain_refill",
            "fountain_deep_clean_start",
            "fountain_deep_clean_confirm",
            "fountain_deep_clean_stop",
            "fountain_reset_cube",
            "fountain_reset_lift",
            "fountain_reset_pump",
            "fountain_reset_water_calibration",
            "fountain_clean_tank_refilled",
            "fountain_clear_alerts",
        ],
        "light": [
            "fountain_clean_tank_light",
            "fountain_waste_tank_light",
        ],
        "select": ["fountain_flow_mode", "fountain_flush_intensity"],
        "switch": [
            "fountain_child_lock",
            "fountain_heater",
            "fountain_auto_flush",
            "fountain_auto_refill",
            "fountain_do_not_disturb",
            "fountain_drink_detection",
            "fountain_auto_water_change",
            "fountain_beeps",
        ],
        "number": [
            "fountain_target_temp",
            "fountain_flush_interval",
            "fountain_water_change_cycle",
            "fountain_flow_on_minutes",
            "fountain_flow_off_minutes",
        ],
        "time": ["fountain_quiet_from", "fountain_quiet_until"],
    }
    for domain, keys in expected.items():
        for key in keys:
            entry = strings["entity"][domain][key]
            name = entry["name"]
            assert name and name[0].isupper(), f"{domain}.{key} name must be capitalized: {name!r}"

    assert strings["entity"]["select"]["fountain_flow_mode"]["state"]["intermittent"] == "Intermittent"
    assert strings["entity"]["switch"]["fountain_do_not_disturb"]["name"] == "Quiet hours"
    assert "name" in strings["config"]["step"]["user"]["data"]
    assert "fountain_light_assist" not in strings["entity"]["switch"]
    assert "fountain_clean_tank_light" not in strings["entity"]["switch"]
    assert "fountain_waste_tank_light" not in strings["entity"]["switch"]

    icons = json.loads((_COMP_DIR / "icons.json").read_text())
    assert icons["entity"]["light"]["fountain_clean_tank_light"] == {"default": "mdi:led-on"}
    assert icons["entity"]["light"]["fountain_waste_tank_light"] == {"default": "mdi:water-alert"}
    assert "fountain_clean_tank_light" not in icons["entity"]["switch"]
    assert "fountain_waste_tank_light" not in icons["entity"]["switch"]


def test_fountain_deep_clean_state_and_entities() -> None:
    from kibble.button import FOUNTAIN_BUTTONS
    from kibble.sensor import FOUNTAIN_SENSORS
    from kibble.switch import FOUNTAIN_CONFIG_SWITCHES

    default_state = fountain.FountainState.from_raw({})
    assert default_state.deep_clean_stage == "idle"
    assert default_state.deep_clean_remaining_s == 0
    assert not hasattr(default_state, "light_assist")

    active_state = fountain.FountainState.from_raw(
        {"deep_clean_stage": "soaking", "deep_clean_remaining_s": 245}
    )
    assert active_state.deep_clean_stage == "soaking"
    assert active_state.deep_clean_remaining_s == 245

    activity_desc = next(d for d in FOUNTAIN_SENSORS if d.key == "fountain_activity")
    assert activity_desc.attributes is not None
    assert activity_desc.attributes(active_state) == {
        "deep_clean_stage": "soaking",
        "deep_clean_remaining_s": 245,
        "processor_temperature_c": None,
        "supply_voltage_v": None,
    }

    btn_actions = {d.key: d.action for d in FOUNTAIN_BUTTONS}
    assert btn_actions["fountain_deep_clean_start"] == "deep_clean_start"
    assert btn_actions["fountain_deep_clean_confirm"] == "deep_clean_confirm"
    assert btn_actions["fountain_deep_clean_stop"] == "deep_clean_stop"

    assert all(d.key != "fountain_light_assist" for d in FOUNTAIN_CONFIG_SWITCHES)


def test_led_state_parses_all_fountain_tank_modes() -> None:
    from kibble.api import LedState

    for mode in range(8):
        led = LedState.from_json(
            {"white": "auto", "green": 0, "camera": "auto", "clean_tank": mode, "dirty_tank": str(mode)}
        )
        assert led.clean_tank == mode
        assert led.dirty_tank == mode

    led_auto = LedState.from_json({"clean_tank": "auto", "dirty_tank": "Auto"})
    assert led_auto.clean_tank == "auto"
    assert led_auto.dirty_tank == "auto"


async def test_fountain_tank_lights_effects_and_wire_contract() -> None:
    from types import MethodType, SimpleNamespace
    from unittest.mock import AsyncMock

    import pytest
    from homeassistant.components.light import ATTR_EFFECT, ColorMode, LightEntityFeature
    from homeassistant.exceptions import ServiceValidationError

    from kibble.api import FeederState, KibbleClient, LedState
    from kibble.coordinator import KibbleCoordinator
    from kibble.light import (
        FOUNTAIN_TANK_LED_EFFECTS,
        FOUNTAIN_TANK_LIGHTS,
        KibbleFountainTankLight,
        _add_entities,
    )
    from kibble import switch as switch_mod

    assert not hasattr(switch_mod, "FOUNTAIN_LED_SWITCHES")
    assert not hasattr(switch_mod, "KibbleFountainLedSwitch")

    descs = {d.key: d for d in FOUNTAIN_TANK_LIGHTS}
    assert set(descs) == {"fountain_clean_tank_light", "fountain_waste_tank_light"}
    assert descs["fountain_clean_tank_light"].led_key == "clean_tank"
    assert descs["fountain_waste_tank_light"].led_key == "dirty_tank"
    for desc in descs.values():
        assert desc.entity_category is None
        assert desc.entity_registry_enabled_default is True

    expected_effects = [
        ("Auto", "auto"),
        ("Solid", 3),
        ("Breathe", 2),
        ("Slow breathe", 7),
        ("Slow blink", 4),
        ("Blink", 1),
        ("Fast blink", 5),
        ("Flash", 6),
    ]
    assert FOUNTAIN_TANK_LED_EFFECTS == [name for name, _ in expected_effects]

    # _add_entities creates both tank lights for a fountain.
    added: list[KibbleFountainTankLight] = []
    fake_entry = SimpleNamespace(
        data={"host": "192.0.2.90", "port": 8765},
        options={},
    )
    fake_coord = SimpleNamespace(
        data=SimpleNamespace(
            state=FeederState.from_json({"serial": "W7H001", "board": "w7h"}),
            led=LedState.from_json({"clean_tank": "auto", "dirty_tank": 0}),
            detected_stack=None,
        ),
        entry=fake_entry,
        last_update_success=True,
    )
    fake_entry.runtime_data = fake_coord
    _add_entities(fake_entry, added.extend)
    assert [e.entity_description.key for e in added] == [
        "fountain_clean_tank_light",
        "fountain_waste_tank_light",
    ]

    clean_ent, waste_ent = added
    assert clean_ent.supported_color_modes == {ColorMode.ONOFF}
    assert clean_ent.color_mode == ColorMode.ONOFF
    assert clean_ent.supported_features == LightEntityFeature.EFFECT
    assert clean_ent.effect_list == FOUNTAIN_TANK_LED_EFFECTS
    assert clean_ent.available is True
    assert clean_ent.is_on is True
    assert clean_ent.effect == "Auto"
    assert waste_ent.is_on is False
    assert waste_ent.effect is None

    # Every hardware mode maps cleanly to is_on + effect.
    for effect_name, wire_mode in expected_effects:
        led = LedState.from_json({"clean_tank": wire_mode, "dirty_tank": wire_mode})
        fake_coord.data = SimpleNamespace(led=led)
        assert clean_ent.is_on is True
        assert clean_ent.effect == effect_name
        assert waste_ent.is_on is True
        assert waste_ent.effect == effect_name

    # Off (0 and "0") -> is_on False, effect None.
    for off_val in (0, "0"):
        fake_coord.data = SimpleNamespace(
            led=SimpleNamespace(clean_tank=off_val, dirty_tank=off_val)
        )
        assert clean_ent.is_on is False
        assert clean_ent.effect is None
        assert waste_ent.is_on is False
        assert waste_ent.effect is None

    # Missing /led payload -> unavailable.
    fake_coord.data = SimpleNamespace(led=None)
    assert clean_ent.available is False
    assert clean_ent.is_on is None
    assert clean_ent.effect is None

    # Wire-level verification of turn_on (default, all 8 effects, case-insensitive) and turn_off.
    class _FakeResp:
        def __init__(self, body):
            self.status = 200
            self._body = body

        async def json(self, content_type=None):
            return self._body

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    class _FakeSession:
        def __init__(self):
            self.calls: list[tuple[str, str, dict]] = []

        def request(self, method: str, url: str, **kwargs):
            payload = kwargs.get("json")
            self.calls.append((method, url, payload))
            body = {"white": "auto", "green": 0, "camera": "auto", "clean_tank": "auto", "dirty_tank": "auto"}
            body.update(payload or {})
            return _FakeResp(body)

    session = _FakeSession()
    client = KibbleClient(session, "192.0.2.90", 8765)
    coord = SimpleNamespace(
        client=client,
        data=None,
        async_set_updated_data=lambda d: None,
        async_request_refresh=AsyncMock(),
        last_update_success=True,
    )
    coord.async_set_fountain_led_mode = MethodType(KibbleCoordinator.async_set_fountain_led_mode, coord)
    clean_ent.coordinator = coord
    waste_ent.coordinator = coord

    # Default turn_on (no effect) -> Solid (3).
    await clean_ent.async_turn_on()
    assert session.calls[-1] == ("POST", "http://192.0.2.90:8765/led", {"clean_tank": 3})

    # All 8 effects on clean_tank and case-insensitive on dirty_tank.
    for effect_name, wire_mode in expected_effects:
        await clean_ent.async_turn_on(**{ATTR_EFFECT: effect_name})
        assert session.calls[-1] == ("POST", "http://192.0.2.90:8765/led", {"clean_tank": wire_mode})

        await waste_ent.async_turn_on(**{ATTR_EFFECT: effect_name.lower()})
        assert session.calls[-1] == ("POST", "http://192.0.2.90:8765/led", {"dirty_tank": wire_mode})

    # turn_off -> 0.
    await clean_ent.async_turn_off()
    assert session.calls[-1] == ("POST", "http://192.0.2.90:8765/led", {"clean_tank": 0})
    await waste_ent.async_turn_off()
    assert session.calls[-1] == ("POST", "http://192.0.2.90:8765/led", {"dirty_tank": 0})

    # Unknown effect raises ServiceValidationError without calling the device.
    calls_before = len(session.calls)
    with pytest.raises(ServiceValidationError):
        await clean_ent.async_turn_on(**{ATTR_EFFECT: "Rainbow"})
    assert len(session.calls) == calls_before


def test_fountain_learned_water_ledger_fields() -> None:
    from kibble.button import FOUNTAIN_BUTTONS
    from kibble.sensor import FOUNTAIN_SENSORS

    raw = {
        "clean_level": "ok",
        "clean_percent": 64,
        "clean_ml": 3216,
        "waste_level": "ok",
        "waste_percent": 61,
        "waste_ml": 1100,
        "waste_flushes": 4,
        "tray_ml": 180,
        "water_calibration": {
            "status": "learning",
            "clean_cycles": 2,
            "waste_cycles": 1,
            "tray_refills": 3,
            "clean_capacity_ml": 5000,
            "waste_capacity_ml": 1800,
            "flow_ml_per_s": 32.5,
            "clean_tracking": True,
            "waste_tracking": False,
        },
    }
    state = fountain.FountainState.from_raw(raw)
    assert state.clean_liters == 3.2
    assert state.waste_liters == 1.1
    assert (state.clean_ml, state.waste_ml, state.tray_ml) == (3216, 1100, 180)

    clean = next(d for d in FOUNTAIN_SENSORS if d.key == "fountain_clean_level").attributes(state)
    assert clean["percent"] == 64
    assert clean["estimated_liters"] == 3.2
    assert clean["estimated_ml"] == 3216
    assert clean["tracking"] is True
    assert clean["tray_ml"] == 180
    assert clean["calibration_status"] == "learning"
    assert clean["clean_cycles"] == 2
    assert clean["flow_ml_per_s"] == 32.5

    waste = next(d for d in FOUNTAIN_SENSORS if d.key == "fountain_waste_level").attributes(state)
    assert waste["tracking"] is False
    assert waste["estimated_ml"] == 1100
    assert waste["flushes_since_empty"] == 4

    # Learned waste capacity replaces the 1.8 L default.
    raw["water_calibration"]["waste_capacity_ml"] = 1650
    state2 = fountain.FountainState.from_raw(raw)
    waste2 = next(d for d in FOUNTAIN_SENSORS if d.key == "fountain_waste_level").attributes(state2)
    assert waste2["capacity_liters"] == 1.65

    # Older firmware: falls back to percent x capacity, no calibration block.
    old = fountain.FountainState.from_raw({"clean_level": "low", "waste_level": "high"})
    assert old.clean_ml is None and old.water_calibration is None
    assert old.clean_liters is not None and old.waste_liters is not None
    attrs = next(d for d in FOUNTAIN_SENSORS if d.key == "fountain_waste_level").attributes(old)
    assert attrs["capacity_liters"] == fountain.WASTE_TANK_LITERS
    assert attrs["tracking"] is None and attrs["calibration_status"] is None

    buttons = {d.key: d for d in FOUNTAIN_BUTTONS}
    for key, action in (
        ("fountain_reset_water_calibration", "reset_water_calibration"),
        ("fountain_clean_tank_refilled", "clean_tank_refilled"),
    ):
        assert buttons[key].action == action
        assert buttons[key].entity_registry_enabled_default is not False
    assert buttons["fountain_reset_water_calibration"].entity_category == "config"
    # A routine "I topped up the tank" tap belongs in Controls, not Configuration.
    assert buttons["fountain_clean_tank_refilled"].entity_category is None


def test_fountain_automation_fields_parse() -> None:
    raw = {
        "flow_mode": "intermittent",
        "flow_on_min": 5,
        "flow_off_min": 20,
        "auto_water_change": True,
        "dnd_from_min": 1320,
        "dnd_till_min": 420,
        "quiet_now": True,
        "sound_enable": False,
        "automation": {
            "last_refill": 1_800_000_000,
            "last_flush": None,
            "next_flush": 1_800_003_600,
            "flush_waiting": "quiet_hours",
            "refill_waiting": "pet_present",
            "refill_paused_until": 1_800_000_900,
            "refills_24h": 3,
        },
        "alerts": ["refill_timeout", "pump_fault"],
    }
    f = fountain.FountainState.from_raw(raw)
    assert f.flow_mode == "intermittent"
    assert "intermittent" in fountain.FLOW_MODES
    assert (f.flow_on_min, f.flow_off_min) == (5, 20)
    assert f.auto_water_change is True
    assert (f.dnd_from_min, f.dnd_till_min, f.quiet_now) == (1320, 420, True)
    assert f.sound_enable is False
    assert f.last_refill == 1_800_000_000 and f.last_flush is None
    assert f.next_flush == 1_800_003_600
    assert f.flush_waiting == "quiet_hours" and f.refill_waiting == "pet_present"
    assert f.refill_paused_until == 1_800_000_900 and f.refills_24h == 3
    assert f.alerts == ("refill_timeout", "pump_fault")
    msg = fountain.alert_message(f.alerts)
    assert msg == (
        "The tray did not fill. Check the clean tank and its hose. "
        "The fountain pump is not running. It may be blocked."
    )


def test_fountain_automation_fields_tolerate_older_firmware() -> None:
    f = fountain.FountainState.from_raw({"board": "w7h", "flow_mode": "smart"})
    assert f.alerts == ()
    assert fountain.alert_message(f.alerts) is None
    for name in (
        "flow_on_min", "flow_off_min", "auto_water_change", "dnd_from_min", "dnd_till_min",
        "quiet_now", "sound_enable", "last_refill", "last_flush", "next_flush",
        "flush_waiting", "refill_waiting", "refill_paused_until", "refills_24h",
    ):
        assert getattr(f, name) is None, name
    # junk is ignored, not guessed at
    g = fountain.FountainState.from_raw(
        {"dnd_from_min": 5000, "automation": {"next_flush": 0, "refills_24h": "x"}, "alerts": "oops"}
    )
    assert g.dnd_from_min is None and g.next_flush is None and g.refills_24h is None
    assert g.alerts == ()


def test_activity_sensor_carries_diagnostic_readings_as_attributes() -> None:
    """The card reads processor temperature / supply voltage from the (enabled) activity
    sensor because the dedicated diagnostic sensors are disabled by default."""
    from kibble import sensor

    desc = next(d for d in sensor.FOUNTAIN_SENSORS if d.key == "fountain_activity")
    f = fountain.FountainState.from_raw(
        {"soc_temp_c": 45.43, "mcu": {"adc_dc_mv": 12345, "cyc_running": False}}
    )
    attrs = desc.attributes(f)
    assert attrs["processor_temperature_c"] == 45.4
    assert attrs["supply_voltage_v"] == 12.35
    assert attrs["deep_clean_stage"] == "idle"
    empty = desc.attributes(fountain.FountainState.from_raw({}))
    assert empty["processor_temperature_c"] is None and empty["supply_voltage_v"] is None


# --- device page wiring: sections, names, icons, versions --------------------------------------

import json as _json
from pathlib import Path as _Path

_COMPONENT = _Path(__file__).parent.parent / "custom_components" / "kibble"
_ICONS = _json.loads((_COMPONENT / "icons.json").read_text())["entity"]
_STRINGS = _json.loads((_COMPONENT / "strings.json").read_text())["entity"]


def test_every_icon_key_names_a_real_translated_entity() -> None:
    for domain, icons in _ICONS.items():
        for key in icons:
            assert key in _STRINGS.get(domain, {}), f"icons.json has {domain}.{key} but strings.json does not"


def test_fountain_entities_that_have_no_device_class_icon_get_one() -> None:
    required = {
        "button": ["fountain_flush", "fountain_turbo_flush", "fountain_drain", "fountain_refill",
                   "fountain_clear_alerts", "fountain_reset_cube", "fountain_reset_lift",
                   "fountain_reset_pump", "fountain_reset_water_calibration",
                   "fountain_clean_tank_refilled", "hopper_1_full", "hopper_2_full", "hopper_full"],
        "switch": ["fountain_child_lock", "fountain_auto_flush", "fountain_auto_refill",
                   "fountain_auto_water_change", "fountain_do_not_disturb", "fountain_beeps",
                   "fountain_drink_detection", "fountain_heater"],
        "number": ["fountain_flush_interval", "fountain_water_change_cycle",
                   "fountain_flow_on_minutes", "fountain_flow_off_minutes"],
        "select": ["fountain_flow_mode", "fountain_flush_intensity"],
        "time": ["fountain_quiet_from", "fountain_quiet_until"],
        "sensor": ["fountain_activity", "fountain_clean_level", "fountain_waste_level",
                   "fountain_clean_percent", "fountain_waste_percent", "fountain_cube_days",
                   "fountain_next_flush", "fountain_last_refill", "controller_firmware"],
        "binary_sensor": ["fountain_tray_installed", "fountain_clean_tank_installed",
                          "fountain_waste_tank_installed", "fountain_problem"],
    }
    for domain, keys in required.items():
        for key in keys:
            assert _ICONS[domain][key]["default"].startswith("mdi:"), f"{domain}.{key}"
    # The three "hopper full" buttons must be tellable apart on the device page.
    assert len({_ICONS["button"][k]["default"] for k in ("hopper_1_full", "hopper_2_full", "hopper_full")}) == 3
    # Beeps shows a muted speaker when off; tank/tray sensors show a "missing" icon.
    assert _ICONS["switch"]["fountain_beeps"]["state"]["off"] == "mdi:volume-off"
    for key in ("fountain_tray_installed", "fountain_clean_tank_installed", "fountain_waste_tank_installed"):
        assert "off" in _ICONS["binary_sensor"][key]["state"]


def test_fountain_names_group_and_use_fountain_wording() -> None:
    def name(domain: str, key: str) -> str:
        return _STRINGS[domain][key]["name"]

    # Controls sort together: Deep clean:*, Tray *.
    assert [name("button", k) for k in ("fountain_deep_clean_start", "fountain_deep_clean_confirm", "fountain_deep_clean_stop")] == [
        "Deep clean: start", "Deep clean: confirm boiling water added", "Deep clean: stop"]
    assert all(name("button", k).startswith("Tray ") for k in ("fountain_flush", "fountain_turbo_flush", "fountain_drain", "fountain_refill"))
    assert "red" not in name("light", "fountain_clean_tank_light").lower()
    # A fountain has drinks and a controller, not meals and a dispenser.
    assert name("sensor", "cat_last_drink") == "{cat_name} last drink"
    assert name("sensor", "cat_drinks_today") == "{cat_name} drinks today"
    assert name("sensor", "controller_firmware") == "Controller firmware"
    assert name("image", "last_detection") != name("sensor", "last_detection")
    # Tank and tray sensors read as physical states, not "Connected".
    for key, on in (("fountain_tray_installed", "Fitted"), ("fountain_clean_tank_installed", "Seated"), ("fountain_waste_tank_installed", "Seated")):
        assert _STRINGS["binary_sensor"][key]["state"] == {"on": on, "off": "Removed"}


def test_fountain_sensor_sections_and_new_percent_sensors() -> None:
    from kibble import binary_sensor, sensor
    from homeassistant.const import EntityCategory

    for key in ("fountain_tray_installed", "fountain_clean_tank_installed", "fountain_waste_tank_installed"):
        desc = next(d for d in binary_sensor.FOUNTAIN_BINARY_SENSORS if d.key == key)
        assert desc.device_class is None
    assert getattr(sensor.KibbleScheduleCardStateSensor, "__attr_entity_category") == EntityCategory.DIAGNOSTIC
    assert getattr(sensor.KibbleScheduleCardStateSensor, "__attr_entity_registry_enabled_default") is False
    assert all(d.entity_category == EntityCategory.DIAGNOSTIC for d in sensor.CALIBRATION_SENSORS)

    state = fountain.FountainState.from_raw({"clean_percent": 61, "waste_percent": 12})
    pct = {d.key: d for d in sensor.FOUNTAIN_SENSORS if d.key.endswith("_percent")}
    assert pct["fountain_clean_percent"].value(state) == 61
    assert pct["fountain_waste_percent"].value(state) == 12
    assert pct["fountain_clean_percent"].native_unit_of_measurement == "%"


def test_device_info_versions_and_wifi_section() -> None:
    from homeassistant.const import EntityCategory

    from kibble import entity, select

    class S:
        firmware = "456"
        build = "265eda9"

    assert entity._software_version(S) == "265eda9 (Petkit 456)"
    S.build = "dev"
    assert entity._software_version(S) == "Petkit 456"
    S.build = ""
    assert entity._software_version(S) == "Petkit 456"
    assert getattr(select.KibbleWifiSelect, "__attr_entity_category") == EntityCategory.CONFIG
