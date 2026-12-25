"""Tests for the migration from Christoph Hornung's version of the add-on.

It has the same unique ids for the main sensors and more sensors of its own.
Its totals include an estimate for the running month.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, date, datetime
from typing import Any
from unittest.mock import patch

from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.recorder import get_instance
from homeassistant.config_entries import SOURCE_USER
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
import pytest

from custom_components.brunata_fetcher.const import (
    CONF_EXTRAS,
    CONF_IMPORT_HISTORY,
    CONF_LIGHT,
    CONF_PORTAL,
    CONF_REWRITE_STATISTICS,
    CONF_SCAN_INTERVAL_HOURS,
    CONF_SPREAD_MONTHS,
    CONF_TAKE_OVER,
    DOMAIN,
)
from custom_components.brunata_fetcher.takeover import find_addon_entities, room_slug

from .common import MockConfigEntry, async_wait_recording_done
from .conftest import defaults, in_sections
from .fake_portal import EMAIL, PASSWORD, UNIT, FakePortal
from .recorder import compile_hour, means, monthly, rows, run_timers
from .test_takeover import (
    _discover,
    _publish,
    _start_addon,
    broker,  # noqa: F401
    expected_lingering_timers,  # noqa: F401
)

HEATING = "sensor.brudirekt_heizung"
ROOMS = {"Küche": "KUE", "Schlafzimmer": "SZ"}
ENERGY = {
    "unit_of_measurement": "kWh",
    "device_class": "energy",
    "state_class": "total_increasing",
}
VALUES = {
    "heizung": 3750.0,
    "kaltwasser": 36.4,
    "warmwasser": 1050.0,
    "heizung_wb": 2790.0,
    "heizung_vs_avg": 91.0,
    "kaltwasser_vs_avg": 100.0,
    "kaltwasser_vs_avg_month": 92.0,
    "warmwasser_vs_avg": 99.0,
    "heizung_kueche": 937.5,
    "heizung_kueche_wb": 697.5,
    "heizung_schlafzimmer": 2812.5,
    "heizung_schlafzimmer_wb": 2092.5,
}


async def _start(hass: HomeAssistant, values: dict[str, float] | None = None) -> None:
    """Publish the same messages as version 0.4.2."""
    values = VALUES if values is None else values
    await _start_addon(hass, {})
    for name in (
        "heizung_vs_avg",
        "kaltwasser_vs_avg",
        "kaltwasser_vs_avg_month",
        "warmwasser_vs_avg",
    ):
        label = name.split("_")[0].capitalize()
        month = " (Monat)" if name.endswith("month") else ""
        await _discover(
            hass,
            "sensor",
            name,
            {
                "name": f"{label} vs. Gebäude{month}",
                "unit_of_measurement": "%",
                "state_class": "measurement",
            },
        )
    await _discover(
        hass,
        "sensor",
        "heizung_wb",
        {"name": "Heizung (witterungsbereinigt)", **ENERGY},
    )
    for room in ROOMS:
        slug = room_slug(room)
        device: Any = {
            "identifiers": [f"brunata_fetcher_room_{slug}"],
            "name": f"Heizkostenverteiler {room}",
            "manufacturer": "BRUNATA-METRONA",
            "model": "Heizkostenverteiler",
            "via_device": "brunata_fetcher",
        }
        for suffix, name in (("", "Heizung"), ("_wb", "Heizung (witterungsbereinigt)")):
            await _discover(
                hass,
                "sensor",
                f"heizung_{slug}{suffix}",
                {"name": name, **ENERGY, "device": device},
            )
    await _publish(hass, values)


async def _set_up(
    hass: HomeAssistant,
    *,
    rewrite: bool = False,
    spread: bool = False,
    extras: list[str] | None = None,
    light: bool = False,
) -> tuple[MockConfigEntry, str]:
    """Run the setup dialog. Return the entry and the list of entities."""
    flow = hass.config_entries.flow
    result = await flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await flow.async_configure(result["flow_id"], {CONF_PORTAL: "munich"})
    result = await flow.async_configure(
        result["flow_id"], {CONF_EMAIL: EMAIL, CONF_PASSWORD: PASSWORD}
    )
    data = defaults(
        result,
        {
            CONF_LIGHT: light,
            CONF_IMPORT_HISTORY: True,
            CONF_SPREAD_MONTHS: spread,
            CONF_SCAN_INTERVAL_HOURS: 24,
        },
    )
    if extras is not None:
        data[CONF_EXTRAS] = extras
    result = await flow.async_configure(result["flow_id"], in_sections(data))
    assert result["step_id"] == "takeover"
    entities = result["description_placeholders"]["entities"]
    result = await flow.async_configure(
        result["flow_id"], {CONF_TAKE_OVER: True, CONF_REWRITE_STATISTICS: rewrite}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)
    return result["result"], entities


@pytest.fixture(autouse=True)
def _rooms(portal: FakePortal) -> None:
    """Let the portal have the same rooms."""
    portal.rooms["HZ01"] = [("KUE", "Küche", "50"), ("SZ", "Schlafzimmer", "150")]
    portal.rooms_ignore_cost_type = True
    for year in (2024, 2025, 2026, 2027):
        portal.shares |= {(year, "KUE"): "25", (year, "SZ"): "75"}


def test_room_slug() -> None:
    """The names have to be converted exactly like in the add-on."""
    assert room_slug("Küche") == "kueche"
    assert room_slug("Gäste-WC / Flur") == "gaeste_wc_flur"
    assert room_slug("Große Öse") == "grosse_oese"


async def test_all_entities(
    hass: HomeAssistant,
    portal: FakePortal,
    broker: dict[str, str],  # noqa: F811
    freezer: FrozenDateTimeFactory,
) -> None:
    """Every sensor that has a counterpart keeps its entity id."""
    freezer.move_to("2026-12-15 12:00:00")
    await _start(hass)
    registry = er.async_get(hass)
    before = {item.name: item.entry.entity_id for item in find_addon_entities(hass)}
    assert len(before) == 7 + 4 + 1 + 4
    # The area belongs to the device of the room there.
    area = ar.async_get(hass).async_create("Küche")
    kitchen = registry.async_get(before["heizung_kueche"])
    dr.async_get(hass).async_update_device(kitchen.device_id, area_id=area.id)

    _, listed = await _set_up(hass)
    assert f"`{HEATING}`: 3750.0 kWh → 3100 kWh" in listed
    assert f"`{before['heizung_kueche_wb']}`: 697.5 kWh → ✓" in listed
    assert f"`{before['next_portal_query']}`: unknown → ✗" in listed
    assert listed.count("✗") == 2

    assert find_addon_entities(hass) == []
    assert set(broker.values()) == {""}
    expected = {
        "heizung": ("hz01_kwh", 3100),
        "kaltwasser": ("kw01_native", 33.4),
        "warmwasser": ("ww01_kwh", 950),
        "heizung_wb": ("hz01_kwh_adjusted", 2790),
        "heizung_vs_avg": ("hz01_kwh_property_percent", 91.23),
        "kaltwasser_vs_avg": ("kw01_native_property_percent", 100.09),
        "kaltwasser_vs_avg_month": ("kw01_native_property_percent_month", 92.11),
        "warmwasser_vs_avg": ("ww01_kwh_property_percent", 100),
        "heizung_kueche": ("hz01_room_KUE_kwh", 775),
        "heizung_kueche_wb": ("hz01_room_KUE_adjusted", 697.5),
        "heizung_schlafzimmer": ("hz01_room_SZ_kwh", 2325),
        "heizung_schlafzimmer_wb": ("hz01_room_SZ_adjusted", 2092.5),
    }
    for name, (suffix, value) in expected.items():
        entity = registry.async_get(before[name])
        assert (entity.platform, entity.unique_id) == (DOMAIN, f"{UNIT}_{suffix}"), name
        state = float(hass.states.get(before[name]).state)
        assert state == pytest.approx(value, abs=0.01), name
        assert entity.area_id is None, name
    # Only our devices are left.
    # A mapping before Home Assistant 2026.9
    devices = dr.async_get(hass).devices
    areas = {
        identifier: device.area_id
        for device in (devices.values() if isinstance(devices, Mapping) else devices)
        for _, identifier in device.identifiers
    }
    assert areas == {
        UNIT: None,
        f"{UNIT}_hz01": None,
        f"{UNIT}_kw01": None,
        f"{UNIT}_ww01": None,
        f"{UNIT}_hz01_room_KUE": area.id,
        f"{UNIT}_hz01_room_SZ": None,
    }


async def test_only_selected(
    hass: HomeAssistant,
    portal: FakePortal,
    broker: dict[str, str],  # noqa: F811
) -> None:
    """The list shows what will be removed."""
    await _start(hass)
    _, listed = await _set_up(hass, extras=["property_percent"])
    # 2 old ones, comparison of the month, 4 rooms
    assert listed.count("✗") == 2 + 1 + 4
    registry = er.async_get(hass)
    assert registry.async_get("sensor.brudirekt_heizung_vs_gebaude")
    assert registry.async_get("sensor.heizkostenverteiler_kuche_heizung") is None


async def test_light_mode(
    hass: HomeAssistant,
    portal: FakePortal,
    broker: dict[str, str],  # noqa: F811
) -> None:
    """Only the measured values are continued."""
    await _start(hass)
    registry = er.async_get(hass)
    before = {item.name: item.entry.entity_id for item in find_addon_entities(hass)}
    _, listed = await _set_up(hass, light=True)
    kept = {
        "heizung",
        "kaltwasser",
        "warmwasser",
        "last_update",
        "last_portal_query",
    }
    assert listed.count("✗") == len(before) - len(kept & set(before))
    assert {name for name in before if registry.async_get(before[name])} == (
        kept & set(before)
    )
    assert registry.async_get(HEATING).unique_id == f"{UNIT}_hz01_kwh"
    assert (
        len(
            dr.async_entries_for_config_entry(
                dr.async_get(hass), registry.async_get(HEATING).config_entry_id
            )
        )
        == 1
    )


async def test_portal_without_rooms(
    hass: HomeAssistant,
    portal: FakePortal,
    broker: dict[str, str],  # noqa: F811
) -> None:
    """Rooms that do not exist in the portal anymore are removed."""
    portal.rooms["HZ01"] = [("KUE", "Küche", "50")]
    await _start(hass)
    _, listed = await _set_up(hass)
    assert listed.count("✗") == 2 + 2
    registry = er.async_get(hass)
    assert registry.async_get("sensor.heizkostenverteiler_kuche_heizung")
    assert registry.async_get("sensor.heizkostenverteiler_schlafzimmer_heizung") is None


async def _record_addon(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    steps: list[tuple[datetime, float]],
) -> None:
    """Record statistics of the add-on."""
    await hass.config.async_set_time_zone("Europe/Berlin")
    for index, (moment, value) in enumerate(steps):
        freezer.move_to(moment.replace(second=30))
        values = {**VALUES, "heizung": value}
        if index:
            await _publish(hass, values)
        else:
            await _start(hass, values)
        await async_wait_recording_done(hass)
        await compile_hour(hass, freezer, moment)


def _nonzero(months: dict[str, float]) -> dict[str, float]:
    return {month: value for month, value in months.items() if value}


@pytest.mark.usefixtures("recorder_mock")
async def test_join_without_rewriting(
    hass: HomeAssistant,
    portal: FakePortal,
    broker: dict[str, str],  # noqa: F811
    freezer: FrozenDateTimeFactory,
) -> None:
    """The estimate is taken back once and nothing is counted twice."""
    await _record_addon(
        hass,
        freezer,
        [
            (datetime(2026, 11, 10, 8, tzinfo=UTC), 2800.0),
            (datetime(2026, 11, 28, 8, tzinfo=UTC), 3100.0),
            (datetime(2026, 12, 15, 8, tzinfo=UTC), 3750.0),
        ],
    )
    before = await rows(hass, HEATING)
    assert [row["sum"] for row in before] == [0, 300, 950]

    freezer.move_to(datetime(2026, 12, 15, 10, 0, 30, tzinfo=UTC))
    entry, _ = await _set_up(hass)
    await async_wait_recording_done(hass)
    await compile_hour(hass, freezer, datetime(2026, 12, 15, 10, tzinfo=UTC))
    await run_timers(hass, freezer)
    key = f"{UNIT}_hz01_kwh"
    assert entry.runtime_data.history.results[key] == "kept"
    after = await rows(hass, HEATING)
    assert after[:3] == before
    assert after[-1]["state"] == 3100
    assert after[-1]["sum"] == 300

    # Later runs do not correct it again.
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)
    await compile_hour(hass, freezer, datetime(2026, 12, 15, 11, tzinfo=UTC))
    await run_timers(hass, freezer)
    assert (await rows(hass, HEATING))[-1]["sum"] == 300

    # December is published with exactly the estimated value.
    portal.periods[0] = (date(2026, 1, 1), date(2026, 12, 31))
    freezer.move_to(datetime(2027, 1, 6, 8, 0, 30, tzinfo=UTC))
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)
    await async_wait_recording_done(hass)
    await compile_hour(hass, freezer, datetime(2027, 1, 6, 8, tzinfo=UTC))
    await run_timers(hass, freezer)
    assert (await rows(hass, HEATING))[-1]["sum"] == 950

    # The user changes the mind: now the whole history is added.
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, CONF_REWRITE_STATISTICS: True}
    )
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    await run_timers(hass, freezer)
    assert entry.runtime_data.history.results[key] == "done"
    months = _nonzero(await monthly(hass, HEATING))
    assert len(months) == 30
    assert (months["2026-11"], months["2026-12"]) == (500, 650)


@pytest.mark.usefixtures("recorder_mock")
@pytest.mark.parametrize("spread", [False, True])
@pytest.mark.parametrize("rewrite", [False, True])
async def test_beginning_of_the_year(
    hass: HomeAssistant,
    portal: FakePortal,
    broker: dict[str, str],  # noqa: F811
    freezer: FrozenDateTimeFactory,
    rewrite: bool,
    spread: bool,
) -> None:
    """In February half of the total is an estimate. That is no new cycle."""
    portal.periods = [
        (date(2027, 1, 1), date(2027, 1, 31)),
        (date(2026, 1, 1), date(2026, 12, 31)),
    ]
    await _record_addon(
        hass,
        freezer,
        [
            (datetime(2027, 1, 4, 8, tzinfo=UTC), 3750.0),
            # January and a part of February in the new year
            (datetime(2027, 2, 10, 8, tzinfo=UTC), 1170.0),
        ],
    )
    assert [row["sum"] for row in await rows(hass, HEATING)] == [0, 1170]
    freezer.move_to(datetime(2027, 2, 10, 10, 0, 30, tzinfo=UTC))
    entry, _ = await _set_up(hass, rewrite=rewrite, spread=spread)
    await async_wait_recording_done(hass)
    await compile_hour(hass, freezer, datetime(2027, 2, 10, 10, tzinfo=UTC))
    await run_timers(hass, freezer)
    january = portal.consumption(("HZ01", True), 2027, 1)
    assert january == pytest.approx(630)
    after = await rows(hass, HEATING)
    if rewrite:
        months = _nonzero(await monthly(hass, HEATING))
        assert len(months) == 13
        assert months["2027-01"] == pytest.approx(630)
        assert after[-1]["sum"] == pytest.approx(3750 + 630)
    else:
        assert entry.runtime_data.history.results[f"{UNIT}_hz01_kwh"] == "kept"
        assert after[-1]["sum"] == pytest.approx(630)


@pytest.mark.usefixtures("recorder_mock")
async def test_lost_join(
    hass: HomeAssistant,
    portal: FakePortal,
    broker: dict[str, str],  # noqa: F811
    freezer: FrozenDateTimeFactory,
) -> None:
    """A correction that did not reach the database is repeated."""
    portal.periods = [
        (date(2027, 1, 1), date(2027, 1, 31)),
        (date(2026, 1, 1), date(2026, 12, 31)),
    ]
    await _record_addon(
        hass,
        freezer,
        [
            (datetime(2027, 1, 4, 8, tzinfo=UTC), 3750.0),
            (datetime(2027, 2, 10, 8, tzinfo=UTC), 1170.0),
        ],
    )
    freezer.move_to(datetime(2027, 2, 10, 10, 0, 30, tzinfo=UTC))
    entry, _ = await _set_up(hass)
    await async_wait_recording_done(hass)
    key = f"{UNIT}_hz01_kwh"
    recorder = get_instance(hass)
    # A retry may already run while the hour is compiled.
    with patch.object(recorder, "async_adjust_statistics") as lost:
        await compile_hour(hass, freezer, datetime(2027, 2, 10, 10, tzinfo=UTC))
        await run_timers(hass, freezer)
    assert HEATING in {call.args[0] for call in lost.call_args_list}
    assert entry.runtime_data.history.results[key] == "pending"
    assert key not in entry.runtime_data.data.statistics
    await run_timers(hass, freezer)
    assert entry.runtime_data.history.results[key] == "kept"
    assert (await rows(hass, HEATING))[-1]["sum"] == pytest.approx(630)


@pytest.mark.parametrize(
    ("shown", "since", "missing"),
    [
        # The whole year 2026, only January 2027 is new.
        (3750.0, datetime(2027, 1, 4, 8, tzinfo=UTC), 630),
        # Stopped with an estimate for December that was a bit too high.
        (3800.0, datetime(2026, 12, 15, 8, tzinfo=UTC), 580),
        # Stopped in spring with less than half of the later value.
        (1170.0, datetime(2026, 3, 4, 8, tzinfo=UTC), 3750 + 630 - 1170),
    ],
)
@pytest.mark.usefixtures("recorder_mock")
async def test_join_broken_addon(
    hass: HomeAssistant,
    portal: FakePortal,
    broker: dict[str, str],  # noqa: F811
    freezer: FrozenDateTimeFactory,
    shown: float,
    since: datetime,
    missing: float,
) -> None:
    """The add-on still ran, but had not read anything new for a long time."""
    portal.periods = [
        (date(2027, 1, 1), date(2027, 1, 31)),
        (date(2026, 1, 1), date(2026, 12, 31)),
    ]
    assert portal.consumption(("HZ01", True), 2027, 1) == pytest.approx(630)
    await _record_addon(
        hass,
        freezer,
        [(since, shown), (datetime(2027, 2, 10, 8, tzinfo=UTC), shown)],
    )
    assert [row["sum"] for row in await rows(hass, HEATING)] == [0, 0]
    freezer.move_to(datetime(2027, 2, 10, 10, 0, 30, tzinfo=UTC))
    entry, _ = await _set_up(hass)
    await async_wait_recording_done(hass)
    await compile_hour(hass, freezer, datetime(2027, 2, 10, 10, tzinfo=UTC))
    await run_timers(hass, freezer)
    assert entry.runtime_data.history.results[f"{UNIT}_hz01_kwh"] == "kept"
    assert (await rows(hass, HEATING))[-1]["sum"] == pytest.approx(missing)


@pytest.mark.usefixtures("recorder_mock")
async def test_join_spread_months(
    hass: HomeAssistant,
    portal: FakePortal,
    broker: dict[str, str],  # noqa: F811
    freezer: FrozenDateTimeFactory,
) -> None:
    """The add-on stopped in January and still had the value of the old year.

    The calculated values of the days in January must not be compared with it.
    """
    portal.periods = [
        (date(2027, 1, 1), date(2027, 1, 31)),
        (date(2026, 1, 1), date(2026, 12, 31)),
    ]
    await _record_addon(hass, freezer, [(datetime(2027, 1, 4, 8, tzinfo=UTC), 3750.0)])
    freezer.move_to(datetime(2027, 2, 10, 10, 0, 30, tzinfo=UTC))
    entry, _ = await _set_up(hass, spread=True)
    await async_wait_recording_done(hass)
    await compile_hour(hass, freezer, datetime(2027, 2, 10, 10, tzinfo=UTC))
    await run_timers(hass, freezer)
    assert entry.runtime_data.history.results[f"{UNIT}_hz01_kwh"] == "kept"
    assert (await rows(hass, HEATING))[-1]["sum"] == pytest.approx(630)


@pytest.mark.parametrize("spread", [False, True])
@pytest.mark.usefixtures("recorder_mock")
async def test_imported_history_of_the_addon(
    hass: HomeAssistant,
    portal: FakePortal,
    broker: dict[str, str],  # noqa: F811
    freezer: FrozenDateTimeFactory,
    spread: bool,
) -> None:
    """The add-on spreads months over days. Adjusting replaces that."""
    from datetime import timedelta  # noqa: PLC0415

    from homeassistant.components.recorder.models import (  # noqa: PLC0415
        StatisticMeanType,
    )
    from homeassistant.components.recorder.statistics import (  # noqa: PLC0415
        async_import_statistics,
    )

    await hass.config.async_set_time_zone("Europe/Berlin")
    freezer.move_to(datetime(2026, 12, 15, 8, 0, 30, tzinfo=UTC))
    await _start(hass)
    total = 0.0
    statistics = []
    day = date(2025, 1, 1)
    while day < date(2026, 12, 15):
        statistics.append(
            {
                "start": datetime(day.year, day.month, day.day, tzinfo=UTC),
                "state": total,
                "sum": total,
            }
        )
        total += portal.consumption(("HZ01", True), day.year, day.month) / 30
        day += timedelta(days=1)
    assert len(statistics) > 700
    async_import_statistics(
        hass,
        {
            "mean_type": StatisticMeanType.NONE,
            "has_sum": True,
            "name": None,
            "source": "recorder",
            "statistic_id": HEATING,
            "unit_class": "energy",
            "unit_of_measurement": "kWh",
        },
        statistics,
    )
    await async_wait_recording_done(hass)
    await compile_hour(hass, freezer, datetime(2026, 12, 15, 8, tzinfo=UTC))
    freezer.move_to(datetime(2026, 12, 15, 10, 0, 30, tzinfo=UTC))
    await _set_up(hass, rewrite=True, spread=spread)
    await async_wait_recording_done(hass)
    await compile_hour(hass, freezer, datetime(2026, 12, 15, 10, tzinfo=UTC))
    await run_timers(hass, freezer)
    months = _nonzero(await monthly(hass, HEATING))
    assert months == {
        f"{year}-{month:02}": pytest.approx(
            portal.consumption(("HZ01", True), year, month), abs=0.01
        )
        for start, end in portal.periods
        for year in [start.year]
        for month in range(start.month, end.month + 1)
    }
    # The days of the add-on are replaced, too.
    november = [
        row
        for row in await rows(hass, HEATING)
        if datetime(2026, 11, 1, tzinfo=UTC).timestamp()
        <= row["start"]
        < datetime(2026, 11, 29, 12, tzinfo=UTC).timestamp()
    ]
    assert len(november) == (29 + 28 if spread else 29)
    changes = [round(row["change"], 3) for row in november if row["change"]]
    assert changes == ([round(500 / 30, 3)] * 28 if spread else [])


@pytest.mark.usefixtures("recorder_mock")
async def test_comparison_continues(
    hass: HomeAssistant,
    portal: FakePortal,
    broker: dict[str, str],  # noqa: F811
    freezer: FrozenDateTimeFactory,
) -> None:
    """Earlier months are added in front of the values of the add-on."""
    await _record_addon(
        hass, freezer, [(datetime(2026, 10, 10, 8, tzinfo=UTC), 2600.0)]
    )
    freezer.move_to(datetime(2026, 12, 15, 10, 0, 30, tzinfo=UTC))
    await _set_up(hass)
    await async_wait_recording_done(hass)
    await compile_hour(hass, freezer, datetime(2026, 12, 15, 10, tzinfo=UTC))
    await run_timers(hass, freezer)
    values = await means(hass, "sensor.brudirekt_heizung_vs_gebaude")
    assert values["2026-10-10 10"] == 91
    assert values["2026-12-15 11"] == 91.23
    # 27 months until September, the add-on, today
    assert len(values) == 27 + 2


@pytest.mark.usefixtures("recorder_mock")
async def test_addon_is_ahead_of_the_portal(
    hass: HomeAssistant,
    portal: FakePortal,
    broker: dict[str, str],  # noqa: F811
    freezer: FrozenDateTimeFactory,
) -> None:
    """The add-on has started the new year, the portal has no value for it."""
    portal.periods = [(date(2026, 1, 1), date(2026, 12, 31))]
    await _record_addon(
        hass,
        freezer,
        [
            (datetime(2027, 1, 4, 8, tzinfo=UTC), 3750.0),
            (datetime(2027, 1, 20, 8, tzinfo=UTC), 400.0),
        ],
    )
    assert [row["sum"] for row in await rows(hass, HEATING)] == [0, 400]
    freezer.move_to(datetime(2027, 1, 20, 10, 0, 30, tzinfo=UTC))
    entry, _ = await _set_up(hass)
    assert hass.states.get(HEATING).state == "3750.0"
    await async_wait_recording_done(hass)
    await compile_hour(hass, freezer, datetime(2027, 1, 20, 10, tzinfo=UTC))
    await run_timers(hass, freezer)
    # Without the correction it would be 3750.
    assert (await rows(hass, HEATING))[-1]["sum"] == 0

    portal.periods.insert(0, (date(2027, 1, 1), date(2027, 1, 31)))
    freezer.move_to(datetime(2027, 2, 5, 8, 0, 30, tzinfo=UTC))
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)
    await async_wait_recording_done(hass)
    await compile_hour(hass, freezer, datetime(2027, 2, 5, 8, tzinfo=UTC))
    await run_timers(hass, freezer)
    assert (await rows(hass, HEATING))[-1]["sum"] == pytest.approx(630)
