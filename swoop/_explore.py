"""Google Flights Explore endpoint client (``GetExploreDestinations``).

Explore is destination *discovery* ("where could I go from here?"). It returns
a list of suggested destinations with images, coordinates, and Google's own
suggested dates. Separate streamed records carry optional shopping estimates
keyed by destination place ID. They have no booking seller attribution.

Response row index map (verified live):
    [0]  place_id              [1]  [lat, lon]        [2]  display name
    [3]  image_url             [4]  country           [7]  secondary_image_url
    [11] departure_date        [12] return_date       [15] destination IATA
    [17] drive_minutes (ground/drive time for nearby drivable destinations;
         null for fly-to destinations — NOT a flight duration)
    origin metadata: ``inner[6][0]`` = [name, [lat, lon], place_id, IATA, ...]

The origin block is ``[[[code, flag]]]``. The IATA + flag ``0`` form returns a
region-scoped subset; a Google place_id origin + flag ``4`` returns the full
worldwide set (a future enhancement — see design spec D8).
"""
from __future__ import annotations

import json
import logging
import re
import threading
import urllib.parse
from datetime import date, timedelta
from typing import Any, Optional

from .builders import CABIN_CLASS_MAP, CabinClass
from ._currency import _currency_header
from ._regions import Region
from .decoder import _decode_price_info, _safe_get, raise_if_error_envelope
from .exceptions import SwoopHTTPError, SwoopPageBlockedError, SwoopParseError, SwoopRateLimitError
from .models import ExploreDestination, ExploreResult, Passengers, TransportConfig
from ._session import client_for_session, get_page, routed_session, session_lock
from .rpc import _apply_country, _encode_f_req_payload, _get_client, _post_with_retry

logger = logging.getLogger(__name__)

_DATED_REGION_IDS: dict[Region, str] = {
    Region.EUROPE: "/m/02j9z", Region.AFRICA: "/m/0dg3n1", Region.NORTH_AMERICA: "/m/059g4",
}
_ANYWHERE = "/m/02j71"

EXPLORE_PAGE_URL = "https://www.google.com/travel/explore"
EXPLORE_RPC_URL = (
    "https://www.google.com/_/FlightsFrontendUi/data/"
    "travel.frontend.flights.FlightsFrontendService/GetExploreDestinations"
)


class _ExploreBlockedError(SwoopPageBlockedError):
    """The page/RPC returned an HTML or consent interstitial (anti-bot block).

    A subclass of :class:`SwoopParseError` (so callers catching that still
    catch this), used internally so :func:`fetch_explore` can tell a real
    block — which a fresh session cannot clear — apart from a stale-session
    parse failure that a page refresh would heal.
    """


