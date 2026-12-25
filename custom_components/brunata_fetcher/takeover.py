"""Replace the MQTT entities of the "Brunata Fetcher" add-ons.

There are two of them: the original one and the version of Christoph Hornung,
which has more sensors. Both use the same unique ids.

Home Assistant stores history and long-term statistics by entity id. New
sensors that get the entity ids of the add-on therefore continue them.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Collection
from dataclasses import dataclass
import logging
import re

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir

from .const import CONF_TAKE_OVER, CONF_TOOK_OVER, DOMAIN, ISSUE_ADDON_ACTIVE

_LOGGER = logging.getLogger(__name__)
_POLL_SECONDS = 0.25

_PREFIX = "brunata_fetcher_"
# Name in the add-on -> suffix of the unique id here.
_REPLACEMENTS = {
    "heizung": "hz01_kwh",
    "kaltwasser": "kw01_native",
    "warmwasser": "ww01_kwh",
    "last_update": "data_as_of",
    "last_portal_query": "last_success",
    "heizung_wb": "hz01_kwh_adjusted",
    "heizung_vs_avg": "hz01_kwh_property_percent",
    "kaltwasser_vs_avg": "kw01_native_property_percent",
    "kaltwasser_vs_avg_month": "kw01_native_property_percent_month",
    "warmwasser_vs_avg": "ww01_kwh_property_percent",
}
_ROOM = re.compile(r"heizung_(?P<room>.+?)(?P<adjusted>_wb)?")
_TOPICS = (
    "homeassistant/{platform}/brunata_fetcher/{name}/config",
    "brunata_fetcher/{platform}/{name}/state",
)


def room_slug(name: str) -> str:
    """Convert the name of a room like the add-on does."""
    text = name.lower()
    for old, new in (("ü", "ue"), ("ä", "ae"), ("ö", "oe"), ("ß", "ss")):
        text = text.replace(old, new)
    return re.sub(r"[^a-z0-9]+", "_", text).strip("_")


@dataclass(frozen=True, slots=True)
class AddonEntity:
    """An entity created by an add-on."""

    name: str
    entry: er.RegistryEntry

    def replacement(self, rooms: dict[str, str]) -> str | None:
        """Return the suffix of the unique id that replaces it.

        ``rooms`` maps the converted name of a room to its key.
        """
        if self.entry.domain != "sensor":
            return None
        if suffix := _REPLACEMENTS.get(self.name):
            return suffix
        if (match := _ROOM.fullmatch(self.name)) and (key := rooms.get(match["room"])):
            return f"{key}_adjusted" if match["adjusted"] else f"{key}_kwh"
        return None


def find_addon_entities(hass: HomeAssistant) -> list[AddonEntity]:
    """Return the entities the add-ons have created through MQTT."""
    order = list(_REPLACEMENTS)
    found = [
        AddonEntity(entry.unique_id.removeprefix(_PREFIX), entry)
        for config_entry in hass.config_entries.async_entries("mqtt")
        for entry in er.async_entries_for_config_entry(
            er.async_get(hass), config_entry.entry_id
        )
        if entry.unique_id.startswith(_PREFIX)
    ]
    return sorted(
        found,
        key=lambda entity: (
            order.index(entity.name) if entity.name in order else len(order),
            entity.name,
        ),
    )


@callback
def async_check_addon(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Tell the user if an add-on has created its entities again."""
    issue_id = f"{ISSUE_ADDON_ACTIVE}_{entry.entry_id}"
    # While CONF_TAKE_OVER is set, a restart removes the entities once more.
    if (
        entry.data.get(CONF_TOOK_OVER)
        and not entry.data.get(CONF_TAKE_OVER)
        and find_addon_entities(hass)
    ):
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_ADDON_ACTIVE,
        )
    else:
        ir.async_delete_issue(hass, DOMAIN, issue_id)


