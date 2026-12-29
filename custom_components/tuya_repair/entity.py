"""Shared entity details."""

from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity import Entity

from .const import DOMAIN
from .manager import RepairManager


class RepairEntity(Entity):
    """Base for this integration's entities."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, manager: RepairManager, key: str) -> None:
        """Set up the entity."""
        self.manager = manager
        entry = manager.entry
        self._attr_translation_key = key
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=entry.title,
            entry_type=DeviceEntryType.SERVICE,
        )

    async def async_added_to_hass(self) -> None:
        """Follow status changes."""
        self.async_on_remove(self.manager.listen(self.async_write_ha_state))
