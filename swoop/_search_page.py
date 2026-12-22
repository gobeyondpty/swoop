"""HTTP-only fallback for exits rejecting unsigned shopping RPCs.

The public page embeds the shopping payload in ds:1. Reuse the existing TFS
builder and decoder; do not launch a browser or borrow another exit's session.
"""
from __future__ import annotations

import base64
import json
import re
from typing import Any, Optional
from urllib.parse import urlencode

from .builders import CABIN_CLASS_MAP, CabinClass, TFSData, _PBPassengers, _apply_tfs_leg
from .decoder import RawSearchResult, _safe_get, decode_result
from .exceptions import SwoopError, SwoopHTTPError, SwoopParseError, SwoopRateLimitError, SwoopTransportError, SwoopUpstreamError
from ._transport_budget import remaining_timeout, transport_deadline
from .models import Passengers, TransportConfig
from .response_observer import read_response_body
from .diagnostics import measure_decode, measure_http

_DATA_START = re.compile(
    r"AF_initDataCallback\(\{key:\s*['\"]ds:1['\"].*?\bdata\s*:", re.S,
)
_REQUEST_START = re.compile(r"""['"]ds:1['"]\s*:\s*\{\s*id\s*:\s*['"]\w+['"]\s*,\s*request\s*:""")


class PageMismatchError(SwoopParseError):
    """The page answered a different search, so its flights are not ours."""


def _intent(filters: Any) -> list[Any]:
    """The parts of an RPC filter block that decide which flights come back."""
    def codes(endpoint: Any) -> list[Any]:
        return sorted(_safe_get(airport, [0]) or "" for airport in _safe_get(endpoint, [0]) or [])

    def names(value: Any) -> list[Any]:
        return sorted(value) if isinstance(value, list) else []

    return [
        _safe_get(filters, [2]), _safe_get(filters, [5]), _safe_get(filters, [6]),
        _safe_get(filters, [7, 1]), _safe_get(filters, [10]) or [0, 0],
        bool(_safe_get(filters, [18])), bool(_safe_get(filters, [28])),
        [[
            codes(_safe_get(leg, [0])), codes(_safe_get(leg, [1])),
            [hour for hour in enumerate(_safe_get(leg, [2]) or []) if hour[1] is not None],
            _safe_get(leg, [3]) or 0,
            names(_safe_get(leg, [4])), names(_safe_get(leg, [5])),
            _safe_get(leg, [6]), _safe_get(leg, [7]) or [], _safe_get(leg, [8]) or [],
            names(_safe_get(leg, [9])), names(_safe_get(leg, [10])),
            _safe_get(leg, [11]), _safe_get(leg, [12]),
        ] for leg in _safe_get(filters, [13]) or []],
    ]


def _check_page_ran(html: str, filters: list[Any]) -> None:
    """Accept a page only if the request it says it ran equals ours.

    Google can drop a filter or blank the airports and still answer with
    flights (seen by upstream swoop from cloud servers).
    """
    match = _REQUEST_START.search(html)
    if match is None:
        raise PageMismatchError("Search page does not say which search it ran")
    try:
        ran = json.JSONDecoder().raw_decode(html[match.end():].lstrip())[0]
    except ValueError as exc:
        raise PageMismatchError("Search page request is not valid JSON") from exc
    if _intent(_safe_get(ran, [1])) != _intent(filters):
        raise PageMismatchError(f"Search page ran a different search: {_intent(_safe_get(ran, [1]))}")


def _page_payload(html: str) -> list[Any]:
    match = _DATA_START.search(html)
    if match is None:
        raise SwoopParseError("Search page has no flight payload (ds:1)")
    try:
        payload, _ = json.JSONDecoder().raw_decode(html[match.end():].lstrip())
    except ValueError as exc:
        raise SwoopParseError("Search page flight payload is not valid JSON") from exc
    # A page can itself contain an upstream rejection instead of inventory.
    if isinstance(payload, list) and payload and type(payload[0]) is int and payload[0] != 0:
        raise SwoopUpstreamError(payload[0])
    if not isinstance(payload, list) or len(payload) < 4:
        raise SwoopParseError("Search page flight payload has an unexpected shape")
    return payload


def supports_search_page(legs: list[dict[str, Any]]) -> bool:
    """The public page supports one-way and symmetric return trips."""
    if len(legs) not in (1, 2):
        return False
    return len(legs) == 1 or (
        legs[0]["origin"] == legs[1]["destination"] and legs[0]["destination"] == legs[1]["origin"]
    )


