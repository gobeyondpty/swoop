"""Flexible date prices from Google's grid, picker and calendar graph RPCs."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import date
from typing import Any, Optional

from .builders import CabinClass
from .decoder import _decode_price_info, _safe_get, raise_if_error_envelope
from .exceptions import SwoopBookingHorizonError, SwoopParseError
from .diagnostics import measure_decode
from .models import CalendarDay, CalendarResult, Passengers, TransportConfig
from .rpc import (
    _build_filters_from_legs,
    _encode_f_req_payload,
    _http_post,
    _last_bookable_date,
    _normalize_rpc_leg,
)

_RPC_ROOT = "https://www.google.com/_/FlightsFrontendUi/data/travel.frontend.flights.FlightsFrontendService/"
CALENDAR_GRID_RPC_URL = _RPC_ROOT + "GetCalendarGrid"
CALENDAR_RPC_URL = _RPC_ROOT + "GetCalendarPicker"
CALENDAR_GRAPH_RPC_URL = _RPC_ROOT + "GetCalendarGraph"


@dataclass(frozen=True)
class CalendarPrice:
    """Cheapest shopping fare for a date pair, in major currency units."""

    departure_date: str
    return_date: Optional[str]
    price: int
    currency: Optional[str]


def _calendar_frames(text: str) -> list[Any]:
    """Read naked JSON or every chunk of Google's length-framed stream."""
    remaining = text.lstrip().removeprefix(")]}'").lstrip()
    decoder = json.JSONDecoder()
    frames: list[Any] = []
    try:
        while remaining:
            line, sep, rest = remaining.partition("\n")
            if line.strip().isdigit() and sep:
                remaining = rest.lstrip()
            chunk, end = decoder.raw_decode(remaining)
            if not isinstance(chunk, list):
                raise ValueError("calendar chunk must be a list")
            frames.extend(chunk)
            remaining = remaining[end:].lstrip()
    except (ValueError, TypeError) as exc:
        raise SwoopParseError("Malformed calendar response") from exc
    return frames


def _is_calendar_metadata_trailer(inner: Any) -> bool:
    """Observed one-slot completion frame, without a fare-cell slot (#2985).

    meta[2] is the frame sequence: 1 after a single fare frame, N after a grid
    streamed one cell per frame (#3037).
    """
    if not isinstance(inner, list) or len(inner) != 1:
        return False
    meta = inner[0]
    return (
        isinstance(meta, list) and len(meta) == 5 and meta[0] is None
        and isinstance(meta[1], list) and type(meta[2]) is int and meta[2] >= 1
        and isinstance(meta[3], str) and isinstance(meta[4], str)
    )


def _parse_calendar_days(
    text: str, *, endpoint: str = "GetCalendarGrid"
) -> list[CalendarDay]:
    frames = _calendar_frames(text)
    raise_if_error_envelope(frames, endpoint=endpoint)
    prices: dict[tuple[str, Optional[str]], CalendarDay] = {}
    payloads = 0
    for frame in frames:
        if not (
            isinstance(frame, list)
            and len(frame) > 2
            and frame[0] == "wrb.fr"
            and isinstance(frame[2], str)
        ):
            continue
        try:
            inner = json.loads(frame[2])
        except ValueError as exc:
            raise SwoopParseError("Malformed inner calendar payload") from exc
        if isinstance(inner, list) and len(inner) > 1 and inner[1] is None:
            continue  # Leading metadata frames carry no fare cells.
        if _is_calendar_metadata_trailer(inner):
            continue  # Completion metadata follows a valid streamed fare table.
        if (
            not isinstance(inner, list)
            or len(inner) < 2
            or not isinstance(inner[1], list)
        ):
            raise SwoopParseError("Calendar payload missing price cells")
        payloads += 1
        for cell in inner[1]:
            departure = _safe_get(cell, [0])
            returning = _safe_get(cell, [1])
            amount = _safe_get(cell, [2, 0, 1])
            if (
                not isinstance(departure, str)
                or type(amount) not in (int, float)
                or not math.isfinite(amount)
                or amount < 0
            ):
                continue
            summary = _decode_price_info(_safe_get(cell, [2]) or [])
            returning = returning if isinstance(returning, str) else None
            prices[(departure, returning)] = CalendarDay(
                departure,
                returning,
                int(amount),
                summary.currency if summary and summary.currency else None,
                _safe_get(cell, [2, 1])
                if isinstance(_safe_get(cell, [2, 1]), str)
                else None,
            )
    if not payloads:
        raise SwoopParseError("Calendar response missing inner payload")
    return list(prices.values())


