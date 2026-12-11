"""The fountain's quiet hours as two native `time` entities (a real time picker in the UI).

`dnd_from_min` / `dnd_till_min` in `GET /state` are minutes after local midnight (0-1439) on
the device; each entity writes its own key through `POST /fountain/setting`. from == till means
"all day" and from > till crosses midnight -- nothing here enforces an order.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import time
from typing import Callable

from homeassistant.components.time import TimeEntity, TimeEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api import KibbleError
from .coordinator import KibbleConfigEntry
from .entity import KibbleEntity, async_when_data_ready
from .errors import raise_agent_action_failed
from .fountain import FountainState

# Writes are coordinator-mediated and serialised by api.py's own lock.
PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class KibbleFountainTimeDescription(TimeEntityDescription):
    setting_key: str
    minutes: Callable[[FountainState], int | None]


FOUNTAIN_TIMES: tuple[KibbleFountainTimeDescription, ...] = (
    KibbleFountainTimeDescription(
        key="fountain_quiet_from",
        translation_key="fountain_quiet_from",
        setting_key="dnd_from_min",
        entity_category=EntityCategory.CONFIG,
        minutes=lambda f: f.dnd_from_min,
    ),
    KibbleFountainTimeDescription(
        key="fountain_quiet_until",
        translation_key="fountain_quiet_until",
        setting_key="dnd_till_min",
        entity_category=EntityCategory.CONFIG,
        minutes=lambda f: f.dnd_till_min,
    ),
)


async def async_setup_entry(
    hass,
    entry: KibbleConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_when_data_ready(entry, lambda: _add_entities(entry, async_add_entities))


def _add_entities(
    entry: KibbleConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    if not coordinator.data.state.is_fountain:
        return
    async_add_entities(KibbleFountainTime(coordinator, d) for d in FOUNTAIN_TIMES)


class KibbleFountainTime(KibbleEntity, TimeEntity):
    """One end of the fountain's quiet-hours window."""

    entity_description: KibbleFountainTimeDescription

    def __init__(self, coordinator, description: KibbleFountainTimeDescription) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    def _minutes(self) -> int | None:
        return self.entity_description.minutes(self.coordinator.data.fountain)

    @property
    def available(self) -> bool:
        return super().available and self._minutes() is not None

    @property
    def native_value(self) -> time | None:
        minutes = self._minutes()
        if minutes is None:
            return None
        return time(minutes // 60, minutes % 60)

    async def async_set_value(self, value: time) -> None:
        try:
            await self.coordinator.async_set_fountain_setting(
                self.entity_description.setting_key, value.hour * 60 + value.minute
            )
        except KibbleError as err:
            raise_agent_action_failed("Set quiet hours", err)
