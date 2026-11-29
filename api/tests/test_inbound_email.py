"""Containerized PostgreSQL integration tests for Ticket 10 inbound email ingestion & draft review."""

import base64
from collections.abc import Generator
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import io
import json
import os
from pathlib import Path
import uuid

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.db import get_db
from app.dependencies import get_booking_extractor
from app.domain.email_ingestion import (
    classify_booking_type,
    extract_provider,
    extract_quoted_cost,
)
from app.main import create_app
from app.models import Attachment, Booking
from app.services.booking_extractor import (
    BookingExtractionError,
    ExtractedBookingResult,
    ExtractedSegment,
    MuninnBookingExtractorAdapter,
)

API_DIR = Path(__file__).resolve().parents[1]
INTEGRATION_TOKEN = "test-iris-odysseus-secret-token"


def _build_minimal_pdf(text_line: str) -> bytes:
    """Build a valid single-page PDF byte payload containing extractable ASCII text."""
    stream_body = f"BT /F1 12 Tf 72 720 Td ({text_line}) Tj ET".encode("latin-1")
    objects = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        (
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n"
        ),
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        (
            f"5 0 obj\n<< /Length {len(stream_body)} >>\nstream\n".encode("latin-1")
            + stream_body
            + b"\nendstream\nendobj\n"
        ),
    ]
    buf = io.BytesIO()
    buf.write(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objects:
        offsets.append(buf.tell())
        buf.write(obj)
    xref_pos = buf.tell()
    buf.write(f"xref\n0 {len(objects) + 1}\n".encode("latin-1"))
    buf.write(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        buf.write(f"{off:010d} 00000 n \n".encode("latin-1"))
    buf.write(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode(
            "latin-1"
        )
    )
    return buf.getvalue()


@pytest.fixture(scope="module")
def alembic_cfg() -> Config:
    test_db_url = os.environ.get("ODYSSEUS_TEST_DATABASE_URL", "").strip()
    if not test_db_url:
        raise RuntimeError(
            "ODYSSEUS_TEST_DATABASE_URL is required for PostgreSQL inbound email tests."
        )
    cfg = Config(str(API_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(API_DIR / "alembic"))
    cfg.set_main_option("sqlalchemy.url", test_db_url)
    return cfg


@pytest.fixture(scope="module")
def db_session_factory(alembic_cfg: Config) -> sessionmaker[Session]:
    """Upgrade Alembic migrations to head and return a PostgreSQL session factory."""
    command.upgrade(alembic_cfg, "head")
    test_db_url = alembic_cfg.get_main_option("sqlalchemy.url")
    assert test_db_url is not None
    engine = create_engine(test_db_url, pool_pre_ping=True)
    return sessionmaker(autocommit=False, autoflush=False, bind=engine)


def _build_client(
    db_session_factory: sessionmaker[Session],
    integration_token: str = INTEGRATION_TOKEN,
) -> TestClient:
    app = create_app(Settings(environment="development", integration_token=integration_token))

    def override_db() -> Generator[Session, None, None]:
        session = db_session_factory()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = override_db
    return TestClient(app)


@pytest.fixture()
def env(
    db_session_factory: sessionmaker[Session],
) -> Generator[tuple[TestClient, sessionmaker[Session]], None, None]:
    """Yield configured TestClient backed by clean PostgreSQL state."""
    with db_session_factory() as cleanup_session:
        cleanup_session.execute(
            text("TRUNCATE TABLE bookings, attachments, trips RESTART IDENTITY CASCADE")
        )
        cleanup_session.commit()

    yield _build_client(db_session_factory), db_session_factory


def _auth_headers(token: str = INTEGRATION_TOKEN) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _create_trip(
    client: TestClient,
    *,
    title: str = "Pacific Crossing",
    start_date: str = "2027-01-12",
    end_date: str = "2027-01-16",
    status: str = "booked",
) -> dict[str, object]:
    resp = client.post(
        "/trips",
        json={
            "title": title,
            "slug": f"trip-{uuid.uuid4().hex[:8]}",
            "status": status,
            "start_date": start_date,
            "end_date": end_date,
            "home_timezone": "Pacific/Auckland",
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_alembic_0007_downgrade_and_upgrade_cycle(
    alembic_cfg: Config,
    db_session_factory: sessionmaker[Session],
) -> None:
    """Verify 0007_inbound_email_bookings downgrades cleanly to 0006 and re-upgrades to head."""
    command.downgrade(alembic_cfg, "0006_share_tokens")
    engine = db_session_factory.kw["bind"]
    inspector = inspect(engine)
    booking_cols = {col["name"] for col in inspector.get_columns("bookings")}
    assert "raw_email_payload" not in booking_cols
    att_cols = {col["name"]: col for col in inspector.get_columns("attachments")}
    assert att_cols["trip_id"]["nullable"] is False

    command.upgrade(alembic_cfg, "head")
    inspector = inspect(engine)
    booking_cols = {col["name"] for col in inspector.get_columns("bookings")}
    assert "raw_email_payload" in booking_cols
    att_cols = {col["name"]: col for col in inspector.get_columns("attachments")}
    assert att_cols["trip_id"]["nullable"] is True


def test_integration_auth_fail_closed_and_ignores_authentik_headers(
    db_session_factory: sessionmaker[Session],
) -> None:
    """Verify 503 when unconfigured, 401 on missing/wrong Bearer, and Authentik immunity."""
    with db_session_factory() as cleanup_session:
        cleanup_session.execute(
            text("TRUNCATE TABLE bookings, attachments, trips RESTART IDENTITY CASCADE")
        )
        cleanup_session.commit()

    payload = {
        "email_id": "iris-email-auth-1",
        "message_id": "<auth-1@airline.example>",
        "subject": "Flight Confirmation",
    }

    unconfigured_client = _build_client(db_session_factory, integration_token="")
    resp_503 = unconfigured_client.post("/integrations/email", json=payload)
    assert resp_503.status_code == 503

    configured_client = _build_client(db_session_factory, integration_token=INTEGRATION_TOKEN)
    resp_missing = configured_client.post(
        "/integrations/email",
        json=payload,
        headers={
            "X-authentik-username": "spoofed-owner",
            "X-authentik-groups": "admins",
        },
    )
    assert resp_missing.status_code == 401

    resp_wrong = configured_client.post(
        "/integrations/email",
        json=payload,
        headers={"Authorization": "Bearer wrong-token"},
    )
    assert resp_wrong.status_code == 401


def test_inbound_email_idempotency_and_date_matched_auto_link_with_share_redaction(
    env: tuple[TestClient, sessionmaker[Session]],
) -> None:
    """Verify 201->200 idempotency, date auto-link, PDF extraction, and draft share exclusion."""
    client, session_factory = env
    trip = _create_trip(
        client,
        title="Tokyo Winter Escape",
        start_date="2027-02-10",
        end_date="2027-02-15",
    )
    trip_id = str(trip["id"])

    pdf_bytes = _build_minimal_pdf("E-Ticket PNR: KLM774 Total NZD 1490.00 on 2027-02-11")
    ics_bytes = b"BEGIN:VCALENDAR\nVERSION:2.0\nEND:VCALENDAR\n"
    webhook_payload = {
        "email_id": "iris-email-101",
        "message_id": "<msg-101@airline.example>",
        "route_target": "odysseus",
        "from_address": "Pacific Air <bookings@pacificair.example>",
        "to_address": "travel@inbox.example",
        "subject": "Fwd: Pacific Air E-Ticket Confirmation",
        "received_at": "2027-01-15T04:12:00Z",
        "text_body": "Passenger: Alex Tan. Flight AKL to NRT departing 11 Feb 2027.",
        "html_excerpt": "<p>Flight AKL to NRT</p>",
        "raw_excerpt": "Flight AKL to NRT",
        "jev_verdict": "travel_booking",
        "attachments": [
            {
                "filename": "e-ticket.pdf",
                "content_type": "application/pdf",
                "size_bytes": len(pdf_bytes),
                "content_base64": base64.b64encode(pdf_bytes).decode("ascii"),
            },
            {
                "filename": "flight.ics",
                "content_type": "text/calendar",
                "size_bytes": len(ics_bytes),
                "content_base64": base64.b64encode(ics_bytes).decode("ascii"),
            },
        ],
    }

    first = client.post("/integrations/email", json=webhook_payload, headers=_auth_headers())
    assert first.status_code == 201, first.text
    first_data = first.json()
    assert first_data["status"] == "staged"
    assert first_data["duplicate"] is False
    assert first_data["trip_id"] == trip_id
    assert first_data["booking_status"] == "draft"
    assert first_data["consumer_ref"] == f"booking:{first_data['booking_id']}"
    assert first_data["attachments_saved"] == 1
    assert first_data["skipped_attachments"] == []

    second = client.post("/integrations/email", json=webhook_payload, headers=_auth_headers())
    assert second.status_code == 200, second.text
    second_data = second.json()
    assert second_data["status"] == "duplicate"
    assert second_data["duplicate"] is True
    assert second_data["booking_id"] == first_data["booking_id"]

    with session_factory() as db:
        booking_count = len(list(db.scalars(select(Booking))))
        assert booking_count == 1

    workspace = client.get(f"/trips/{trip_id}/workspace").json()
    assert len(workspace["bookings"]) == 1
    booking = workspace["bookings"][0]
    assert booking["status"] == "draft"
    assert booking["booking_type"] == "flight"
    assert booking["title"] == "Pacific Air E-Ticket Confirmation"
    assert booking["provider"] == "Pacific Air"
    assert booking["confirmation_code"] == "KLM774"
    assert booking["quoted_cost"] == "1490.00"
    assert booking["quoted_currency"] == "NZD"
    assert booking["raw_email_payload"]["matched_trip_reason"] == "exact_date_match"
    assert "content_base64" not in str(booking["raw_email_payload"])
    assert len(workspace["attachments"]) == 1
    att_id = workspace["attachments"][0]["id"]
    assert "KLM774" in (workspace["attachments"][0]["extracted_text"] or "")

    token_str = client.post(
        f"/trips/{trip_id}/share-tokens",
        json={"label": "Companion", "include_attachments": True, "include_pnrs": True},
    ).json()["token"]
    shared_before = client.get(f"/share/{token_str}").json()
    assert shared_before["bookings"] == []
    assert shared_before["attachments"] == []
    assert client.get(f"/share/{token_str}/attachments/{att_id}/content").status_code == 404

    confirmed = client.post(f"/trips/{trip_id}/bookings/{booking['id']}/confirm")
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["status"] == "confirmed"

    shared_after = client.get(f"/share/{token_str}").json()
    assert len(shared_after["bookings"]) == 1
    assert shared_after["bookings"][0]["confirmation_code"] == "KLM774"
    assert len(shared_after["attachments"]) == 1
    assert client.get(f"/share/{token_str}/attachments/{att_id}/content").status_code == 200


def test_unmatched_email_oversized_skip_and_unassigned_inbox_assign_and_delete(
    env: tuple[TestClient, sessionmaker[Session]],
) -> None:
    """Verify unmatched staging, >15 MB graceful skip, unassigned streaming, assign, and delete."""
    client, session_factory = env
    trip = _create_trip(
        client,
        title="South Island Roadtrip",
        start_date="2027-04-01",
        end_date="2027-04-06",
    )
    trip_id = str(trip["id"])

    valid_pdf = _build_minimal_pdf("Harbour Lodge Booking Ref: HTL552 Total SGD 420.50")
    oversized_pdf = b"%PDF-1.4\n" + (b"0" * (15 * 1024 * 1024 + 64))

    bad_b64_resp = client.post(
        "/integrations/email",
        json={
            "message_id": "<bad-b64@hotel.example>",
            "subject": "Hotel Voucher",
            "attachments": [
                {
                    "filename": "voucher.pdf",
                    "content_type": "application/pdf",
                    "content_base64": "%%%not-valid-base64%%%",
                }
            ],
        },
        headers=_auth_headers(),
    )
    assert bad_b64_resp.status_code == 422

    ingest_resp = client.post(
        "/integrations/email",
        json={
            "email_id": "iris-email-202",
            "message_id": "<msg-202@hotel.example>",
            "from_address": "Harbour Lodge <reservations@harbourlodge.example>",
            "subject": "Hotel Reservation Confirmation",
            "text_body": "Check-in 2027-09-10 for Alex Tan. Total SGD 420.50.",
            "attachments": [
                {
                    "filename": "brochure-huge.pdf",
                    "content_type": "application/pdf",
                    "content_base64": base64.b64encode(oversized_pdf).decode("ascii"),
                },
                {
                    "filename": "hotel-voucher.pdf",
                    "content_type": "application/pdf",
                    "content_base64": base64.b64encode(valid_pdf).decode("ascii"),
                },
            ],
        },
        headers=_auth_headers(),
    )
    assert ingest_resp.status_code == 201, ingest_resp.text
    staged = ingest_resp.json()
    assert staged["trip_id"] is None
    assert staged["booking_status"] == "draft"
    assert staged["attachments_saved"] == 1
    assert staged["skipped_attachments"] == ["brochure-huge.pdf"]

    inbox = client.get("/bookings/unassigned")
    assert inbox.status_code == 200, inbox.text
    items = inbox.json()
    assert len(items) == 1
    unassigned = items[0]
    assert unassigned["id"] == staged["booking_id"]
    assert unassigned["booking_type"] == "lodging"
    assert unassigned["confirmation_code"] == "HTL552"
    assert "brochure-huge.pdf" in (unassigned["notes"] or "")
    assert len(unassigned["attachments"]) == 1
    att_id = unassigned["attachments"][0]["id"]
    assert unassigned["attachments"][0]["trip_id"] is None
    assert "content_bytes" not in unassigned["attachments"][0]

    content_url = f"/bookings/unassigned/{unassigned['id']}/attachments/{att_id}/content"
    full = client.get(content_url)
    assert full.status_code == 200
    assert full.content == valid_pdf
    assert client.get(content_url, headers={"If-None-Match": full.headers["etag"]}).status_code == 304
    partial = client.get(content_url, headers={"Range": "bytes=0-7"})
    assert partial.status_code == 206
    assert partial.content == valid_pdf[:8]

    assign_resp = client.post(
        f"/bookings/unassigned/{unassigned['id']}/assign",
        json={"trip_id": trip_id, "confirm": True},
    )
    assert assign_resp.status_code == 200, assign_resp.text
    assigned = assign_resp.json()
    assert assigned["trip_id"] == trip_id
    assert assigned["status"] == "confirmed"

    assert client.get("/bookings/unassigned").json() == []
    workspace = client.get(f"/trips/{trip_id}/workspace").json()
    assert len(workspace["bookings"]) == 1
    assert len(workspace["attachments"]) == 1
    assert workspace["attachments"][0]["trip_id"] == trip_id

    ferry_pdf = _build_minimal_pdf("Cook Strait Ferry Boarding Pass FERRY01")
    second_ingest = client.post(
        "/integrations/email",
        json={
            "email_id": "iris-email-203",
            "message_id": "<msg-203@ferry.example>",
            "subject": "Cook Strait Ferry Ticket",
            "text_body": "Ferry sailing 2027-11-20 for Alex Tan.",
            "attachments": [
                {
                    "filename": "ferry-pass.pdf",
                    "content_type": "application/pdf",
                    "content_base64": base64.b64encode(ferry_pdf).decode("ascii"),
                }
            ],
        },
        headers=_auth_headers(),
    )
    assert second_ingest.status_code == 201
    dismiss_id = second_ingest.json()["booking_id"]

    delete_resp = client.delete(f"/bookings/unassigned/{dismiss_id}")
    assert delete_resp.status_code == 204
    assert client.get("/bookings/unassigned").json() == []

    with session_factory() as db:
        orphans = list(db.scalars(select(Attachment).where(Attachment.trip_id.is_(None))))
        assert orphans == []


def test_inbound_date_matching_margin_ambiguity_and_assign_draft_confirm(
    env: tuple[TestClient, sessionmaker[Session]],
) -> None:
    """Verify +/-1d margin match, multi-trip tie stays unassigned, assign-draft & confirm guard."""
    client, _ = env
    trip_a = _create_trip(client, title="Osaka Spring", start_date="2027-06-10", end_date="2027-06-14")
    trip_b = _create_trip(client, title="Kyoto Overlap", start_date="2027-06-12", end_date="2027-06-16")
    trip_c = _create_trip(client, title="Fiji Break", start_date="2027-08-10", end_date="2027-08-14")

    blank_msg = client.post(
        "/integrations/email",
        json={"message_id": "   ", "subject": "Blank ID"},
        headers=_auth_headers(),
    )
    assert blank_msg.status_code == 422

    margin_resp = client.post(
        "/integrations/email",
        json={
            "message_id": "<margin-1@airline.example>",
            "subject": "Fiji Resort Shuttle",
            "text_body": "Pickup scheduled 2027-08-09 ahead of stay.",
        },
        headers=_auth_headers(),
    )
    assert margin_resp.status_code == 201
    assert margin_resp.json()["trip_id"] == str(trip_c["id"])

    tie_pdf = _build_minimal_pdf("JR Rail Pass Confirmation REF9981")
    tie_resp = client.post(
        "/integrations/email",
        json={
            "message_id": "<tie-1@rail.example>",
            "subject": "Shinkansen Voucher",
            "text_body": "Travel date 2027-06-13 between cities.",
            "attachments": [
                {
                    "filename": "rail-pass.pdf",
                    "content_type": "application/pdf",
                    "content_base64": base64.b64encode(tie_pdf).decode("ascii"),
                }
            ],
        },
        headers=_auth_headers(),
    )
    assert tie_resp.status_code == 201
    tie_data = tie_resp.json()
    assert tie_data["trip_id"] is None
    assert tie_data["booking_status"] == "draft"

    assign_draft = client.post(
        f"/bookings/unassigned/{tie_data['booking_id']}/assign",
        json={"trip_id": str(trip_a["id"]), "confirm": False},
    )
    assert assign_draft.status_code == 200
    assert assign_draft.json()["status"] == "draft"
    assert assign_draft.json()["trip_id"] == str(trip_a["id"])

    token_str = client.post(
        f"/trips/{trip_a['id']}/share-tokens",
        json={"include_attachments": True},
    ).json()["token"]
    assert client.get(f"/share/{token_str}").json()["bookings"] == []

    cancelled = client.post(
        f"/trips/{trip_b['id']}/bookings",
        json={"booking_type": "activity", "status": "cancelled", "title": "Cancelled Tour"},
    ).json()
    bad_confirm = client.post(f"/trips/{trip_b['id']}/bookings/{cancelled['id']}/confirm")
    assert bad_confirm.status_code == 422


def test_inbound_email_id_integer_coercion_and_validation(
    env: tuple[TestClient, sessionmaker[Session]],
) -> None:
    """Verify Iris integer email_id values coerce to str while booleans return HTTP 422."""
    client, session_factory = env
    cases: list[tuple[int | str | None, str, str | None]] = [
        (21, "<int-21@airline.example.com>", "21"),
        (0, "<int-0@airline.example.com>", "0"),
        ("iris-str-42", "<str-42@airline.example.com>", "iris-str-42"),
        (None, "<none-id@airline.example.com>", None),
    ]
    for idx, (email_id, message_id, expected_ref) in enumerate(cases, start=1):
        code = f"ABC10{idx}"
        resp = client.post(
            "/integrations/email",
            json={
                "email_id": email_id,
                "message_id": message_id,
                "from_address": "flight@airline.example.com",
                "subject": f"Flight Confirmation {code}",
                "text_body": f"Itinerary confirmation {code}.",
            },
            headers=_auth_headers(),
        )
        assert resp.status_code == 201, resp.text
        booking_id = uuid.UUID(resp.json()["booking_id"])
        with session_factory() as db:
            booking = db.get(Booking, booking_id)
            assert booking is not None
            assert booking.source_reference == expected_ref

    bool_resp = client.post(
        "/integrations/email",
        json={
            "email_id": True,
            "message_id": "<bool-id@airline.example.com>",
            "from_address": "flight@airline.example.com",
            "subject": "Invalid email_id",
        },
        headers=_auth_headers(),
    )
    assert bool_resp.status_code == 422


def test_classify_booking_type_prioritizes_subject_and_body_flight_over_footer_insurance() -> None:
    """Ensure flight itineraries with insurance footers stay flights while insurance emails stay insurance."""
    assert (
        classify_booking_type(
            "Jetstar Flight Itinerary",
            "Passenger Alex Tan. Flight departure at 09:00. Footer: Add travel insurance before takeoff.",
        )
        == "flight"
    )
    assert (
        classify_booking_type(
            "Tax Invoice",
            "Booking Ref ABC123. Flight JQ201 AKL to MEL. Footer: Add travel insurance for peace of mind.",
        )
        == "flight"
    )
    assert (
        classify_booking_type(
            "Travel Insurance Policy",
            "Policy number POL9988 covers flight delays and baggage loss.",
        )
        == "insurance"
    )
    assert (
        classify_booking_type(
            "World Nomads Travel Insurance - Flight Cover",
            "Certificate of insurance for Alex Tan.",
        )
        == "insurance"
    )


def test_inbound_email_flight_with_insurance_footer_persists_flight_booking(
    env: tuple[TestClient, sessionmaker[Session]],
) -> None:
    """Verify POST /integrations/email persists flight type when body footer mentions travel insurance."""
    client, session_factory = env
    cases: list[tuple[str, str, str, str, str]] = [
        (
            "<flight-itinerary-footer@airline.example.com>",
            "flight@airline.example.com",
            "Jetstar Flight Itinerary",
            "Booking Ref ABC123 for Alex Tan. Add travel insurance before departure.",
            "flight",
        ),
        (
            "<flight-tax-invoice-footer@airline.example.com>",
            "flight@airline.example.com",
            "Tax Invoice",
            "Flight summary PNR XYZ789. Need cover? Add travel insurance.",
            "flight",
        ),
        (
            "<insurance-policy-flight-cover@insurer.example.com>",
            "insurance@insurer.example.com",
            "Travel Insurance Policy",
            "Policy POL9988 covers flight delays and medical emergencies.",
            "insurance",
        ),
    ]
    for message_id, from_addr, subject, text_body, expected_type in cases:
        resp = client.post(
            "/integrations/email",
            json={
                "message_id": message_id,
                "from_address": from_addr,
                "subject": subject,
                "text_body": text_body,
            },
            headers=_auth_headers(),
        )
        assert resp.status_code == 201, resp.text
        booking_id = uuid.UUID(resp.json()["booking_id"])
        with session_factory() as db:
            booking = db.get(Booking, booking_id)
            assert booking is not None
            assert booking.booking_type == expected_type


def test_alembic_0009_dedup_indexes_downgrade_and_upgrade_cycle(
    alembic_cfg: Config,
    db_session_factory: sessionmaker[Session],
) -> None:
    """Verify 0009_booking_dedup_indexes downgrades to 0008 and upgrades back cleanly."""
    command.downgrade(alembic_cfg, "0008_itinerary_item_leg_id")
    engine = db_session_factory.kw["bind"]
    inspector = inspect(engine)
    booking_indexes = {idx["name"] for idx in inspector.get_indexes("bookings")}
    att_indexes = {idx["name"] for idx in inspector.get_indexes("attachments")}
    assert "ix_bookings_confirmation_code" not in booking_indexes
    assert "ix_attachments_sha256" not in att_indexes

    command.upgrade(alembic_cfg, "head")
    inspector = inspect(engine)
    booking_indexes = {idx["name"] for idx in inspector.get_indexes("bookings")}
    att_indexes = {idx["name"] for idx in inspector.get_indexes("attachments")}
    assert "ix_bookings_confirmation_code" in booking_indexes
    assert "ix_attachments_sha256" in att_indexes


def test_production_settings_require_muninn_configuration() -> None:
    """Verify production Settings fail loud when Muninn config or secret file is absent."""
    with pytest.raises(ValueError, match="ODYSSEUS_MUNINN_API_BASE"):
        Settings(
            environment="production",
            db_password="db-secret",
            mcp_token="mcp-secret",
            integration_token="int-secret",
            immich_api_key="immich-secret",
            plutus_api_url="http://plutus-api:8000",
            chronos_api_url="http://chronos-api:8000",
            immich_api_url="http://immich-server:2283",
            domain_name="odysseus.example.test",
            muninn_api_base="",
            muninn_api_key="muninn-secret",
        )


def test_deterministic_provider_and_nonzero_cost_and_16k_line_break_retention(
    env: tuple[TestClient, sessionmaker[Session]],
) -> None:
    """Verify forwarded personal From: is ignored, $0.00 balance skipped, and 16k newlines preserved."""
    client, session_factory = env
    assert extract_provider("Alex Tan <alex@gmail.com>", "Fwd: Skyline Air E-Ticket", "Flight SA101") == "Skyline Air"
    assert extract_provider("Alex Tan <alex@gmail.com>", "Fwd: Tour Receipt", "Meet at pier 2.") is None
    assert extract_quoted_cost("Balance due: NZD 0.00\nChange fee: NZD 0.00\nTotal paid: NZD 642.50") == (
        Decimal("642.50"),
        "NZD",
    )

    long_lines = "\n".join(f"Segment line {idx:03d}: AKL -> WLG" for idx in range(500))
    assert len(long_lines) > 12000
    resp = client.post(
        "/integrations/email",
        json={
            "email_id": "iris-email-long-1",
            "message_id": "<long-1@skyline.example>",
            "from_address": "Alex Tan <alex@gmail.com>",
            "subject": "Fwd: Skyline Air Confirmation ABC123",
            "text_body": (
                "Booking Ref: ABC123\n"
                "Balance due: PHP 0.00\n"
                "Total paid: PHP 12500.00\n"
                f"{long_lines}"
            ),
        },
        headers=_auth_headers(),
    )
    assert resp.status_code == 201, resp.text
    booking_id = uuid.UUID(resp.json()["booking_id"])
    with session_factory() as db:
        booking = db.get(Booking, booking_id)
        assert booking is not None
        assert booking.provider == "Skyline Air"
        assert booking.quoted_cost == Decimal("12500.00")
        assert booking.quoted_currency == "PHP"
        payload = booking.raw_email_payload or {}
        body_text = payload.get("body_text") or ""
        assert "\n" in body_text
        assert len(body_text) > 2000
        assert len(body_text) <= 16000

    html_resp = client.post(
        "/integrations/email",
        json={
            "message_id": "<html-breaks@skyline.example>",
            "from_address": "Alex Tan <alex@outlook.com>",
            "subject": "Fwd: Local Shuttle",
            "html_excerpt": "<p>Shuttle Stop A</p><p>Boarding 08:30<br/>Gate 4</p>",
        },
        headers=_auth_headers(),
    )
    assert html_resp.status_code == 201
    with session_factory() as db:
        html_booking = db.get(Booking, uuid.UUID(html_resp.json()["booking_id"]))
        assert html_booking is not None
        assert html_booking.provider is None
        assert (html_booking.raw_email_payload or {}).get("body_text") == (
            "Shuttle Stop A\nBoarding 08:30\nGate 4"
        )


def test_fake_extractor_persists_ordered_segments_and_muninn_errors_fail_loud_502(
    db_session_factory: sessionmaker[Session],
) -> None:
    """Verify BookingExtractorPort persists ordered segments with UTC bounds and 502 on failure."""
    with db_session_factory() as cleanup_session:
        cleanup_session.execute(
            text("TRUNCATE TABLE bookings, attachments, trips RESTART IDENTITY CASCADE")
        )
        cleanup_session.commit()

    class _FakeExtractor:
        def extract(self, _payload: object, _pdf_texts: object) -> ExtractedBookingResult:
            return ExtractedBookingResult(
                provider="Skyline Air",
                quoted_cost=Decimal("980.00"),
                currency="NZD",
                confirmation_code="ABC123",
                booking_type="flight",
                segments=(
                    ExtractedSegment(
                        segment_order=1,
                        carrier="Skyline Air",
                        flight_or_service_number="SA 202",
                        origin_label="Singapore Changi",
                        origin_code="SIN",
                        destination_label="Manila NAIA",
                        destination_code="MNL",
                        departure_local=datetime(2027, 3, 11, 8, 15),
                        departure_tz="Asia/Singapore",
                        arrival_local=datetime(2027, 3, 11, 11, 55),
                        arrival_tz="Asia/Manila",
                        terminal_gate="T2",
                    ),
                    ExtractedSegment(
                        segment_order=0,
                        carrier="Skyline Air",
                        flight_or_service_number="SA 201",
                        origin_label="Auckland Airport",
                        origin_code="AKL",
                        destination_label="Singapore Changi",
                        destination_code="SIN",
                        departure_local=datetime(2027, 3, 10, 23, 0),
                        departure_tz="Pacific/Auckland",
                        arrival_local=datetime(2027, 3, 11, 5, 10),
                        arrival_tz="Asia/Singapore",
                        seat_or_cabin="12A",
                    ),
                ),
            )

    app = create_app(Settings(environment="development", integration_token=INTEGRATION_TOKEN))

    def override_db() -> Generator[Session, None, None]:
        session = db_session_factory()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_booking_extractor] = lambda: _FakeExtractor()
    client = TestClient(app)

    trip = _create_trip(
        client,
        title="Spring Crossing",
        start_date="2027-03-10",
        end_date="2027-03-18",
    )
    resp = client.post(
        "/integrations/email",
        json={
            "email_id": "iris-seg-1",
            "message_id": "<seg-1@skyline.example>",
            "from_address": "Alex Tan <alex@gmail.com>",
            "subject": "Fwd: Itinerary",
            "text_body": "See attached itinerary.",
        },
        headers=_auth_headers(),
    )
    assert resp.status_code == 201, resp.text
    trip_id = str(trip["id"])
    assert resp.json()["trip_id"] == trip_id

    workspace = client.get(f"/trips/{trip_id}/workspace").json()
    assert len(workspace["bookings"]) == 1
    booking = workspace["bookings"][0]
    assert booking["provider"] == "Skyline Air"
    assert booking["quoted_cost"] == "980.00"
    assert [seg["flight_or_service_number"] for seg in booking["segments"]] == ["SA 201", "SA 202"]
    assert booking["segments"][0]["departure_tz"] == "Pacific/Auckland"
    assert booking["segments"][0]["departure_utc"].startswith("2027-03-10T10:00:00")
    assert booking["segments"][1]["arrival_tz"] == "Asia/Manila"

    class _FailingExtractor:
        def extract(self, _payload: object, _pdf_texts: object) -> ExtractedBookingResult:
            raise BookingExtractionError("Muninn returned HTTP 503.")

    app.dependency_overrides[get_booking_extractor] = lambda: _FailingExtractor()
    fail_resp = client.post(
        "/integrations/email",
        json={
            "message_id": "<seg-fail@skyline.example>",
            "subject": "Flight Confirmation XYZ987",
            "text_body": "Ref XYZ987",
        },
        headers=_auth_headers(),
    )
    assert fail_resp.status_code == 502
    assert "Muninn" in fail_resp.json()["detail"]

    with db_session_factory() as db:
        assert len(list(db.scalars(select(Booking)))) == 1


def test_muninn_adapter_validates_http_json_and_iana_timezones() -> None:
    """Verify MuninnBookingExtractorAdapter parses valid JSON and rejects invalid TZ or HTTP errors."""
    valid_payload = {
        "choices": [
            {
                "message": {
                    "content": json.dumps(
                        {
                            "booking_type": "flight",
                            "provider": "Skyline Air",
                            "confirmation_code": "XYZ987",
                            "quoted_cost": 550.0,
                            "currency": "nzd",
                            "segments": [
                                {
                                    "segment_order": 0,
                                    "carrier": "Skyline Air",
                                    "flight_or_service_number": "SA 404",
                                    "origin_label": "Auckland",
                                    "origin_code": "AKL",
                                    "destination_label": "Tokyo Narita",
                                    "destination_code": "NRT",
                                    "departure_local": "2027-04-01T09:00:00",
                                    "departure_tz": "Pacific/Auckland",
                                    "arrival_local": "2027-04-01T16:30:00",
                                    "arrival_tz": "Asia/Tokyo",
                                }
                            ],
                        }
                    )
                }
            }
        ]
    }
    ok_transport = httpx.MockTransport(lambda _req: httpx.Response(200, json=valid_payload))
    adapter = MuninnBookingExtractorAdapter(
        api_base="http://muninn.test/v1",
        api_key="synthetic-key",
        client=httpx.Client(base_url="http://muninn.test/v1", transport=ok_transport),
    )
    from app.schemas.integrations import InboundEmailWebhookPayload

    webhook = InboundEmailWebhookPayload(
        message_id="<muninn-1@example.test>",
        subject="Skyline Air XYZ987",
        text_body="Flight SA 404",
    )
    parsed = adapter.extract(webhook, [])
    assert parsed.provider == "Skyline Air"
    assert parsed.currency == "NZD"
    assert len(parsed.segments) == 1
    assert parsed.segments[0].departure_tz == "Pacific/Auckland"

    bad_tz_payload = {
        "choices": [
            {
                "message": {
                    "content": json.dumps(
                        {
                            "segments": [
                                {
                                    "origin_label": "AKL",
                                    "destination_label": "NRT",
                                    "departure_local": "2027-04-01T09:00:00",
                                    "departure_tz": "Mars/Phobos",
                                    "arrival_local": "2027-04-01T16:30:00",
                                    "arrival_tz": "Asia/Tokyo",
                                }
                            ]
                        }
                    )
                }
            }
        ]
    }
    bad_tz_adapter = MuninnBookingExtractorAdapter(
        api_base="http://muninn.test/v1",
        api_key="synthetic-key",
        client=httpx.Client(
            base_url="http://muninn.test/v1",
            transport=httpx.MockTransport(lambda _req: httpx.Response(200, json=bad_tz_payload)),
        ),
    )
    with pytest.raises(BookingExtractionError, match="Invalid IANA timezone"):
        bad_tz_adapter.extract(webhook, [])

    err_adapter = MuninnBookingExtractorAdapter(
        api_base="http://muninn.test/v1",
        api_key="synthetic-key",
        client=httpx.Client(
            base_url="http://muninn.test/v1",
            transport=httpx.MockTransport(lambda _req: httpx.Response(502, text="Bad Gateway")),
        ),
    )
    with pytest.raises(BookingExtractionError, match="HTTP 502"):
        err_adapter.extract(webhook, [])


def test_auto_merge_by_pnr_and_attachment_sha256_preserves_target_and_dedups(
    db_session_factory: sessionmaker[Session],
) -> None:
    """Verify auto-merge by PNR and sha256 preserves target fields, dedups PDFs, and merges segments."""
    with db_session_factory() as cleanup_session:
        cleanup_session.execute(
            text("TRUNCATE TABLE bookings, attachments, trips RESTART IDENTITY CASCADE")
        )
        cleanup_session.commit()

    class _SegmentByMessageExtractor:
        def extract(self, payload: object, _pdf_texts: object) -> ExtractedBookingResult:
            msg_id = getattr(payload, "message_id", "")
            if msg_id == "<merge-pnr-2@skyline.example>":
                return ExtractedBookingResult(
                    provider="Wrong Override Provider",
                    quoted_cost=Decimal("9999.00"),
                    currency="USD",
                    confirmation_code="ABC-123",
                    booking_type="insurance",
                    segments=(
                        ExtractedSegment(
                            segment_order=0,
                            carrier="Skyline Air",
                            flight_or_service_number="SA 101",
                            origin_label="Auckland",
                            origin_code="AKL",
                            destination_label="Sydney",
                            destination_code="SYD",
                            departure_local=datetime(2027, 5, 1, 9, 0),
                            departure_tz="Pacific/Auckland",
                            arrival_local=datetime(2027, 5, 1, 10, 45),
                            arrival_tz="Australia/Sydney",
                        ),
                        ExtractedSegment(
                            segment_order=1,
                            carrier="Skyline Air",
                            flight_or_service_number="SA 102",
                            origin_label="Sydney",
                            origin_code="SYD",
                            destination_label="Auckland",
                            destination_code="AKL",
                            departure_local=datetime(2027, 5, 5, 12, 0),
                            departure_tz="Australia/Sydney",
                            arrival_local=datetime(2027, 5, 5, 17, 15),
                            arrival_tz="Pacific/Auckland",
                        ),
                    ),
                )
            return ExtractedBookingResult()

    app = create_app(Settings(environment="development", integration_token=INTEGRATION_TOKEN))

    def override_db() -> Generator[Session, None, None]:
        session = db_session_factory()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_booking_extractor] = lambda: _SegmentByMessageExtractor()
    client = TestClient(app)

    trip = _create_trip(
        client,
        title="Tasman Trip",
        start_date="2027-05-01",
        end_date="2027-05-06",
    )
    trip_id = str(trip["id"])
    created_booking = client.post(
        f"/trips/{trip_id}/bookings",
        json={
            "booking_type": "flight",
            "status": "confirmed",
            "title": "Confirmed Skyline Flight",
            "provider": "Skyline Air",
            "confirmation_code": "ABC123",
            "quoted_cost": "750.00",
            "quoted_currency": "NZD",
            "source_reference": "iris:email:10",
            "segments": [
                {
                    "segment_order": 0,
                    "carrier": "Skyline Air",
                    "flight_or_service_number": "SA 101",
                    "origin_label": "Auckland",
                    "origin_code": "AKL",
                    "destination_label": "Sydney",
                    "destination_code": "SYD",
                    "departure_local": "2027-05-01T09:00:00",
                    "departure_tz": "Pacific/Auckland",
                    "arrival_local": "2027-05-01T10:45:00",
                    "arrival_tz": "Australia/Sydney",
                }
            ],
        },
    ).json()
    target_id = created_booking["id"]

    shared_pdf = _build_minimal_pdf("Skyline Air Itinerary Ref ABC123")
    extra_pdf = _build_minimal_pdf("Skyline Air Tax Invoice Ref ABC123")
    shared_sha = hashlib.sha256(shared_pdf).hexdigest()
    upload_resp = client.post(
        f"/trips/{trip_id}/attachments",
        data={"booking_id": target_id},
        files={"file": ("itinerary.pdf", shared_pdf, "application/pdf")},
    )
    assert upload_resp.status_code == 201

    pnr_merge_resp = client.post(
        "/integrations/email",
        json={
            "email_id": "21",
            "message_id": "<merge-pnr-2@skyline.example>",
            "from_address": "Alex Tan <alex@gmail.com>",
            "subject": "Fwd: Skyline Air Itinerary",
            "text_body": "Confirmation ABC-123\nTotal NZD 9999.00",
            "attachments": [
                {
                    "filename": "itinerary-dup.pdf",
                    "content_type": "application/pdf",
                    "content_base64": base64.b64encode(shared_pdf).decode("ascii"),
                },
                {
                    "filename": "tax-invoice.pdf",
                    "content_type": "application/pdf",
                    "content_base64": base64.b64encode(extra_pdf).decode("ascii"),
                },
            ],
        },
        headers=_auth_headers(),
    )
    assert pnr_merge_resp.status_code == 200, pnr_merge_resp.text
    pnr_data = pnr_merge_resp.json()
    assert pnr_data["status"] == "merged"
    assert pnr_data["merged"] is True
    assert pnr_data["duplicate"] is False
    assert pnr_data["booking_id"] == target_id
    assert pnr_data["attachments_saved"] == 1

    # Replay of merged email is idempotent
    replay_resp = client.post(
        "/integrations/email",
        json={
            "email_id": "21",
            "message_id": "<merge-pnr-2@skyline.example>",
            "subject": "Fwd: Skyline Air Itinerary",
        },
        headers=_auth_headers(),
    )
    assert replay_resp.status_code == 200
    assert replay_resp.json()["duplicate"] is True
    assert replay_resp.json()["merged"] is False

    # Second merge by attachment sha256 only (no PNR, no dates)
    sha_merge_resp = client.post(
        "/integrations/email",
        json={
            "email_id": "22",
            "message_id": "<merge-sha-3@skyline.example>",
            "from_address": "Alex Tan <alex@gmail.com>",
            "subject": "Fwd: Attached Receipt",
            "text_body": "See attached file.",
            "attachments": [
                {
                    "filename": "itinerary-copy.pdf",
                    "content_type": "application/pdf",
                    "content_base64": base64.b64encode(shared_pdf).decode("ascii"),
                }
            ],
        },
        headers=_auth_headers(),
    )
    assert sha_merge_resp.status_code == 200, sha_merge_resp.text
    assert sha_merge_resp.json()["merged"] is True
    assert sha_merge_resp.json()["booking_id"] == target_id
    assert sha_merge_resp.json()["trip_id"] == trip_id
    assert sha_merge_resp.json()["attachments_saved"] == 0

    workspace = client.get(f"/trips/{trip_id}/workspace").json()
    assert len(workspace["bookings"]) == 1
    merged_booking = workspace["bookings"][0]
    assert merged_booking["title"] == "Confirmed Skyline Flight"
    assert merged_booking["booking_type"] == "flight"
    assert merged_booking["provider"] == "Skyline Air"
    assert merged_booking["quoted_cost"] == "750.00"
    assert merged_booking["status"] == "confirmed"
    assert merged_booking["source_reference"] == "iris:email:10;21;22"
    assert [seg["flight_or_service_number"] for seg in merged_booking["segments"]] == ["SA 101", "SA 102"]
    assert len(merged_booking["raw_email_payload"]["merged_emails"]) == 2
    assert len(workspace["attachments"]) == 2
    assert sum(1 for att in workspace["attachments"] if att["sha256"] == shared_sha) == 1


def test_manual_inbound_booking_merge_and_error_guards(
    env: tuple[TestClient, sessionmaker[Session]],
) -> None:
    """Verify POST /inbound-bookings/{id}/merge merges drafts, dedups attachments, and validates targets."""
    client, session_factory = env
    trip = _create_trip(
        client,
        title="Japan Autumn",
        start_date="2027-10-10",
        end_date="2027-10-18",
    )
    trip_id = str(trip["id"])

    target = client.post(
        f"/trips/{trip_id}/bookings",
        json={
            "booking_type": "lodging",
            "status": "confirmed",
            "title": "Harbour View Ryokan",
            "provider": "Harbour View",
            "confirmation_code": "HV900",
            "quoted_cost": "0.00",
            "quoted_currency": "JPY",
        },
    ).json()
    target_id = target["id"]

    dup_pdf = _build_minimal_pdf("Harbour View Ryokan Receipt")
    new_pdf = _build_minimal_pdf("Ryokan Check-in Map")

    unassigned_a = client.post(
        "/integrations/email",
        json={
            "email_id": "31",
            "message_id": "<unassigned-merge-a@hotel.example>",
            "from_address": "Alex Tan <alex@gmail.com>",
            "subject": "Fwd: Ryokan Voucher",
            "text_body": "Check-in instructions.\nTotal JPY 45000.00",
            "attachments": [
                {
                    "filename": "ryokan-dup.pdf",
                    "content_type": "application/pdf",
                    "content_base64": base64.b64encode(dup_pdf).decode("ascii"),
                },
                {
                    "filename": "ryokan-map.pdf",
                    "content_type": "application/pdf",
                    "content_base64": base64.b64encode(new_pdf).decode("ascii"),
                },
            ],
        },
        headers=_auth_headers(),
    )
    assert unassigned_a.status_code == 201
    draft_a_id = unassigned_a.json()["booking_id"]

    client.post(
        f"/trips/{trip_id}/attachments",
        data={"booking_id": target_id},
        files={"file": ("ryokan-confirm.pdf", dup_pdf, "application/pdf")},
    )

    unassigned_b = client.post(
        "/integrations/email",
        json={
            "email_id": "32",
            "message_id": "<unassigned-merge-b@hotel.example>",
            "subject": "Another Unrelated Draft",
            "text_body": "No matching dates.",
        },
        headers=_auth_headers(),
    )
    assert unassigned_b.status_code == 201
    draft_b_id = unassigned_b.json()["booking_id"]

    missing_resp = client.post(
        f"/inbound-bookings/{draft_a_id}/merge",
        json={"target_booking_id": str(uuid.uuid4())},
    )
    assert missing_resp.status_code == 404

    unassigned_target_resp = client.post(
        f"/inbound-bookings/{draft_a_id}/merge",
        json={"target_booking_id": draft_b_id},
    )
    assert unassigned_target_resp.status_code == 422

    merge_resp = client.post(
        f"/inbound-bookings/{draft_a_id}/merge",
        json={"target_booking_id": target_id},
    )
    assert merge_resp.status_code == 200, merge_resp.text
    merged = merge_resp.json()
    assert merged["id"] == target_id
    assert merged["title"] == "Harbour View Ryokan"
    assert merged["quoted_cost"] == "45000.00"
    assert merged["source_reference"] == "31"
    assert len(merged["raw_email_payload"]["merged_emails"]) == 1

    inbox_after = client.get("/bookings/unassigned").json()
    assert [item["id"] for item in inbox_after] == [draft_b_id]

    workspace = client.get(f"/trips/{trip_id}/workspace").json()
    assert len(workspace["attachments"]) == 2
    with session_factory() as db:
        assert db.get(Booking, uuid.UUID(draft_a_id)) is None
        assert len(list(db.scalars(select(Attachment).where(Attachment.trip_id == uuid.UUID(trip_id))))) == 2


def _make_jq_segment(segment_order: int, flight_number: str) -> ExtractedSegment:
    return ExtractedSegment(
        segment_order=segment_order,
        carrier="Jetstar",
        flight_or_service_number=flight_number,
        origin_label="Singapore",
        origin_code="SIN",
        destination_label="Auckland",
        destination_code="AKL",
        departure_local=datetime(2027, 6, 10, 21, 5),
        departure_tz="Asia/Singapore",
        arrival_local=datetime(2027, 6, 11, 10, 45),
        arrival_tz="Pacific/Auckland",
    )


class _CompactFlightExtractor:
    def extract(self, _payload: object, _pdf_texts: object) -> ExtractedBookingResult:
        return ExtractedBookingResult(
            provider="Jetstar",
            confirmation_code="LPT1XG",
            booking_type="flight",
            segments=(_make_jq_segment(0, "JQ100"), _make_jq_segment(1, "JQ-100")),
        )


def test_auto_merge_deduplicates_segment_numbers_ignoring_spaces_and_hyphens(
    env: tuple[TestClient, sessionmaker[Session]],
) -> None:
    """Verify auto-merge deduplicates segments whose service numbers differ only by spaces or hyphens."""
    client, _ = env
    client.app.dependency_overrides[get_booking_extractor] = lambda: _CompactFlightExtractor()
    trip_id = str(_create_trip(client, title="Return Leg", start_date="2027-06-09", end_date="2027-06-12")["id"])
    created = client.post(
        f"/trips/{trip_id}/bookings",
        json={
            "booking_type": "flight",
            "status": "confirmed",
            "title": "Jetstar SIN-AKL",
            "provider": "Jetstar",
            "confirmation_code": "LPT1XG",
            "segments": [{
                "segment_order": 0, "carrier": "Jetstar", "flight_or_service_number": "JQ 100",
                "origin_label": "Singapore", "origin_code": "SIN",
                "destination_label": "Auckland", "destination_code": "AKL",
                "departure_local": "2027-06-10T21:05:00", "departure_tz": "Asia/Singapore",
                "arrival_local": "2027-06-11T10:45:00", "arrival_tz": "Pacific/Auckland",
            }],
        },
    ).json()

    merge_resp = client.post(
        "/integrations/email",
        json={
            "email_id": "41",
            "message_id": "<jq100-dedup@jetstar.example>",
            "subject": "Jetstar Itinerary LPT1XG",
            "text_body": "Flight JQ100 SIN to AKL",
        },
        headers=_auth_headers(),
    )
    assert merge_resp.status_code == 200, merge_resp.text
    assert merge_resp.json()["merged"] is True
    assert merge_resp.json()["booking_id"] == created["id"]

    workspace = client.get(f"/trips/{trip_id}/workspace").json()
    assert len(workspace["bookings"]) == 1
    assert [seg["flight_or_service_number"] for seg in workspace["bookings"][0]["segments"]] == ["JQ 100"]
