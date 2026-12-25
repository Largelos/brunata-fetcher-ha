"""Client for the SAP OData services behind the Brunata "Nutzerportal".

This module does not import Home Assistant. It never logs credentials, cookies,
identifiers, addresses or consumption values.

Login works like in the portal's own web app:
1. ``CredentialSet`` with action ``validLCR`` checks e-mail and password and
   returns the SAP user id. It does not create a session.
2. A GET with HTTP basic auth (SAP user id and password) creates the session.
"""

from __future__ import annotations

import base64
from collections import deque
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
import json
import re
import time
from typing import Any
from urllib.parse import parse_qs, urlsplit

import aiohttp

DEFAULT_SAP_CLIENT = "201"

_ODATA = "/sap/opu/odata/bme"
_LOGON = f"{_ODATA}/NP_REG_LOGON_SRV_01"
_LAUNCHER = f"{_ODATA}/NP_APPLAUNCHER_SRV"
_DASHBOARD = f"{_ODATA}/NP_DASHBOARD_SRV"
_MONTHLY = f"{_ODATA}/NP_UVI_SRV"
_LOGIN_PAGE = "/np_anmeldung/index.html"
_SERVICES_PAGE = "/np_dienste/index.html"

_TIMEOUT = aiohttp.ClientTimeout(total=45)
# The first month of a billing period is published some days after it has ended.
_NEW_PERIOD = timedelta(days=62)
_KWH = "KWH"
_MWH = "MWH"


class BrunataError(Exception):
    """Base error. ``code`` is safe to log and to publish."""

    def __init__(self, code: str) -> None:
        """Store the code."""
        super().__init__(code)
        self.code = code


class BrunataConnectionError(BrunataError):
    """The portal cannot be reached or is down."""


class BrunataUnsupportedError(BrunataError):
    """The host is not a supported Brunata portal."""


class BrunataAuthError(BrunataError):
    """The portal clearly rejected the credentials."""


class BrunataLoginRejectedError(BrunataError):
    """The login failed, but the reason may also be the portal itself."""


class BrunataResponseError(BrunataError):
    """The portal answered with something unexpected."""


class BrunataSessionError(BrunataResponseError):
    """The portal does not know the session (anymore)."""


class BrunataRefusedError(BrunataResponseError):
    """The portal understood the request and has no answer, e.g. no data."""


@dataclass(frozen=True, slots=True)
class Portal:
    """A portal address."""

    base_url: str
    sap_client: str | None = None


@dataclass(frozen=True, slots=True)
class UserUnit:
    """A "Nutzeinheit" (flat) of the account."""

    unit_id: str
    partner: str
    label: str


@dataclass(frozen=True, slots=True)
class UnitOption:
    """A unit in which the portal offers a cost type."""

    cost_type: str
    code: str
    label: str
    weather_adjustable: bool = False


@dataclass(frozen=True, slots=True)
class Period:
    """A billing period. ``end`` is the last day with data."""

    start: date
    end: date
    options: tuple[UnitOption, ...]

    def is_new(self, today: date) -> bool:
        """Return if the portal may not have any values yet."""
        return today - self.start < _NEW_PERIOD


@dataclass(frozen=True, slots=True)
class Meter:
    """A cost type in one kind of unit, optionally adjusted for the weather."""

    cost_type: str
    in_kwh: bool
    weather_adjusted: bool = False

    @property
    def key(self) -> str:
        """Return a stable key."""
        return (
            f"{self.cost_type.lower()}_{'kwh' if self.in_kwh else 'native'}"
            f"{'_adjusted' if self.weather_adjusted else ''}"
        )

    @classmethod
    def from_key(cls, key: str) -> Meter:
        """Create from a key."""
        base = key.removesuffix("_adjusted")
        cost_type, _, kind = base.rpartition("_")
        return cls(cost_type.upper(), kind == "kwh", base != key)


