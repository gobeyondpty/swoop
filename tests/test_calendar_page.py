from dataclasses import replace
from unittest.mock import patch

import pytest

import swoop
from swoop.builders import ItinerarySummary
from swoop.decoder import Itinerary, RawSearchResult, Segment
from swoop.exceptions import SwoopPageBlockedError

DAY = "2027-02-10"
HOME = "2027-02-17"


def flight(price, currency="USD", **changes):
    segment = Segment(airline="CM", departure_airport_code="MIA", arrival_airport_code="PTY",
                      departure_date=(2027, 2, 10), cabin_class=1)
    return Itinerary(segments=[replace(segment, **changes)], direct_price=price,
                     price_info=ItinerarySummary("", 123, currency))


@pytest.fixture
def page():
    with patch("swoop.rpc._get_transport_client"), patch("swoop._search_page.fetch_search_page") as fetch:
        yield fetch


def test_one_exact_restricted_page_uses_display_total_and_checks_actual_flights(page):
    connecting = flight(12)
    connecting.segments.append(replace(connecting.segments[0], departure_airport_code="PTY"))
    page.return_value = RawSearchResult(best=[flight(580)], other=[
        flight(507), flight(100, "EUR"), flight(30, cabin_class=2), flight(40, airline="AA"),
        flight(20, departure_date=(2027, 2, 11)), flight(42, arrival_airport_code="SAL"),
        flight(41, departure_airport_code="FLL"), flight(0), flight(None), connecting,
    ])
    result = swoop.calendar_page_price("MIA", "PTY", DAY, HOME, adults=2, airlines=["CM"],
                                       max_stops=0, transport=swoop.TransportConfig(currency="USD"))
    assert result == swoop.CalendarPrice(DAY, HOME, 507, "USD")
    page.assert_called_once()
    filters = page.call_args.kwargs["filters"]
    assert filters[18] and filters[28] and filters[6][0] == 2
    assert [(s[6], s[3], s[4]) for s in filters[13]] == [(DAY, 1, ["CM"]), (HOME, 1, ["CM"])]


def test_one_way_and_unknown_price_are_not_invented(page):
    for rows in ([], [flight(11, "")], [flight(100), flight(11, "EUR")], [flight(90, cabin_class=None)]):
        page.return_value = RawSearchResult(best=rows)
        assert swoop.calendar_page_price("MIA", "PTY", DAY) is None
    page.return_value = RawSearchResult(best=[flight(210)])
    assert swoop.calendar_page_price("MIA", "PTY", DAY, exclude_basic_economy=False) == (
        swoop.CalendarPrice(DAY, None, 210, "USD"))
    filters = page.call_args.kwargs["filters"]
    assert filters[18] and not filters[28] and len(filters[13]) == 1


def test_invalid_pair_and_challenge_stop(page):
    with pytest.raises(ValueError):
        swoop.calendar_page_price("MIA", "PTY", HOME, DAY)
    page.assert_not_called()
    page.side_effect = SwoopPageBlockedError("redirect")
    with pytest.raises(SwoopPageBlockedError):
        swoop.calendar_page_price("MIA", "PTY", DAY)
    page.assert_called_once()


def test_metro_cell_requires_full_airport_sets_and_checks_membership(page):
    page.return_value = RawSearchResult(best=[
        flight(55, departure_airport_code="PBI"), flight(61, arrival_airport_code="SJO"),
        flight(170, departure_airport_code="FLL"), flight(198, arrival_airport_code="BLB"),
    ])
    result = swoop.calendar_page_price(["MIA", "FLL"], ["PTY", "BLB"], DAY, HOME)
    assert result == swoop.CalendarPrice(DAY, HOME, 170, "USD")
    page.assert_called_once()
    outbound, inbound = page.call_args.kwargs["filters"][13]
    assert outbound[0] == inbound[1] == [[["MIA", 0], ["FLL", 0]]]
    assert outbound[1] == inbound[0] == [[["PTY", 0], ["BLB", 0]]]
    with pytest.raises(ValueError):
        swoop.calendar_page_price(["MIA", "MIA"], "PTY", DAY)
    page.assert_called_once()
