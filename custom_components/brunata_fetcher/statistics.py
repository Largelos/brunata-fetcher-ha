"""Write the monthly history into the long-term statistics of the sensors.

The portal publishes a month some time after it has ended. Home Assistant would
count that consumption on the day it was published. This module knows the real
month end values, so it

* adds the months before the sensor existed and
* moves the consumption of new months to the end of the month it belongs to.

The recorder keeps compiling statistics from the state of the sensor. Its next
sum is always "last short-term sum + change of the state". So the sums must not
simply be overwritten: first all existing sums are shifted so that the newest
one equals the known total, then single hours are corrected. A month is put
into its last hour because there is no finer data. On request it is spread evenly
over its days instead, the total of the month stays the same.
"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from enum import StrEnum
import hashlib
from itertools import takewhile
import logging
from typing import Any

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_import_statistics,
    get_last_short_term_statistics,
    get_metadata,
    statistics_during_period,
)
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import (
    BaseUnitConverter,
    EnergyConverter,
    VolumeConverter,
)

from .const import COST_MISSING, COST_OFF
from .models import PeriodHistory

_LOGGER = logging.getLogger(__name__)
_EPSILON = 1e-6
_CONVERTERS: tuple[type[BaseUnitConverter], ...] = (EnergyConverter, VolumeConverter)


class Result(StrEnum):
    """Outcome of an attempt to write the history."""

    DONE = "done"
    # Everything was handed over to the recorder. That is lost if Home Assistant
    # crashes, so it only counts as done after it was found in the database.
    WRITTEN = "written"
    # The recorder has not processed the current state yet.
    PENDING = "pending"
    # There are statistics that this integration did not create. They were kept
    # and are continued, but no history was added.
    KEPT = "kept"
    # The sensor uses a unit that cannot be converted.
    INCOMPATIBLE = "incompatible"


class Mark(StrEnum):
    """What is stored instead of a signature."""

    # Older statistics were kept, see Result.KEPT.
    KEPT = "kept"
    # Written by this integration, but it has to be compared again.
    OUTDATED = "outdated"


@dataclass(frozen=True, slots=True)
class Point:
    """A known value at the start of an hour."""

    start: datetime
    state: float
    total: float
    # Values of the days within a month are calculated, not read.
    reading: bool = True


def _hour(day: date, hour: int, time_zone: tzinfo) -> datetime:
    """Return a local hour in UTC."""
    return datetime.combine(day, time(hour), time_zone).astimezone(UTC)


def build_points(
    history: list[PeriodHistory], time_zone: tzinfo, *, spread: bool = False
) -> list[Point]:
    """Turn the billing periods into a continuous total.

    With ``spread`` each month is divided evenly among its days.
    """
    points: list[Point] = []
    total = 0.0
    for period in sorted(history, key=lambda item: item.start):
        if not period.months:
            continue
        if not points:
            points.append(Point(_hour(period.start, 0, time_zone), 0.0, 0.0))
        before = 0.0
        for day, value in sorted(period.months.items()):
            if spread:
                first = max(day.replace(day=1), period.start)
                days = (day - first).days + 1
                for index in range(1, days):
                    state = before + (value - before) * index / days
                    start = _hour(first + timedelta(days=index - 1), 23, time_zone)
                    points.append(Point(start, state, total + state, reading=False))
            before = value
            points.append(Point(_hour(day, 23, time_zone), value, total + value))
        total = points[-1].total
    return points


def signature(statistic_id: str, points: list[Point]) -> str:
    """Identify a history that has been written."""
    text = f"{statistic_id}|" + "|".join(
        f"{point.start.timestamp():.0f}:{point.total:.6f}" for point in points
    )
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def point_at(points: list[Point], moment: datetime) -> Point | None:
    """Return the last known value at a moment."""
    index = bisect_right(points, moment, key=lambda point: point.start)
    return points[index - 1] if index else None


def total_at(points: list[Point], moment: datetime) -> float:
    """Return the total that was reached at a moment."""
    point = point_at(points, moment)
    return point.total if point else 0.0


def _same(stored: float | None, wanted: float | None) -> bool:
    """Compare two values of the statistics."""
    if stored is None or wanted is None:
        return stored is wanted
    return abs(stored - wanted) <= _EPSILON


def _read(
    hass: HomeAssistant, statistic_id: str
) -> tuple[StatisticMetaData, dict[str, Any], list[dict[str, Any]]] | None:
    """Read what the recorder has. Runs in the executor of the recorder."""
    if not (found := get_metadata(hass, statistic_ids={statistic_id})):
        return None
    metadata = found[statistic_id][1]
    last = get_last_short_term_statistics(
        hass, 1, statistic_id, False, {"state", "sum"}
    ).get(statistic_id)
    if not last:
        return None
    unit_class, unit = metadata["unit_class"], metadata["unit_of_measurement"]
    rows = statistics_during_period(
        hass,
        dt_util.utc_from_timestamp(0),
        None,
        {statistic_id},
        "hour",
        {unit_class: unit} if unit_class and unit else None,
        {"state", "sum"},
    ).get(statistic_id, [])
    return metadata, dict(last[0]), [dict(row) for row in rows]


def _converted(points: list[Point], unit: str, wanted: str) -> list[Point]:
    """Convert to the unit in which the statistics are stored."""
    if unit == wanted:
        return points
    for converter in _CONVERTERS:
        if unit in converter.VALID_UNITS and wanted in converter.VALID_UNITS:
            convert = converter.converter_factory(unit, wanted)
            return [
                replace(point, state=convert(point.state), total=convert(point.total))
                for point in points
            ]
    raise ValueError("incompatible unit")


def _position(points: list[Point], moment: datetime, state: float) -> float:
    """Return the total that belongs to a state of an earlier sensor.

    The add-ons may already include an estimate for the running month, so the
    state can be higher than the last known point. A much lower state belongs to
    a billing period that has started after this point.
    """
    if not (point := point_at(points, moment)):
        return state
    base = point.total - point.state
    if state < point.state / 2:
        base = point.total
    return base + state


async def _async_join(
    hass: HomeAssistant,
    statistic_id: str,
    points: list[Point],
    last: dict[str, Any],
    unit: str,
    created: datetime,
) -> Result:
    """Continue older statistics without a jump.

    If the new sensor starts with a lower value, the recorder may take that for
    a new cycle of the meter and would count the whole value again. Only
    statistics since the change are corrected. That is checked again later.
    """
    instance = get_instance(hass)
    before = await instance.async_add_executor_job(
        _read_before, hass, statistic_id, created
    )
    if before is None:
        return Result.KEPT
    moment, state, total = before
    # An earlier sensor only knew the readings.
    readings = [point for point in points if point.reading]
    expected = total + points[-1].total - _position(readings, moment, state)
    offset = expected - last["sum"]
    if abs(offset) <= _EPSILON:
        return Result.KEPT
    start = created.replace(
        minute=created.minute - created.minute % 5, second=0, microsecond=0
    )
    instance.async_adjust_statistics(statistic_id, start, offset, unit)
    _LOGGER.debug("Joined the statistics of %s", statistic_id)
    return Result.PENDING


def _read_before(
    hass: HomeAssistant, statistic_id: str, created: datetime
) -> tuple[datetime, float, float] | None:
    """Return the last statistics of the earlier sensor.

    The moment is when the sensor got its last state. If the add-on has not read
    the portal for a long time, that state belongs to an earlier month.
    """
    metadata = get_metadata(hass, statistic_ids={statistic_id})[statistic_id][1]
    unit_class, unit = metadata["unit_class"], metadata["unit_of_measurement"]
    units = {unit_class: unit} if unit_class and unit else None
    rows: list[Any] = []
    # Short-term statistics are newer, but only kept for some days.
    for period, length in (("hour", 3600), ("5minute", 300)):
        rows += [
            row
            for row in statistics_during_period(
                hass,
                dt_util.utc_from_timestamp(0),
                created,
                {statistic_id},
                period,  # type: ignore[arg-type]
                units,
                {"state", "sum"},
            ).get(statistic_id, [])
            if row["start"] + length <= created.timestamp()
            and row.get("state") is not None
            and row.get("sum") is not None
        ]
    if not rows:
        return None
    state, total = rows[-1]["state"], rows[-1]["sum"]
    unchanged = takewhile(lambda row: _same(row["state"], state), reversed(rows))
    moment = min(row["start"] for row in unchanged)
    return dt_util.utc_from_timestamp(moment), state, total


def _fill_missing_costs(
    hass: HomeAssistant,
    metadata: StatisticMetaData,
    points: list[Point],
    rows: list[dict[str, Any]],
    last: dict[str, Any],
) -> Result:
    """Add only months without cost records, preserving even zero-cost months."""

    def month(moment: datetime) -> tuple[int, int]:
        local = dt_util.as_local(moment)
        return local.year, local.month

    occupied = {
        month(dt_util.utc_from_timestamp(row["start"])) for row in [*rows, last]
    }
    # Each gap adds a constant to later sums, not to later monthly expenses.
    # Group adjacent missing months so the recorder shifts each gap only once.
    stored = [row for row in rows if row["sum"] is not None]
    starts = [row["start"] for row in stored]
    shifts: dict[int, float] = {}
    additions: list[StatisticData] = []
    offset = previous = 0.0
    for point in points:
        delta = point.total - previous
        previous = point.total
        if month(point.start) in occupied:
            continue
        index = bisect_right(starts, point.start.timestamp())
        base = stored[index - 1]["sum"] if index else 0.0
        offset += delta
        shifts[index] = shifts.get(index, 0.0) + delta
        additions.append(
            {"start": point.start, "state": point.state, "sum": base + offset}
        )
    if not additions:
        return Result.DONE

    instance = get_instance(hass)
    for index, amount in shifts.items():
        if amount:
            start = starts[index] if index < len(starts) else last["start"]
            instance.async_adjust_statistics(
                metadata["statistic_id"],
                dt_util.utc_from_timestamp(start).replace(minute=0),
                amount,
                metadata["unit_of_measurement"] or "",
            )
    async_import_statistics(hass, metadata, additions)
    return Result.WRITTEN


async def async_write_history(
    hass: HomeAssistant,
    statistic_id: str,
    unit: str,
    points: list[Point],
    created: datetime,
    *,
    rewrite: bool,
    cost_mode: str = COST_OFF,
) -> Result:
    """Bring the statistics of a sensor in line with the known history.

    ``created`` is when this integration was set up. Older statistics belong to
    something else, e.g. the add-on. They are only changed with ``rewrite``.
    Months before the first point are not known to the portal (anymore). They always
    stay as they are and the known total continues them.
    """
    if not points:
        return Result.DONE
    instance = get_instance(hass)
    # What was handed over before must not be corrected twice.
    await instance.async_block_till_done()
    found = await instance.async_add_executor_job(_read, hass, statistic_id)
    if found is None:
        return Result.PENDING
    metadata, last, rows = found
    stored_unit = metadata["unit_of_measurement"] or ""
    try:
        points = _converted(points, unit, stored_unit)
    except ValueError:
        return Result.INCOMPATIBLE

    newest = points[-1]
    if last["state"] is None or last["sum"] is None:
        return Result.PENDING
    # Energy starts counting costs at setup, not at the start of the billing
    # period. The caller has already checked the underlying meter's state.
    if cost_mode == COST_MISSING:
        return _fill_missing_costs(hass, metadata, points, rows, last)
    if cost_mode == COST_OFF and abs(last["state"] - newest.state) > max(
        _EPSILON, abs(newest.state) * _EPSILON
    ):
        return Result.PENDING

    first_known = points[0].start.timestamp()
    unknown = [row for row in rows if row["start"] < first_known]
    base = next((row["sum"] for row in reversed(unknown) if row["sum"] is not None), 0)
    unshifted = points
    points = [replace(point, total=point.total + base) for point in points]
    newest = points[-1]

    known = {point.start.timestamp() for point in points}
    old_until = (created - timedelta(hours=1)).timestamp()
    offset = newest.total - last["sum"]
    corrections: list[StatisticData] = []
    recorded: dict[float, float] = {}
    changes_old = False
    for row in rows:
        if row["sum"] is None:
            continue
        start = dt_util.utc_from_timestamp(row["start"])
        is_unknown = row["start"] < first_known
        expected = row["sum"] if is_unknown else total_at(points, start)
        is_old = row["start"] < old_until
        if not is_old and row["state"] is not None:
            recorded[row["start"]] = row["state"]
        # A constant shift would be harmless, but it is a change, too.
        if is_old and abs(row["sum"] - expected) > _EPSILON:
            changes_old = True
        if row["start"] not in known and abs(row["sum"] + offset - expected) > _EPSILON:
            # States that this sensor had are kept.
            state = row["state"]
            if is_old and not is_unknown:
                point = point_at(points, start)
                state = point.state if point else 0.0
            corrections.append({"start": start, "state": state, "sum": expected})
    if changes_old and not rewrite:
        return await _async_join(
            hass, statistic_id, unshifted, last, stored_unit, created
        )

    statistics: list[StatisticData] = [
        {
            "start": point.start,
            "state": point.state
            if point.reading
            else recorded.get(point.start.timestamp(), point.state),
            "sum": point.total,
        }
        for point in points
    ]
    stored = {row["start"]: row for row in rows}
    if (
        abs(offset) <= _EPSILON
        and not corrections
        and all(
            (existing := stored.get(item["start"].timestamp()))
            and _same(existing["state"], item["state"])
            and _same(existing["sum"], item["sum"])
            for item in statistics
        )
    ):
        return Result.DONE

    if abs(offset) > _EPSILON:
        first = min([last["start"], *(row["start"] for row in rows)])
        instance.async_adjust_statistics(
            statistic_id,
            # Short-term statistics may start earlier than the first full hour.
            dt_util.utc_from_timestamp(first) - timedelta(hours=1),
            offset,
            stored_unit,
        )
    statistics += corrections
    async_import_statistics(
        hass,
        {
            "mean_type": StatisticMeanType.NONE,
            "has_sum": True,
            "name": None,
            "source": "recorder",
            "statistic_id": statistic_id,
            "unit_class": metadata["unit_class"],
            "unit_of_measurement": metadata["unit_of_measurement"],
        },
        statistics,
    )
    _LOGGER.debug("Wrote %d statistics for %s", len(statistics), statistic_id)
    return Result.WRITTEN


async def async_write_measurements(
    hass: HomeAssistant,
    statistic_id: str,
    values: dict[date, float],
    time_zone: tzinfo,
) -> Result:
    """Add earlier values of a sensor that measures, e.g. a percentage.

    The values are put into the last hour of each month, but only before the
    first statistics from somewhere else. So these are never changed.
    """
    if not values:
        return Result.DONE
    hours = {_hour(day, 23, time_zone): value for day, value in values.items()}
    own = {start.timestamp() for start in hours}

    def _read_means() -> tuple[StatisticMetaData, float, dict[float, Any]] | None:
        if not (found := get_metadata(hass, statistic_ids={statistic_id})):
            return None
        rows = statistics_during_period(
            hass,
            dt_util.utc_from_timestamp(0),
            None,
            {statistic_id},
            "hour",
            None,
            {"mean"},
        ).get(statistic_id, [])
        first = next((row["start"] for row in rows if row["start"] not in own), 0)
        if not first:
            return None
        return (
            found[statistic_id][1],
            first,
            {row["start"]: row["mean"] for row in rows},
        )

    instance = get_instance(hass)
    await instance.async_block_till_done()
    found = await instance.async_add_executor_job(_read_means)
    if found is None:
        return Result.PENDING
    metadata, first, stored = found
    if metadata["has_sum"] or metadata["mean_type"] is StatisticMeanType.NONE:
        return Result.INCOMPATIBLE
    statistics: list[StatisticData] = [
        {"start": start, "mean": value, "min": value, "max": value}
        for start, value in sorted(hours.items())
        if start.timestamp() < first
    ]
    if all(
        _same(stored.get(item["start"].timestamp()), item["mean"])
        for item in statistics
    ):
        return Result.DONE
    async_import_statistics(
        hass,
        {
            "mean_type": metadata["mean_type"],
            "has_sum": False,
            "name": None,
            "source": "recorder",
            "statistic_id": statistic_id,
            "unit_class": metadata["unit_class"],
            "unit_of_measurement": metadata["unit_of_measurement"],
        },
        statistics,
    )
    return Result.WRITTEN


def measurement_signature(statistic_id: str, values: dict[date, float]) -> str:
    """Identify measurements that have been written."""
    text = f"{statistic_id}|" + "|".join(
        f"{day}:{value:.3f}" for day, value in sorted(values.items())
    )
    return hashlib.sha256(text.encode()).hexdigest()[:16]
