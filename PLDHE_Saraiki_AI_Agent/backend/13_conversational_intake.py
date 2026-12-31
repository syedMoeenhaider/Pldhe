"""PLDHE durable conversational intake, local synthetic DEMO mode.

Requires migration 06_conversational_intake_setup.sql. This is a deterministic
state machine for a later voice agent, not a speech or language model. It creates
anonymous test sessions and records structured facts, review and simulated
confirmation. It never creates a real case, claims true consent, or dispatches.
"""
from datetime import date, datetime
import hashlib
from importlib import import_module
import json
import logging
from typing import Annotated, Literal
from uuid import UUID

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

automation = import_module("backend.09_automation_jobs")
connect_db = automation.connect_db
require_automation_key = automation.require_automation_key
logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/internal/conversations/demo",
    tags=["Demo Conversational Intake"],
    dependencies=[Depends(require_automation_key)],
)

Service = Literal["sick_animal", "vaccination", "complaint"]
Species = Literal["cattle", "buffalo", "sheep", "goat", "camel", "other", "unknown"]
State = Literal["select_service", "collect_details", "review_report", "confirmed",
                "case_created", "cancelled"]
Language = Literal["skr", "ur"]
Channel = Literal["android", "phone", "web"]
Description = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=4000)]
VaccineName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Version = Annotated[int, Field(strict=True, ge=0, le=9223372036854775807)]
SERVICES = ["sick_animal", "vaccination", "complaint"]


class RequestModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class StartRequest(RequestModel):
    request_id: UUID
    channel: Channel = "android"
    language_code: Language = "skr"


class ActionRequest(RequestModel):
    request_id: UUID
    expected_version: Version


class SelectServiceRequest(ActionRequest):
    service_type: Service


class DetailsRequest(ActionRequest):
    # PUT replaces the previous draft. Null means unknown/not provided.
    description: Description
    animal_species: Species | None = None
    vaccine_name: VaccineName | None = None
    last_vaccination_date: date | None = None

    @field_validator("last_vaccination_date")
    @classmethod
    def no_future_date(cls, value: date | None) -> date | None:
        if value is not None and value > date.today():
            raise ValueError("Last vaccination date cannot be in the future")
        return value


class ConfirmRequest(ActionRequest):
    report_revision: Version
    confirm: Literal[True]

    @field_validator("confirm", mode="before")
    @classmethod
    def explicit_boolean(cls, value):
        if value is not True:
            raise ValueError("confirm must be the JSON boolean true")
        return value


class IntakeRecord(BaseModel):
    intake_id: UUID
    session_id: UUID
    caller_id: UUID
    channel: Channel
    language_code: Language
    is_test: Literal[True] = True
    state: State
    service_type: Service | None
    available_services: list[Service]
    animal_species: Species | None
    draft_description: str | None
    vaccine_name: str | None
    last_vaccination_date: date | None
    missing_fields: list[str]
    next_action: str
    version: int
    report_revision: int
    confirmed_revision: int | None
    confirmed_at: datetime | None
    case_id: UUID | None
    session_ended_at: datetime | None
    created_at: datetime
    updated_at: datetime
    replayed: bool = False
    confirmation_is_real_consent: Literal[False] = False
    dispatch_allowed: Literal[False] = False


class IntakeEvent(BaseModel):
    event_id: UUID
    version: int
    event_type: str
    old_state: State | None
    new_state: State
    actor_role: str
    created_at: datetime


def db_error(exc: Exception) -> HTTPException:
    logger.warning("Demo conversational intake failed: %s (SQLSTATE=%s)",
                   type(exc).__name__, getattr(exc, "sqlstate", None))
    return HTTPException(503, "Conversational intake temporarily unavailable")