def _parse_calendar_prices(
    text: str, *, endpoint: str = "GetCalendarGrid"
) -> list[CalendarPrice]:
    return [
        CalendarPrice(d.departure_date, d.return_date, d.price, d.currency)
        for d in _parse_calendar_days(text, endpoint=endpoint)
    ]


# Google answers a longer departure window with gRPC 3 INVALID_ARGUMENT on the
# grid, picker and graph RPCs alike (live probes 2026-10-30, #3048).
MAX_DEPARTURE_DATES = 200


def _window(start: str, end: str, name: str) -> list[str]:
    try:
        first, last = date.fromisoformat(start), date.fromisoformat(end)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"{name} requires YYYY-MM-DD dates") from exc
    if first.isoformat() != start or last.isoformat() != end or first > last:
        raise ValueError(f"{name} requires ordered YYYY-MM-DD dates")
    return [start, end]


def _calendar_airports(endpoint: str | list[str], name: str) -> list[str]:
    from ._validate import validate_iata_code

    codes = endpoint if isinstance(endpoint, list) else [endpoint]
    if not 1 <= len(codes) <= 8 or any(not isinstance(code, str) for code in codes) or len(set(codes)) != len(codes):
        raise ValueError(f"{name} requires 1-8 distinct airport codes")
    for code in codes:
        validate_iata_code(code, name)
    return codes


def _fetch_calendar(
    method: str,
    origin: str | list[str],
    destination: str | list[str],
    start: str,
    end: str,
    *,
    return_start: Optional[str] = None,
    return_end: Optional[str] = None,
    min_stay: Optional[int] = None,
    max_stay: Optional[int] = None,
    cabin: CabinClass = "economy",
    passengers: Passengers = Passengers(),
    max_stops: Optional[int] = None,
    airlines: Optional[list[str]] = None,
    exclude_airlines: Optional[list[str]] = None,
    exclude_basic_economy: bool = False,
    exclude_separate_tickets: bool = False,
    carry_on_bags: int = 0,
    checked_bags: int = 0,
    max_price: Optional[int] = None,
    max_duration: Optional[int] = None,
    connecting_airports: Optional[list[str]] = None,
    exclude_connecting_airports: Optional[list[str]] = None,
    min_layover_duration: Optional[int] = None,
    max_layover_duration: Optional[int] = None,
    earliest_departure: Optional[int] = None,
    latest_departure: Optional[int] = None,
    earliest_arrival: Optional[int] = None,
    latest_arrival: Optional[int] = None,
    return_earliest_departure: Optional[int] = None,
    return_latest_departure: Optional[int] = None,
    transport: TransportConfig = TransportConfig(),
) -> list[CalendarDay]:
    from ._validate import validate_cabin, validate_adults, validate_time_range

    _calendar_airports(origin, "origin")
    _calendar_airports(destination, "destination")
    validate_cabin(cabin)
    validate_adults(passengers.adults)
    for earliest_name, earliest, latest_name, latest in (
        ("earliest_departure", earliest_departure, "latest_departure", latest_departure),
        ("earliest_arrival", earliest_arrival, "latest_arrival", latest_arrival),
        ("return_earliest_departure", return_earliest_departure, "return_latest_departure", return_latest_departure),
    ):
        validate_time_range(earliest, earliest_name, 0, 23)
        validate_time_range(latest, latest_name, 1, 24)
        if earliest is not None and latest is not None and earliest >= latest:
            raise ValueError(f"{earliest_name} must be before {latest_name}")
    _window(start, end, "departure window")
    # Google rejects a window reaching past its booking horizon (gRPC 3,
    # #3213). Later dates are not on sale yet, so omit them like any other.
    last = _last_bookable_date().isoformat()
    if start > last:
        raise SwoopBookingHorizonError(last)
    end = min(end, last)
    windows = [[start, end]]
    if (date.fromisoformat(end) - date.fromisoformat(start)).days >= MAX_DEPARTURE_DATES:
        raise ValueError(f"departure window spans at most {MAX_DEPARTURE_DATES} dates")
    if (return_start is None) != (return_end is None):
        raise ValueError("return_start and return_end must be given together")
    stay = None
    if min_stay is not None or max_stay is not None:
        lo, hi = (
            min_stay if min_stay is not None else 0,
            max_stay if max_stay is not None else min_stay,
        )
        if type(lo) is not int or type(hi) is not int or not 0 <= lo <= hi <= 365:
            raise ValueError("stay requires 0 <= min_stay <= max_stay <= 365")
        stay = [lo, hi]
    if return_start is not None and return_end is not None:
        _window(return_start, return_end, "return window")
        if return_start > last:
            raise SwoopBookingHorizonError(last)
        return_end = min(return_end, last)
        # Google rejects a return window opening before the first departure
        # (gRPC 3, #3048). Those dates have no fare, so omit them like any other.
        return_start = max(return_start, start)
        if return_start > return_end:
            return []
        windows.append([return_start, return_end])
    route_filters: dict[str, Any] = dict(
        max_stops=max_stops,
        airlines=airlines,
        exclude_airlines=exclude_airlines,
        max_duration=max_duration,
        connecting_airports=connecting_airports,
        exclude_connecting_airports=exclude_connecting_airports,
        min_layover_duration=min_layover_duration,
        max_layover_duration=max_layover_duration,
    )
    legs = [_normalize_rpc_leg(origin, destination, start,
        earliest_departure=earliest_departure, latest_departure=latest_departure,
        earliest_arrival=earliest_arrival, latest_arrival=latest_arrival, **route_filters)]
    if len(windows) == 2 or stay is not None:
        legs.append(_normalize_rpc_leg(destination, origin, return_start or start,
            earliest_departure=return_earliest_departure,
            latest_departure=return_latest_departure, **route_filters))
    filters = _build_filters_from_legs(
        legs,
        cabin=cabin,
        passengers=passengers,
        exclude_basic_economy=exclude_basic_economy,
        carry_on_bags=carry_on_bags,
        checked_bags=checked_bags,
        max_price=max_price,
    )[1]
    # This new endpoint option complements the search/selector work in PR #34.
    filters[18] = 1 if exclude_separate_tickets else None
    payload: list[Any] = [None, filters, *windows]
    if stay is not None:
        payload = [None, filters, windows[0], None, stay]
    response = _http_post(
        _RPC_ROOT + method,
        content=("f.req=" + _encode_f_req_payload(payload)).encode(),
        transport=transport,
    )
    with measure_decode(transport):
        return _parse_calendar_days(response.text, endpoint=method)


