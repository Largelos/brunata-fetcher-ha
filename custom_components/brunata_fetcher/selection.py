"""What the options select."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .api import Meter
from .const import CONF_EXTRAS, CONF_LIGHT, CONF_METERS


def is_light(options: Mapping[str, Any]) -> bool:
    """Return if there is only one device per flat, with measured values."""
    return bool(options.get(CONF_LIGHT, False))


def selected_meters(options: Mapping[str, Any]) -> list[str]:
    """Return the meters to read. The light mode leaves out calculated ones."""
    meters: list[str] = options[CONF_METERS]
    if is_light(options):
        return [key for key in meters if not Meter.from_key(key).weather_adjusted]
    return meters


def selected_extras(options: Mapping[str, Any]) -> list[str]:
    """Return the additional sensors. The light mode only remembers them."""
    extras: list[str] = options[CONF_EXTRAS]
    return [] if is_light(options) else extras