def fingerprint(action: str, payload: BaseModel, intake_id: UUID | None = None) -> str:
    raw = json.dumps(
        {"action": action, "intake_id": str(intake_id) if intake_id else None,
         "payload": payload.model_dump(mode="json")},
        sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def existing_action(cur, request_id: UUID, expected_hash: str, event_type: str,
                    intake_id: UUID | None = None):
    # Same logical request ID is serialized even for concurrent starts.
    # Unique request_id on the event table is the persistent safeguard.
    cur.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s::text, 0::bigint))",
        ("pldhe:conversation:" + str(request_id),),
    )
    cur.execute(
        """SELECT intake_id, event_type, request_fingerprint
           FROM public.conversation_intake_events WHERE request_id = %s""",
        (request_id,),
    )
    row = cur.fetchone()
    if row is None:
        return None
    if (row["request_fingerprint"] != expected_hash or row["event_type"] != event_type
            or (intake_id is not None and row["intake_id"] != intake_id)):
        raise HTTPException(409, "Request ID already used for a different action")
    return row["intake_id"]


def read_intake(cur, intake_id: UUID, *, lock: bool = False):
    sql = """
        SELECT i.intake_id, i.session_id, i.language_code, i.state, i.service_type,
               i.animal_species, i.draft_description, i.version, i.report_revision,
               i.confirmed_revision, i.confirmed_at, i.case_id, i.created_at, i.updated_at,
               s.caller_id, s.channel, s.ended_at AS session_ended_at,
               v.vaccine_name, v.last_vaccination_date
        FROM public.conversation_intakes AS i
        JOIN public.call_sessions AS s ON s.session_id = i.session_id
        LEFT JOIN public.conversation_vaccination_details AS v ON v.intake_id = i.intake_id
        WHERE i.intake_id = %s AND i.is_test AND s.is_test
    """
    if lock:
        # Do not lock the nullable side of the outer join. The parent intake
        # serializes all subtype updates, and the session lock guards closure.
        sql += " FOR UPDATE OF i, s"
    cur.execute(sql, (intake_id,))
    row = cur.fetchone()
    if row is None:
        raise HTTPException(404, "Demo intake not found")
    return row


def snapshot(row, *, replayed: bool = False) -> IntakeRecord:
    missing = []
    service = row["service_type"]
    if service is not None:
        if row["draft_description"] is None:
            missing.append("description")
        if service in ("sick_animal", "vaccination") and row["animal_species"] in (None, "unknown"):
            missing.append("animal_species")
        if service == "vaccination":
            if row["vaccine_name"] is None:
                missing.append("vaccine_name")
            if row["last_vaccination_date"] is None:
                missing.append("last_vaccination_date")

    stage = row["state"]
    if stage == "collect_details":
        # Unknown facts can be explicitly recorded. Do not require invented
        # vaccination details to proceed to review.
        ready = row["draft_description"] is not None and (
            service == "complaint" or row["animal_species"] is not None
        )
        next_action = "prepare_report" if ready else "collect_details"
    else:
        next_action = {
            "select_service": "select_service",
            "review_report": "confirm_or_correct_report",
            "confirmed": "demo_report_confirmed",
            "case_created": "track_case",
            "cancelled": "end",
        }[stage]

    if row["session_ended_at"] is not None and stage not in ("case_created", "cancelled"):
        next_action = "session_ended"

    return IntakeRecord(
        **row,
        available_services=SERVICES if stage == "select_service" and row["session_ended_at"] is None else [],
        missing_fields=missing,
        next_action=next_action,
        replayed=replayed,
    )


def append_event(cur, *, intake_id: UUID, request_id: UUID, request_hash: str,
                 version: int, event_type: str, old_state: str | None, new_state: str):
    cur.execute(
        """
        INSERT INTO public.conversation_intake_events
          (intake_id, request_id, request_fingerprint, version,
           event_type, old_state, new_state, actor_role)
        VALUES (%s, %s, %s, %s, %s, %s, %s, 'demo_operator')
        """,
        (intake_id, request_id, request_hash, version, event_type, old_state, new_state),
    )


@router.post("/start", response_model=IntakeRecord, status_code=status.HTTP_201_CREATED,
             responses={200: {"description": "Existing demo intake returned on retry"}})
