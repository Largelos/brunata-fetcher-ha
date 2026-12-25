"""Damaged answers may only lead to errors that the integration knows."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
import copy
from datetime import date
import json
import random
from typing import Any

import aiohttp
import pytest

from custom_components.brunata_fetcher.api import (
    BrunataClient,
    BrunataError,
    RequestLogEntry,
    current_options,
    derive_meters,
)

from .fake_portal import EMAIL, PASSWORD, FakePortal

ROUNDS = 5000
VALUES: list[Any] = [
    None,
    "",
    0,
    -1,
    1e308,
    float("nan"),
    float("inf"),
    True,
    False,
    [],
    {},
    [None],
    "x",
    "1,5",
    "/Date(0)/",
    "/Date(-99999999999999999)/",
    "9" * 5000,
    "\0",
    "💧",
    {"results": None},
    {"results": [None]},
    {"results": {}},
    "https://[::1",
    "KWH",
]


def _paths(value: Any, path: tuple[Any, ...] = ()) -> Iterator[tuple[Any, ...]]:
    """Return the way to every value in a JSON document."""
    yield path
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _paths(item, (*path, key))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _paths(item, (*path, index))


def _damage(rng: random.Random, body: str) -> str:
    """Change an answer a little."""
    if rng.random() < 0.1:
        start = rng.randrange(len(body))
        filler = rng.choice(["", "\0", "}", "\ud83d"])
        return body[:start] + filler + body[start + rng.randrange(1, 40) :]
    document = json.loads(body)
    for _ in range(rng.choice([1, 1, 1, 2, 4])):
        path = rng.choice(list(_paths(document)))
        if not path:
            document = copy.deepcopy(rng.choice(VALUES))
            continue
        parent = document
        for key in path[:-1]:
            parent = parent[key]
        action = rng.random()
        if action < 0.25:
            del parent[path[-1]]
        elif action < 0.35 and isinstance(parent, list):
            parent.append(copy.deepcopy(parent[path[-1]]))
        else:
            parent[path[-1]] = copy.deepcopy(rng.choice(VALUES))
    return json.dumps(document)


async def _read_everything(client: BrunataClient) -> None:
    await client.login(EMAIL, PASSWORD)
    for unit in await client.user_units():
        periods = await client.periods(unit)
        options = current_options(periods, date(2026, 12, 5))
        for meter, _ in derive_meters(options):
            period, _ = await client.newest_months(unit, periods, meter, may_fail=True)
            if not meter.weather_adjusted:
                await client.comparison(unit, period, meter)
        for cost_type in dict.fromkeys(option.cost_type for option in options):
            await client.rooms(unit, periods[0], cost_type)


async def test_damaged_answers(portal: FakePortal) -> None:
    """The seed makes every failure repeatable."""
    portal.rooms["HZ01"] = [("001", "Bad", "12.5"), ("002", "Küche", "3")]
    answers: list[tuple[int, str]] = []
    results: Counter[str] = Counter()
    unexpected: dict[str, int] = {}
    async with aiohttp.ClientSession(
        cookie_jar=aiohttp.CookieJar(unsafe=True)
    ) as session:
        client = BrunataClient(session, portal.base_url)
        send = client._request

        async def record(*args: Any, **kwargs: Any) -> tuple[int, str]:
            answers.append(await send(*args, **kwargs))
            return answers[-1]

        client._request = record  # type: ignore[method-assign]
        await _read_everything(client)
        # The cookies of this login stay, because the answers are only replayed.
        session.cookie_jar.clear = lambda *_: None  # type: ignore[method-assign]
        documents = [
            index for index, (_, body) in enumerate(answers) if body.startswith("{")
        ]
        assert len(documents) > 10

        for seed in range(ROUNDS):
            rng = random.Random(seed)
            damaged = rng.choice(documents)
            replay = iter(range(len(answers) * 2))

            async def answer(
                *_: Any,
                rng: random.Random = rng,
                damaged: int = damaged,
                replay: Iterator[int] = replay,
                **__: Any,
            ) -> tuple[int, str]:
                client.requests.append(RequestLogEntry("replay", 200, None, 1))
                index = next(replay)
                status, body = answers[min(index, len(answers) - 1)]
                return status, _damage(rng, body) if index == damaged else body

            client._request = answer  # type: ignore[method-assign]
            try:
                await _read_everything(client)
            except BrunataError:
                results["error"] += 1
            except Exception as err:
                unexpected.setdefault(repr(err), seed)
            else:
                results["read"] += 1
    if unexpected:
        pytest.fail(f"Unexpected errors with these seeds: {unexpected}")
    assert min(results["error"], results["read"]) > ROUNDS / 5