def _build_explore_payload(
    origin: str,
    *,
    cabin: CabinClass = "economy",
    one_way: bool = False,
    max_stops: Optional[int] = None,
    passengers: Passengers = Passengers(),
    departure_date: Optional[str] = None,
    nights: Optional[int] = None,
    region: Optional[Region] = None,
    exclude_separate_tickets: bool = False,
) -> list[Any]:
    """Build the ``GetExploreDestinations`` ``f.req`` payload."""
    cabin_code = CABIN_CLASS_MAP.get(cabin, 1)
    stops_val = 0 if max_stops is None else max_stops + 1
    # Origin block: ``[[[code, flag]]]``. Flag is always 0 (IATA-origin form);
    # the place_id + flag-4 worldwide form is a documented future enhancement.
    ob = [[[origin, 0]]]
    trip_type = 2 if one_way else 1
    if one_way:
        segments = [[ob, [], None, stops_val]]
    else:
        segments = [[ob, [], None, stops_val], [[], ob, None, stops_val]]
    # Slot 6 mirrors rpc._build_request: [adults, children, infants_in_seat,
    # infants_on_lap]. Wire the real counts through so the explored set (and
    # the dates Google suggests) reflect the requested party size.
    pax = [
        passengers.adults, passengers.children,
        passengers.infants_in_seat, passengers.infants_on_lap,
    ]
    filters = [
        None, None, trip_type, None, [], cabin_code,
        pax,
        None, None, None, None, None, None,
        segments,
        None, None, None, 0,
    ]
    # Slot 18 is the shared shopping filter for separate/self-transfer tickets.
    # Preserve the original shorter undated request when no policy was set.
    if exclude_separate_tickets and departure_date is None:
        filters.append(1)
    if departure_date is not None:
        # Dated Explore uses one outbound slice even for a round trip. A
        # fixed night count requests a round-trip fare for that length.
        window = [4, 23, nights, nights] if nights is not None else None
        area = _DATED_REGION_IDS.get(region, _ANYWHERE) if region is not None else _ANYWHERE
        filters[13] = [[ob, [[[area, 6]]], window, stops_val, None, None, departure_date, None]]
        filters[17:] = [1, 1 if exclude_separate_tickets else None, None, None, None, None, None, 1, 1]
        return [[], None, None, filters, None, 1, None, 0, None, 0, [447, 712], 3]
    return [[], None, None, filters, None, 1, None, 0, None, 1, [1004, 833], 2]


def _encode_explore_f_req(payload: list[Any]) -> bytes:
    return f"f.req={_encode_f_req_payload(payload)}&".encode()


def _extract_inner(text: str) -> list[Any]:
    """Unwrap the RPC framing to the inner destination payload.

    Google batchexecute responses are chunked: a ``)]}'`` prefix, then repeated
    (length-prefix line, ``[[...]]`` data line) pairs. Scan every candidate line
    for ``wrb.fr`` frames and combine destination, fare, and origin records.
    """
    stripped = text[4:].lstrip() if text.startswith(")]}'") else text
    lowered = stripped.lstrip().lower()
    if lowered.startswith("<!doctype") or lowered.startswith("<html") or "consent.google.com" in lowered:
        raise _ExploreBlockedError("Explore RPC returned an HTML/consent page (likely blocked)")

    candidates: list[Any] = []
    frames: list[Any] = []
    for raw_line in stripped.splitlines():
        line = raw_line.strip()
        if not line.startswith("[["):
            continue
        try:
            outer = json.loads(line)
        except ValueError:
            continue
        for entry in outer if isinstance(outer, list) else []:
            if isinstance(entry, list) and entry and entry[0] == "wrb.fr":
                if len(entry) > 2 and isinstance(entry[2], str):
                    try:
                        candidates.append(json.loads(entry[2]))
                    except ValueError:
                        continue
                else:
                    # Only a frame without a string payload can carry the error
                    # envelope; collect just those so a successful explore (the
                    # common case) never builds this list.
                    frames.append(entry)

    # A metadata frame can precede a terminal refusal. Never turn it
    # into a successful empty result or publish a partial fare stream.
    raise_if_error_envelope(frames, endpoint="GetExploreDestinations")
    if candidates:
        # Destination and fare frames may arrive in either order. Keep origin
        # metadata even when it comes in its own frame.
        destinations: list[Any] = []
        prices: list[Any] = []
        origin = None
        for chunk in candidates:
            for slot, combined in ((3, destinations), (4, prices)):
                rows = _safe_get(chunk, [slot, 0])
                if isinstance(rows, list):
                    combined.extend(rows)
            if origin is None:
                origin = _safe_get(chunk, [6, 0])
        return [None, None, None, [destinations], [prices], None, [origin]]
    raise SwoopParseError("Explore response missing inner payload")


def _float_pair(value: Any) -> tuple[Optional[float], Optional[float]]:
    if not isinstance(value, list) or len(value) < 2:
        return (None, None)
    try:
        return (float(value[0]), float(value[1]))
    except (TypeError, ValueError):
        return (None, None)