@dataclass(frozen=True, slots=True)
class MonthSeries:
    """Cumulated month end values of one billing period."""

    unit_code: str
    unit_label: str
    months: dict[date, float]
    previous_year: float | None = None
    forecast: float | None = None
    # Cumulated values for all months of the period, estimated for future ones.
    projections: dict[date, float] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Comparison:
    """Comparison with the whole property."""

    unit_label: str
    average: float
    own: float | None
    reference_user: float | None

    @property
    def percent(self) -> float | None:
        """Return the own value in percent of the average."""
        if self.own is None or self.average <= 0:
            return None
        return self.own / self.average * 100

    @property
    def precise(self) -> bool:
        """Return if the values are exact enough to compare single months.

        Values per m² are rounded to whole numbers or are far below 1.
        """
        return "/m²" not in self.unit_label

    def follows(self, reading: float) -> bool:
        """Return if the own value is the reading of the meter.

        In a first, incomplete period the portal has returned higher values
        that dropped later. Single months cannot be calculated from them.
        """
        # Both are rounded to two decimals.
        return self.own is not None and abs(self.own - reading) < 0.02

    def minus(self, earlier: Comparison | None) -> Comparison:
        """Return the comparison of the time since an earlier month end."""
        if earlier is None:
            return self
        own = None
        if self.own is not None and earlier.own is not None:
            own = round(self.own - earlier.own, 6)
        return Comparison(
            self.unit_label, round(self.average - earlier.average, 6), own, None
        )


@dataclass(frozen=True, slots=True)
class RoomValue:
    """Consumption of one room."""

    cost_type: str
    room_id: str
    name: str
    value: float
    unit_code: str
    unit_label: str
    # Percentage of the whole flat
    share: float | None = None

    @property
    def key(self) -> str:
        """Return a stable key."""
        return f"{self.cost_type.lower()}_room_{self.room_id}"


@dataclass(frozen=True, slots=True)
class RequestLogEntry:
    """What happened with a request. Contains no identifiers."""

    name: str
    status: int | None
    code: str | None
    milliseconds: int
    rows: int | None = None


def parse_portal_url(text: str) -> Portal:
    """Turn a login address into a portal. Only the host matters."""
    text = text.strip()
    if "://" not in text:
        text = f"https://{text}"
    try:
        parts = urlsplit(text)
        host, port = parts.hostname, parts.port
    except ValueError as err:
        raise ValueError("invalid_url") from err
    if parts.scheme != "https" or not host or "." not in host or parts.username:
        raise ValueError("invalid_url")
    client = parse_qs(parts.query).get("sap-client", [""])[0]
    return Portal(
        f"https://{host}{f':{port}' if port else ''}",
        client if re.fullmatch(r"\d{3}", client) else None,
    )


def derive_meters(options: tuple[UnitOption, ...]) -> list[tuple[Meter, str]]:
    """Return the meters offered by the portal together with their unit label.

    kWh and MWh are the same quantity, so MWh is only used if there is no kWh.
    Weather adjusted values are offered in the first unit of the cost type.
    """
    by_type: dict[str, dict[str, str]] = {}
    adjustable: set[str] = set()
    for option in options:
        by_type.setdefault(option.cost_type, {})[option.code] = option.label
        if option.weather_adjustable:
            adjustable.add(option.cost_type)
    meters: list[tuple[Meter, str]] = []
    for cost_type, units in by_type.items():
        if energy := units.get(_KWH) or units.get(_MWH):
            meters.append((Meter(cost_type, True), energy))
        if others := [
            label for code, label in units.items() if code not in (_KWH, _MWH)
        ]:
            meters.append((Meter(cost_type, False), others[0]))
        if cost_type in adjustable:
            in_kwh = bool(energy)
            label = energy or others[0]
            meters.append((Meter(cost_type, in_kwh, True), label))
    return meters


def current_options(periods: list[Period], today: date) -> tuple[UnitOption, ...]:
    """Return what the portal offers now. A new period may be incomplete at first."""
    if len(periods) > 1 and periods[0].is_new(today):
        return periods[1].options + periods[0].options
    return periods[0].options


