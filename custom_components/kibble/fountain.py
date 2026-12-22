"""Pure state parser for the Petkit Eversweet Ultra AI (W7H) water fountain.

Kept free of Home Assistant imports so the parsing logic (tank levels, estimated liter
volumes, water temperature, cycle activity, interlocks, and optional PTC heater state) can
be exercised directly in lightweight unit tests without spinning up HA core.

Wire contract: `librefeed/daemon/src/fountain.rs` (`GET /state` when compiled with
`--features board-w7h`) embeds the decoded UART snapshot from `librefeed/mcu/src/w7h/state.rs`
under `"mcu"`, alongside top-level `"board": "w7h"`, `"drinking"`, `"soc_temp_c"`, and
optional higher-level fields once actuator firmware adds them.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

CLEAN_TANK_LITERS = 5.0
WASTE_TANK_LITERS = 1.8

CLEAN_LEVELS: tuple[str, ...] = ("full", "ok", "low", "empty")
WASTE_LEVELS: tuple[str, ...] = ("empty", "ok", "high", "full")
ACTIVITIES: tuple[str, ...] = (
    "idle",
    "circulating",
    "refilling",
    "draining",
    "flushing",
    "drinking",
)
FLOW_MODES: tuple[str, ...] = ("off", "smart", "intermittent", "continuous")
FLUSH_INTENSITIES: tuple[str, ...] = ("gentle", "standard", "turbo")

_FLUSH_INTENSITY_ALIASES: dict[str, str] = {
    "gentle": "gentle",
    "mild": "gentle",
    "soft": "gentle",
    "low": "gentle",
    "0": "gentle",
    "standard": "standard",
    "default": "standard",
    "normal": "standard",
    "medium": "standard",
    "1": "standard",
    "turbo": "turbo",
    "deep": "turbo",
    "strong": "turbo",
    "high": "turbo",
    "2": "turbo",
}

# Plain-language sentence for each alert code the fountain firmware can raise
# (`GET /state` -> `alerts`). Shown by `binary_sensor.fountain_problem` (`binary_sensor.py` `KibbleProblemSensor`).
ALERT_MESSAGES: dict[str, str] = {
    "refill_timeout": "The tray did not fill. Check the clean tank and its hose.",
    "refill_frequent": "The tray keeps needing water. Check for a leak.",
    "lift_fault": "The drain valve did not move.",
    "pump_fault": "The fountain pump is not running. It may be blocked.",
}

_CLEAN_PERCENT_BY_LEVEL: dict[str, int] = {
    "full": 88,
    "ok": 55,
    "low": 16,
    "empty": 0,
}

_WASTE_PERCENT_BY_LEVEL: dict[str, int] = {
    "empty": 8,
    "ok": 45,
    "high": 78,
    "full": 96,
}

_FLOW_MODE_ALIASES: dict[str, str] = {
    "off": "off",
    "0": "off",
    "paused": "off",
    "smart": "smart",
    "1": "smart",
    "intermittent": "intermittent",
    "continuous": "continuous",
    "flow": "continuous",
    "normal": "continuous",
    "2": "continuous",
}


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def _as_int(value: Any) -> int | None:
    num = _as_float(value)
    return int(round(num)) if num is not None else None


def _as_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("1", "true", "on", "yes"):
            return True
        if low in ("0", "false", "off", "no"):
            return False
    return None


def _as_epoch(value: Any) -> int | None:
    """A unix-seconds timestamp, or None for null / absent / non-positive."""
    num = _as_int(value)
    return num if num is not None and num > 0 else None


def _as_minute_of_day(value: Any) -> int | None:
    num = _as_int(value)
    return num if num is not None and 0 <= num <= 1439 else None


def _as_str(value: Any) -> str | None:
    return value.strip().lower() if isinstance(value, str) and value.strip() else None


def _parse_alerts(value: Any) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(a for a in (_as_str(item) for item in value) if a)


def alert_message(alerts: tuple[str, ...]) -> str | None:
    """One plain sentence per active alert, joined; unknown codes are described generically."""
    if not alerts:
        return None
    return " ".join(
        ALERT_MESSAGES.get(code, f"The fountain reported a problem ({code}).") for code in alerts
    )


def _hall_at(hall: Any, index: int) -> int | None:
    if isinstance(hall, (list, tuple)) and 0 <= index < len(hall):
        return _as_int(hall[index])
    return None


def _parse_clean_level(raw: dict[str, Any], mcu: dict[str, Any]) -> str | None:
    explicit = raw.get("clean_level")
    if isinstance(explicit, str):
        norm = explicit.strip().lower()
        if norm in CLEAN_LEVELS:
            return norm
        if norm in ("good", "normal"):
            return "ok"
    # On W7H, `hall[0]` (CLEAN_BUKET_WATER_LVL_H) & `hall[1]` (CLEAN_BUKET_WATER_LVL_L) are
    # the 5 L clean water tank floats. `water_lvl_min`/`water_lvl_low`/`water_lvl_high` are
    # the drinking tray's capacitive sensors (they go to 0 every time the tray drains!).
    hall = mcu.get("hall")
    clean_high = _hall_at(hall, 0)
    clean_low = _hall_at(hall, 1)
    if clean_high is None and clean_low is None:
        return None
    if clean_low == 0:
        return "empty"
    if clean_high == 1:
        return "full"
    if clean_low == 1:
        return "ok"
    return "low"


def _parse_waste_level(raw: dict[str, Any], mcu: dict[str, Any]) -> str | None:
    explicit = raw.get("waste_level")
    if isinstance(explicit, str):
        norm = explicit.strip().lower()
        if norm in WASTE_LEVELS:
            return norm
        if norm in ("good", "normal", "low"):
            return "ok"
    hall = mcu.get("hall")
    sewage_high = _hall_at(hall, 4)
    if sewage_high is None:
        return None
    return "full" if sewage_high == 1 else "empty"


def _parse_activity(raw: dict[str, Any], mcu: dict[str, Any], drinking: bool) -> str:
    explicit = raw.get("activity")
    if isinstance(explicit, str):
        norm = explicit.strip().lower()
        if norm in ACTIVITIES:
            return norm
    if drinking:
        return "drinking"
    adc_valve = _as_int(mcu.get("adc_valve")) or 0
    adc_rep = _as_int(mcu.get("adc_rep")) or 0
    adc_cyc = _as_int(mcu.get("adc_cyc")) or 0
    cyc_running = _as_bool(mcu.get("cyc_running"))
    if adc_valve >= 100 and adc_rep >= 100:
        return "flushing"
    if adc_valve >= 100:
        return "draining"
    if adc_rep >= 100:
        return "refilling"
    if cyc_running is True or adc_cyc >= 100:
        return "circulating"
    return "idle"


def _parse_flow_mode(raw: dict[str, Any], config: dict[str, Any]) -> str | None:
    for candidate in (raw.get("flow_mode"), config.get("flow_mode"), config.get("mode")):
        if candidate is None:
            continue
        mapped = _FLOW_MODE_ALIASES.get(str(candidate).strip().lower())
        if mapped is not None:
            return mapped
    return None


def _parse_flush_intensity(raw: dict[str, Any], config: dict[str, Any]) -> str | None:
    for candidate in (
        raw.get("flush_intensity"),
        config.get("flush_intensity"),
        config.get("flushIntensity"),
    ):
        if candidate is None:
            continue
        mapped = _FLUSH_INTENSITY_ALIASES.get(str(candidate).strip().lower())
        if mapped is not None:
            return mapped
    return None


@dataclass(frozen=True, slots=True)
class FountainState:
    """Normalized state for a Petkit Eversweet Ultra AI (W7H) water fountain."""

    clean_level: str | None
    clean_percent: int | None
    clean_liters: float | None
    waste_level: str | None
    waste_percent: int | None
    waste_liters: float | None
    water_temp_c: float | None
    activity: str
    flow_mode: str | None
    drinking: bool
    tray_installed: bool | None
    clean_tank_installed: bool | None
    waste_tank_installed: bool | None
    child_lock: bool | None
    heater_installed: bool | None
    heater_enabled: bool | None
    heating: bool
    target_temp_c: int | None
    cube_days_left: int | None
    soc_temp_c: float | None
    auto_flush: bool | None = None
    auto_refill: bool | None = None
    flush_intensity: str | None = None
    flush_interval_hours: int | None = None
    water_change_cycle_days: int | None = None
    do_not_disturb: bool | None = None
    drink_detection: bool | None = None
    dc_voltage_v: float | None = None
    deep_clean_stage: str = "idle"
    deep_clean_remaining_s: int = 0
    waste_flushes: int | None = None
    clean_ml: int | None = None
    waste_ml: int | None = None
    tray_ml: int | None = None
    water_calibration: dict[str, Any] | None = None
    flow_on_min: int | None = None
    flow_off_min: int | None = None
    auto_water_change: bool | None = None
    dnd_from_min: int | None = None
    dnd_till_min: int | None = None
    quiet_now: bool | None = None
    sound_enable: bool | None = None
    last_refill: int | None = None
    last_flush: int | None = None
    next_flush: int | None = None
    flush_waiting: str | None = None
    refill_waiting: str | None = None
    refill_paused_until: int | None = None
    refills_24h: int | None = None
    #: Unix time of the last splash visit (a cat playing in the tray) and until when the refill
    #: waits for the cat to stay away because of it (`splash_guard` in `refill_waiting`).
    last_splash: int | None = None
    splash_guard_until: int | None = None
    alerts: tuple[str, ...] = ()

    @classmethod
    def from_raw(
        cls, raw: dict[str, Any], config: dict[str, Any] | None = None
    ) -> FountainState:
        cfg = config or {}
        mcu = raw.get("mcu") if isinstance(raw.get("mcu"), dict) else {}
        hall = mcu.get("hall")

        drinking = bool(raw.get("drinking"))
        clean_level = _parse_clean_level(raw, mcu)
        waste_level = _parse_waste_level(raw, mcu)

        clean_pct = _as_int(raw.get("clean_percent"))
        if clean_pct is None and clean_level is not None:
            clean_pct = _CLEAN_PERCENT_BY_LEVEL[clean_level]
        if clean_pct is not None:
            clean_pct = max(0, min(100, clean_pct))

        waste_pct = _as_int(raw.get("waste_percent"))
        if waste_pct is None and waste_level is not None:
            waste_pct = _WASTE_PERCENT_BY_LEVEL[waste_level]
        if waste_pct is not None:
            waste_pct = max(0, min(100, waste_pct))

        clean_ml = _as_int(raw.get("clean_ml"))
        waste_ml = _as_int(raw.get("waste_ml"))
        tray_ml = _as_int(raw.get("tray_ml"))
        if clean_ml is not None:
            clean_ml = max(0, clean_ml)
        if waste_ml is not None:
            waste_ml = max(0, waste_ml)
        if tray_ml is not None:
            tray_ml = max(0, tray_ml)
        cal_raw = raw.get("water_calibration")
        water_calibration = cal_raw if isinstance(cal_raw, dict) else None

        if clean_ml is not None:
            clean_liters = round(clean_ml / 1000.0, 1)
        elif clean_pct is not None:
            clean_liters = round((clean_pct / 100.0) * CLEAN_TANK_LITERS, 1)
        else:
            clean_liters = None
        if waste_ml is not None:
            waste_liters = round(waste_ml / 1000.0, 1)
        elif waste_pct is not None:
            waste_liters = round((waste_pct / 100.0) * WASTE_TANK_LITERS, 1)
        else:
            waste_liters = None

        water_temp = _as_float(
            raw.get("water_temp_c")
            if raw.get("water_temp_c") is not None
            else mcu.get("water_temp_c")
            if mcu.get("water_temp_c") is not None
            else mcu.get("heat_real_temp")
        )
        if water_temp is not None:
            water_temp = round(water_temp, 1)

        tray_installed = _as_bool(raw.get("tray_installed"))
        if tray_installed is None:
            tray_h = _hall_at(hall, 9)
            if tray_h is not None:
                tray_installed = tray_h == 1

        # No sensor tells whether the clean tank is seated (a removed tank reads like a full one,
        # 2026-12-11); hall[2]/[3] are the WASTE tank's lock lever. Only a firmware value counts.
        clean_installed = _as_bool(raw.get("clean_tank_installed"))

        waste_installed = _as_bool(raw.get("waste_tank_installed"))
        if waste_installed is None:
            l_sw = _hall_at(hall, 5)
            r_sw = _hall_at(hall, 6)
            if l_sw is not None and r_sw is not None:
                waste_installed = l_sw == 1 and r_sw == 1

        child_lock = _as_bool(
            raw.get("child_lock") if "child_lock" in raw else cfg.get("child_lock")
        )

        heat_install_raw = (
            raw.get("heater_installed")
            if "heater_installed" in raw
            else mcu.get("heat_install")
        )
        heater_installed = _as_bool(heat_install_raw)

        heater_enabled = _as_bool(
            raw.get("heater_enabled")
            if "heater_enabled" in raw
            else cfg.get("heater_enabled")
        )

        heat_state = _as_int(mcu.get("heat_state"))
        adc_ptc = _as_int(mcu.get("adc_ptc")) or 0
        heating_explicit = _as_bool(raw.get("heating"))
        heating = (
            heating_explicit
            if heating_explicit is not None
            else bool((heat_state is not None and heat_state > 0) or adc_ptc >= 50)
        )

        target_temp = _as_int(
            raw.get("target_temp_c")
            if "target_temp_c" in raw
            else cfg.get("target_temp_c")
        )
        cube_days = _as_int(
            raw.get("cube_days_left")
            if "cube_days_left" in raw
            else cfg.get("cube_days_left")
        )
        soc_temp = _as_float(raw.get("soc_temp_c"))
        if soc_temp is not None:
            soc_temp = round(soc_temp, 1)

        adc_dc_mv = _as_float(mcu.get("adc_dc_mv"))
        dc_voltage_v = round(adc_dc_mv / 1000.0, 2) if adc_dc_mv is not None and adc_dc_mv > 0 else None

        auto_flush = _as_bool(
            raw.get("auto_flush") if "auto_flush" in raw else cfg.get("auto_flush", cfg.get("autoFlush"))
        )
        auto_refill = _as_bool(
            raw.get("auto_refill") if "auto_refill" in raw else cfg.get("auto_refill", cfg.get("addWaterSwitch"))
        )
        flush_interval_hours = _as_int(
            raw.get("flush_interval_hours")
            if "flush_interval_hours" in raw
            else cfg.get("flush_interval_hours", cfg.get("flushCycle"))
        )
        water_change_cycle_days = _as_int(
            raw.get("water_change_cycle_days")
            if "water_change_cycle_days" in raw
            else cfg.get("water_change_cycle_days", cfg.get("waterChangeCycle"))
        )
        do_not_disturb = _as_bool(
            raw.get("do_not_disturb")
            if "do_not_disturb" in raw
            else cfg.get("do_not_disturb", cfg.get("disturbMode", cfg.get("tone_mode")))
        )
        drink_detection = _as_bool(
            raw.get("drink_detection")
            if "drink_detection" in raw
            else cfg.get("drink_detection", cfg.get("drinkDetection"))
        )
        deep_clean_stage_raw = raw.get("deep_clean_stage")
        deep_clean_stage = (
            deep_clean_stage_raw.strip().lower()
            if isinstance(deep_clean_stage_raw, str) and deep_clean_stage_raw.strip()
            else "idle"
        )
        deep_clean_remaining_s = max(0, _as_int(raw.get("deep_clean_remaining_s")) or 0)

        automation = raw.get("automation") if isinstance(raw.get("automation"), dict) else {}
        refills_24h = _as_int(automation.get("refills_24h"))

        return cls(
            clean_level=clean_level,
            clean_percent=clean_pct,
            clean_liters=clean_liters,
            waste_level=waste_level,
            waste_percent=waste_pct,
            waste_liters=waste_liters,
            water_temp_c=water_temp,
            activity=_parse_activity(raw, mcu, drinking),
            flow_mode=_parse_flow_mode(raw, cfg),
            drinking=drinking,
            tray_installed=tray_installed,
            clean_tank_installed=clean_installed,
            waste_tank_installed=waste_installed,
            child_lock=child_lock,
            heater_installed=heater_installed,
            heater_enabled=heater_enabled,
            heating=heating,
            target_temp_c=target_temp,
            cube_days_left=cube_days,
            soc_temp_c=soc_temp,
            auto_flush=auto_flush,
            auto_refill=auto_refill,
            flush_intensity=_parse_flush_intensity(raw, cfg),
            flush_interval_hours=flush_interval_hours,
            water_change_cycle_days=water_change_cycle_days,
            do_not_disturb=do_not_disturb,
            drink_detection=drink_detection,
            dc_voltage_v=dc_voltage_v,
            deep_clean_stage=deep_clean_stage,
            deep_clean_remaining_s=deep_clean_remaining_s,
            waste_flushes=_as_int(raw.get("waste_flushes")),
            clean_ml=clean_ml,
            waste_ml=waste_ml,
            tray_ml=tray_ml,
            water_calibration=water_calibration,
            flow_on_min=_as_int(raw.get("flow_on_min")),
            flow_off_min=_as_int(raw.get("flow_off_min")),
            auto_water_change=_as_bool(raw.get("auto_water_change")),
            dnd_from_min=_as_minute_of_day(raw.get("dnd_from_min")),
            dnd_till_min=_as_minute_of_day(raw.get("dnd_till_min")),
            quiet_now=_as_bool(raw.get("quiet_now")),
            sound_enable=_as_bool(raw.get("sound_enable")),
            last_refill=_as_epoch(automation.get("last_refill")),
            last_flush=_as_epoch(automation.get("last_flush")),
            next_flush=_as_epoch(automation.get("next_flush")),
            flush_waiting=_as_str(automation.get("flush_waiting")),
            refill_waiting=_as_str(automation.get("refill_waiting")),
            refill_paused_until=_as_epoch(automation.get("refill_paused_until")),
            refills_24h=max(0, refills_24h) if refills_24h is not None else None,
            last_splash=_as_epoch(automation.get("last_splash")),
            splash_guard_until=_as_epoch(automation.get("splash_guard_until")),
            alerts=_parse_alerts(raw.get("alerts")),
        )


def water_calibration_attributes(f: FountainState) -> dict[str, Any]:
    """Learned-water-ledger details for the tank sensors (empty on older firmware)."""
    cal = f.water_calibration or {}
    return {
        "calibration_status": cal.get("status"),
        "clean_cycles": _as_int(cal.get("clean_cycles")),
        "waste_cycles": _as_int(cal.get("waste_cycles")),
        "tray_refills": _as_int(cal.get("tray_refills")),
        "flow_ml_per_s": _as_float(cal.get("flow_ml_per_s")),
    }


def waste_capacity_liters(f: FountainState) -> float:
    cap = _as_int((f.water_calibration or {}).get("waste_capacity_ml"))
    return round(cap / 1000.0, 2) if cap else WASTE_TANK_LITERS
