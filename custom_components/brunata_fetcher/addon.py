"""Stop the add-ons that this integration replaces.

This needs the Supervisor. Its library is only installed together with it.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant
from homeassistant.helpers.hassio import is_hassio

if TYPE_CHECKING:
    from aiohasupervisor import SupervisorClient
    from aiohasupervisor.models import InstalledAddonComplete

_LOGGER = logging.getLogger(__name__)
# Both add-ons use it. The Supervisor puts the repository in front of it.
_SLUG = "brunata_fetcher"


def _runs(addon: InstalledAddonComplete) -> bool:
    return addon.state in ("startup", "started")


def _starts_on_boot(addon: InstalledAddonComplete) -> bool:
    return addon.boot == "auto"


async def _async_active_addons(
    client: SupervisorClient,
) -> list[InstalledAddonComplete]:
    """Return the add-ons that run now or after the next restart."""
    addons = [
        await client.addons.addon_info(addon.slug)
        for addon in await client.addons.list()
        if addon.slug.partition("_")[2] == _SLUG
    ]
    return [addon for addon in addons if _runs(addon) or _starts_on_boot(addon)]


async def async_can_stop_addons(hass: HomeAssistant) -> bool:
    """Return if there is an add-on that has to be stopped."""
    if not is_hassio(hass):
        return False
    from aiohasupervisor import SupervisorError  # noqa: PLC0415
    from homeassistant.components.hassio import get_supervisor_client  # noqa: PLC0415

    try:
        return bool(await _async_active_addons(get_supervisor_client(hass)))
    except SupervisorError as err:
        _LOGGER.warning("Could not look for the add-on: %r", err)
        return False


async def async_stop_addons(hass: HomeAssistant) -> bool:
    """Stop the add-ons and do not start them on boot. Return if it worked."""
    from aiohasupervisor import SupervisorError  # noqa: PLC0415
    from aiohasupervisor.models import AddonBoot, AddonsOptions  # noqa: PLC0415
    from homeassistant.components.hassio import get_supervisor_client  # noqa: PLC0415

    client = get_supervisor_client(hass)
    try:
        for addon in await _async_active_addons(client):
            if _starts_on_boot(addon):
                await client.addons.set_addon_options(
                    addon.slug, AddonsOptions(boot=AddonBoot.MANUAL)
                )
            if _runs(addon):
                await client.addons.stop_addon(addon.slug)
    except SupervisorError as err:
        _LOGGER.warning("Could not stop the add-on: %r", err)
        return False
    return True
