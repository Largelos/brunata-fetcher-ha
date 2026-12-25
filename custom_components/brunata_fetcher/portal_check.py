"""Find out what the portal offers for an account and describe it.

The report is meant to be published. It contains only the structure of the
data: no identifiers, addresses, consumption values or credentials.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date
from functools import partial
from urllib.parse import urlencode

from homeassistant.const import __version__ as HA_VERSION
from homeassistant.loader import Integration
from homeassistant.util import dt as dt_util

from .api import (
    BrunataClient,
    BrunataConnectionError,
    BrunataError,
    BrunataRefusedError,
    BrunataSessionError,
    Meter,
    Period,
    UserUnit,
    current_options,
    derive_meters,
)
from .const import (
    EXTRA_CURRENT_MONTH,
    EXTRA_LAST_MONTH,
    EXTRA_NATIONAL_AVERAGE,
    EXTRA_PREVIOUS_FORECAST,
    EXTRA_PROPERTY_AVERAGE,
    EXTRA_PROPERTY_PERCENT,
    EXTRA_PROPERTY_PERCENT_MONTH,
    EXTRA_ROOMS,
    EXTRA_ROOMS_ADJUSTED,
    EXTRAS,
    REPO_URL,
)
from .takeover import room_slug

_MAX_REPORT = 5000


@dataclass(slots=True)
class PortalCheck:
    """What was found."""

    # Meter key -> unit label
    meters: dict[str, str] = field(default_factory=dict)
    extras: list[str] = field(default_factory=list)
    periods: list[Period] = field(default_factory=list)
    # Newest value per meter, only for the user
    values: dict[str, tuple[float, str]] = field(default_factory=dict)
    # Converted name of a room -> key
    rooms: dict[str, str] = field(default_factory=dict)
    lines: list[str] = field(default_factory=list)
    # What could not be read: meter key -> unit label, or "comparison" and "rooms"
    # without a label
    unreadable: dict[str, str] = field(default_factory=dict)


async def _ask[T](request: Callable[[], Awaitable[T]]) -> T:
    """Ask a second time after a wrong or empty answer.

    What is not found here is not offered, so a single wrong answer must not count.
    """
    try:
        if answer := await request():
            return answer
    except BrunataConnectionError, BrunataRefusedError, BrunataSessionError:
        raise
    except BrunataError:
        pass
    return await request()


async def async_check(client: BrunataClient, units: list[UserUnit]) -> PortalCheck:
    """Read the newest billing period of the selected flats."""
    check = PortalCheck()
    extras: set[str] = set()
    for number, unit in enumerate(units, 1):
        periods = await _ask(partial(client.periods, unit))
        if len(periods) > len(check.periods):
            check.periods = periods
        check.lines.append(
            f"- Unit {number}: {len(periods)} billing periods, "
            f"{periods[-1].start.isoformat()} to {periods[0].end.isoformat()}"
        )
        today = dt_util.now().date()
        options = current_options(periods, today)
        with_values: list[Period] = []
        for meter, label in derive_meters(options):
            if period := await _check_meter(
                client, unit, periods, meter, label, check, extras, today
            ):
                with_values.append(period)
        # A new period may not have values yet, so rooms would be missing, too.
        newest = max(with_values, key=lambda item: item.start, default=periods[0])
        for cost_type in dict.fromkeys(option.cost_type for option in options):
            try:
                rooms = await _ask(partial(client.rooms, unit, newest, cost_type))
            except BrunataConnectionError, BrunataSessionError:
                raise
            except BrunataError as err:
                check.lines.append(f"  - {cost_type} rooms: error {err.code}")
                # Accounts without rooms may get an error that says so.
                if not isinstance(err, BrunataRefusedError):
                    check.unreadable["rooms"] = ""
                continue
            if rooms:
                extras.add(EXTRA_ROOMS)
                check.rooms |= {room_slug(room.name): room.key for room in rooms}
                if (
                    Meter(cost_type, True, True).key in check.meters
                    and rooms[0].share is not None
                ):
                    extras.add(EXTRA_ROOMS_ADJUSTED)
            check.lines.append(f"  - {cost_type} rooms: {len(rooms)}")
    check.extras = [extra for extra in EXTRAS if extra in extras]
    # Another flat may have it.
    for key in (*check.meters, *check.extras):
        check.unreadable.pop(key, None)
    return check


async def _check_meter(
    client: BrunataClient,
    unit: UserUnit,
    periods: list[Period],
    meter: Meter,
    label: str,
    check: PortalCheck,
    extras: set[str],
    today: date,
) -> Period | None:
    """Check one meter. It is only offered if it can be read.

    Returns the period that has values.
    """
    try:
        period, series = await _ask(
            partial(
                client.newest_months,
                unit,
                periods,
                meter,
                may_fail=periods[0].is_new(today),
            )
        )
    except BrunataConnectionError, BrunataSessionError:
        raise
    except BrunataError as err:
        check.lines.append(f"  - {meter.key} ({label}): error {err.code}")
        check.unreadable[meter.key] = label
        return None
    check.meters.setdefault(meter.key, label)
    if series.months:
        extras.add(EXTRA_LAST_MONTH)
        check.values.setdefault(
            meter.key, (series.months[max(series.months)], series.unit_label)
        )
    if meter.weather_adjusted:
        check.lines.append(
            f"  - {meter.key} ({label}): {len(series.months)} months in "
            f"{series.unit_label or '-'}"
        )
        return period if series.months else None
    has_previous = series.previous_year is not None
    has_forecast = series.forecast is not None
    if has_previous or has_forecast:
        extras.add(EXTRA_PREVIOUS_FORECAST)
    if has_forecast:
        extras.add(EXTRA_CURRENT_MONTH)
    try:
        comparison = await _ask(partial(client.comparison, unit, period, meter))
        compared = comparison.unit_label if comparison else "no"
        if comparison:
            extras.add(EXTRA_PROPERTY_AVERAGE)
            if comparison.reference_user is not None:
                extras.add(EXTRA_NATIONAL_AVERAGE)
            if comparison.percent is not None:
                extras.add(EXTRA_PROPERTY_PERCENT)
                if comparison.precise:
                    extras.add(EXTRA_PROPERTY_PERCENT_MONTH)
    except BrunataConnectionError, BrunataSessionError:
        raise
    except BrunataError as err:
        compared = f"error {err.code}"
        if not isinstance(err, BrunataRefusedError):
            check.unreadable["comparison"] = ""
    check.lines.append(
        f"  - {meter.key} ({label}): {len(series.months)} months in "
        f"{series.unit_label or '-'}, previous year {_yes(has_previous)}, "
        f"forecast {_yes(has_forecast)}, property average {compared}"
    )
    return period if series.months else None


def _yes(value: bool) -> str:
    """Format a flag."""
    return "yes" if value else "no"


def create_report(
    integration: Integration,
    client: BrunataClient | None,
    host: str,
    problem: str | None,
    check: PortalCheck | None = None,
) -> str:
    """Create a report in Markdown."""
    lines = [
        f"- Integration {integration.version}, Home Assistant {HA_VERSION}",
        f"- Portal: {host}",
    ]
    if problem:
        lines.append(f"- Problem: {problem}")
    if client:
        lines.append("- Requests:")
        lines += [
            f"  - {item.name}: HTTP {item.status or '-'}"
            + (f", {item.rows} rows" if item.rows is not None else "")
            + (f", {item.code}" if item.code else "")
            + f", {item.milliseconds} ms"
            for item in client.requests
        ]
    if check:
        lines += ["- Data:", *check.lines]
    return "\n".join(lines)[:_MAX_REPORT]


def issue_url(host: str, report: str) -> str:
    """Return a link that opens a prefilled GitHub issue."""
    return f"{REPO_URL}/issues/new?" + urlencode(
        {
            "template": "portal.yml",
            "title": f"Portal check: {host}",
            "report": report,
        }
    )
