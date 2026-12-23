"""Sends a phone notice to the entry's own `notify.*` service (the `notify_service` option)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .const import CONF_NOTIFY_SERVICE, DEFAULT_NOTIFY_SERVICE

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant


def notify_service(entry: ConfigEntry) -> str:
    return (entry.options.get(CONF_NOTIFY_SERVICE) or DEFAULT_NOTIFY_SERVICE).strip()


async def async_send_phone_notice(
    hass: HomeAssistant, entry: ConfigEntry, title: str, message: str
) -> bool:
    """True once the notify service was called; False while there is no such service (it does not
    exist, or its integration has not started yet)."""
    domain, _, name = notify_service(entry).partition(".")
    if not name or not hass.services.has_service(domain, name):
        return False
    await hass.services.async_call(domain, name, {"title": title, "message": message}, blocking=False)
    return True