def _encode(text: str) -> str:
    """Encode like ``btoa`` in the portal's web app (Latin-1)."""
    try:
        return base64.b64encode(text.encode("latin-1")).decode("ascii")
    except UnicodeEncodeError as err:
        raise BrunataAuthError("unsupported_character") from err


def _date(value: Any) -> date:
    """Parse ``/Date(ms)/``. SAP encodes calendar days as midnight UTC.

    Midnight in Germany, which is on the day before in UTC, was reported, too.
    """
    if match := re.search(r"/Date\((-?\d+)", str(value)):
        try:
            moment = datetime.fromtimestamp(int(match[1]) / 1000, UTC)
            return (moment + timedelta(hours=12)).date()
        except (OverflowError, OSError, ValueError) as err:
            raise BrunataResponseError("invalid_date") from err
    raise BrunataResponseError("invalid_date")


def _number(value: Any) -> float | None:
    """Parse a number with decimal point. Empty means "not available"."""
    if value is None or not (text := str(value).strip()):
        return None
    try:
        number = float(text)
    except ValueError as err:
        raise BrunataResponseError("invalid_number") from err
    if not -1e12 < number < 1e12:
        raise BrunataResponseError("invalid_number")
    return number


def _text(row: dict[str, Any], key: str) -> str:
    """Return a stripped string field."""
    return str(row.get(key) or "").strip()


def _rows(payload: Any) -> list[dict[str, Any]]:
    """Return the rows of an OData v2 response."""
    data = payload.get("d") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        raise BrunataResponseError("invalid_response")
    rows = data.get("results", [data])
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise BrunataResponseError("invalid_response")
    return rows


def _odata_error_code(body: str) -> str | None:
    """Return the code of an OData error or None if it is not an OData error."""
    try:
        error = json.loads(body)["error"]
        code = str(error.get("code") or "unknown")
    except ValueError, KeyError, TypeError, AttributeError:
        return None
    return re.sub(r"[^\w/.-]", "", code)[:60] or "unknown"


