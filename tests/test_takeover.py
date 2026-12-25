"""Tests for the migration from the add-on."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import json
from typing import Any
from unittest.mock import patch

from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import SOURCE_USER
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
import pytest

from custom_components.brunata_fetcher.const import (
    CONF_EXTRAS,
    CONF_IMPORT_HISTORY,
    CONF_METERS,
    CONF_PORTAL,
    CONF_REWRITE_STATISTICS,
    CONF_SCAN_INTERVAL_HOURS,
    CONF_TAKE_OVER,
    CONF_TOOK_OVER,
    DOMAIN,
)
from custom_components.brunata_fetcher.coordinator import storage
from custom_components.brunata_fetcher.takeover import find_addon_entities

from .common import (
    MockConfigEntry,
    MqttMockHAClient,
    async_fire_mqtt_message,
    async_fire_time_changed,
    async_wait_recording_done,
)
from .conftest import ALL_METERS, in_sections
from .fake_portal import EMAIL, PASSWORD, UNIT, FakePortal
from .recorder import compile_hour, monthly, rows, run_timers

HEATING = "sensor.brudirekt_heizung"
DEVICE = {
    "identifiers": ["brunata_fetcher"],
    "name": "BRUdirekt",
    "manufacturer": "BRUNATA-METRONA",
    "model": "Nutzerportal Scraper",
}
SENSORS = {
    "heizung": ("Heizung", "kWh", "energy"),
    "kaltwasser": ("Kaltwasser", "m³", "water"),
    "warmwasser": ("Warmwasser", "kWh", "energy"),
}


@pytest.fixture
def expected_lingering_timers() -> bool:
    """MQTT keeps a timer for its subscriptions."""
    return True


async def _start_addon(hass: HomeAssistant, values: dict[str, float]) -> None:
    """Publish the same messages as version 0.2.1 of the add-on."""
    for slug, (name, unit, device_class) in SENSORS.items():
        await _discover(
            hass,
            "sensor",
            slug,
            {
                "name": name,
                "unit_of_measurement": unit,
                "device_class": device_class,
                "state_class": "total_increasing",
            },
        )
    await _discover(hass, "sensor", "last_update", {"name": "Letztes Update"})
    for slug, name in (
        ("last_portal_query", "Letzte Portal-Abfrage"),
        ("next_portal_query", "Naechste Portal-Abfrage"),
    ):
        await _discover(
            hass, "sensor", slug, {"name": name, "device_class": "timestamp"}
        )
    await _discover(
        hass,
        "binary_sensor",
        "portal_query_problem",
        {"name": "Portal-Abfrage Problem", "device_class": "problem"},
    )
    await _publish(hass, values)


async def _discover(
    hass: HomeAssistant, platform: str, slug: str, config: dict[str, Any]
) -> None:
    async_fire_mqtt_message(
        hass,
        f"homeassistant/{platform}/brunata_fetcher/{slug}/config",
        json.dumps(
            {
                "unique_id": f"brunata_fetcher_{slug}",
                "state_topic": f"brunata_fetcher/{platform}/{slug}/state",
                "device": DEVICE,
                **config,
            }
        ),
    )
    await hass.async_block_till_done()


async def _publish(hass: HomeAssistant, values: dict[str, float]) -> None:
    for slug, value in values.items():
        async_fire_mqtt_message(
            hass, f"brunata_fetcher/sensor/{slug}/state", str(value)
        )
    await hass.async_block_till_done()


@pytest.fixture
def broker(hass: HomeAssistant, mqtt_mock: MqttMockHAClient) -> dict[str, str]:
    """Let the broker send published messages back to Home Assistant."""
    published: dict[str, str] = {}

    async def publish(
        topic: str, payload: str | None, qos: int, retain: bool, **_: Any
    ) -> None:
        assert retain
        payload = payload or ""
        published[topic] = payload
        async_fire_mqtt_message(hass, topic, payload, retain=False)

    mqtt_mock.async_publish.side_effect = publish
    return published


async def _to_takeover(
    hass: HomeAssistant, meters: list[str] | None = None
) -> dict[str, Any]:
    """Run the setup dialog until it asks about the add-on."""
    flow = hass.config_entries.flow
    result = await flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await flow.async_configure(result["flow_id"], {CONF_PORTAL: "munich"})
    result = await flow.async_configure(
        result["flow_id"], {CONF_EMAIL: EMAIL, CONF_PASSWORD: PASSWORD}
    )
    result = await flow.async_configure(
        result["flow_id"],
        in_sections(
            {
                CONF_METERS: meters or ALL_METERS,
                CONF_EXTRAS: [],
                CONF_IMPORT_HISTORY: True,
                CONF_SCAN_INTERVAL_HOURS: 24,
            }
        ),
    )
    assert result["step_id"] == "takeover"
    return result


async def _set_up(
    hass: HomeAssistant,
    *,
    take_over: bool = True,
    rewrite: bool = False,
    meters: list[str] | None = None,
) -> MockConfigEntry:
    """Run the setup dialog."""
    result = await _to_takeover(hass, meters)
    entities = result["description_placeholders"]["entities"]
    assert "`sensor.brudirekt_heizung`: 3,100 kWh → 3,100 kWh" in entities
    assert "`sensor.brudirekt_naechste_portal_abfrage`: – → ✗" in entities
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_TAKE_OVER: take_over, CONF_REWRITE_STATISTICS: rewrite},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)
    return result["result"]


VALUES = {"heizung": 3100.0, "kaltwasser": 33.4, "warmwasser": 950.0}


async def test_take_over(
    hass: HomeAssistant, portal: FakePortal, broker: dict[str, str]
) -> None:
    """Entity ids and settings of the user stay, the rest is cleaned up."""
    await _start_addon(hass, VALUES)
    registry = er.async_get(hass)
    registry.async_update_entity(HEATING, name="Meine Heizung", icon="mdi:fire")
    registry.async_update_entity(
        "sensor.brudirekt_kaltwasser", new_entity_id="sensor.mein_wasser"
    )

    entry = await _set_up(hass)
    assert entry.data[CONF_TOOK_OVER] is True
    heating = registry.async_get(HEATING)
    assert (heating.platform, heating.unique_id) == (DOMAIN, f"{UNIT}_hz01_kwh")
    assert (heating.name, heating.icon) == ("Meine Heizung", "mdi:fire")
    assert hass.states.get(HEATING).state == "3100.0"
    assert hass.states.get("sensor.mein_wasser").state == "33.4"
    assert hass.states.get("sensor.brudirekt_warmwasser").state == "950.0"
    assert hass.states.get("sensor.brudirekt_letztes_update").state == "2026-11-30"
    assert registry.async_get("sensor.brudirekt_letzte_portal_abfrage")
    assert hass.states.get("sensor.brudirekt_naechste_portal_abfrage") is None
    assert hass.states.get("binary_sensor.brudirekt_portal_abfrage_problem") is None
    assert find_addon_entities(hass) == []
    assert len(broker) == 14
    assert set(broker.values()) == {""}
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert {
        identifier for device in devices for _, identifier in device.identifiers
    } == {
        UNIT,
        f"{UNIT}_hz01",
        f"{UNIT}_kw01",
        f"{UNIT}_ww01",
    }

    # Everything survives a restart of the integration.
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(HEATING).state == "3100.0"

    # The new entities are saved now.
    assert entry.data[CONF_TAKE_OVER] is True
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=6))
    await hass.async_block_till_done()
    assert CONF_TAKE_OVER not in entry.data
    assert entry.data[CONF_TOOK_OVER] is True

    # The user forgot to stop the add-on.
    issue_id = f"addon_still_active_{entry.entry_id}"
    await entry.runtime_data.async_refresh()
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
    await _start_addon(hass, VALUES)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    await entry.runtime_data.async_refresh()
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert registry.async_get(HEATING).platform == DOMAIN


@pytest.mark.parametrize("data_saved", [True, False])
async def test_crash_after_the_takeover(
    hass: HomeAssistant, portal: FakePortal, broker: dict[str, str], data_saved: bool
) -> None:
    """The entry was saved, but not yet the new entities."""
    await _start_addon(hass, VALUES)
    registry = er.async_get(hass)
    registry.async_update_entity(HEATING, name="Meine Heizung")
    saved = [entity.entry for entity in find_addon_entities(hass)]
    entry = await _set_up(hass)

    assert await hass.config_entries.async_unload(entry.entry_id)
    for known in er.async_entries_for_config_entry(registry, entry.entry_id):
        registry.async_remove(known.entity_id)
    [mqtt] = hass.config_entries.async_entries("mqtt")
    for old in saved:
        registry.async_get_or_create(
            old.domain,
            "mqtt",
            old.unique_id,
            suggested_object_id=old.entity_id.partition(".")[2],
            config_entry=mqtt,
        )
        registry.async_update_entity(old.entity_id, name=old.name)
    if not data_saved:
        await storage(hass, entry.entry_id).async_remove()

    with patch("custom_components.brunata_fetcher.takeover._POLL_SECONDS", 0):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert registry.async_get(HEATING).platform == DOMAIN
    assert registry.async_get(HEATING).name == "Meine Heizung"
    assert find_addon_entities(hass) == []
    assert [key for key in registry.entities if key.endswith("_2")] == []
    assert not ir.async_get(hass).issues
    await entry.runtime_data.async_refresh()
    assert not ir.async_get(hass).issues


async def test_repeated_takeover_keeps_changes(
    hass: HomeAssistant, portal: FakePortal, broker: dict[str, str]
) -> None:
    """A restart shortly after the takeover does not reset the new entities."""
    await _start_addon(hass, VALUES)
    entry = await _set_up(hass)
    registry = er.async_get(hass)
    registry.async_update_entity(HEATING, name="Neuer Name")
    await _start_addon(hass, VALUES)
    assert find_addon_entities(hass)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert registry.async_get(HEATING).name == "Neuer Name"
    assert find_addon_entities(hass) == []


async def test_take_over_some(
    hass: HomeAssistant, portal: FakePortal, broker: dict[str, str]
) -> None:
    """Entities of meters that were not selected are removed."""
    await _start_addon(hass, VALUES)
    await _set_up(hass, meters=["hz01_kwh"])
    assert hass.states.get(HEATING)
    assert er.async_get(hass).async_get("sensor.brudirekt_kaltwasser") is None


async def test_keep_both(
    hass: HomeAssistant, portal: FakePortal, broker: dict[str, str]
) -> None:
    """Without a takeover the add-on stays untouched, e.g. to compare."""
    await _start_addon(hass, VALUES)
    entry = await _set_up(hass, take_over=False)
    registry = er.async_get(hass)
    assert registry.async_get(HEATING).platform == "mqtt"
    assert registry.async_get("sensor.brudirekt_heating").platform == DOMAIN
    assert broker == {}
    await entry.runtime_data.async_refresh()
    assert not [
        key for key in ir.async_get(hass).issues if key[1].startswith("addon_still")
    ]


async def test_broker_does_not_answer(
    hass: HomeAssistant, portal: FakePortal, mqtt_mock: MqttMockHAClient
) -> None:
    """The entities are removed directly if MQTT does not do it."""
    await _start_addon(hass, VALUES)
    with patch("custom_components.brunata_fetcher.takeover._POLL_SECONDS", 0):
        await _set_up(hass)
    assert er.async_get(hass).async_get(HEATING).platform == DOMAIN


@pytest.mark.usefixtures("broker")
async def test_german_values(hass: HomeAssistant, portal: FakePortal) -> None:
    """Values of the add-on and of the portal are written in the same way."""
    hass.config.language = "de"
    await _start_addon(hass, {"heizung": 3512.0, "kaltwasser": 36.1})
    result = await _to_takeover(hass)
    entities = result["description_placeholders"]["entities"]
    assert "`sensor.brudirekt_heizung`: 3.512 kWh → 3.100 kWh" in entities
    assert "`sensor.brudirekt_kaltwasser`: 36,10 m³ → 33,40 m³" in entities


async def test_mqtt_not_running(hass: HomeAssistant, portal: FakePortal) -> None:
    """Leftovers of MQTT in the registry can be taken over, too."""
    mqtt = MockConfigEntry(domain="mqtt")
    mqtt.add_to_hass(hass)
    registry = er.async_get(hass)
    registry.async_get_or_create(
        "sensor",
        "mqtt",
        "brunata_fetcher_heizung",
        suggested_object_id="brudirekt_heizung",
        config_entry=mqtt,
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "base_url": portal.base_url,
            "sap_client": "201",
            CONF_EMAIL: EMAIL,
            CONF_PASSWORD: PASSWORD,
            "available_extras": [],
            CONF_TAKE_OVER: True,
        },
        options={
            "units": [UNIT],
            CONF_METERS: ["hz01_kwh"],
            CONF_EXTRAS: [],
            CONF_IMPORT_HISTORY: False,
            CONF_SCAN_INTERVAL_HOURS: 24,
            CONF_REWRITE_STATISTICS: False,
        },
    )
    entry.add_to_hass(hass)
    # The old state disappears a little later. Until then the id is not free.
    hass.states.async_set(HEATING, "3100")
    hass.loop.call_later(0.6, hass.states.async_remove, HEATING)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert registry.async_get(HEATING).platform == DOMAIN
    assert hass.states.get(HEATING).state == "3100.0"


@pytest.mark.usefixtures("recorder_mock")
@pytest.mark.parametrize("rewrite", [False, True])
async def test_statistics(
    hass: HomeAssistant,
    portal: FakePortal,
    broker: dict[str, str],
    freezer: FrozenDateTimeFactory,
    rewrite: bool,
) -> None:
    """The statistics of the add-on continue, with and without adjusting."""
    await hass.config.async_set_time_zone("Europe/Berlin")
    # The add-on was installed in October and saw October on 5 November.
    freezer.move_to(datetime(2026, 10, 10, 8, 0, 30, tzinfo=UTC))
    await _start_addon(hass, {**VALUES, "heizung": 2300.0})
    await async_wait_recording_done(hass)
    await compile_hour(hass, freezer, datetime(2026, 10, 10, 8, tzinfo=UTC))
    for month, day, value in ((11, 5, 2600.0), (12, 4, 3100.0)):
        freezer.move_to(datetime(2026, month, day, 8, 0, 30, tzinfo=UTC))
        await _publish(hass, {"heizung": value})
        await async_wait_recording_done(hass)
        await compile_hour(hass, freezer, datetime(2026, month, day, 8, tzinfo=UTC))
    before = await rows(hass, HEATING)
    assert [row["sum"] for row in before] == [0, 300, 800]

    freezer.move_to(datetime(2026, 12, 5, 10, 0, 30, tzinfo=UTC))
    entry = await _set_up(hass, rewrite=rewrite)
    await async_wait_recording_done(hass)
    await compile_hour(hass, freezer, datetime(2026, 12, 5, 10, tzinfo=UTC))
    await run_timers(hass, freezer)
    after = await rows(hass, HEATING)
    months = {
        key: value for key, value in (await monthly(hass, HEATING)).items() if value
    }
    result = entry.runtime_data.history.results[f"{UNIT}_hz01_kwh"]
    if rewrite:
        assert result == "done"
        assert len(months) == 29
        assert months["2024-07"] == 12
        assert (months["2026-10"], months["2026-11"]) == (300, 500)
        assert "2026-12" not in months
        assert after[-1]["sum"] == pytest.approx(sum(months.values()))
    else:
        assert result == "kept"
        assert after[:3] == before
        assert after[3]["sum"] == 800
        assert months == {"2026-11": 300, "2026-12": 500}
        # The user was asked, so there is no additional warning.
        assert not ir.async_get(hass).issues
