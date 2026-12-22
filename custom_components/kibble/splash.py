"""One phone notice per splash session -- when a cat plays in the fountain's tray water.

The fountain's firmware (`librefeed/daemon/src/automation.rs`) recognises play from the tray
level and reports the visit as class `play` (docs/43-fountain-automation.md). `ingest.py` stores it
as a visit with `played` set, and tells this notifier. A *session* is a run of play visits with
less than `SESSION_GAP_S` between them: the first visit of a session sends one notice, the rest
stay silent however long the cat keeps playing, and a visit after a long enough gap is a new
session with its own notice.

The notice waits `NAME_DELAY_S` so the identity engine has had a go at the visit's photos; it
names the cat when it knows (a visit of two known cats names both) and says "A cat" otherwise.
Nothing is sent for a visit older than `FRESH_S` (a restart re-reads the journal), when the option
is off, or when the notify service does not exist.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from .const import (
    CONF_NOTIFY_SERVICE,
    CONF_SPLASH_NOTIFY,
    DEFAULT_NOTIFY_SERVICE,
    DEFAULT_SPLASH_NOTIFY,
)

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import CALLBACK_TYPE, HomeAssistant

    from .store import KibbleStore

_LOGGER = logging.getLogger(__name__)

#: A splash session ends after this long without a play visit.
SESSION_GAP_S = 30 * 60
#: A play visit that ended longer ago than this never notifies (startup re-ingest, late poll).
FRESH_S = 10 * 60
#: How long to wait for the identity engine before naming the cat.
NAME_DELAY_S = 20.0


class SplashSessions:
    """Pure session bookkeeping: which play visits open a new session."""

    def __init__(self) -> None:
        self._last_activity: int | None = None

    def is_new_session(self, activity_ts: int) -> bool:
        """Record a play visit at `activity_ts` (unix s); True if it opens a new session.

        Re-seeing the same visit (it is re-polled while open and after) is never new, and a visit
        reported out of order cannot reopen a finished session."""
        last = self._last_activity
        self._last_activity = activity_ts if last is None else max(last, activity_ts)
        return last is None or activity_ts - last > SESSION_GAP_S


def message_for(names: list[str]) -> str:
    """The notice text for the cats found on the visit."""
    if not names:
        who = "A cat is"
    elif len(names) == 1:
        who = f"{names[0]} is"
    else:
        who = f"{', '.join(names[:-1])} and {names[-1]} are"
    return f"{who} playing in the fountain water"


class SplashNotifier:
    """Sends the notice; options are read when it is sent, so changing them needs no reload."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        store: KibbleStore,
        *,
        schedule: Callable[..., CALLBACK_TYPE] | None = None,
        now: Callable[[], float] = time.time,
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._store = store
        self._sessions = SplashSessions()
        self._schedule = schedule
        self._now = now
        self._pending: list[CALLBACK_TYPE] = []

    @property
    def enabled(self) -> bool:
        return bool(self._entry.options.get(CONF_SPLASH_NOTIFY, DEFAULT_SPLASH_NOTIFY))

    def observe(self, event_uid: str, activity_ts: int) -> None:
        """A play visit (its latest activity time) was ingested."""
        if not self._sessions.is_new_session(activity_ts):
            return
        if not self.enabled or self._now() - activity_ts > FRESH_S:
            return
        schedule = self._schedule
        if schedule is None:
            from homeassistant.helpers.event import async_call_later

            schedule = async_call_later

        async def _send(_when: Any) -> None:
            await self.async_send(event_uid)

        self._pending.append(schedule(self._hass, NAME_DELAY_S, _send))

    async def async_send(self, event_uid: str) -> bool:
        """Send the notice for the visit now; True if the notify service was called."""
        if not self.enabled:
            return False
        service = (self._entry.options.get(CONF_NOTIFY_SERVICE) or DEFAULT_NOTIFY_SERVICE).strip()
        domain, _, name = service.partition(".")
        if not name or not self._hass.services.has_service(domain, name):
            _LOGGER.warning("Splash notice not sent: no service %s", service)
            return False
        try:
            names = await self._store.async_event_cat_names(event_uid)
        except Exception:  # noqa: BLE001 -- a lookup failure must not lose the notice
            _LOGGER.exception("Could not look up the cat for splash visit %s", event_uid)
            names = []
        await self._hass.services.async_call(
            domain, name, {"title": "Fountain", "message": message_for(names)}, blocking=False
        )
        return True

    def cancel(self) -> None:
        """Drop notices still waiting for the name delay (the entry is unloading)."""
        pending, self._pending = self._pending, []
        for unsub in pending:
            unsub()