def start(payload: StartRequest, response: Response):
    """Start an anonymous test conversation; retry with the same request_id."""
    request_hash = fingerprint("started", payload)
    try:
        with connect_db() as conn:
            with conn.cursor() as cur:
                replay = existing_action(cur, payload.request_id, request_hash, "started")
                if replay is not None:
                    result = snapshot(read_intake(cur, replay), replayed=True)
                    response.status_code = status.HTTP_200_OK
                else:
                    cur.execute(
                        """INSERT INTO public.call_sessions (channel, is_test)
                           VALUES (%s, TRUE) RETURNING session_id""",
                        (payload.channel,),
                    )
                    session_id = cur.fetchone()["session_id"]
                    cur.execute(
                        """INSERT INTO public.conversation_intakes (session_id, language_code, is_test)
                           VALUES (%s, %s, TRUE) RETURNING intake_id""",
                        (session_id, payload.language_code),
                    )
                    intake_id = cur.fetchone()["intake_id"]
                    append_event(cur, intake_id=intake_id, request_id=payload.request_id,
                                 request_hash=request_hash, version=0, event_type="started",
                                 old_state=None, new_state="select_service")
                    result = snapshot(read_intake(cur, intake_id))
        return result
    except (psycopg.Error, RuntimeError, ValueError) as exc:
        raise db_error(exc) from None


@router.get("/{intake_id}", response_model=IntakeRecord)
def get_intake(intake_id: UUID):
    """Return current structured conversation state (no raw transcript)."""
    try:
        with connect_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                return snapshot(read_intake(cur, intake_id))
    except (psycopg.Error, RuntimeError, ValueError) as exc:
        raise db_error(exc) from None


def perform_action(intake_id: UUID, payload: ActionRequest, event_type: str) -> IntakeRecord:
    request_hash = fingerprint(event_type, payload, intake_id)
    try:
        with connect_db() as conn:
            with conn.cursor() as cur:
                replay = existing_action(cur, payload.request_id, request_hash, event_type, intake_id)
                if replay is not None:
                    return snapshot(read_intake(cur, replay), replayed=True)

                row = read_intake(cur, intake_id, lock=True)
                old_state = row["state"]
                if row["version"] != payload.expected_version:
                    raise HTTPException(409, "Intake version changed; retrieve current state before retry")
                if row["session_ended_at"] is not None:
                    raise HTTPException(409, "Demo session has already ended")

                # A fixed SQL statement per action; no request data becomes SQL.
                # Intake and event history are committed together.
                if event_type == "service_selected":
                    assert isinstance(payload, SelectServiceRequest)
                    if old_state != "select_service":
                        raise HTTPException(409, "Service has already been selected")
                    cur.execute(
                        """UPDATE public.conversation_intakes
                           SET service_type = %s, state = 'collect_details', version = version + 1,
                               updated_at = GREATEST(updated_at, now())
                           WHERE intake_id = %s""",
                        (payload.service_type, intake_id),
                    )
                    if payload.service_type == "vaccination":
                        cur.execute(
                            "INSERT INTO public.conversation_vaccination_details (intake_id) VALUES (%s)",
                            (intake_id,),
                        )
                elif event_type == "details_updated":
                    assert isinstance(payload, DetailsRequest)
                    if old_state not in ("collect_details", "review_report"):
                        raise HTTPException(409, "Intake is not open for details")
                    if row["service_type"] != "vaccination" and (
                        payload.vaccine_name is not None or payload.last_vaccination_date is not None
                    ):
                        raise HTTPException(422, "Vaccination-only fields do not apply to the selected service")
                    cur.execute(
                        """UPDATE public.conversation_intakes
                           SET draft_description = %s, animal_species = %s,
                               state = 'collect_details', version = version + 1,
                               report_revision = report_revision + 1,
                               updated_at = GREATEST(updated_at, now())
                           WHERE intake_id = %s""",
                        (payload.description, payload.animal_species, intake_id),
                    )
                    if row["service_type"] == "vaccination":
                        cur.execute(
                            """UPDATE public.conversation_vaccination_details
                               SET vaccine_name = %s, last_vaccination_date = %s
                               WHERE intake_id = %s""",
                            (payload.vaccine_name, payload.last_vaccination_date, intake_id),
                        )
                        if cur.rowcount != 1:
                            raise HTTPException(409, "Vaccination draft record is missing")
                elif event_type == "report_prepared":
                    if old_state != "collect_details" or row["draft_description"] is None:
                        raise HTTPException(409, "Collect report details before review")
                    if row["service_type"] in ("sick_animal", "vaccination") and row["animal_species"] is None:
                        raise HTTPException(409, "Collect animal species or record it explicitly as unknown")
                    cur.execute(
                        """UPDATE public.conversation_intakes
                           SET state = 'review_report', version = version + 1,
                               updated_at = GREATEST(updated_at, now())
                           WHERE intake_id = %s""",
                        (intake_id,),
                    )
                elif event_type == "report_confirmed":
                    assert isinstance(payload, ConfirmRequest)
                    if old_state != "review_report" or payload.report_revision != row["report_revision"]:
                        raise HTTPException(409, "Only the current reviewed report revision can be confirmed")
                    cur.execute(
                        """UPDATE public.conversation_intakes
                           SET state = 'confirmed', version = version + 1,
                               confirmed_revision = report_revision,
                               confirmed_at = GREATEST(updated_at, now()),
                               updated_at = GREATEST(updated_at, now())
                           WHERE intake_id = %s""",
                        (intake_id,),
                    )
                elif event_type == "cancelled":
                    if old_state not in ("select_service", "collect_details", "review_report"):
                        raise HTTPException(409, "Only unconfirmed intakes can be cancelled by this endpoint")
                    cur.execute(
                        """UPDATE public.conversation_intakes
                           SET state = 'cancelled', version = version + 1,
                               updated_at = GREATEST(updated_at, now())
                           WHERE intake_id = %s""",
                        (intake_id,),
                    )
                    cur.execute(
                        """UPDATE public.call_sessions
                           SET ended_at = GREATEST(started_at, clock_timestamp())
                           WHERE session_id = %s AND ended_at IS NULL""",
                        (row["session_id"],),
                    )
                else:
                    raise RuntimeError("Unsupported internal action")

                updated = read_intake(cur, intake_id)
                append_event(cur, intake_id=intake_id, request_id=payload.request_id,
                             request_hash=request_hash, version=updated["version"],
                             event_type=event_type, old_state=old_state, new_state=updated["state"])
                return snapshot(updated)
    except (psycopg.Error, RuntimeError, ValueError) as exc:
        raise db_error(exc) from None


