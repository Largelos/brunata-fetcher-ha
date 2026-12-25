"""Base entity and devices."""

from __future__ import annotations

from typing import Any

from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import Meter, RoomValue
from .const import DOMAIN, MANUFACTURER
from .coordinator import BrunataCoordinator
from .models import UnitData
from .names import flat_name, meter_names


def flat_device(coordinator: BrunataCoordinator, unit_id: str) -> DeviceInfo:
    """Return the device of a flat."""
    return DeviceInfo(
        identifiers={(DOMAIN, unit_id)},
        name=flat_name(coordinator.config_entry.options, unit_id),
        manufacturer=MANUFACTURER,
        model="Nutzerportal",
        entry_type=DeviceEntryType.SERVICE,
        configuration_url=coordinator.client.base_url,
    )


def _part(
    coordinator: BrunataCoordinator, unit_id: str, key: str, cost_type: str, room: str
) -> DeviceInfo:
    """Return a device below the one of the flat."""
    kind, suffix = meter_names(Meter(cost_type, True))
    translation_key = f"{kind}_room" if room else kind
    placeholders = {
        "flat": flat_name(coordinator.config_entry.options, unit_id),
        "suffix": suffix,
        "room": room,
    }
    naming: dict[str, Any] = {
        "translation_key": translation_key,
        "translation_placeholders": placeholders,
    }
    text = coordinator.texts.get(f"component.{DOMAIN}.device.{translation_key}.name")
    if text:
        naming = {"name": text.format(**placeholders)}
    return DeviceInfo(
        identifiers={(DOMAIN, f"{unit_id}_{key}")},
        **naming,
        manufacturer=MANUFACTURER,
        model="Nutzerportal",
        entry_type=DeviceEntryType.SERVICE,
        configuration_url=coordinator.client.base_url,
    )


def meter_device(
    coordinator: BrunataCoordinator, unit_id: str, cost_type: str
) -> DeviceInfo:
    """Return the device for all values of a cost type."""
    return _part(coordinator, unit_id, cost_type.lower(), cost_type, "")


def room_device(
    coordinator: BrunataCoordinator, unit_id: str, room: RoomValue
) -> DeviceInfo:
    """Return the device of a room, which can have an area of its own."""
    return _part(coordinator, unit_id, room.key, room.cost_type, room.name)


class BrunataEntity(CoordinatorEntity[BrunataCoordinator]):
    """An entity of a flat."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: BrunataCoordinator,
        unit_id: str,
        key: str,
        device: DeviceInfo | None = None,
    ) -> None:
        """Initialize the entity."""
        super().__init__(coordinator)
        self._unit_id = unit_id
        self._attr_unique_id = f"{unit_id}_{key}"
        self._attr_device_info = device or flat_device(coordinator, unit_id)

    def use_chosen_language(self, platform: str) -> None:
        """Set the name if its language does not follow Home Assistant.

        The translation key stays, because the icon depends on it.
        """
        text = self.coordinator.texts.get(
            f"component.{DOMAIN}.entity.{platform}.{self.translation_key}.name"
        )
        if text and not hasattr(self, "_attr_name"):
            self._attr_name = text.format(**self.translation_placeholders)

    async def async_added_to_hass(self) -> None:
        """Assign the device of a meter or room to its flat.

        The device info cannot do this in all supported versions of Home Assistant:
        ``via_device`` is deprecated, ``via_device_id`` is too new.
        """
        await super().async_added_to_hass()
        registry = dr.async_get(self.hass)
        flat = next(
            device
            for device in dr.async_entries_for_config_entry(
                registry, self.coordinator.config_entry.entry_id
            )
            if (DOMAIN, self._unit_id) in device.identifiers
        )
        if self.device_entry and self.device_entry.id != flat.id:
            registry.async_update_device(self.device_entry.id, via_device_id=flat.id)

    @property
    def unit_data(self) -> UnitData | None:
        """Return the data of the flat."""
        return self.coordinator.data.units.get(self._unit_id)

    @property
    def available(self) -> bool:
        """Month end values stay correct while the portal is down."""
        return self.unit_data is not None