class BrunataClient:
    """Talk to the portal. Needs a session with a cookie jar of its own."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        base_url: str,
        sap_client: str = DEFAULT_SAP_CLIENT,
    ) -> None:
        """Initialize the client."""
        self._session = session
        self._base_url = base_url.rstrip("/")
        self._sap_client = sap_client
        self.requests: deque[RequestLogEntry] = deque(maxlen=60)

    @property
    def base_url(self) -> str:
        """Return the address of the portal."""
        return self._base_url

    async def _request(
        self,
        name: str,
        path: str,
        *,
        method: str = "GET",
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        json_body: dict[str, str] | None = None,
    ) -> tuple[int, str]:
        """Send a request. Redirects are not followed, so nothing leaks."""
        started = time.monotonic()
        status: int | None = None
        code: str | None = None
        try:
            async with self._session.request(
                method,
                self._base_url + path,
                params={"sap-client": self._sap_client, **(params or {})},
                headers={
                    "Accept": "application/json",
                    "X-Requested-With": "XMLHttpRequest",
                    **(headers or {}),
                },
                json=json_body,
                allow_redirects=False,
                timeout=_TIMEOUT,
            ) as response:
                status = response.status
                body = await response.text(errors="replace")
                if status >= 400:
                    code = _odata_error_code(body)
                return status, body
        except TimeoutError as err:
            code = "timeout"
            raise BrunataConnectionError(code) from err
        except aiohttp.ClientError as err:
            code = type(err).__name__
            raise BrunataConnectionError(code) from err
        finally:
            self.requests.append(
                RequestLogEntry(
                    name, status, code, int((time.monotonic() - started) * 1000)
                )
            )

    async def _query(
        self,
        name: str,
        path: str,
        params: dict[str, str] | None = None,
        unit: UserUnit | None = None,
    ) -> list[dict[str, Any]]:
        """Read an entity set."""
        headers = (
            {"UserUnitID": unit.unit_id, "ContactPerson": unit.partner} if unit else {}
        )
        status, body = await self._request(
            name, path, params={"$format": "json", **(params or {})}, headers=headers
        )
        if status != 200:
            code = _odata_error_code(body)
            if status in (302, 401):
                raise BrunataSessionError(code or f"http_{status}")
            if code:
                raise BrunataRefusedError(code)
            if status >= 500:
                raise BrunataConnectionError(f"http_{status}")
            raise BrunataResponseError(f"http_{status}")
        try:
            rows = _rows(json.loads(body))
        except ValueError as err:
            raise BrunataResponseError("invalid_response") from err
        last = self.requests[-1]
        self.requests[-1] = RequestLogEntry(
            last.name, last.status, last.code, last.milliseconds, len(rows)
        )
        return rows

    async def probe(self) -> str:
        """Check without credentials that this is a supported portal.

        Returns the SAP client to use.
        """
        status, body = await self._request(
            "probe", f"{_LOGON}/$metadata", headers={"Accept": "*/*"}
        )
        if status >= 500:
            raise BrunataConnectionError(f"http_{status}")
        if status != 200 or 'Name="CredentialSet"' not in body:
            raise BrunataUnsupportedError(
                "no_sap_service" if status == 200 else f"http_{status}"
            )
        return self._sap_client

    async def detect_sap_client(self) -> str:
        """Read the SAP client from the public login page."""
        status, body = await self._request(
            "login_page", _LOGIN_PAGE, headers={"Accept": "text/html"}
        )
        if status == 200 and (
            match := re.search(r'name="sap-client"\s+content="(\d{3})"', body)
        ):
            self._sap_client = match[1]
        return self._sap_client

    async def login(self, email: str, password: str) -> str:
        """Log in with exactly one attempt and return the SAP user id."""
        self._session.cookie_jar.clear()
        status, body = await self._request(
            "validate_credentials",
            f"{_LOGON}/CredentialSet",
            method="POST",
            json_body={
                "Action": "validLCR",
                "Email": email,
                "Password": _encode(password),
            },
        )
        if status not in (200, 201):
            code = _odata_error_code(body)
            if status in (400, 401):
                raise BrunataAuthError(code or f"http_{status}")
            if code is None:
                raise BrunataConnectionError(f"http_{status}")
            raise BrunataLoginRejectedError(code)
        try:
            row = _rows(json.loads(body))[0]
        except (ValueError, IndexError) as err:
            raise BrunataResponseError("invalid_login_response") from err
        if not (user_id := _text(row, "Userid")):
            raise BrunataLoginRejectedError("no_user_id")
        self._check_service_host(_text(row, "Serviceurl"))

        status, _ = await self._request(
            "create_session",
            _SERVICES_PAGE,
            headers={
                "Accept": "text/html",
                "Authorization": f"Basic {_encode(f'{user_id}:{password}')}",
            },
        )
        cookies = {cookie.key for cookie in self._session.cookie_jar}
        if status >= 500:
            raise BrunataConnectionError(f"http_{status}")
        if status != 200:
            raise BrunataLoginRejectedError(f"session_http_{status}")
        if not any(
            name == "MYSAPSSO2" or name.startswith("SAP_SESSIONID") for name in cookies
        ):
            raise BrunataLoginRejectedError("no_session")
        return user_id

    def _check_service_host(self, service_url: str) -> None:
        """Never send the password to another host than the chosen one."""
        if not service_url:
            return
        if "://" not in service_url:
            service_url = f"https://{service_url}"
        try:
            host = urlsplit(service_url).netloc.lower()
        except ValueError:
            host = None
        if host != urlsplit(self._base_url).netloc:
            raise BrunataUnsupportedError("other_service_host")

    async def user_units(self) -> list[UserUnit]:
        """Return the flats of the account."""
        units: list[UserUnit] = []
        for row in await self._query("user_units", f"{_LAUNCHER}/UserContextSet"):
            unit_id, partner = _text(row, "UserUnitID"), _text(row, "Partner")
            if not unit_id or not partner:
                raise BrunataResponseError("incomplete_user_context")
            street = " ".join(
                part for part in (_text(row, "Street"), _text(row, "HouseNo")) if part
            )
            label = ", ".join(
                part for part in (street, _text(row, "FloorDescription")) if part
            )
            units.append(UserUnit(unit_id, partner, label))
        if not units:
            raise BrunataResponseError("no_user_unit")
        return units

    async def periods(self, unit: UserUnit) -> list[Period]:
        """Return the billing periods, newest first."""
        rows = await self._query(
            "periods",
            f"{_DASHBOARD}/DatesSet",
            {"$expand": "Units", "$filter": f"Nutzein eq '{unit.unit_id}'"},
            unit,
        )
        periods: list[Period] = []
        for row in rows:
            units = row.get("Units")
            options = (
                _rows({"d": {"results": [], **units}})
                if isinstance(units, dict)
                else []
            )
            periods.append(
                Period(
                    _date(row.get("Abdatum")),
                    _date(row.get("Bisdatum")),
                    tuple(
                        UnitOption(
                            _text(option, "CostType"),
                            _text(option, "Unit"),
                            _text(option, "UnitLabel") or _text(option, "Unit"),
                            option.get("WeatherAdjustable") is True,
                        )
                        for option in options
                        if _text(option, "CostType") and _text(option, "Unit")
                    ),
                )
            )
        if not periods:
            raise BrunataResponseError("no_period")
        return sorted(periods, key=lambda period: period.start, reverse=True)

    @staticmethod
    def _filter(
        unit: UserUnit, period: Period, cost_type: str, in_kwh: bool | None = None
    ) -> dict[str, str]:
        """Build the filter all consumption sets need."""
        expression = (
            f"Nutzein eq '{unit.unit_id}'"
            f" and Bis eq datetime'{period.end.isoformat()}T00:00:00'"
            f" and Kotyp eq '{cost_type}'"
        )
        if in_kwh is not None:
            expression += f" and InKwh eq {str(in_kwh).lower()}"
        return {"$filter": expression}

    async def months(self, unit: UserUnit, period: Period, meter: Meter) -> MonthSeries:
        """Return the cumulated month end values of a billing period."""
        if meter.weather_adjusted:
            return await self._adjusted_months(unit, period, meter)
        rows = await self._query(
            "months",
            f"{_DASHBOARD}/CumuConsMonCompSet",
            self._filter(unit, period, meter.cost_type, meter.in_kwh),
            unit,
        )
        rows = sorted(
            (row for row in rows if row.get("IsWeatherAdjusted") is not True),
            key=lambda row: _date(row.get("Datum")),
        )
        months: dict[date, float] = {}
        projections: dict[date, float] = {}
        previous_year = None
        unit_code = unit_label = ""
        for row in rows:
            day = _date(row.get("Datum"))
            if (projected := _number(row.get("Prognose"))) is not None:
                projections[day] = projected
            if not period.start <= day <= period.end:
                continue
            if (value := _number(row.get("Aktuell"))) is None:
                continue
            code, label = _text(row, "Massread"), _text(row, "MassreadTxt")
            if months and code != unit_code:
                raise BrunataResponseError("mixed_units")
            unit_code, unit_label = code, label or code
            months[day] = value
            previous_year = _number(row.get("Vorjahr"))
        forecast = projections[max(projections)] if projections else None
        return MonthSeries(
            unit_code, unit_label, months, previous_year, forecast, projections
        )

    async def newest_months(
        self, unit: UserUnit, periods: list[Period], meter: Meter, *, may_fail: bool
    ) -> tuple[Period, MonthSeries]:
        """Return the newest billing period that has values.

        A new period may be listed before its first month is published. The portal
        then answers without values or, with ``may_fail``, with an error.
        """
        newest, *older = periods[:2]
        try:
            series = await self.months(unit, newest, meter)
        except BrunataConnectionError:
            raise
        except BrunataError:
            if not older or not may_fail:
                raise
        else:
            if series.months or not older:
                return newest, series
        return older[0], await self.months(unit, older[0], meter)

    async def _adjusted_months(
        self, unit: UserUnit, period: Period, meter: Meter
    ) -> MonthSeries:
        """Return weather adjusted values.

        The dashboard service ignores the flag. The other service has the
        consumption of single months, so they are added up here.
        """
        parameters = self._filter(unit, period, meter.cost_type, meter.in_kwh)
        parameters["$filter"] += " and IsWeatherAdjusted eq true"
        rows = await self._query(
            "adjusted_months", f"{_MONTHLY}/CumuConsumptionMonSet", parameters, unit
        )
        months: dict[date, float] = {}
        total = 0.0
        unit_code = unit_label = ""
        for row in sorted(rows, key=lambda row: _date(row.get("Datum"))):
            day = _date(row.get("Datum"))
            value = _number(row.get("Verbrauch"))
            # "E" marks estimates.
            if (
                value is None
                or not period.start <= day <= period.end
                or _text(row, "Vbkz") == "E"
            ):
                continue
            if row.get("IsWeatherAdjusted") is not True:
                raise BrunataResponseError("not_weather_adjusted")
            code, label = _text(row, "Massread"), _text(row, "MassreadTxt")
            if months and code != unit_code:
                raise BrunataResponseError("mixed_units")
            unit_code, unit_label = code, label or code
            total += value
            months[day] = round(total, 6)
        return MonthSeries(unit_code, unit_label, months)

    async def comparison(
        self,
        unit: UserUnit,
        period: Period,
        meter: Meter,
        until: date | None = None,
    ) -> Comparison | None:
        """Return the comparison with the property (own row is marked "I").

        The values cover the period up to its end or an earlier month end.
        """
        if until:
            period = replace(period, end=until)
        rows = await self._query(
            "comparison",
            f"{_DASHBOARD}/CumuConsLGCompSet",
            self._filter(unit, period, meter.cost_type, meter.in_kwh),
            unit,
        )
        for row in rows:
            if _text(row, "Vbkz") != "I" or row.get("KJahr") is True:
                continue
            if (average := _number(row.get("LgVerbrauch"))) is None:
                return None
            return Comparison(
                _text(row, "MassreadTxt") or _text(row, "Massread"),
                average,
                _number(row.get("Verbrauch")),
                _number(row.get("Refnutzer")),
            )
        return None

    async def rooms(
        self,
        unit: UserUnit,
        period: Period,
        cost_type: str,
        until: date | None = None,
    ) -> list[RoomValue]:
        """Return the consumption per room. Many accounts do not have any.

        The values cover the period up to its end or an earlier month end.
        """
        if until:
            period = replace(period, end=until)
        rows = await self._query(
            "rooms",
            f"{_DASHBOARD}/CumuConsumptionRoomSet",
            self._filter(unit, period, cost_type),
            unit,
        )
        rooms: dict[str, RoomValue] = {}
        for row in rows:
            # Some accounts get the heating values whatever cost type is asked for.
            if _text(row, "Kotyp") != cost_type:
                continue
            room_id = _text(row, "Raum")
            value = _number(row.get("Verbrauch"))
            if not room_id or value is None:
                continue
            code, label = _text(row, "Massread"), _text(row, "MassreadTxt")
            if known := rooms.get(room_id):
                if known.unit_code != code:
                    raise BrunataResponseError("mixed_units")
                value += known.value
            share = _number(row.get("Anteil"))
            if known and share is not None and known.share is not None:
                share += known.share
            rooms[room_id] = RoomValue(
                cost_type,
                room_id,
                _text(row, "RaumTxt") or room_id,
                value,
                code,
                label or code,
                share,
            )
        return list(rooms.values())
