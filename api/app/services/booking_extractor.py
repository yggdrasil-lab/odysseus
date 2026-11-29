"""LLM booking segment extraction port and Muninn adapter for inbound travel emails."""

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
import json
from typing import Any, Protocol

import httpx

from app.domain.bookings import (
    BOOKING_TYPES,
    compute_segment_utc_bounds,
    validate_booking_type,
)
from app.domain.email_ingestion import extract_cleaned_email_body
from app.domain.errors import DomainUpstreamError, DomainValidationError
from app.domain.timezones import validate_iana_timezone
from app.schemas.bookings import BookingType
from app.schemas.integrations import InboundEmailWebhookPayload

MAX_PROMPT_BODY_LEN = 16000
MAX_PROMPT_PDF_LEN = 12000

_SYSTEM_PROMPT = (
    "You extract structured travel booking metadata and ordered transit segments from emails and PDFs "
    "into strict JSON. Return ONLY a JSON object with keys: "
    '"booking_type" ("flight"|"lodging"|"transport"|"activity"|"insurance"|null), '
    '"provider" (string or null; actual airline, hotel, ferry, rail, or vendor, never a forwarding person), '
    '"confirmation_code" (string or null), '
    '"quoted_cost" (number or null; positive total paid/quoted amount, ignoring 0.00 balances/fees), '
    '"currency" (3-letter uppercase ISO currency code or null), '
    '"segments" (array of objects ordered chronologically). '
    'Each segment object must have: "segment_order" (int), "carrier" (string or null), '
    '"flight_or_service_number" (string or null), "origin_label" (string), "origin_code" (string or null), '
    '"destination_label" (string), "destination_code" (string or null), '
    '"departure_local" ("YYYY-MM-DDTHH:MM:SS" naive wall-clock without offset), '
    '"departure_tz" (valid IANA timezone e.g. "Pacific/Auckland"), '
    '"arrival_local" ("YYYY-MM-DDTHH:MM:SS" naive wall-clock without offset), '
    '"arrival_tz" (valid IANA timezone), '
    '"seat_or_cabin" (string or null), "terminal_gate" (string or null), "notes" (string or null).'
)


class BookingExtractionError(DomainUpstreamError):
    """Raised when Muninn booking extraction fails, times out, or returns invalid JSON."""


@dataclass(frozen=True)
class ExtractedSegment:
    """Validated booking segment extracted by a BookingExtractorPort."""

    origin_label: str
    destination_label: str
    departure_local: datetime
    departure_tz: str
    arrival_local: datetime
    arrival_tz: str
    segment_order: int = 0
    carrier: str | None = None
    flight_or_service_number: str | None = None
    origin_code: str | None = None
    destination_code: str | None = None
    seat_or_cabin: str | None = None
    terminal_gate: str | None = None
    notes: str | None = None


@dataclass(frozen=True)
class ExtractedBookingResult:
    """Structured booking metadata and segments returned by a BookingExtractorPort."""

    provider: str | None = None
    quoted_cost: Decimal | None = None
    currency: str | None = None
    confirmation_code: str | None = None
    booking_type: BookingType | None = None
    segments: tuple[ExtractedSegment, ...] = ()


class BookingExtractorPort(Protocol):
    """Port for extracting structured booking metadata and segments from inbound emails."""

    def extract(
        self,
        payload: InboundEmailWebhookPayload,
        pdf_texts: Sequence[str],
    ) -> ExtractedBookingResult:
        """Extract structured booking details and segments from email and PDF text."""


class NullBookingExtractor:
    """Deterministic no-op extractor used in development/test when Muninn is unconfigured."""

    def extract(
        self,
        payload: InboundEmailWebhookPayload,
        pdf_texts: Sequence[str],
    ) -> ExtractedBookingResult:
        del payload, pdf_texts
        return ExtractedBookingResult()


@contextmanager
def _client_scope(
    api_base: str,
    timeout_seconds: float,
    client: httpx.Client | None,
) -> Iterator[httpx.Client]:
    if client is not None:
        yield client
        return
    with httpx.Client(base_url=api_base, timeout=timeout_seconds) as managed:
        yield managed


