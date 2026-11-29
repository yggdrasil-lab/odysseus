"""Shared deduplication lookup and safe additive merge logic for bookings."""

from collections.abc import Sequence
from datetime import date, datetime
from decimal import Decimal
import re
from typing import Any
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.domain.attachments import NormalizedAttachment
from app.domain.bookings import compute_segment_utc_bounds
from app.domain.email_ingestion import normalize_confirmation_code
from app.models import Attachment, Booking, BookingSegment
from app.services.booking_extractor import ExtractedSegment

MAX_SOURCE_REF_LEN = 255


def _select_candidate_booking(
    candidates: Sequence[Booking],
    matched_trip_id: uuid.UUID | None,
) -> Booking | None:
    if not candidates:
        return None
    if matched_trip_id is not None:
        same_trip = [b for b in candidates if b.trip_id == matched_trip_id]
        if same_trip:
            return same_trip[0]
        unassigned = [b for b in candidates if b.trip_id is None]
        if unassigned:
            return unassigned[0]
        return None
    assigned = [b for b in candidates if b.trip_id is not None]
    return assigned[0] if assigned else candidates[0]


def _find_booking_by_pnr(
    db: Session,
    confirmation_code: str | None,
    matched_trip_id: uuid.UUID | None,
) -> Booking | None:
    normalized = normalize_confirmation_code(confirmation_code)
    if normalized is None:
        return None
    candidates = list(
        db.scalars(
            select(Booking)
            .where(Booking.status != "cancelled", Booking.confirmation_code.is_not(None))
            .options(selectinload(Booking.segments), selectinload(Booking.attachments))
            .order_by(Booking.created_at.asc())
        )
    )
    matching = [
        booking
        for booking in candidates
        if normalize_confirmation_code(booking.confirmation_code) == normalized
    ]
    return _select_candidate_booking(matching, matched_trip_id)


def _find_booking_by_attachment_sha(
    db: Session,
    attachment_shas: Sequence[str],
    matched_trip_id: uuid.UUID | None,
) -> Booking | None:
    unique_shas = {sha for sha in attachment_shas if sha}
    if not unique_shas:
        return None
    candidates = list(
        db.scalars(
            select(Booking)
            .join(Attachment, Attachment.booking_id == Booking.id)
            .where(Booking.status != "cancelled", Attachment.sha256.in_(unique_shas))
            .options(selectinload(Booking.segments), selectinload(Booking.attachments))
            .order_by(Booking.created_at.asc())
            .distinct()
        )
    )
    return _select_candidate_booking(candidates, matched_trip_id)


def find_auto_merge_target(
    db: Session,
    *,
    confirmation_code: str | None,
    attachment_shas: Sequence[str],
    matched_trip_id: uuid.UUID | None,
) -> tuple[Booking | None, str | None]:
    """Locate an existing non-cancelled booking by PNR or attachment sha256."""
    pnr_target = _find_booking_by_pnr(db, confirmation_code, matched_trip_id)
    if pnr_target is not None:
        return pnr_target, "confirmation_code"
    sha_target = _find_booking_by_attachment_sha(db, attachment_shas, matched_trip_id)
    if sha_target is not None:
        return sha_target, "attachment_sha256"
    return None, None


def merge_source_references(existing_ref: str | None, incoming_ref: str | None) -> str | None:
    """Append non-duplicate semicolon-delimited source_reference tokens up to 255 chars."""
    tokens: list[str] = []
    seen: set[str] = set()
    for raw in (existing_ref, incoming_ref):
        if not raw:
            continue
        for part in raw.split(";"):
            cleaned = part.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                tokens.append(cleaned)
    if not tokens:
        return None
    result = ""
    for token in tokens:
        candidate = f"{result};{token}" if result else token
        if len(candidate) <= MAX_SOURCE_REF_LEN:
            result = candidate
        elif not result:
            return token[:MAX_SOURCE_REF_LEN]
        else:
            break
    return result


def _is_blank_text(value: Any) -> bool:
    return not isinstance(value, str) or not value.strip()


def _build_merged_email_entry(
    snapshot: dict[str, Any],
    matched_by: str,
) -> dict[str, Any]:
    return {
        "email_id": snapshot.get("email_id"),
        "message_id": snapshot.get("message_id"),
        "from_address": snapshot.get("from_address"),
        "subject": snapshot.get("subject"),
        "received_at": snapshot.get("received_at"),
        "matched_by": matched_by,
        "body_text": snapshot.get("body_text") or snapshot.get("excerpt"),
    }