@router.post("/{intake_id}/service", response_model=IntakeRecord)
def select_service(intake_id: UUID, payload: SelectServiceRequest):
    """Select exactly one of the three supported service paths."""
    return perform_action(intake_id, payload, "service_selected")


@router.put("/{intake_id}/details", response_model=IntakeRecord)
def save_details(intake_id: UUID, payload: DetailsRequest):
    """Replace structured demo details; corrections invalidate previous review."""
    return perform_action(intake_id, payload, "details_updated")


@router.post("/{intake_id}/prepare-report", response_model=IntakeRecord)
def prepare_report(intake_id: UUID, payload: ActionRequest):
    """Make the current draft ready for human review, without external submission."""
    return perform_action(intake_id, payload, "report_prepared")


@router.post("/{intake_id}/confirm-report", response_model=IntakeRecord)
def confirm_report(intake_id: UUID, payload: ConfirmRequest):
    """Simulate explicit confirmation of a reviewed revision; not real consent."""
    return perform_action(intake_id, payload, "report_confirmed")


@router.post("/{intake_id}/cancel", response_model=IntakeRecord)
def cancel_intake(intake_id: UUID, payload: ActionRequest):
    """Cancel an unconfirmed test intake and end its demo session."""
    return perform_action(intake_id, payload, "cancelled")


@router.get("/{intake_id}/events", response_model=list[IntakeEvent])
def list_events(intake_id: UUID):
    """List audit events in causal version order, without request fingerprints."""
    try:
        with connect_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                read_intake(cur, intake_id)
                cur.execute(
                    """SELECT event_id, version, event_type, old_state, new_state, actor_role, created_at
                       FROM public.conversation_intake_events
                       WHERE intake_id = %s ORDER BY version""",
                    (intake_id,),
                )
                return [IntakeEvent(**row) for row in cur.fetchall()]
    except (psycopg.Error, RuntimeError, ValueError) as exc:
        raise db_error(exc) from None