@callback
def async_watch_addon(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Notice immediately when an add-on creates or loses its entities."""

    @callback
    def _changed(event: Event[er.EventEntityRegistryUpdatedData]) -> None:
        if event.data["action"] == "create":
            new = er.async_get(hass).async_get(event.data["entity_id"])
            if not new or not new.unique_id.startswith(_PREFIX):
                return
        elif event.data["action"] != "remove" or not ir.async_get(hass).async_get_issue(
            DOMAIN, f"{ISSUE_ADDON_ACTIVE}_{entry.entry_id}"
        ):
            return
        async_check_addon(hass, entry)

    entry.async_on_unload(
        hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, _changed)
    )
    async_check_addon(hass, entry)


async def _async_clear_topics(hass: HomeAssistant, entity: AddonEntity) -> None:
    """Delete the retained messages, otherwise MQTT creates the entity again."""
    from homeassistant.components import mqtt  # noqa: PLC0415

    for topic in _TOPICS:
        await mqtt.async_publish(
            hass,
            topic.format(platform=entity.entry.domain, name=entity.name),
            "",
            qos=1,
            retain=True,
        )


async def _async_wait_until(condition: Callable[[], bool]) -> None:
    """Wait a few seconds for something that other integrations do."""
    for _ in range(20):
        if condition():
            return
        await asyncio.sleep(_POLL_SECONDS)


def _room_area(hass: HomeAssistant, entry: er.RegistryEntry) -> str | None:
    """Return the area of a room. One add-on has a device for each of them."""
    if not entry.device_id or "_heizung_" not in entry.unique_id:
        return None
    device = dr.async_get(hass).async_get(entry.device_id)
    return device.area_id if device else None


async def async_take_over(
    hass: HomeAssistant,
    entry: ConfigEntry,
    unit_id: str,
    wanted: Collection[str],
    rooms: dict[str, str],
) -> dict[str, str]:
    """Remove the entities of the add-on and reserve their entity ids.

    This may run again after a restart. Entities that exist already stay as they are.

    ``wanted`` contains the unique ids that will be created. Returns the areas of
    the rooms, because the new devices do not exist yet.
    """
    registry = er.async_get(hass)
    entities = find_addon_entities(hass)
    # Devices disappear together with their entities.
    old_areas = {
        entity.entry.entity_id: _room_area(hass, entity.entry) for entity in entities
    }
    if "mqtt" in hass.config.components:
        try:
            for entity in entities:
                await _async_clear_topics(hass, entity)
        except HomeAssistantError as err:
            _LOGGER.warning(
                "Could not delete the add-on's MQTT discovery messages: %s", err
            )
        # MQTT removes the entities itself as soon as it gets the messages.
        await _async_wait_until(lambda: not find_addon_entities(hass))
    for entity in find_addon_entities(hass):
        registry.async_remove(entity.entry.entity_id)
    # An entity id cannot be used again before the old state is gone.
    await _async_wait_until(
        lambda: not any(hass.states.get(item.entry.entity_id) for item in entities)
    )

    areas: dict[str, str] = {}
    for entity in entities:
        old = entity.entry
        suffix = entity.replacement(rooms)
        unique_id = f"{unit_id}_{suffix}"
        if suffix is None or unique_id not in wanted:
            continue
        if registry.async_get_entity_id(old.domain, DOMAIN, unique_id):
            continue
        new = registry.async_get_or_create(
            old.domain,
            DOMAIN,
            unique_id,
            suggested_object_id=old.entity_id.partition(".")[2],
            config_entry=entry,
            disabled_by=old.disabled_by,
            hidden_by=old.hidden_by,
        )
        registry.async_update_entity(
            new.entity_id,
            name=old.name,
            icon=old.icon,
            area_id=old.area_id,
            labels=old.labels,
        )
        if area_id := old_areas[old.entity_id]:
            room_key = suffix.removesuffix("_adjusted").removesuffix("_kwh")
            areas[f"{unit_id}_{room_key}"] = area_id
        if new.entity_id != old.entity_id:
            _LOGGER.warning(
                "%s is still in use, created %s", old.entity_id, new.entity_id
            )
    return areas