def calendar_prices(
    origin: str | list[str],
    destination: str | list[str],
    departure_start: str,
    departure_end: str,
    *,
    return_start: Optional[str] = None,
    return_end: Optional[str] = None,
    cabin: CabinClass = "economy",
    passengers: Passengers = Passengers(),
    max_stops: Optional[int] = None,
    airlines: Optional[list[str]] = None,
    exclude_airlines: Optional[list[str]] = None,
    exclude_basic_economy: bool = False,
    exclude_separate_tickets: bool = False,
    carry_on_bags: int = 0,
    checked_bags: int = 0,
    max_price: Optional[int] = None,
    max_duration: Optional[int] = None,
    connecting_airports: Optional[list[str]] = None,
    exclude_connecting_airports: Optional[list[str]] = None,
    min_layover_duration: Optional[int] = None,
    max_layover_duration: Optional[int] = None,
    earliest_departure: Optional[int] = None,
    latest_departure: Optional[int] = None,
    earliest_arrival: Optional[int] = None,
    latest_arrival: Optional[int] = None,
    return_earliest_departure: Optional[int] = None,
    return_latest_departure: Optional[int] = None,
    transport: TransportConfig = TransportConfig(),
) -> list[CalendarPrice]:
    """Cheapest fares for each departure/return date pair in inclusive windows.

    Duration and layover limits are in minutes; max_price is in major units of
    the display currency. Filters have the same wire format as shopping.
    Time windows apply to the outbound leg; return departure hours are independent.
    Dates with no published fare, and return dates before ``departure_start``,
    are omitted. The departure window spans at most 200 dates. Dates past
    Google's booking horizon are omitted; a window wholly past it raises
    ``SwoopBookingHorizonError``.
    """
    prices = _fetch_calendar(
        "GetCalendarGrid",
        origin,
        destination,
        departure_start,
        departure_end,
        return_start=return_start,
        return_end=return_end,
        cabin=cabin,
        passengers=passengers,
        max_stops=max_stops,
        airlines=airlines,
        exclude_airlines=exclude_airlines,
        exclude_basic_economy=exclude_basic_economy,
        exclude_separate_tickets=exclude_separate_tickets,
        carry_on_bags=carry_on_bags,
        checked_bags=checked_bags,
        max_price=max_price,
        max_duration=max_duration,
        connecting_airports=connecting_airports,
        exclude_connecting_airports=exclude_connecting_airports,
        min_layover_duration=min_layover_duration,
        max_layover_duration=max_layover_duration,
        earliest_departure=earliest_departure,
        latest_departure=latest_departure,
        earliest_arrival=earliest_arrival,
        latest_arrival=latest_arrival,
        return_earliest_departure=return_earliest_departure,
        return_latest_departure=return_latest_departure,
        transport=transport,
    )
    return [
        CalendarPrice(d.departure_date, d.return_date, d.price, d.currency)
        for d in prices
    ]


