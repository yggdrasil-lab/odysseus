"""Pure deterministic extraction and trip date-matching for inbound travel emails."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
import html
import re
from typing import Any, Protocol
import uuid

from app.schemas.bookings import BookingType
from app.schemas.integrations import InboundEmailWebhookPayload

MAX_TITLE_LEN = 250
MAX_PROVIDER_LEN = 160
MAX_EXCERPT_LEN = 16000

SUBJECT_PREFIX_RE = re.compile(r"^(?:(?:re|fwd|fw)\s*:\s*)+", re.IGNORECASE)
WHITESPACE_RE = re.compile(r"\s+")
HORIZONTAL_WHITESPACE_RE = re.compile(r"[ \t\f\v]+")
HTML_BREAK_RE = re.compile(
    r"<(?:br\s*/?|hr\s*/?|/(?:p|div|li|tr|h[1-6]|section|article|table))>",
    re.IGNORECASE,
)
HTML_TAG_RE = re.compile(r"<[^>]+>")

BOOKING_TYPE_KEYWORDS: tuple[tuple[BookingType, tuple[str, ...]], ...] = (
    (
        "insurance",
        (
            "travel insurance",
            "policy number",
            "certificate of insurance",
            "world nomads",
            "allianz",
        ),
    ),
    (
        "flight",
        (
            "flight",
            "boarding pass",
            "e-ticket",
            "eticket",
            "airlines",
            "airways",
            "air new zealand",
            "qantas",
            "jetstar",
            "departure gate",
            "baggage",
            "pnr",
        ),
    ),
    (
        "lodging",
        (
            "hotel",
            "check-in",
            "check in",
            "check-out",
            "check out",
            "accommodation",
            "airbnb",
            "booking.com",
            "agoda",
            "hostel",
            "ryokan",
            "room night",
            "marriott",
            "hilton",
            "hyatt",
        ),
    ),
    (
        "transport",
        (
            "ferry",
            "rail",
            "train",
            "shinkansen",
            "jr pass",
            "shuttle",
            "car rental",
            "rental car",
            "interislander",
            "bluebridge",
            "coach",
        ),
    ),
    (
        "activity",
        (
            "tour",
            "museum",
            "admission",
            "excursion",
            "activity",
            "entry pass",
        ),
    ),
)

_BODY_BOOKING_TYPE_ORDER: tuple[BookingType, ...] = (
    "flight",
    "lodging",
    "transport",
    "insurance",
    "activity",
)
_BOOKING_TYPE_KEYWORD_MAP: dict[BookingType, tuple[str, ...]] = dict(BOOKING_TYPE_KEYWORDS)

CONFIRMATION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?i:confirmation(?:\s+code|\s+number|\s+ref(?:erence)?)?|"
        r"booking\s+(?:code|ref(?:erence)?|number)|"
        r"record\s+locator|pnr|itinerary\s+(?:ref(?:erence)?|number))"
        r"\s*[:#-]?\s*([A-Z0-9][A-Z0-9-]{4,15})\b"
    ),
    re.compile(r"(?i:reference(?:\s+code|\s+number)?)\s*[:#-]\s*([A-Z0-9][A-Z0-9-]{4,15})\b"),
)

CONFIRMATION_STOPWORDS = frozenset(
    {"NUMBER", "CONFIRM", "CONFIRMED", "BOOKING", "DETAILS", "TICKET", "RECEIPT", "TOTAL"}
)

GENERIC_SENDERS = frozenset(
    {"noreply", "no-reply", "donotreply", "do-not-reply", "bookings", "reservations", "support", "info"}
)
PERSONAL_EMAIL_DOMAINS = frozenset(
    {
        "gmail.com",
        "googlemail.com",
        "outlook.com",
        "hotmail.com",
        "live.com",
        "msn.com",
        "yahoo.com",
        "yahoo.co.nz",
        "icloud.com",
        "me.com",
        "mac.com",
        "proton.me",
        "protonmail.com",
        "fastmail.com",
        "aol.com",
    }
)
KNOWN_PROVIDERS: tuple[str, ...] = (
    "Air New Zealand",
    "Singapore Airlines",
    "Philippine Airlines",
    "Jetstar Airways",
    "Jetstar",
    "Qantas",
    "Cebu Pacific",
    "Cathay Pacific",
    "All Nippon Airways",
    "Japan Airlines",
    "Virgin Australia",
    "Fiji Airways",
    "Qatar Airways",
    "Emirates",
    "United Airlines",
    "Delta Air Lines",
    "American Airlines",
    "EVA Air",
    "Korean Air",
    "China Airlines",
    "Thai Airways",
    "Malaysia Airlines",
    "British Airways",
    "Lufthansa",
    "Air France",
    "Pacific Air",
    "Skyline Air",
    "Interislander",
    "Bluebridge",
    "Booking.com",
    "Agoda",
    "Airbnb",
    "Expedia",
    "Hotels.com",
    "Trip.com",
    "Klook",
    "World Nomads",
    "Allianz",
    "Southern Cross Travel Insurance",
    "Marriott",
    "Hilton",
    "Hyatt",
    "Hertz",
    "Avis",
    "Budget",
    "Sixt",
    "Europcar",
)
_KNOWN_PROVIDER_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (name, re.compile(rf"(?<![A-Za-z0-9]){re.escape(name)}(?![A-Za-z0-9])", re.IGNORECASE))
    for name in KNOWN_PROVIDERS
)
VENDOR_SUFFIX_RE = re.compile(
    r"\b([A-Z][A-Za-z0-9&'.-]*(?:\s+[A-Z][A-Za-z0-9&'.-]*){0,2})\s+"
    r"(Airways|Airlines|Ferry|Ferries|Rail|Cruises|Hotel|Hotels|Resort|Lodge|Hostel|Insurance)\b"
)
VENDOR_PREFIX_STOPWORDS = frozenset(
    {
        "your",
        "the",
        "my",
        "our",
        "this",
        "that",
        "flight",
        "hotel",
        "travel",
        "inbound",
        "booking",
        "confirmation",
        "itinerary",
        "e-ticket",
        "eticket",
        "add",
        "buy",
        "cheap",
        "best",
        "online",
        "international",
        "domestic",
        "certificate",
        "policy",
        "return",
        "direct",
        "trip",
    }
)
FORWARDED_FROM_RE = re.compile(r"(?im)^From:\s*(.+)$")

DISPLAY_FROM_RE = re.compile(r'^\s*"?([^"<]+?)"?\s*<([^>]+)>\s*$')
EMAIL_DOMAIN_RE = re.compile(r"@([A-Za-z0-9.-]+)")

PRIMARY_COST_LINE_HINT_RE = re.compile(r"(?i)\b(?:total|amount|paid|price|fare|charge)\b")
COST_LINE_HINT_RE = re.compile(r"(?i)\b(?:total|amount|paid|price|fare|charge|balance)\b")
CURRENCY_BEFORE_AMOUNT_RE = re.compile(
    r"\b(NZD|AUD|USD|EUR|GBP|JPY|SGD|PHP|CAD|CHF)\s*\$?\s*"
    r"([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]{1,2})?|[0-9]+(?:\.[0-9]{1,2})?)\b"
)
DOLLAR_WITH_CURRENCY_RE = re.compile(
    r"\$\s*([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]{1,2})?|[0-9]+(?:\.[0-9]{1,2})?)"
    r"\s*(NZD|AUD|USD|SGD|CAD)\b"
)

MONTH_MAP: dict[str, int] = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}

ISO_DATE_RE = re.compile(r"\b(20[2-3][0-9])-(0?[1-9]|1[0-2])-(0?[1-9]|[12][0-9]|3[01])\b")
SLASH_DATE_RE = re.compile(r"\b(0?[1-9]|[12][0-9]|3[01])/(0?[1-9]|1[0-2])/(20[2-3][0-9])\b")
DMY_MONTH_RE = re.compile(
    r"\b(0?[1-9]|[12][0-9]|3[01])\s+([A-Za-z]{3,9})\s+(20[2-3][0-9])\b"
)
MDY_MONTH_RE = re.compile(
    r"\b([A-Za-z]{3,9})\s+(0?[1-9]|[12][0-9]|3[01]),?\s+(20[2-3][0-9])\b"
)

ELIGIBLE_MATCH_STATUSES = frozenset({"planning", "booked", "active"})


class TripDateCandidate(Protocol):
    """Minimal Trip shape needed for deterministic date matching."""

    id: uuid.UUID
    status: str
    start_date: date | None
    end_date: date | None


@dataclass(frozen=True)
class ExtractedBookingFields:
    """Deterministic booking metadata extracted from an inbound email."""

    title: str
    booking_type: BookingType
    provider: str | None
    confirmation_code: str | None
    quoted_cost: Decimal | None
    quoted_currency: str | None
    extracted_dates: tuple[date, ...]


def normalize_confirmation_code(code: str | None) -> str | None:
    """Normalize a confirmation/PNR code to uppercase alphanumeric (>= 5 chars)."""
    cleaned = re.sub(r"[^A-Z0-9]", "", (code or "").upper())
    return cleaned if len(cleaned) >= 5 else None


def normalize_email_text(raw: str | None, *, is_html: bool = False) -> str:
    """Normalize email or HTML text while preserving meaningful line breaks."""
    if not raw or not raw.strip():
        return ""
    text = raw
    if is_html:
        text = HTML_BREAK_RE.sub("\n", text)
        text = HTML_TAG_RE.sub(" ", text)
        text = html.unescape(text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = [HORIZONTAL_WHITESPACE_RE.sub(" ", line).strip() for line in text.split("\n")]
    joined = "\n".join(lines)
    return re.sub(r"\n{3,}", "\n\n", joined).strip()


def sanitize_email_title(subject: str | None) -> str:
    """Strip reply/forward prefixes, collapse whitespace, and bound to 250 chars."""
    raw = (subject or "").strip()
    stripped = SUBJECT_PREFIX_RE.sub("", raw)
    collapsed = WHITESPACE_RE.sub(" ", stripped).strip()
    if not collapsed:
        return "Inbound Travel Booking"
    return collapsed[:MAX_TITLE_LEN]


def _match_booking_type(text: str, order: Sequence[BookingType]) -> BookingType | None:
    """Return the first BookingType whose keywords match the lowercased text."""
    lowered = text.lower()
    for booking_type in order:
        keywords = _BOOKING_TYPE_KEYWORD_MAP[booking_type]
        if any(keyword in lowered for keyword in keywords):
            return booking_type
    return None


def classify_booking_type(subject: str, body_text: str) -> BookingType:
    """Classify email text into a canonical Odysseus BookingType using subject-first matching."""
    subject_order = tuple(booking_type for booking_type, _ in BOOKING_TYPE_KEYWORDS)
    subject_match = _match_booking_type(subject, subject_order)
    if subject_match is not None:
        return subject_match
    body_match = _match_booking_type(body_text, _BODY_BOOKING_TYPE_ORDER)
    if body_match is not None:
        return body_match
    return "activity"


def extract_confirmation_code(text: str) -> str | None:
    """Extract an uppercase booking confirmation/PNR code when preceded by an explicit label."""
    for pattern in CONFIRMATION_PATTERNS:
        for match in pattern.finditer(text):
            candidate = match.group(1).strip("-")
            if candidate in CONFIRMATION_STOPWORDS:
                continue
            if len(candidate) >= 5:
                return candidate[:120]
    return None


def _match_vendor_in_text(text: str) -> str | None:
    if not text.strip():
        return None
    for canonical_name, pattern in _KNOWN_PROVIDER_PATTERNS:
        if pattern.search(text):
            return canonical_name[:MAX_PROVIDER_LEN]
    for match in VENDOR_SUFFIX_RE.finditer(text):
        prefix = match.group(1).strip()
        first_word = prefix.split()[0].lower()
        if first_word in VENDOR_PREFIX_STOPWORDS:
            continue
        candidate = WHITESPACE_RE.sub(" ", match.group(0)).strip()
        return candidate[:MAX_PROVIDER_LEN]
    return None


def _extract_email_domain(from_address: str) -> str | None:
    domain_match = EMAIL_DOMAIN_RE.search(from_address)
    return domain_match.group(1).strip().lower() if domain_match else None


def _extract_provider_from_address(from_address: str | None) -> str | None:
    if not from_address:
        return None
    domain = _extract_email_domain(from_address)
    if domain in PERSONAL_EMAIL_DOMAINS:
        return None
    display_match = DISPLAY_FROM_RE.match(from_address)
    if display_match:
        display = WHITESPACE_RE.sub(" ", display_match.group(1)).strip()
        if display and display.lower() not in GENERIC_SENDERS:
            return display[:MAX_PROVIDER_LEN]
    if domain:
        stem = domain.split(".")[0].replace("-", " ").strip()
        if stem and stem.lower() not in GENERIC_SENDERS:
            return stem.title()[:MAX_PROVIDER_LEN]
    return None


def extract_provider(from_address: str | None, subject: str, body_text: str) -> str | None:
    """Extract vendor provider from subject/body patterns before safe From: fallback."""
    cleaned_subject = SUBJECT_PREFIX_RE.sub("", (subject or "").strip())
    for text_block in (cleaned_subject, body_text):
        matched = _match_vendor_in_text(text_block)
        if matched is not None:
            return matched

    for fwd_match in FORWARDED_FROM_RE.finditer(body_text):
        forwarded_provider = _extract_provider_from_address(fwd_match.group(1))
        if forwarded_provider is not None:
            return forwarded_provider

    return _extract_provider_from_address(from_address)


def _parse_decimal(raw_amount: str) -> Decimal | None:
    cleaned = raw_amount.replace(",", "").strip()
    try:
        value = Decimal(cleaned).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return None
    return value if value > Decimal("0.00") else None


def _find_cost_in_segment(segment: str) -> tuple[Decimal | None, str | None]:
    for match in CURRENCY_BEFORE_AMOUNT_RE.finditer(segment):
        amount = _parse_decimal(match.group(2))
        if amount is not None:
            return amount, match.group(1).upper()
    for dollar_match in DOLLAR_WITH_CURRENCY_RE.finditer(segment):
        amount = _parse_decimal(dollar_match.group(1))
        if amount is not None:
            return amount, dollar_match.group(2).upper()
    return None, None


def extract_quoted_cost(text: str) -> tuple[Decimal | None, str | None]:
    """Extract positive quoted cost and currency, skipping 0.00 balance/fee lines."""
    lines = text.splitlines()
    for hint_re in (PRIMARY_COST_LINE_HINT_RE, COST_LINE_HINT_RE):
        for line in lines:
            if hint_re.search(line):
                amount, currency = _find_cost_in_segment(line)
                if amount is not None and currency is not None:
                    return amount, currency
    return _find_cost_in_segment(text)


def _safe_date(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def extract_travel_dates(text: str) -> list[date]:
    """Extract sorted unique calendar dates from ISO, slash, and month-name formats."""
    found: set[date] = set()
    for y_str, m_str, d_str in ISO_DATE_RE.findall(text):
        parsed = _safe_date(int(y_str), int(m_str), int(d_str))
        if parsed is not None:
            found.add(parsed)
    for d_str, m_str, y_str in SLASH_DATE_RE.findall(text):
        parsed = _safe_date(int(y_str), int(m_str), int(d_str))
        if parsed is not None:
            found.add(parsed)
    for d_str, mon_str, y_str in DMY_MONTH_RE.findall(text):
        month = MONTH_MAP.get(mon_str.lower())
        if month is not None:
            parsed = _safe_date(int(y_str), month, int(d_str))
            if parsed is not None:
                found.add(parsed)
    for mon_str, d_str, y_str in MDY_MONTH_RE.findall(text):
        month = MONTH_MAP.get(mon_str.lower())
        if month is not None:
            parsed = _safe_date(int(y_str), month, int(d_str))
            if parsed is not None:
                found.add(parsed)
    return sorted(found)


def match_trip_by_dates(
    trips: Sequence[TripDateCandidate],
    extracted_dates: Sequence[date],
) -> tuple[uuid.UUID | None, str]:
    """Match extracted dates against dated trips; return None on zero or ambiguous matches."""
    if not extracted_dates:
        return None, "no_dates_extracted"

    candidates = [
        trip
        for trip in trips
        if trip.status in ELIGIBLE_MATCH_STATUSES
        and trip.start_date is not None
        and trip.end_date is not None
    ]
    exact = [
        trip
        for trip in candidates
        if any(trip.start_date <= day <= trip.end_date for day in extracted_dates)  # type: ignore[operator]
    ]
    if len(exact) == 1:
        return exact[0].id, "exact_date_match"
    if len(exact) > 1:
        return None, "ambiguous_exact_matches"

    margin = timedelta(days=1)
    near = [
        trip
        for trip in candidates
        if any(
            (trip.start_date - margin) <= day <= (trip.end_date + margin)  # type: ignore[operator]
            for day in extracted_dates
        )
    ]
    if len(near) == 1:
        return near[0].id, "margin_date_match"
    if len(near) > 1:
        return None, "ambiguous_margin_matches"
    return None, "no_matching_trip"


def extract_booking_fields(
    payload: InboundEmailWebhookPayload,
    extracted_pdf_texts: Sequence[str],
) -> ExtractedBookingFields:
    """Combine email body and extracted PDF text to derive deterministic booking fields."""
    body_parts = [
        part.strip()
        for part in (
            payload.text_body or "",
            payload.raw_excerpt or "",
            payload.html_excerpt or "",
            *extracted_pdf_texts,
        )
        if part and part.strip()
    ]
    combined_body = "\n\n".join(body_parts)
    full_text = f"{payload.subject}\n\n{combined_body}".strip()
    quoted_cost, quoted_currency = extract_quoted_cost(full_text)
    return ExtractedBookingFields(
        title=sanitize_email_title(payload.subject),
        booking_type=classify_booking_type(payload.subject, combined_body),
        provider=extract_provider(payload.from_address, payload.subject, combined_body),
        confirmation_code=extract_confirmation_code(full_text),
        quoted_cost=quoted_cost,
        quoted_currency=quoted_currency,
        extracted_dates=tuple(extract_travel_dates(full_text)),
    )


def extract_cleaned_email_body(payload: InboundEmailWebhookPayload) -> str:
    """Return line-break-preserved cleaned email body capped at MAX_EXCERPT_LEN."""
    if payload.text_body and payload.text_body.strip():
        cleaned = normalize_email_text(payload.text_body, is_html=False)
    elif payload.raw_excerpt and payload.raw_excerpt.strip():
        cleaned = normalize_email_text(payload.raw_excerpt, is_html=False)
    elif payload.html_excerpt and payload.html_excerpt.strip():
        cleaned = normalize_email_text(payload.html_excerpt, is_html=True)
    else:
        cleaned = ""
    return cleaned[:MAX_EXCERPT_LEN]


def build_raw_email_snapshot(
    payload: InboundEmailWebhookPayload,
    matched_trip_reason: str,
    skipped_attachments: Sequence[str],
) -> dict[str, Any]:
    """Build JSONB metadata snapshot with preserved line breaks without binary payloads."""
    body_text = extract_cleaned_email_body(payload)
    return {
        "email_id": payload.email_id,
        "message_id": payload.message_id.strip(),
        "route_target": payload.route_target,
        "from_address": payload.from_address,
        "to_address": payload.to_address,
        "subject": payload.subject,
        "received_at": payload.received_at,
        "jev_verdict": payload.jev_verdict,
        "matched_trip_reason": matched_trip_reason,
        "skipped_attachments": list(skipped_attachments),
        "attachment_filenames": [att.filename for att in payload.attachments],
        "body_text": body_text or None,
        "excerpt": body_text or None,
    }
