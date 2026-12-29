"""A button to re-add waiting devices now."""

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import RepairConfigEntry
from .entity import RepairEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: RepairConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Add the button."""
    manager = entry.runtime_data
    async_add_entities([ReaddButton(manager, "readd_now")])


class ReaddButton(RepairEntity, ButtonEntity):
    """Skips the wait before an automatic re-add."""

    async def async_press(self) -> None:
        """Start now. Progress shows on the status sensor."""
        await self.manager.async_readd_all()