def get_calendar(
    origin: str | list[str],
    destination: str | list[str],
    window_start: str,
    window_end: str,
    *,
    min_stay: Optional[int] = None,
    max_stay: Optional[int] = None,
    cabin: CabinClass = "economy",
    passengers: Passengers = Passengers(),
    max_stops: Optional[int] = None,
    airlines: Optional[list[str]] = None,
    exclude_airlines: Optional[list[str]] = None,
    exclude_basic_economy: bool = False,
    exclude_separate_tickets: bool = False,
    carry_on_bags: int = 0,
    checked_bags: int = 0,
    max_price: Optional[int] = None,
    max_duration: Optional[int] = None,
    connecting_airports: Optional[list[str]] = None,
    exclude_connecting_airports: Optional[list[str]] = None,
    min_layover_duration: Optional[int] = None,
    max_layover_duration: Optional[int] = None,
    earliest_departure: Optional[int] = None,
    latest_departure: Optional[int] = None,
    earliest_arrival: Optional[int] = None,
    latest_arrival: Optional[int] = None,
    return_earliest_departure: Optional[int] = None,
    return_latest_departure: Optional[int] = None,
    transport: TransportConfig = TransportConfig(),
) -> CalendarResult:
    """Cheapest fares per departure date; optional stay bounds select a roundtrip.

    Duration and layover limits are in minutes; max_price is in major units of
    the display currency. Filters have the same wire format as shopping.
    Time windows apply to the outbound leg; return departure hours are independent.
    Dates with no published fare, or past Google's booking horizon, are
    omitted. The window spans at most 200 dates.
    """
    prices = _fetch_calendar(
        "GetCalendarPicker",
        origin,
        destination,
        window_start,
        window_end,
        min_stay=min_stay,
        max_stay=max_stay,
        cabin=cabin,
        passengers=passengers,
        max_stops=max_stops,
        airlines=airlines,
        exclude_airlines=exclude_airlines,
        exclude_basic_economy=exclude_basic_economy,
        exclude_separate_tickets=exclude_separate_tickets,
        carry_on_bags=carry_on_bags,
        checked_bags=checked_bags,
        max_price=max_price,
        max_duration=max_duration,
        connecting_airports=connecting_airports,
        exclude_connecting_airports=exclude_connecting_airports,
        min_layover_duration=min_layover_duration,
        max_layover_duration=max_layover_duration,
        earliest_departure=earliest_departure,
        latest_departure=latest_departure,
        earliest_arrival=earliest_arrival,
        latest_arrival=latest_arrival,
        return_earliest_departure=return_earliest_departure,
        return_latest_departure=return_latest_departure,
        transport=transport,
    )
    return CalendarResult(days=prices)


def get_price_graph(
    origin: str | list[str],
    destination: str | list[str],
    window_start: str,
    window_end: str,
    *,
    min_stay: Optional[int] = None,
    max_stay: Optional[int] = None,
    cabin: CabinClass = "economy",
    passengers: Passengers = Passengers(),
    max_stops: Optional[int] = None,
    airlines: Optional[list[str]] = None,
    exclude_airlines: Optional[list[str]] = None,
    exclude_basic_economy: bool = False,
    exclude_separate_tickets: bool = False,
    carry_on_bags: int = 0,
    checked_bags: int = 0,
    max_price: Optional[int] = None,
    max_duration: Optional[int] = None,
    connecting_airports: Optional[list[str]] = None,
    exclude_connecting_airports: Optional[list[str]] = None,
    min_layover_duration: Optional[int] = None,
    max_layover_duration: Optional[int] = None,
    earliest_departure: Optional[int] = None,
    latest_departure: Optional[int] = None,
    earliest_arrival: Optional[int] = None,
    latest_arrival: Optional[int] = None,
    return_earliest_departure: Optional[int] = None,
    return_latest_departure: Optional[int] = None,
    transport: TransportConfig = TransportConfig(),
) -> list[CalendarPrice]:
    """Cheapest fares per departure date; optional stay bounds select a roundtrip.

    Duration and layover limits are in minutes; max_price is in major units of
    the display currency. Filters have the same wire format as shopping.
    Time windows apply to the outbound leg; return departure hours are independent.
    Dates with no published fare, or past Google's booking horizon, are
    omitted. The window spans at most 200 dates.
    """
    prices = _fetch_calendar(
        "GetCalendarGraph",
        origin,
        destination,
        window_start,
        window_end,
        min_stay=min_stay,
        max_stay=max_stay,
        cabin=cabin,
        passengers=passengers,
        max_stops=max_stops,
        airlines=airlines,
        exclude_airlines=exclude_airlines,
        exclude_basic_economy=exclude_basic_economy,
        exclude_separate_tickets=exclude_separate_tickets,
        carry_on_bags=carry_on_bags,
        checked_bags=checked_bags,
        max_price=max_price,
        max_duration=max_duration,
        connecting_airports=connecting_airports,
        exclude_connecting_airports=exclude_connecting_airports,
        min_layover_duration=min_layover_duration,
        max_layover_duration=max_layover_duration,
        earliest_departure=earliest_departure,
        latest_departure=latest_departure,
        earliest_arrival=earliest_arrival,
        latest_arrival=latest_arrival,
        return_earliest_departure=return_earliest_departure,
        return_latest_departure=return_latest_departure,
        transport=transport,
    )
    return [
        CalendarPrice(d.departure_date, d.return_date, d.price, d.currency)
        for d in prices
    ]


