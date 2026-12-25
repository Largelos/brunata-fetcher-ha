"""Tests for the calculation of the history."""

from __future__ import annotations

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pytest

from custom_components.brunata_fetcher.models import PeriodHistory
from custom_components.brunata_fetcher.statistics import (
    Point,
    _converted,
    _position,
    build_points,
    signature,
    total_at,
)

BERLIN = ZoneInfo("Europe/Berlin")
HISTORY = [
    PeriodHistory(
        date(2025, 1, 1),
        date(2025, 3, 31),
        {date(2025, 3, 31): 30.0, date(2025, 1, 31): 10.0},
    ),
    PeriodHistory(date(2025, 4, 1), date(2025, 4, 30), {}),
    PeriodHistory(
        date(2024, 7, 1),
        date(2024, 12, 31),
        {date(2024, 7, 31): 1.0, date(2024, 12, 31): 5.0},
    ),
]


def test_build_points() -> None:
    """Years are added up, months are put into their last local hour."""
    assert build_points(HISTORY, BERLIN) == [
        Point(datetime(2024, 6, 30, 22, tzinfo=UTC), 0, 0),
        Point(datetime(2024, 7, 31, 21, tzinfo=UTC), 1, 1),
        Point(datetime(2024, 12, 31, 22, tzinfo=UTC), 5, 5),
        Point(datetime(2025, 1, 31, 22, tzinfo=UTC), 10, 15),
        # Changed to daylight saving time the day before
        Point(datetime(2025, 3, 31, 21, tzinfo=UTC), 30, 35),
    ]
    assert build_points([], BERLIN) == []


def test_build_points_spread() -> None:
    """Each month is divided evenly, its last hour still has the exact value."""
    points = build_points(HISTORY, BERLIN, spread=True)
    readings = [point for point in points if point.reading]
    assert readings == build_points(HISTORY, BERLIN)
    # The start, July and December 2024, January and March 2025
    assert len(points) == 1 + 31 + 31 + 31 + 31
    july = [point for point in points if point.start < readings[1].start][1:]
    assert july[0].start == datetime(2024, 7, 1, 21, tzinfo=UTC)
    assert [point.total for point in july] == [
        pytest.approx(day / 31) for day in range(1, 31)
    ]
    # Nothing is known about August to November, so all is put into December.
    assert total_at(points, datetime(2024, 11, 30, 23, tzinfo=UTC)) == 1
    assert total_at(points, datetime(2024, 12, 1, 22, tzinfo=UTC)) == pytest.approx(
        1 + 4 / 31
    )
    # The state starts again with the period, the total does not.
    january = points[-61]
    assert january.start == datetime(2025, 1, 2, 22, tzinfo=UTC)
    assert january.state == pytest.approx(20 / 31)
    assert january.total == pytest.approx(5 + 20 / 31)


def test_build_points_spread_from_the_middle_of_a_month() -> None:
    """Days before the period have no consumption."""
    history = [
        PeriodHistory(date(2025, 4, 21), date(2025, 4, 30), {date(2025, 4, 30): 100.0})
    ]
    points = build_points(history, BERLIN, spread=True)
    assert [point.total for point in points] == [
        pytest.approx(value) for value in range(0, 101, 10)
    ]


def test_total_at() -> None:
    """The total is a step function."""
    points = build_points(HISTORY, BERLIN)
    assert total_at(points, datetime(2020, 1, 1, tzinfo=UTC)) == 0
    assert total_at(points, datetime(2024, 12, 31, 21, tzinfo=UTC)) == 1
    assert total_at(points, datetime(2024, 12, 31, 22, tzinfo=UTC)) == 5
    assert total_at(points, datetime(2026, 1, 1, tzinfo=UTC)) == 35


def test_signature() -> None:
    """Corrected values and other entity ids are written again."""
    points = build_points(HISTORY, BERLIN)
    mark = signature("sensor.a", points)
    assert mark == signature("sensor.a", list(points))
    assert mark != signature("sensor.b", points)
    assert mark != signature("sensor.a", points[:-1])


def test_convert() -> None:
    """Statistics may be stored in another unit of the same kind."""
    points = [Point(datetime(2025, 1, 1, tzinfo=UTC), 1500, 3000)]
    assert _converted(points, "kWh", "kWh") is points
    assert _converted(points, "kWh", "MWh")[0].total == pytest.approx(3)
    with pytest.raises(ValueError, match="incompatible"):
        _converted(points, "kWh", "m³")


@pytest.mark.parametrize(
    ("day", "state", "expected"),
    [
        # Before the first known month
        ((2024, 7, 10), 0.4, 0.4),
        # Exactly the published value
        ((2025, 1, 10), 5, 5),
        # Published value and an estimate for the running month
        ((2025, 2, 10), 18, 23),
        # January is not published yet, but the estimate has already started
        ((2025, 1, 10), 1.5, 6.5),
        # The period after the last known one has started
        ((2025, 4, 10), 4, 39),
    ],
)
def test_position(day: tuple[int, int, int], state: float, expected: float) -> None:
    """The state of an add-on is assigned to the right billing period."""
    points = build_points(HISTORY, BERLIN)
    assert _position(points, datetime(*day, tzinfo=UTC), state) == expected
