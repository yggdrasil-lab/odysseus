"""Pure domain logic for travel bookings and cross-timezone flight/transit segments."""

from collections.abc import Sequence
from datetime import date, datetime, timezone
from typing import Protocol, TypeVar

from app.domain.errors import DomainValidationError
from app.domain.timezones import compute_item_utc_bounds

BOOKING_TYPES = frozenset({"flight", "lodging", "transport", "activity", "insurance"})
BOOKING_STATUSES = frozenset({"draft", "pending", "confirmed", "cancelled"})
_MAX_UTC_DT = datetime.max.replace(tzinfo=timezone.utc)


class _SortableSegment(Protocol):
    departure_utc: datetime | None


class _SortableBooking(Protocol):
    id: object
    sort_order: int
    created_at: datetime
    segments: Sequence[_SortableSegment]


TBooking = TypeVar("TBooking", bound=_SortableBooking)


def validate_booking_type(booking_type: str) -> str:
    """Validate booking_type against supported categories."""
    if booking_type not in BOOKING_TYPES:
        raise DomainValidationError(f"Unsupported booking_type: {booking_type}")
    return booking_type


def validate_booking_status(status: str) -> str:
    """Validate booking status against supported lifecycle values."""
    if status not in BOOKING_STATUSES:
        raise DomainValidationError(f"Unsupported booking status: {status}")
    return status


def compute_segment_utc_bounds(
    departure_local: datetime,
    departure_tz: str,
    arrival_local: datetime,
    arrival_tz: str,
) -> tuple[datetime, datetime]:
    """Compute and validate UTC departure/arrival timestamps for a booking segment."""
    departure_utc, arrival_utc = compute_item_utc_bounds(
        departure_local,
        departure_tz,
        arrival_local,
        arrival_tz,
    )
    if departure_utc is None or arrival_utc is None:
        raise DomainValidationError("Segment departure and arrival timestamps are required.")
    return departure_utc, arrival_utc


def compute_day_offset(departure_local: datetime, arrival_local: datetime) -> int:
    """Return local calendar day delta (negative for dateline gain, positive for overnight)."""
    return (arrival_local.date() - departure_local.date()).days


def compute_projected_arrival_date(
    departure_local: datetime,
    arrival_local: datetime,
) -> date | None:
    """Return arrival local date when arrival falls on a later local day than departure."""
    if arrival_local.date() > departure_local.date():
        return arrival_local.date()
    return None


def _as_utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _booking_sort_key(
    booking: _SortableBooking,
) -> tuple[int, datetime, int, datetime, str]:
    departures = [
        _as_utc(seg.departure_utc)
        for seg in booking.segments
        if seg.departure_utc is not None
    ]
    has_no_segments = 0 if booking.segments else 1
    earliest = min(departures) if departures else _MAX_UTC_DT
    return (
        has_no_segments,
        earliest,
        booking.sort_order,
        _as_utc(booking.created_at),
        str(booking.id),
    )


def sort_bookings_chronologically(bookings: Sequence[TBooking]) -> list[TBooking]:
    """Order bookings by earliest segment departure_utc, placing segment-less bookings last."""
    return sorted(bookings, key=_booking_sort_key)