def _opt_str(value: Any) -> Optional[str]:
    return value if isinstance(value, str) else None


def _opt_int(value: Any) -> Optional[int]:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _parse_destination(
    row: list[Any], *, origin: str, cabin: str, adults: int,
    children: int = 0, infants_in_seat: int = 0, infants_on_lap: int = 0,
    max_stops: Optional[int] = None, one_way: bool = False,
) -> Optional[ExploreDestination]:
    place_id = _safe_get(row, [0])
    name = _safe_get(row, [2])
    if not isinstance(place_id, str) or not isinstance(name, str):
        return None
    lat, lon = _float_pair(_safe_get(row, [1]))
    return ExploreDestination(
        origin=origin,
        destination=_opt_str(_safe_get(row, [15])),
        destination_name=name,
        destination_country=_opt_str(_safe_get(row, [4])) or "",
        place_id=place_id,
        latitude=lat,
        longitude=lon,
        departure_date=_opt_str(_safe_get(row, [11])),
        # Enforce the one-way contract here rather than trusting the server to
        # omit [12]: a one-way ExploreDestination must never carry a return
        # date, or price_explore would silently price a roundtrip.
        return_date=None if one_way else _opt_str(_safe_get(row, [12])),
        image_url=_opt_str(_safe_get(row, [3])),
        secondary_image_url=_opt_str(_safe_get(row, [7])),
        drive_minutes=_opt_int(_safe_get(row, [17])),
        # Carry the discovery query context so price_explore re-prices the same
        # product (cabin, full party, stop limit), not a default search.
        query_cabin=cabin,
        query_adults=adults,
        query_children=children,
        query_infants_in_seat=infants_in_seat,
        query_infants_on_lap=infants_on_lap,
        query_max_stops=max_stops,
    )


def parse_explore_payload(
    inner: list[Any], *, origin: str, cabin: str = "economy",
    passengers: Passengers = Passengers(), max_stops: Optional[int] = None,
    one_way: bool = False, nights: Optional[int] = None,
) -> ExploreResult:
    """Parse an Explore inner payload into public models."""
    fares: dict[str, tuple[int, Optional[str], Optional[str]]] = {}
    records = _safe_get(inner, [4, 0])
    for record in records if isinstance(records, list) else []:
        place_id = _safe_get(record, [0])
        amount = _safe_get(record, [1, 0, 1])
        if not isinstance(place_id, str) or type(amount) is not int or amount < 0:
            continue
        summary = _decode_price_info(record[1])
        currency = summary.currency if summary and re.fullmatch(r"[A-Z]{3}", summary.currency) else None
        airport = _opt_str(_safe_get(record, [6, 5]))
        fares[place_id] = (amount, currency, airport)
    raw = _safe_get(inner, [3, 0])
    seen: set[str] = set()
    destinations: list[ExploreDestination] = []
    if isinstance(raw, list):
        for row in raw:
            if isinstance(row, list):
                dest = _parse_destination(
                    row, origin=origin, cabin=cabin,
                    adults=passengers.adults, children=passengers.children,
                    infants_in_seat=passengers.infants_in_seat,
                    infants_on_lap=passengers.infants_on_lap,
                    max_stops=max_stops, one_way=one_way,
                )
                if dest is not None and dest.place_id not in seen:
                    if nights is not None and not one_way and dest.departure_date and not dest.return_date:
                        # The dated roundtrip slice pins the number of nights.
                        try:
                            dest.return_date = (date.fromisoformat(dest.departure_date) + timedelta(days=nights)).isoformat()
                        except (ValueError, OverflowError):
                            logger.debug("Invalid Explore departure date %r", dest.departure_date)
                    fare = fares.get(dest.place_id)
                    if fare is not None:
                        dest.estimated_price, dest.currency, airport = fare
                        if airport and re.fullmatch(r"[A-Z]{3}", airport):
                            dest.destination = airport
                    seen.add(dest.place_id)
                    destinations.append(dest)
    orow = _safe_get(inner, [6, 0])
    if isinstance(orow, list):
        olat, olon = _float_pair(_safe_get(orow, [1]))
        return ExploreResult(
            destinations=destinations,
            origin=_opt_str(_safe_get(orow, [3])) or origin,
            origin_name=_opt_str(_safe_get(orow, [0])),
            origin_place_id=_opt_str(_safe_get(orow, [2])),
            origin_latitude=olat,
            origin_longitude=olon,
        )
    return ExploreResult(destinations=destinations, origin=origin)


