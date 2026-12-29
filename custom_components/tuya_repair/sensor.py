"""Shows what the re-add is doing."""

from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import ReaddConfigEntry
from .entity import ReaddEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: ReaddConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Add the sensor."""
    async_add_entities([ReaddStatus(entry.runtime_data, "status")])


class ReaddStatus(ReaddEntity, SensorEntity):
    """Current step."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["watching", "ready_to_pair", "pairing", "joining", "repairing", "failed"]

    @property
    def native_value(self) -> str:
        """The step."""
        return self.manager.status

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Why it failed, and whether the device can be seen."""
        return {"detail": self.manager.detail, "asking_to_pair_from": self.manager.last_seen}
