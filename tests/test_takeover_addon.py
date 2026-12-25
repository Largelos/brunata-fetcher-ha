"""Tests for stopping the add-on during the setup."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from datetime import timedelta
from typing import Any
from unittest.mock import patch

from aiohasupervisor import SupervisorClient
from aiohttp import ClientSession
from aiohttp.test_utils import TestServer
from homeassistant.config_entries import SOURCE_USER
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
import pytest

from custom_components.brunata_fetcher.config_flow import VisibleOptional
from custom_components.brunata_fetcher.const import (
    CONF_EXTRAS,
    CONF_IMPORT_HISTORY,
    CONF_METERS,
    CONF_PORTAL,
    CONF_REWRITE_STATISTICS,
    CONF_SCAN_INTERVAL_HOURS,
    CONF_STOP_ADDON,
    CONF_TAKE_OVER,
    DOMAIN,
)
from custom_components.brunata_fetcher.takeover import find_addon_entities

from .common import async_fire_time_changed
from .conftest import ALL_METERS, in_sections
from .fake_portal import EMAIL, PASSWORD
from .fake_supervisor import FORK, MOSQUITTO, ORIGINAL, FakeSupervisor
from .test_takeover import (  # noqa: F401
    HEATING,
    VALUES,
    _set_up,
    _start_addon,
    broker,
    expected_lingering_timers,
)

pytestmark = pytest.mark.usefixtures("portal", "broker")


@pytest.fixture
async def supervisor(hass: HomeAssistant) -> AsyncGenerator[FakeSupervisor]:
    """Run Home Assistant with a Supervisor."""
    fake = FakeSupervisor()
    server = TestServer(fake.app(), host="127.0.0.1")
    await server.start_server(access_log=None)
    hass.config.components.add("hassio")
    async with ClientSession() as session:
        client = SupervisorClient(
            f"http://127.0.0.1:{server.port}", "token", session=session
        )
        with patch(
            "homeassistant.components.hassio.get_supervisor_client",
            return_value=client,
        ):
            yield fake
    await server.close()


async def _dialog(hass: HomeAssistant) -> dict[str, Any]:
    """Go to the last step of the setup."""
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
                CONF_METERS: ALL_METERS,
                CONF_EXTRAS: [],
                CONF_IMPORT_HISTORY: True,
                CONF_SCAN_INTERVAL_HOURS: 24,
            }
        ),
    )
    assert result["step_id"] == "takeover"
    return result


def _defaults(result: dict[str, Any]) -> dict[str, Any]:
    return result["data_schema"]({})


def _issues(hass: HomeAssistant) -> list[str]:
    return [
        issue
        for _, issue in ir.async_get(hass).issues
        if issue.startswith("addon_still_active")
    ]


@pytest.mark.parametrize(
    ("addons", "changes"),
    [
        (
            {ORIGINAL: ("started", "auto")},
            [(ORIGINAL, "boot manual"), (ORIGINAL, "stop")],
        ),
        ({FORK: ("started", "auto")}, [(FORK, "boot manual"), (FORK, "stop")]),
        # Nobody has disabled the start on boot, so it would come back.
        ({ORIGINAL: ("stopped", "auto")}, [(ORIGINAL, "boot manual")]),
        ({ORIGINAL: ("error", "auto")}, [(ORIGINAL, "boot manual")]),
        ({ORIGINAL: ("startup", "manual")}, [(ORIGINAL, "stop")]),
        (
            {ORIGINAL: ("stopped", "manual"), FORK: ("started", "auto")},
            [(FORK, "boot manual"), (FORK, "stop")],
        ),
        (
            {ORIGINAL: ("started", "auto"), FORK: ("started", "manual")},
            [(ORIGINAL, "boot manual"), (ORIGINAL, "stop"), (FORK, "stop")],
        ),
    ],
)
async def test_stop(
    hass: HomeAssistant,
    supervisor: FakeSupervisor,
    addons: dict[str, tuple[str, str]],
    changes: list[tuple[str, str]],
) -> None:
    """Both add-ons are stopped before their entities are replaced."""
    for slug, (state, boot) in addons.items():
        supervisor.install(slug, state, boot)
    await _start_addon(hass, VALUES)
    result = await _dialog(hass)
    assert _defaults(result) == {
        CONF_TAKE_OVER: True,
        CONF_STOP_ADDON: True,
        CONF_REWRITE_STATISTICS: False,
    }
    # The dialog only looks, nothing happens before the user confirms.
    assert supervisor.changes == []

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)
    assert supervisor.changes == changes
    assert supervisor.addons.pop(MOSQUITTO) == {"state": "started", "boot": "auto"}
    assert all(addon["boot"] == "manual" for addon in supervisor.addons.values())
    assert er.async_get(hass).async_get(HEATING).platform == DOMAIN
    # It only matters now.
    assert CONF_STOP_ADDON not in {**result["result"].data, **result["result"].options}


async def _stopped(supervisor: FakeSupervisor) -> None:
    supervisor.install(ORIGINAL, "stopped", "manual")


async def _not_installed(supervisor: FakeSupervisor) -> None:
    supervisor.install("local_brunata_fetcher_dev", "started", "auto")


async def _no_list(supervisor: FakeSupervisor) -> None:
    supervisor.install(ORIGINAL, "started", "auto")
    supervisor.broken.add("/addons")


async def _no_details(supervisor: FakeSupervisor) -> None:
    supervisor.install(ORIGINAL, "started", "auto")
    supervisor.broken.add(f"/addons/{ORIGINAL}/info")


@pytest.mark.parametrize("prepare", [_stopped, _not_installed, _no_list, _no_details])
async def test_nothing_to_stop(
    hass: HomeAssistant, supervisor: FakeSupervisor, prepare: Any
) -> None:
    """There is no switch if it would have no effect. The setup works anyway."""
    await prepare(supervisor)
    await _start_addon(hass, VALUES)
    result = await _dialog(hass)
    assert CONF_STOP_ADDON not in _defaults(result)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)
    assert supervisor.changes == []


async def test_no_supervisor(hass: HomeAssistant) -> None:
    """The add-on runs elsewhere, and there is no library for the Supervisor."""
    await _start_addon(hass, VALUES)
    with patch.dict("sys.modules", {"aiohasupervisor": None}):
        result = await _dialog(hass)
        assert CONF_STOP_ADDON not in _defaults(result)
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        assert result["type"] is FlowResultType.CREATE_ENTRY
        await hass.async_block_till_done(wait_background_tasks=True)


@pytest.mark.parametrize(
    "broken", ["/addons", f"/addons/{ORIGINAL}/options", f"/addons/{ORIGINAL}/stop"]
)
async def test_cannot_stop(
    hass: HomeAssistant, supervisor: FakeSupervisor, broken: str
) -> None:
    """Nothing is set up until the add-on is stopped or the user does it."""
    supervisor.install(ORIGINAL, "started", "auto")
    await _start_addon(hass, VALUES)
    result = await _dialog(hass)
    supervisor.broken.add(broken)
    flow = hass.config_entries.flow
    for _ in range(2):
        result = await flow.async_configure(
            result["flow_id"], {CONF_REWRITE_STATISTICS: True}
        )
        assert result["type"] is FlowResultType.FORM
        assert result["errors"] == {"base": "addon_not_stopped"}
        # The other choices stay.
        assert _defaults(result) == {
            CONF_TAKE_OVER: True,
            CONF_STOP_ADDON: True,
            CONF_REWRITE_STATISTICS: True,
        }
    assert hass.config_entries.async_entries(DOMAIN) == []
    assert er.async_get(hass).async_get(HEATING).platform == "mqtt"

    supervisor.broken.clear()
    result = await flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)
    assert supervisor.addons[ORIGINAL] == {"state": "stopped", "boot": "manual"}
    assert result["result"].options[CONF_REWRITE_STATISTICS] is True


async def test_stopped_by_the_user(
    hass: HomeAssistant, supervisor: FakeSupervisor
) -> None:
    """The user stops the add-on while the dialog is open."""
    supervisor.install(ORIGINAL, "started", "auto")
    await _start_addon(hass, VALUES)
    result = await _dialog(hass)
    supervisor.install(ORIGINAL, "stopped", "manual")
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)
    assert supervisor.changes == []


@pytest.mark.parametrize("can_hide", [True, False])
@pytest.mark.parametrize(
    "choice",
    [
        {CONF_TAKE_OVER: True, CONF_STOP_ADDON: False},
        {CONF_TAKE_OVER: False},
        {CONF_TAKE_OVER: False, CONF_STOP_ADDON: True},
    ],
)
async def test_keep_running(
    hass: HomeAssistant,
    supervisor: FakeSupervisor,
    choice: dict[str, bool],
    can_hide: bool,
) -> None:
    """The user does not want it, or both run side by side.

    Home Assistant before 2026.11 also shows the second switch in that case.
    """
    supervisor.install(ORIGINAL, "started", "auto")
    await _start_addon(hass, VALUES)
    marker = VisibleOptional if can_hide else None
    with patch("custom_components.brunata_fetcher.config_flow.VisibleOptional", marker):
        result = await _dialog(hass)
    [stop] = [key for key in result["data_schema"].schema if key == CONF_STOP_ADDON]
    visible = {"field": CONF_TAKE_OVER, "value": True} if marker else None
    assert getattr(stop, "visible", None) == visible
    result = await hass.config_entries.flow.async_configure(result["flow_id"], choice)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)
    assert supervisor.changes == []


async def test_addon_comes_back(hass: HomeAssistant) -> None:
    """The message appears and disappears together with the entities."""
    await _start_addon(hass, VALUES)
    entry = await _set_up(hass)
    # A restart would still remove the entities once more, so there is no message.
    await _start_addon(hass, VALUES)
    assert find_addon_entities(hass)
    assert _issues(hass) == []
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=6))
    await hass.async_block_till_done()
    assert _issues(hass) == [f"addon_still_active_{entry.entry_id}"]

    devices = dr.async_get(hass)
    [mqtt] = hass.config_entries.async_entries("mqtt")

    async def delete_device() -> None:
        [device] = dr.async_entries_for_config_entry(devices, mqtt.entry_id)
        devices.async_remove_device(device.id)
        await hass.async_block_till_done()

    await delete_device()
    assert find_addon_entities(hass) == []
    assert _issues(hass) == []

    # Other entities do not matter.
    registry = er.async_get(hass)
    registry.async_get_or_create("sensor", "mqtt", "other", config_entry=mqtt)
    await hass.async_block_till_done()
    assert _issues(hass) == []

    await _start_addon(hass, VALUES)
    assert _issues(hass)

    # It is known immediately after a restart, too.
    assert await hass.config_entries.async_unload(entry.entry_id)
    ir.async_delete_issue(hass, DOMAIN, f"addon_still_active_{entry.entry_id}")
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert _issues(hass)

    # Nobody listens after the integration was removed.
    assert await hass.config_entries.async_remove(entry.entry_id)
    assert _issues(hass) == []
    await delete_device()
    await _start_addon(hass, VALUES)
    assert _issues(hass) == []