def merge_raw_email_payload(
    target_payload: dict[str, Any] | None,
    incoming_snapshot: dict[str, Any],
    *,
    matched_by: str,
    extra_merged_emails: Sequence[dict[str, Any]] = (),
) -> dict[str, Any]:
    """Preserve primary email snapshot/body_text while appending merged email history."""
    merged: dict[str, Any] = dict(target_payload) if target_payload else dict(incoming_snapshot)
    existing_body = merged.get("body_text")
    if _is_blank_text(existing_body):
        fallback_body = merged.get("excerpt") or incoming_snapshot.get("body_text") or incoming_snapshot.get("excerpt")
        if isinstance(fallback_body, str) and fallback_body.strip():
            merged["body_text"] = fallback_body
            if _is_blank_text(merged.get("excerpt")):
                merged["excerpt"] = fallback_body

    history: list[dict[str, Any]] = [
        dict(item) for item in (merged.get("merged_emails") or []) if isinstance(item, dict)
    ]
    seen_ids = {
        str(item["message_id"]).strip()
        for item in history
        if isinstance(item.get("message_id"), str) and item["message_id"].strip()
    }

    incoming_entries = [_build_merged_email_entry(incoming_snapshot, matched_by)]
    incoming_entries.extend(dict(entry) for entry in extra_merged_emails if isinstance(entry, dict))
    for entry in incoming_entries:
        msg_id = str(entry.get("message_id") or "").strip()
        if msg_id and msg_id in seen_ids:
            continue
        if msg_id:
            seen_ids.add(msg_id)
        history.append(entry)

    merged["merged_emails"] = history
    return merged


def apply_additive_booking_fields(
    target: Booking,
    *,
    title: str | None,
    booking_type: str | None,
    provider: str | None,
    confirmation_code: str | None,
    quoted_cost: Decimal | None,
    quoted_currency: str | None,
    source_reference: str | None,
    notes: str | None,
) -> None:
    """Populate blank or zero-cost fields without overwriting confirmed target metadata."""
    if _is_blank_text(target.title) and not _is_blank_text(title):
        target.title = str(title).strip()[:250]
    if _is_blank_text(target.booking_type) and not _is_blank_text(booking_type):
        target.booking_type = str(booking_type).strip()[:32]
    if _is_blank_text(target.provider) and not _is_blank_text(provider):
        target.provider = str(provider).strip()[:160]
    if _is_blank_text(target.confirmation_code) and not _is_blank_text(confirmation_code):
        target.confirmation_code = str(confirmation_code).strip()[:120]

    target_has_positive_cost = target.quoted_cost is not None and target.quoted_cost > Decimal("0.00")
    if not target_has_positive_cost and quoted_cost is not None and quoted_cost > Decimal("0.00"):
        target.quoted_cost = quoted_cost
        if not _is_blank_text(quoted_currency):
            target.quoted_currency = str(quoted_currency).strip()[:8]
    elif _is_blank_text(target.quoted_currency) and not _is_blank_text(quoted_currency):
        target.quoted_currency = str(quoted_currency).strip()[:8]

    target.source_reference = merge_source_references(target.source_reference, source_reference)
    if _is_blank_text(target.notes) and not _is_blank_text(notes):
        target.notes = str(notes).strip()


def _segment_dedup_key(
    flight_or_service_number: str | None,
    departure_local: datetime,
    origin_code: str | None,
    destination_code: str | None,
) -> tuple[str, date, str, str]:
    return (
        re.sub(r"[\s-]+", "", flight_or_service_number or "").upper(),
        departure_local.date(),
        (origin_code or "").strip().upper(),
        (destination_code or "").strip().upper(),
    )


def _build_segment_model(
    seg: ExtractedSegment | BookingSegment,
    segment_order: int,
) -> BookingSegment:
    departure_utc, arrival_utc = compute_segment_utc_bounds(
        seg.departure_local,
        seg.departure_tz,
        seg.arrival_local,
        seg.arrival_tz,
    )
    return BookingSegment(
        segment_order=segment_order,
        carrier=seg.carrier,
        flight_or_service_number=seg.flight_or_service_number,
        origin_label=seg.origin_label,
        origin_code=seg.origin_code,
        destination_label=seg.destination_label,
        destination_code=seg.destination_code,
        departure_local=seg.departure_local,
        departure_tz=seg.departure_tz,
        arrival_local=seg.arrival_local,
        arrival_tz=seg.arrival_tz,
        departure_utc=departure_utc,
        arrival_utc=arrival_utc,
        seat_or_cabin=seg.seat_or_cabin,
        terminal_gate=seg.terminal_gate,
        notes=seg.notes,
    )