def calendar_page_price(
    origin: str | list[str],
    destination: str | list[str],
    departure: str,
    returning: Optional[str] = None,
    *,
    cabin: CabinClass = "economy",
    adults: int = 1,
    max_stops: Optional[int] = None,
    airlines: Optional[list[str]] = None,
    exclude_basic_economy: bool = True,
    transport: TransportConfig = TransportConfig(),
) -> Optional[CalendarPrice]:
    """Read one exact date pair from one limited shopping page.

    The minimum displayed party total is an estimate, including the return
    when requested. None means no verified estimate. Never infer availability
    for other days or issue extra requests, even on a verification redirect.
    The caller owns pacing and admission on a single route.
    """
    from ._search_page import fetch_search_page
    from ._validate import validate_adults, validate_cabin
    from .builders import CABIN_CLASS_MAP
    from .rpc import SORT_CHEAPEST, _get_transport_client

    origins = _calendar_airports(origin, "origin")
    destinations = _calendar_airports(destination, "destination")
    validate_cabin(cabin)
    validate_adults(adults)
    _window(departure, returning if returning is not None else departure, "page dates")
    if transport.fallback_proxies or transport.address_family != "auto":
        raise ValueError("Calendar page reads require one HTTP route")
    if max_stops is not None and max_stops not in (0, 1, 2, 3):
        raise ValueError("Invalid stop limit")
    legs = [_normalize_rpc_leg(origin, destination, departure, airlines=airlines, max_stops=max_stops)]
    if returning is not None:
        legs.append(_normalize_rpc_leg(destination, origin, returning, airlines=airlines, max_stops=max_stops))
    passengers = Passengers(adults=adults)
    filters = _build_filters_from_legs(
        legs, cabin=cabin, passengers=passengers, sort=SORT_CHEAPEST,
        exclude_basic_economy=exclude_basic_economy, exclude_separate_tickets=True,
    )[1]
    result = fetch_search_page(
        _get_transport_client(transport), legs, filters=filters, cabin=cabin,
        passengers=passengers, sort=SORT_CHEAPEST, exclude_separate_tickets=True,
        exclude_basic_economy=exclude_basic_economy, transport=transport,
    )
    day = date.fromisoformat(departure)
    amounts: list[int] = []
    currencies: set[str] = set()
    for row in result.best + result.other:
        segments = row.segments
        if not segments or row.price is None or row.price <= 0 or not row.currency:
            continue
        if transport.currency and row.currency != transport.currency:
            continue
        if (segments[0].departure_date != (day.year, day.month, day.day)
                or segments[0].departure_airport_code not in origins
                or segments[-1].arrival_airport_code not in destinations
                or any(a.arrival_airport_code != b.departure_airport_code
                       for a, b in zip(segments, segments[1:]))
                or any(s.cabin_class != CABIN_CLASS_MAP[cabin] for s in segments)
                or (max_stops is not None and len(segments) > max_stops + 1)):
            continue
        if airlines and any(s.airline not in airlines and not any(
            code.airline_code in airlines for code in s.codeshares
        ) for s in segments):
            continue
        amounts.append(row.price)
        currencies.add(row.currency)
    if len(currencies) != 1:
        return None
    return CalendarPrice(departure, returning, min(amounts), currencies.pop())