def fetch_search_page(
    client: Any, legs: list[dict[str, Any]], *, filters: list[Any], cabin: CabinClass,
    passengers: Passengers, sort: int, exclude_basic_economy: bool,
    transport: TransportConfig,
    exclude_separate_tickets: bool = False,
    _deadline: Optional[float] = None,
    carry_on_bags: int = 0,
    checked_bags: int = 0,
    max_price: int | None = None,
) -> RawSearchResult:
    """Make one page request and accept it only if it ran ``filters``.

    ``filters`` is the rejected RPC's filter block. Multi-city needs the RPC.
    """
    deadline = transport_deadline(transport.timeout, _deadline)
    tfs = TFSData(
        flight_data=[],
        seat=CABIN_CLASS_MAP[cabin], trip=2 if len(legs) == 1 else 1,
        passengers=_PBPassengers(
            adults=passengers.adults, children=passengers.children,
            infants_in_seat=passengers.infants_in_seat, infants_on_lap=passengers.infants_on_lap,
        ),
        carry_on_bags=carry_on_bags, checked_bags=checked_bags, max_price=max_price,
        exclude_basic_economy=exclude_basic_economy,
        exclude_separate_tickets=exclude_separate_tickets,
    )
    info = tfs.pb()
    for leg in legs:
        _apply_tfs_leg(
            info, date=leg["date"], origin=leg["origin"], destination=leg["destination"],
            max_stops=leg.get("max_stops"), airlines=leg.get("airlines"), exclude_airlines=leg.get("exclude_airlines"),
            max_duration=leg.get("max_duration"), connecting_airports=leg.get("connecting_airports"),
            exclude_connecting_airports=leg.get("exclude_connecting_airports"),
            min_layover_duration=leg.get("min_layover_duration"), max_layover_duration=leg.get("max_layover_duration"),
            earliest_departure=leg.get("earliest_departure"), latest_departure=leg.get("latest_departure"),
            earliest_arrival=leg.get("earliest_arrival"), latest_arrival=leg.get("latest_arrival"),
            selected_legs=leg.get("selected_legs"),
        )
    params = {"tfs": base64.b64encode(info.SerializeToString()).decode(), "hl": "en"}
    if exclude_basic_economy:
        # The results page uses this fare-view setting alongside TFS field 25.
        params["tfu"] = "EgYIABAAGAA"
    if transport.currency:
        params["curr"] = transport.currency
    if transport.country:
        params["gl"] = transport.country.upper()
    timeout = remaining_timeout(deadline)
    try:
        with measure_http(transport, "shopping", "page", "GET") as measurement:
            response = client.get(
                "https://www.google.com/travel/flights/search?" + urlencode(params),
                headers={"accept": "text/html", "accept-language": "en-US,en;q=0.9"},
                timeout=timeout,
            )
            measurement.status_code = response.status_code
            text = read_response_body(response, transport, operation="shopping", phase="page",
                method="GET", required=response.status_code == 200) if response.status_code == 200 or transport.response_observer else ""
            if response.status_code == 200:
                measurement.body(text)
                remaining_timeout(deadline)
    except SwoopError:
        raise
    except Exception as exc:
        raise SwoopTransportError("Google Flights page transport failed while sending or reading a response") from exc
    if response.status_code == 429:
        raise SwoopRateLimitError()
    if response.status_code != 200:
        raise SwoopHTTPError(response.status_code)
    with measure_decode(transport):
        payload = _page_payload(text)
        _check_page_ran(text, filters)
        result = decode_result(payload)
    remaining_timeout(deadline)
    result._result_scope = "limited"
    # The page ranks best flights by default. Honor the requested ordering over
    # the returned inventory without claiming the page provides every RPC row.
    if sort != 1:
        rows = [*result.best, *result.other]
        if sort == 2:
            rows.sort(key=lambda row: row.price if row.price is not None else float("inf"))
        elif sort == 3:
            rows.sort(key=lambda row: (row.departure_date, row.departure_time))
        elif sort == 4:
            rows.sort(key=lambda row: (row.arrival_date, row.arrival_time))
        elif sort == 5:
            rows.sort(key=lambda row: row.travel_time)
        result.best, result.other = [], rows
    return result