def _browser_params(page_html: str) -> dict[str, str]:
    """Extract the volatile ``bl`` / ``f.sid`` RPC session params from the page."""
    params: dict[str, str] = {}
    bl = re.search(r'"cfb2h":"([^"]+)"', page_html)
    if bl:
        params["bl"] = bl.group(1)
    fsid = re.search(r'"FdrFJe":"([^"]+)"', page_html)
    if fsid:
        params["f.sid"] = fsid.group(1)
    return params


# bl / f.sid are stable build/session identifiers, so cache them per
# (proxy, impersonate, country) to avoid a full page GET on every explore()
# call. Invalidated on a rejection (a likely sign they went stale).
_browser_params_cache: dict[str, dict[str, str]] = {}
# Guards the cache dict AND the per-key lock registry. Critical sections are
# tiny (dict read/write only) and are never held across the page GET.
_browser_params_lock = threading.Lock()
# One lock per cache key so a cold miss is single-flight: concurrent callers
# for the same key wait for the first page fetch and then hit the cache,
# instead of each issuing a redundant GET (and racing on the write).
_browser_params_key_locks: dict[str, threading.Lock] = {}
_MAX_BROWSER_SESSIONS = 32
_MAX_BROWSER_LOCKS = 64
_browser_params_overflow_lock = threading.Lock()


def _params_complete(params: dict[str, str]) -> bool:
    """True only when both session tokens are present.

    A partial/empty extraction — Google reshuffled the page markup, or served a
    thin/soft-blocked body — must NOT be cached: doing so would pin a broken,
    session-less request for every later call until something happened to raise.
    """
    return bool(params.get("bl") and params.get("f.sid"))


def _key_lock(key: str) -> threading.Lock:
    """Return the per-key single-flight lock, creating it on first use."""
    with _browser_params_lock:
        lock = _browser_params_key_locks.get(key)
        if lock is None:
            if len(_browser_params_key_locks) >= _MAX_BROWSER_LOCKS:
                return _browser_params_overflow_lock
            lock = threading.Lock()
            _browser_params_key_locks[key] = lock
        return lock


def _get_browser_params(
    client: Any, page_url: str, *, key: str, transport: TransportConfig, force_refresh: bool = False
) -> tuple[dict[str, str], bool]:
    """Return ``(session_params, served_from_cache)``.

    Fetches the page on a miss/refresh. Only *complete* params (both ``bl`` and
    ``f.sid``) are cached, so a failed extraction can never poison the cache.
    ``served_from_cache`` lets the caller decide whether a downstream rejection
    is worth a fresh-page retry (stale cache) or is real.
    """
    if not force_refresh:
        with _browser_params_lock:
            cached = _browser_params_cache.get(key)
        if cached:
            return cached, True
    # Single-flight per key: one cold caller fetches the page; the rest block
    # here and then find the populated cache on the re-check below.
    with session_lock(_key_lock(key), transport):
        if not force_refresh:
            with _browser_params_lock:
                cached = _browser_params_cache.get(key)
            if cached:
                return cached, True
        page = get_page(client, page_url, transport=transport, operation="explore",
                        headers={"accept": "text/html", "accept-language": "en-US,en;q=0.9"})
        params = _browser_params(page)
        if _params_complete(params):
            with _browser_params_lock:
                if key not in _browser_params_cache and len(_browser_params_cache) >= _MAX_BROWSER_SESSIONS:
                    _browser_params_cache.pop(next(iter(_browser_params_cache)))
                _browser_params_cache[key] = params
        return params, False


