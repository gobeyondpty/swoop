"""Validation shared by RPC, TFS and staged pricing constraints."""

from __future__ import annotations

from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from .models import Passengers


def _nonnegative(value: Optional[int], name: str) -> None:
    if value is not None and (type(value) is not int or value < 0):
        raise ValueError(f"{name} must be a non-negative integer")


def _validate_pricing(
    carry_on_bags: int, checked_bags: int, max_price: Optional[int],
    passengers: Optional[Passengers] = None,
) -> None:
    """Bags are totals for the whole party.

    Google prices at most one bag of each kind per seat and drops the rest
    without a word (live 2026-12-22), so more would return a price that is
    too low.
    """
    if type(carry_on_bags) is not int or type(checked_bags) is not int:
        raise ValueError("bag counts must be integers")
    _nonnegative(carry_on_bags, "carry_on_bags")
    _nonnegative(checked_bags, "checked_bags")
    _nonnegative(max_price, "max_price")
    if passengers is not None:
        seats = passengers.adults + passengers.children + passengers.infants_in_seat
        for name, bags in (("carry_on_bags", carry_on_bags), ("checked_bags", checked_bags)):
            if bags > seats:
                raise ValueError(f"{name} must be at most {seats}, one per seat, got {bags}")


def _validate_routing(
    max_duration: Optional[int],
    connecting_airports: Optional[list[str]],
    exclude_connecting_airports: Optional[list[str]],
    min_layover_duration: Optional[int],
    max_layover_duration: Optional[int],
) -> None:
    for name, value in [
        ("max_duration", max_duration),
        ("min_layover_duration", min_layover_duration),
        ("max_layover_duration", max_layover_duration),
    ]:
        _nonnegative(value, name)
    if (
        min_layover_duration is not None
        and max_layover_duration is not None
        and min_layover_duration > max_layover_duration
    ):
        raise ValueError("min_layover_duration must not exceed max_layover_duration")
    if connecting_airports and exclude_connecting_airports:
        raise ValueError("choose connecting_airports or exclude_connecting_airports")
    for codes in (connecting_airports, exclude_connecting_airports):
        if codes is not None:
            if not isinstance(codes, list) or any(
                not isinstance(c, str)
                or len(c) != 3
                or not c.isascii()
                or not c.isalpha()
                for c in codes
            ):
                raise ValueError(
                    "connecting airports must be a list of three-letter IATA codes"
                )
