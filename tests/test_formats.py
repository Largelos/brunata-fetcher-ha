"""Tests for numbers and dates in dialogs and notifications."""

from __future__ import annotations

from datetime import date

from homeassistant.core import HomeAssistant, State
import pytest

from custom_components.brunata_fetcher.formats import (
    format_date,
    format_state,
    format_value,
)


@pytest.mark.parametrize(
    ("value", "unit", "german", "english"),
    [
        (3056, "kWh", "3.056 kWh", "3,056 kWh"),
        (436.5, "kWh", "437 kWh", "437 kWh"),
        (1234567.8, "kWh", "1.234.568 kWh", "1,234,568 kWh"),
        (12.3456, "MWh", "12,346 MWh", "12.346 MWh"),
        (1033.175, "m³", "1.033,18 m³", "1,033.18 m³"),
        (3, "m³", "3,00 m³", "3.00 m³"),
        (88.6, "%", "89 %", "89 %"),
        (110, "Einh.", "110,0 Einh.", "110.0 Einh."),
        (0, "kWh", "0 kWh", "0 kWh"),
    ],
)
def test_values(value: float, unit: str, german: str, english: str) -> None:
    """They look like the sensors in Home Assistant."""
    assert format_value("de", value, unit) == german
    assert format_value("de-AT", value, unit) == german
    assert format_value("en-GB", value, unit) == english
    assert format_value("fr", value, unit) == english


def test_dates() -> None:
    """German dates have another order."""
    assert format_date("de", date(2026, 11, 3)) == "03.11.2026"
    assert format_date("en", date(2026, 11, 3)) == "2026-11-03"


@pytest.mark.parametrize(
    ("state", "unit", "german", "english"),
    [
        ("3512.0", "kWh", "3.512 kWh", "3,512 kWh"),
        ("36.1", "m³", "36,10 m³", "36.10 m³"),
        ("broken", "kWh", "broken", "broken"),
        ("inf", "kWh", "inf", "inf"),
        ("unknown", "kWh", "–", "–"),
        ("unavailable", None, "–", "–"),
        ("30.11.2026", None, "30.11.2026", "30.11.2026"),
        ("2026-12-24T23:30:00+00:00", None, "25.12.2026 00:30", "2026-12-25 00:30"),
        ("on", None, "on", "on"),
    ],
)
async def test_states(
    hass: HomeAssistant, state: str, unit: str | None, german: str, english: str
) -> None:
    """The add-on has values, times and texts."""
    await hass.config.async_set_time_zone("Europe/Berlin")
    attributes = {"unit_of_measurement": unit} if unit else {}
    shown = State("sensor.test", state, attributes)
    assert format_state("de", shown) == german
    assert format_state("en", shown) == english
    assert format_state("de", None) == "–"