def _build_user_prompt(payload: InboundEmailWebhookPayload, pdf_texts: Sequence[str]) -> str:
    cleaned_body = extract_cleaned_email_body(payload)[:MAX_PROMPT_BODY_LEN]
    parts = [
        f"Subject: {payload.subject}",
        f"From: {payload.from_address or 'unknown'}",
        f"Received At: {payload.received_at or 'unknown'}",
        f"Email Body:\n{cleaned_body}",
    ]
    joined_pdfs = "\n\n---\n\n".join(text.strip() for text in pdf_texts if text.strip())
    if joined_pdfs:
        parts.append(f"Attachment Extracted Text:\n{joined_pdfs[:MAX_PROMPT_PDF_LEN]}")
    return "\n\n".join(parts)


def _strip_code_fences(content: str) -> str:
    cleaned = content.strip()
    if not cleaned.startswith("```"):
        return cleaned
    lines = cleaned.splitlines()
    if len(lines) >= 2 and lines[-1].strip().startswith("```"):
        return "\n".join(lines[1:-1]).strip()
    return cleaned


def _optional_str(value: Any, max_len: int) -> str | None:
    if value is None:
        return None
    cleaned = str(value).strip()
    return cleaned[:max_len] if cleaned else None


def _parse_optional_cost(raw_cost: Any) -> Decimal | None:
    if raw_cost is None or raw_cost == "":
        return None
    if isinstance(raw_cost, bool):
        raise BookingExtractionError("Muninn returned boolean quoted_cost.")
    try:
        amount = Decimal(str(raw_cost).replace(",", "").strip()).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError) as exc:
        raise BookingExtractionError(f"Muninn returned invalid quoted_cost: {raw_cost!r}") from exc
    if amount < Decimal("0.00"):
        raise BookingExtractionError(f"Muninn returned negative quoted_cost: {amount}")
    return amount if amount > Decimal("0.00") else None


def _parse_local_datetime(raw_value: Any, field_name: str) -> datetime:
    if not isinstance(raw_value, str) or not raw_value.strip():
        raise BookingExtractionError(f"Muninn segment missing {field_name}.")
    try:
        parsed = datetime.fromisoformat(raw_value.strip())
    except ValueError as exc:
        raise BookingExtractionError(
            f"Muninn segment invalid {field_name}: {raw_value!r}"
        ) from exc
    if parsed.tzinfo is not None:
        raise BookingExtractionError(
            f"Muninn segment {field_name} must be naive wall-clock time without offset."
        )
    return parsed


def _parse_segment(raw: Any, default_order: int) -> ExtractedSegment:
    if not isinstance(raw, dict):
        raise BookingExtractionError("Muninn segment entry must be a JSON object.")
    origin_label = _optional_str(raw.get("origin_label"), 200)
    destination_label = _optional_str(raw.get("destination_label"), 200)
    if not origin_label or not destination_label:
        raise BookingExtractionError("Muninn segment missing origin_label or destination_label.")

    departure_local = _parse_local_datetime(raw.get("departure_local"), "departure_local")
    arrival_local = _parse_local_datetime(raw.get("arrival_local"), "arrival_local")
    departure_tz = _optional_str(raw.get("departure_tz"), 64) or ""
    arrival_tz = _optional_str(raw.get("arrival_tz"), 64) or ""

    try:
        validate_iana_timezone(departure_tz)
        validate_iana_timezone(arrival_tz)
        compute_segment_utc_bounds(departure_local, departure_tz, arrival_local, arrival_tz)
    except DomainValidationError as exc:
        raise BookingExtractionError(f"Muninn segment failed timezone/bounds check: {exc}") from exc

    raw_order = raw.get("segment_order")
    segment_order = (
        raw_order
        if isinstance(raw_order, int) and not isinstance(raw_order, bool)
        else default_order
    )
    return ExtractedSegment(
        segment_order=segment_order,
        carrier=_optional_str(raw.get("carrier"), 120),
        flight_or_service_number=_optional_str(raw.get("flight_or_service_number"), 64),
        origin_label=origin_label,
        origin_code=_optional_str(raw.get("origin_code"), 16),
        destination_label=destination_label,
        destination_code=_optional_str(raw.get("destination_code"), 16),
        departure_local=departure_local,
        departure_tz=departure_tz,
        arrival_local=arrival_local,
        arrival_tz=arrival_tz,
        seat_or_cabin=_optional_str(raw.get("seat_or_cabin"), 64),
        terminal_gate=_optional_str(raw.get("terminal_gate"), 64),
        notes=_optional_str(raw.get("notes"), 2000),
    )


