"""Tests for the client."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from dataclasses import replace
from datetime import date, tzinfo
from zoneinfo import ZoneInfo

import aiohttp
import pytest

from custom_components.brunata_fetcher.api import (
    BrunataAuthError,
    BrunataClient,
    BrunataConnectionError,
    BrunataError,
    BrunataLoginRejectedError,
    BrunataRefusedError,
    BrunataResponseError,
    BrunataSessionError,
    BrunataUnsupportedError,
    Meter,
    Period,
    Portal,
    UnitOption,
    current_options,
    derive_meters,
    parse_portal_url,
)

from .fake_portal import EMAIL, PASSWORD, SECOND_UNIT, UNIT, USER_ID, FakePortal


@pytest.fixture
async def client(portal: FakePortal) -> AsyncGenerator[BrunataClient]:
    """Return a client for the fake portal."""
    async with aiohttp.ClientSession(
        cookie_jar=aiohttp.CookieJar(unsafe=True)
    ) as session:
        yield BrunataClient(session, portal.base_url)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("portal.example.de", Portal("https://portal.example.de")),
        (
            " https://portal.example.de/np_anmeldung/index.html?sap-client=301#x ",
            Portal("https://portal.example.de", "301"),
        ),
        (
            "https://Portal.Example.de:8443/a?sap-client=x",
            Portal("https://portal.example.de:8443"),
        ),
    ],
)
def test_parse_portal_url(text: str, expected: Portal) -> None:
    """Only the host and the SAP client are used."""
    assert parse_portal_url(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "",
        "http://portal.example.de",
        "https://user:pw@portal.example.de",
        "https://localhost",
        "ftp://portal.example.de",
        "https://portal.example.de:port",
        "https://[portal",
    ],
)
def test_parse_portal_url_invalid(text: str) -> None:
    """Credentials must never go to an unencrypted or odd address."""
    with pytest.raises(ValueError, match="invalid_url"):
        parse_portal_url(text)


def test_derive_meters() -> None:
    """KWh wins over MWh, other units become a second meter."""
    options = tuple(
        UnitOption(*item)
        for item in (
            ("HZ01", "MWH", "MWh", True),
            ("HZ01", "KWH", "kWh", True),
            ("HZ02", "VBW", "Einh.", True),
            ("KT01", "MWH", "MWh"),
            ("WW01", "KWH", "kWh"),
            ("WW01", "MTQ", "m³"),
        )
    )
    assert [(meter.key, label) for meter, label in derive_meters(options)] == [
        ("hz01_kwh", "kWh"),
        ("hz01_kwh_adjusted", "kWh"),
        ("hz02_native", "Einh."),
        ("hz02_native_adjusted", "Einh."),
        ("kt01_kwh", "MWh"),
        ("ww01_kwh", "kWh"),
        ("ww01_native", "m³"),
    ]
    for meter, _ in derive_meters(options):
        assert Meter.from_key(meter.key) == meter


async def test_login_and_data(client: BrunataClient, portal: FakePortal) -> None:
    """Read everything with one login. The password contains umlauts."""
    assert await client.probe() == "201"
    assert await client.login(EMAIL, PASSWORD) == USER_ID
    [unit] = await client.user_units()
    assert (unit.unit_id, unit.label) == (UNIT, "Musterstraße 1, 1. OG")
    periods = await client.periods(unit)
    assert [(period.start, period.end) for period in periods] == portal.periods

    series = await client.months(unit, periods[0], Meter("HZ01", True))
    assert series.unit_label == "kWh"
    assert len(series.months) == 11
    assert series.months[date(2026, 1, 31)] == 700
    assert series.months[date(2026, 11, 30)] == 3100
    assert series.forecast == 3750
    assert series.previous_year == pytest.approx(3410)

    first = await client.months(unit, periods[2], Meter("KW01", False))
    assert min(first.months) == date(2024, 7, 31)
    assert first.previous_year is None

    comparison = await client.comparison(unit, periods[0], Meter("HZ01", True))
    assert (comparison.average, comparison.own, comparison.reference_user) == (
        57,
        52,
        49,
    )
    assert (comparison.unit_label, comparison.precise) == ("kWh/m²", False)
    # One month alone is the difference between two month ends.
    water = Meter("KW01", False)
    now = await client.comparison(unit, periods[0], water)
    before = await client.comparison(unit, periods[0], water, date(2026, 10, 31))
    month = now.minus(before)
    assert now.precise
    assert month.own == pytest.approx(2.8)
    assert month.percent == pytest.approx(2.8 / (36.4 / 12) * 100, rel=0.01)
    assert now.minus(None) is now
    assert await client.rooms(unit, periods[0], "HZ01") == []
    assert portal.logins == 1


async def test_rooms(client: BrunataClient, portal: FakePortal) -> None:
    """Several devices in a room are added up."""
    portal.rooms["HZ01"] = [
        ("001", "Wohnzimmer", "100.0"),
        ("001", "Wohnzimmer", "20.5"),
        ("002", "", "7"),
        ("003", "Bad", ""),
    ]
    await client.login(EMAIL, PASSWORD)
    [unit] = await client.user_units()
    periods = await client.periods(unit)
    rooms = await client.rooms(unit, periods[0], "HZ01")
    assert [(room.name, room.value, room.unit_label) for room in rooms] == [
        ("Wohnzimmer", 120.5, "Einh."),
        ("002", 7, "Einh."),
    ]


async def test_wrong_password(client: BrunataClient, portal: FakePortal) -> None:
    """There is exactly one attempt and no basic auth after a refusal."""
    with pytest.raises(BrunataAuthError) as err:
        await client.login(EMAIL, "falsch")
    assert err.value.code == "/BME/LOGON/001"
    assert portal.logins == 1
    assert portal.calls["session"] == 0


async def test_password_not_encodable(
    client: BrunataClient, portal: FakePortal
) -> None:
    """The web app cannot send such passwords either."""
    with pytest.raises(BrunataAuthError, match="unsupported_character"):
        await client.login(EMAIL, "pass€")
    assert portal.logins == 0


@pytest.mark.parametrize(
    ("step", "status", "body", "error"),
    [
        (
            "CredentialSet",
            500,
            FakePortal.error("/BME/X/1"),
            BrunataLoginRejectedError,
        ),
        ("CredentialSet", 503, "<html>", BrunataConnectionError),
        ("CredentialSet", 403, "<html>", BrunataConnectionError),
        ("CredentialSet", 201, "<html>", BrunataResponseError),
        ("CredentialSet", 201, '{"d": {"Userid": ""}}', BrunataLoginRejectedError),
        ("session", 302, "", BrunataLoginRejectedError),
        ("session", 401, "", BrunataLoginRejectedError),
        ("session", 200, "", BrunataLoginRejectedError),
        ("session", 502, "", BrunataConnectionError),
    ],
)
async def test_login_errors(
    client: BrunataClient,
    portal: FakePortal,
    step: str,
    status: int,
    body: str,
    error: type[BrunataError],
) -> None:
    """Outages are not mistaken for wrong credentials."""
    portal.failures[step] = (status, body)
    with pytest.raises(error):
        await client.login(EMAIL, PASSWORD)
    assert portal.logins == 1


async def test_password_stays_on_host(
    client: BrunataClient, portal: FakePortal
) -> None:
    """A service address on another host must not receive the password."""
    portal.service_host = "evil.example.com"
    with pytest.raises(BrunataUnsupportedError, match="other_service_host"):
        await client.login(EMAIL, PASSWORD)
    assert portal.calls["session"] == 0


async def test_unreadable_service_host(
    client: BrunataClient, portal: FakePortal
) -> None:
    """An address that is not valid does not receive the password either."""
    portal.service_host = "[::1"
    with pytest.raises(BrunataUnsupportedError, match="other_service_host"):
        await client.login(EMAIL, PASSWORD)
    assert portal.calls["session"] == 0


async def test_probe(client: BrunataClient, portal: FakePortal) -> None:
    """Other systems and outages are told apart without credentials."""
    portal.sap_client = "301"
    assert await client.detect_sap_client() == "301"
    portal.supported = False
    with pytest.raises(BrunataUnsupportedError, match="no_sap_service"):
        await client.probe()
    portal.failures["metadata"] = (302, "")
    with pytest.raises(BrunataUnsupportedError, match="http_302"):
        await client.probe()
    portal.failures["metadata"] = (503, "")
    with pytest.raises(BrunataConnectionError, match="http_503"):
        await client.probe()
    assert portal.logins == 0


async def test_unreachable(client: BrunataClient) -> None:
    """Network errors become connection errors."""
    client._base_url = "http://127.0.0.1:1"
    with pytest.raises(BrunataConnectionError):
        await client.probe()


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ("<html>", "invalid_response"),
        ("[]", "invalid_response"),
        ('{"d": {"results": 1}}', "invalid_response"),
        ('{"d": {"results": []}}', "no_period"),
        ('{"d": {"results": [{"Abdatum": "2026"}]}}', "invalid_date"),
        ('{"d": {"results": [{"Units": {"results": null}}]}}', "invalid_response"),
        ('{"d": {"results": [{"Units": {"results": [null]}}]}}', "invalid_response"),
    ],
)
async def test_unexpected_periods(
    client: BrunataClient, portal: FakePortal, body: str, code: str
) -> None:
    """Changed responses are reported, not guessed."""
    await client.login(EMAIL, PASSWORD)
    [unit] = await client.user_units()
    portal.failures["DatesSet"] = (200, body)
    with pytest.raises(BrunataResponseError, match=code):
        await client.periods(unit)


@pytest.mark.parametrize("zone", [ZoneInfo("Europe/Berlin"), ZoneInfo("UTC")])
async def test_days(client: BrunataClient, portal: FakePortal, zone: tzinfo) -> None:
    """A day is the same whether it starts in Germany or in UTC."""
    portal.zone = zone
    await client.login(EMAIL, PASSWORD)
    [unit] = await client.user_units()
    periods = await client.periods(unit)
    assert [(period.start, period.end) for period in periods] == portal.periods
    series = await client.months(unit, periods[1], Meter("HZ01", True))
    assert [(day.month, day.day) for day in series.months] == [
        *((1, 31), (2, 28), (3, 31), (4, 30), (5, 31), (6, 30)),
        *((7, 31), (8, 31), (9, 30), (10, 31), (11, 30), (12, 31)),
    ]


async def test_newest_months(client: BrunataClient, portal: FakePortal) -> None:
    """Only a problem with a new period leads to the one before."""
    await client.login(EMAIL, PASSWORD)
    [unit] = await client.user_units()
    periods = await client.periods(unit)
    meter = Meter("HZ01", True)
    period, series = await client.newest_months(unit, periods, meter, may_fail=True)
    assert (period.start.year, len(series.months)) == (2026, 11)

    portal.years_without_data = {2026}
    period, series = await client.newest_months(unit, periods, meter, may_fail=True)
    assert (period.start.year, len(series.months)) == (2025, 12)
    with pytest.raises(BrunataResponseError, match="NP_UVI/001"):
        await client.newest_months(unit, periods, meter, may_fail=False)
    with pytest.raises(BrunataResponseError, match="NP_UVI/001"):
        await client.newest_months(unit, periods[:1], meter, may_fail=True)

    portal.failures["CumuConsMonCompSet"] = (503, "")
    calls = portal.calls["CumuConsMonCompSet"]
    with pytest.raises(BrunataConnectionError):
        await client.newest_months(unit, periods, meter, may_fail=True)
    assert portal.calls["CumuConsMonCompSet"] == calls + 1


def test_current_options() -> None:
    """The meters of the period before are used until the new one is filled."""
    heating, water = UnitOption("HZ01", "KWH", "kWh"), UnitOption("KW01", "MTQ", "m³")
    new = Period(date(2027, 1, 1), date(2027, 1, 1), (heating,))
    old = Period(date(2026, 1, 1), date(2026, 12, 31), (heating, water))
    january, march = date(2027, 1, 5), date(2027, 3, 10)
    assert set(current_options([new, old], january)) == {heating, water}
    assert current_options([new, old], march) == (heating,)
    assert current_options([new], january) == (heating,)


@pytest.mark.parametrize(
    ("status", "body", "error"),
    [
        (401, "<html>", BrunataSessionError),
        (302, "", BrunataSessionError),
        (400, FakePortal.error("/BME/NP_UVI/001"), BrunataRefusedError),
        (500, FakePortal.error("/BME/NP_UVI/001"), BrunataRefusedError),
        (500, "<html>", BrunataConnectionError),
        (404, "<html>", BrunataResponseError),
    ],
)
async def test_kinds_of_problems(
    client: BrunataClient,
    portal: FakePortal,
    status: int,
    body: str,
    error: type[BrunataError],
) -> None:
    """No data, a lost session and an outage are different things."""
    await client.login(EMAIL, PASSWORD)
    [unit] = await client.user_units()
    [period, *_] = await client.periods(unit)
    portal.failures["CumuConsumptionRoomSet"] = (status, body)
    with pytest.raises(BrunataError) as err:
        await client.rooms(unit, period, "HZ01")
    assert type(err.value) is error


async def test_unexpected_numbers(client: BrunataClient, portal: FakePortal) -> None:
    """A wrong number must never become a value."""
    await client.login(EMAIL, PASSWORD)
    [unit] = await client.user_units()
    [period, *_] = await client.periods(unit)
    portal.failures["CumuConsMonCompSet"] = (
        200,
        '{"d": {"results": [{"Datum": "/Date(1769817600000)/", "Aktuell": "1.234,5"}]}}',
    )
    with pytest.raises(BrunataResponseError, match="invalid_number"):
        await client.months(unit, period, Meter("HZ01", True))


async def test_session_is_needed(client: BrunataClient, portal: FakePortal) -> None:
    """Without a login the portal answers with 401."""
    with pytest.raises(BrunataResponseError, match="http_401"):
        await client.user_units()
    portal.units = [UNIT, SECOND_UNIT]
    await client.login(EMAIL, PASSWORD)
    assert len(await client.user_units()) == 2


async def test_request_log_has_no_identifiers(
    client: BrunataClient, portal: FakePortal
) -> None:
    """The log is published in reports."""
    await client.login(EMAIL, PASSWORD)
    [unit] = await client.user_units()
    await client.periods(unit)
    text = str(list(client.requests))
    for secret in (EMAIL, PASSWORD, USER_ID, UNIT, unit.partner, "Muster"):
        assert secret not in text
    assert client.requests[-1].rows == 3


async def test_weather_adjusted(client: BrunataClient, portal: FakePortal) -> None:
    """Single months are added up. A portal without the option is noticed."""
    await client.login(EMAIL, PASSWORD)
    [unit] = await client.user_units()
    [period, *_] = await client.periods(unit)
    meter = Meter("HZ01", True, True)
    series = await client.months(unit, period, meter)
    assert series.months[date(2026, 1, 31)] == 630
    assert series.months[date(2026, 11, 30)] == pytest.approx(2790)
    assert len(series.months) == 11
    assert series.forecast is None
    portal.estimates = True
    again = await client.months(unit, replace(period, end=date(2026, 12, 31)), meter)
    assert again == series
    portal.ignores_weather = True
    with pytest.raises(BrunataResponseError, match="not_weather_adjusted"):
        await client.months(unit, period, meter)
