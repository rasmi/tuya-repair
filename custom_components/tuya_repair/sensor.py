"""Shows what the re-add is doing."""

from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import RepairConfigEntry
from .entity import RepairEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: RepairConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Add the sensor."""
    async_add_entities([ReaddStatus(entry.runtime_data, "status")])


class ReaddStatus(RepairEntity, SensorEntity):
    """Current step."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["signed_out", "watching", "ready_to_pair", "pairing", "joining", "repairing", "failed"]

    @property
    def native_value(self) -> str:
        """The step."""
        return self.manager.status

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """What it is doing, and which devices are off the account or asking to be paired."""
        return {
            "detail": self.manager.detail,
            "removed": [d["name"] for d in self.manager.devices.values() if d["removed"]],
            "asking_to_be_paired": [w.name for w in self.manager.waiting.values()],
        }