def _parse_booking_type(raw_type: Any) -> BookingType | None:
    if raw_type is None:
        return None
    cleaned = str(raw_type).strip().lower()
    if not cleaned:
        return None
    if cleaned not in BOOKING_TYPES:
        raise BookingExtractionError(f"Muninn returned unsupported booking_type: {raw_type!r}")
    validated: Any = validate_booking_type(cleaned)
    return validated


def _parse_extractor_json(raw_content: str) -> ExtractedBookingResult:
    try:
        parsed = json.loads(_strip_code_fences(raw_content))
    except json.JSONDecodeError as exc:
        raise BookingExtractionError(f"Muninn returned invalid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise BookingExtractionError("Muninn returned a non-object JSON payload.")

    raw_segments = parsed.get("segments")
    if raw_segments is None:
        segments: tuple[ExtractedSegment, ...] = ()
    elif isinstance(raw_segments, list):
        segments = tuple(_parse_segment(item, idx) for idx, item in enumerate(raw_segments))
    else:
        raise BookingExtractionError("Muninn returned non-list segments field.")

    currency = _optional_str(parsed.get("currency"), 8)
    return ExtractedBookingResult(
        provider=_optional_str(parsed.get("provider"), 160),
        quoted_cost=_parse_optional_cost(parsed.get("quoted_cost")),
        currency=currency.upper() if currency else None,
        confirmation_code=_optional_str(parsed.get("confirmation_code"), 120),
        booking_type=_parse_booking_type(parsed.get("booking_type")),
        segments=segments,
    )


class MuninnBookingExtractorAdapter:
    """OpenAI-compatible Muninn LLM adapter for travel booking and segment extraction."""

    def __init__(
        self,
        *,
        api_base: str,
        api_key: str,
        model: str = "app-synthesize",
        timeout_seconds: float = 60.0,
        client: httpx.Client | None = None,
    ) -> None:
        self._api_base = api_base.strip().rstrip("/")
        self._api_key = api_key.strip()
        self._model = model.strip() or "app-synthesize"
        self._timeout_seconds = timeout_seconds
        self._client = client

    def extract(
        self,
        payload: InboundEmailWebhookPayload,
        pdf_texts: Sequence[str],
    ) -> ExtractedBookingResult:
        if self._client is None and (not self._api_base or not self._api_key):
            raise BookingExtractionError("Muninn booking extractor is not configured.")
        request_body: dict[str, Any] = {
            "model": self._model,
            "temperature": 0,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": _build_user_prompt(payload, pdf_texts)},
            ],
        }
        headers = {"Authorization": f"Bearer {self._api_key}"} if self._api_key else {}
        try:
            with _client_scope(self._api_base, self._timeout_seconds, self._client) as client:
                response = client.post("/chat/completions", json=request_body, headers=headers)
        except httpx.HTTPError as exc:
            raise BookingExtractionError(f"Muninn request failed: {exc}") from exc
        if response.status_code != 200:
            raise BookingExtractionError(f"Muninn returned HTTP {response.status_code}.")
        try:
            body = response.json()
            content = body["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise BookingExtractionError(
                "Muninn response missing choices[0].message.content."
            ) from exc
        if not isinstance(content, str):
            raise BookingExtractionError("Muninn message content is not text.")
        return _parse_extractor_json(content)