def _explore_rpc_url(rpc_url: str, params: dict[str, str], currency: Optional[str] = None) -> str:
    """Append the display currency and available session parameters."""
    query_params = {"curr": currency.upper()} if currency else {}
    if params:
        query_params.update(params)
        query_params.update({"hl": "en-US", "soc-app": "162", "soc-platform": "1",
                             "soc-device": "1", "rt": "c"})
    if not query_params:
        return rpc_url
    query = urllib.parse.urlencode(query_params)
    separator = "&" if "?" in rpc_url else "?"
    return f"{rpc_url}{separator}{query}"


@routed_session("explore", inventory=lambda result: bool(result.destinations))
def fetch_explore(
    origin: str,
    *,
    cabin: CabinClass = "economy",
    one_way: bool = False,
    max_stops: Optional[int] = None,
    passengers: Passengers = Passengers(),
    transport: TransportConfig = TransportConfig(),
    departure_date: Optional[str] = None,
    nights: Optional[int] = None,
    region: Optional[Region] = None,
    exclude_separate_tickets: bool = False,
) -> ExploreResult:
    """Fetch Explore destination suggestions from Google Flights."""
    client = client_for_session(transport, _get_client)
    page_url = _apply_country(EXPLORE_PAGE_URL, transport.country)
    rpc_base = _apply_country(EXPLORE_RPC_URL, transport.country)
    cache_key = f"{transport.proxy or ''}|{transport.impersonate or ''}|{transport.country or ''}"

    if transport._route_state is not None:
        cache_key = "route-session:" + client.session_id

    body = _encode_explore_f_req(
        _build_explore_payload(
            origin, cabin=cabin, one_way=one_way, max_stops=max_stops, passengers=passengers,
            departure_date=departure_date, nights=nights, region=region,
            exclude_separate_tickets=exclude_separate_tickets,
        )
    )
    headers = {
        "content-type": "application/x-www-form-urlencoded;charset=UTF-8",
        "x-same-domain": "1",
        "referer": page_url,
        "origin": "https://www.google.com",
    }

    if transport.currency:
        headers["x-goog-ext-259736195-jspb"] = _currency_header(transport.country, transport.currency)

    used_cache = False

    def _attempt(force_refresh: bool) -> ExploreResult:
        nonlocal used_cache
        params, from_cache = _get_browser_params(
            client, page_url, key=cache_key, transport=transport, force_refresh=force_refresh
        )
        used_cache = from_cache
        rpc_url = _explore_rpc_url(rpc_base, params, transport.currency)
        res = _post_with_retry(client, rpc_url, body, headers, transport=transport)
        inner = _extract_inner(res.text)
        return parse_explore_payload(
            inner, origin=origin, cabin=cabin, passengers=passengers,
            max_stops=max_stops, one_way=one_way, nights=nights,
        )

    # Cached bl/f.sid can go stale. A stale-session rejection (a generic parse
    # error or a 4xx) is healed by dropping the cache and retrying once with a
    # fresh page — but only if this attempt actually USED cached params, decided
    # from `used_cache` (set at the moment of use) so a concurrent populate can't
    # mislead the retry. A hard block (HTML/consent interstitial) or a rate limit
    # is not a stale-session symptom, so both propagate without a wasted retry.
    try:
        return _attempt(force_refresh=transport._route_state is not None and transport._route_state.index > 0)
    except (SwoopRateLimitError, SwoopPageBlockedError):
        raise
    except (SwoopParseError, SwoopHTTPError):
        with _browser_params_lock:
            _browser_params_cache.pop(cache_key, None)
        if transport._route_state is not None or not used_cache:
            raise  # params were already fresh — the failure is real, not stale
    return _attempt(force_refresh=True)
