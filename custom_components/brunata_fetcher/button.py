"""Buttons of the Brunata Nutzerportal integration."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import CONF_IMPORT_HISTORY, CONF_UNITS, DOMAIN
from .coordinator import BrunataConfigEntry, BrunataCoordinator
from .entity import BrunataEntity

PARALLEL_UPDATES = 1


@dataclass(frozen=True, kw_only=True)
class BrunataButtonDescription(ButtonEntityDescription):
    """Describe a button."""

    press_fn: Callable[[BrunataCoordinator], Awaitable[None]]


REFRESH = BrunataButtonDescription(
    key="refresh",
    translation_key="refresh",
    entity_category=EntityCategory.DIAGNOSTIC,
    press_fn=lambda coordinator: coordinator.async_refresh(),
)
RELOAD_HISTORY = BrunataButtonDescription(
    key="reload_history",
    translation_key="reload_history",
    entity_category=EntityCategory.DIAGNOSTIC,
    press_fn=lambda coordinator: coordinator.async_reload_history(),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BrunataConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Create the buttons. One login fetches all flats, so one set is enough."""
    descriptions = [REFRESH]
    if entry.options[CONF_IMPORT_HISTORY]:
        descriptions.append(RELOAD_HISTORY)
    buttons = [
        BrunataButton(entry.runtime_data, entry.options[CONF_UNITS][0], description)
        for description in descriptions
    ]
    for button in buttons:
        button.use_chosen_language("button")
    wanted = {button.unique_id for button in buttons}
    registry = er.async_get(hass)
    for known in er.async_entries_for_config_entry(registry, entry.entry_id):
        if known.domain == "button" and known.unique_id not in wanted:
            registry.async_remove(known.entity_id)
    async_add_entities(buttons)


class BrunataButton(BrunataEntity, ButtonEntity):
    """A button that fetches data."""

    entity_description: BrunataButtonDescription

    def __init__(
        self,
        coordinator: BrunataCoordinator,
        unit_id: str,
        description: BrunataButtonDescription,
    ) -> None:
        """Initialize the button."""
        super().__init__(coordinator, unit_id, description.key)
        self.entity_description = description

    @property
    def available(self) -> bool:
        """The button must work especially after a failure."""
        return True

    async def async_press(self) -> None:
        """Fetch now and report a failure."""
        await self.entity_description.press_fn(self.coordinator)
        # Nobody waits for the result anymore when Home Assistant stops.
        if not self.coordinator.last_update_success and not self.hass.is_stopping:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="update_failed",
                translation_placeholders={"code": self.coordinator.last_error or "?"},
            )