def append_missing_segments(
    target: Booking,
    incoming_segments: Sequence[ExtractedSegment | BookingSegment],
) -> int:
    """Append ordered segments whose identity key is not already present on target."""
    if not incoming_segments:
        return 0
    existing_keys = {
        _segment_dedup_key(
            seg.flight_or_service_number,
            seg.departure_local,
            seg.origin_code,
            seg.destination_code,
        )
        for seg in target.segments
    }
    target_had_segments = len(target.segments) > 0
    next_order = max((seg.segment_order for seg in target.segments), default=-1) + 1
    added = 0
    for seg in sorted(incoming_segments, key=lambda item: item.segment_order):
        key = _segment_dedup_key(
            seg.flight_or_service_number,
            seg.departure_local,
            seg.origin_code,
            seg.destination_code,
        )
        if key in existing_keys:
            continue
        existing_keys.add(key)
        order = (next_order + added) if target_had_segments else seg.segment_order
        target.segments.append(_build_segment_model(seg, order))
        added += 1
    return added


def _collect_known_attachment_shas(db: Session, target: Booking) -> set[str]:
    known = {att.sha256 for att in target.attachments if att.sha256}
    if target.trip_id is not None:
        trip_shas = db.scalars(
            select(Attachment.sha256).where(Attachment.trip_id == target.trip_id)
        )
        known.update(sha for sha in trip_shas if sha)
    return known


def merge_inbound_payload_into_booking(
    db: Session,
    target: Booking,
    *,
    matched_by: str,
    matched_trip_id: uuid.UUID | None,
    title: str,
    booking_type: str,
    provider: str | None,
    confirmation_code: str | None,
    quoted_cost: Decimal | None,
    quoted_currency: str | None,
    source_reference: str | None,
    notes: str | None,
    incoming_snapshot: dict[str, Any],
    incoming_segments: Sequence[ExtractedSegment],
    normalized_attachments: Sequence[NormalizedAttachment],
) -> int:
    """Apply safe additive merge from an inbound email payload into an existing booking."""
    if target.trip_id is None and matched_trip_id is not None:
        target.trip_id = matched_trip_id
        for att in target.attachments:
            att.trip_id = matched_trip_id

    apply_additive_booking_fields(
        target,
        title=title,
        booking_type=booking_type,
        provider=provider,
        confirmation_code=confirmation_code,
        quoted_cost=quoted_cost,
        quoted_currency=quoted_currency,
        source_reference=source_reference,
        notes=notes,
    )
    target.raw_email_payload = merge_raw_email_payload(
        target.raw_email_payload,
        incoming_snapshot,
        matched_by=matched_by,
    )
    append_missing_segments(target, incoming_segments)

    known_shas = _collect_known_attachment_shas(db, target)
    attachments_added = 0
    for item in normalized_attachments:
        if item.sha256 in known_shas:
            continue
        known_shas.add(item.sha256)
        target.attachments.append(
            Attachment(
                trip_id=target.trip_id,
                filename=item.filename,
                mime_type=item.mime_type,
                size_bytes=item.size_bytes,
                sha256=item.sha256,
                content_bytes=item.content_bytes,
                extracted_text=item.extracted_text,
            )
        )
        attachments_added += 1
    return attachments_added


def merge_unassigned_booking_into_target(
    db: Session,
    source: Booking,
    target: Booking,
) -> None:
    """Merge an unassigned draft booking into an assigned target booking and delete source."""
    apply_additive_booking_fields(
        target,
        title=source.title,
        booking_type=source.booking_type,
        provider=source.provider,
        confirmation_code=source.confirmation_code,
        quoted_cost=source.quoted_cost,
        quoted_currency=source.quoted_currency,
        source_reference=source.source_reference,
        notes=source.notes,
    )

    source_payload = dict(source.raw_email_payload or {})
    if source_payload or source.source_email_message_id:
        if "message_id" not in source_payload and source.source_email_message_id:
            source_payload["message_id"] = source.source_email_message_id
        if "subject" not in source_payload:
            source_payload["subject"] = source.title
        extra_history = [
            entry
            for entry in (source_payload.get("merged_emails") or [])
            if isinstance(entry, dict)
        ]
        target.raw_email_payload = merge_raw_email_payload(
            target.raw_email_payload,
            source_payload,
            matched_by="manual_merge",
            extra_merged_emails=extra_history,
        )

    append_missing_segments(target, list(source.segments))

    known_shas = _collect_known_attachment_shas(db, target)
    for att in list(source.attachments):
        if att.sha256 in known_shas:
            db.delete(att)
            continue
        known_shas.add(att.sha256)
        att.booking_id = target.id
        att.trip_id = target.trip_id

    db.flush()
    db.delete(source)
