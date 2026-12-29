"""Buttons to re-add now, and to test scene repair."""

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import ReaddConfigEntry
from .entity import ReaddEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: ReaddConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Add the buttons."""
    manager = entry.runtime_data
    async_add_entities([ReaddButton(manager, "readd_now"), TestButton(manager, "test_scenes")])


class ReaddButton(ReaddEntity, ButtonEntity):
    """Skips the wait before an automatic re-add."""

    async def async_press(self) -> None:
        """Start now. Progress shows on the status sensor."""
        self.manager.async_readd()


class TestButton(ReaddEntity, ButtonEntity):
    """Creates, changes and deletes a scene that never runs by itself."""

    async def async_press(self) -> None:
        """Run the test. The result is a notification."""
        await self.manager.async_test()
