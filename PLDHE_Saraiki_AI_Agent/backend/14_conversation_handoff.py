"""Atomically hand a confirmed synthetic conversation to the internal case queue.

Requires migrations 06 and 07. Existing case tracking and route_case automation
are reused. The demo farmer is explicitly tagged; no actual identity verification,
consent, government submission, doctor notification, or external dispatch occurs.
"""
from datetime import datetime
from importlib import import_module
from typing import Literal
from uuid import UUID, NAMESPACE_URL, uuid5

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel

intake = import_module("backend.13_conversational_intake")
automation = import_module("backend.09_automation_jobs")
connect_db = automation.connect_db
require_automation_key = automation.require_automation_key

router = APIRouter(
    prefix="/internal/conversations/demo",
    tags=["Demo Conversation Case Handoff"],
    dependencies=[Depends(require_automation_key)],
)


class CreateCaseRequest(intake.ActionRequest):
    report_revision: intake.Version
    farmer_id: UUID


class CaseRecord(BaseModel):
    case_id: UUID
    tracking_id: str
    farmer_id: UUID
    session_id: UUID
    service_type: intake.Service
    status: str
    is_test: Literal[True]
    created_at: datetime


class RoutingJob(BaseModel):
    job_id: UUID
    workflow_type: Literal["route_case"]
    status: Literal["queued", "running", "retrying", "succeeded", "failed"]
    attempts: int


class HandoffResult(BaseModel):
    intake: intake.IntakeRecord
    case: CaseRecord
    routing_job: RoutingJob
    replayed: bool = False
    confirmation_is_real_consent: Literal[False] = False
    dispatch_allowed: Literal[False] = False


def read_handoff(cur, row, *, replayed: bool = False) -> HandoffResult:
    if row["state"] != "case_created" or row["case_id"] is None:
        raise HTTPException(409, "Demo intake has not been handed off")
    cur.execute(
        """
        SELECT c.case_id, c.tracking_id, c.farmer_id, c.session_id,
               c.service_type, c.status, c.is_test, c.created_at
        FROM public.service_cases c
        JOIN public.farmers f ON f.farmer_id = c.farmer_id AND f.is_test
        WHERE c.case_id = %s AND c.is_test
          AND c.session_id = %s AND c.service_type = %s
        """,
        (row["case_id"], row["session_id"], row["service_type"]),
    )
    case = cur.fetchone()
    if case is None:
        raise HTTPException(409, "Linked demo case or demo farmer is unavailable")
    cur.execute(
        """
        SELECT job_id, workflow_type, status, attempts
        FROM public.automation_jobs
        WHERE case_id = %s AND workflow_type = 'route_case' AND idempotency_key = %s
        """,
        (case["case_id"], f"case:{case['case_id']}:route_case"),
    )
    job = cur.fetchone()
    if job is None:
        raise HTTPException(409, "Linked routing job is unavailable")
    return HandoffResult(
        intake=intake.snapshot(row, replayed=replayed),
        case=CaseRecord(**case),
        routing_job=RoutingJob(**job),
        replayed=replayed,
    )


@router.post("/{intake_id}/create-case", response_model=HandoffResult,
             status_code=status.HTTP_201_CREATED,
             responses={200: {"description": "Existing case returned on retry"}})
def create_demo_case(intake_id: UUID, payload: CreateCaseRequest, response: Response):
    """Create one demo case and one queued routing job from a confirmed revision."""
    request_hash = intake.fingerprint("case_created", payload, intake_id)
    try:
        with connect_db() as conn:
            with conn.cursor() as cur:
                # Shared request ID namespace and audit semantics with intake.
                replay = intake.existing_action(
                    cur, payload.request_id, request_hash, "case_created", intake_id
                )
                if replay is not None:
                    response.status_code = status.HTTP_200_OK
                    return read_handoff(cur, intake.read_intake(cur, replay), replayed=True)

                # Lock both intake and session. A second distinct request cannot
                # create another case from the same intake while we hold the lock.
                row = intake.read_intake(cur, intake_id, lock=True)
                if row["state"] == "case_created":
                    raise HTTPException(409, "A case already exists for this intake; retrieve it using GET")
                if row["version"] != payload.expected_version:
                    raise HTTPException(409, "Intake version changed; retrieve current state")
                if (row["state"] != "confirmed" or row["confirmed_at"] is None
                        or row["confirmed_revision"] != payload.report_revision
                        or row["report_revision"] != payload.report_revision
                        or not row["draft_description"] or row["service_type"] is None):
                    raise HTTPException(409, "The exact current demo report revision must be confirmed")
                if row["session_ended_at"] is not None:
                    raise HTTPException(409, "Demo session has already ended")

                # Never accept an arbitrary existing real farmer. No contact
                # information is read or shared; this is simulated account linking.
                cur.execute(
                    "SELECT farmer_id FROM public.farmers WHERE farmer_id = %s AND is_test FOR SHARE",
                    (payload.farmer_id,),
                )
                if cur.fetchone() is None:
                    raise HTTPException(403, "Explicitly marked demo farmer required")

                # Do not duplicate the farmer row or overwrite a previous link.
                cur.execute(
                    """SELECT farmer_id FROM public.call_sessions
                       WHERE session_id = %s AND is_test FOR UPDATE""",
                    (row["session_id"],),
                )
                session = cur.fetchone()
                if session is None:
                    raise HTTPException(409, "Demo session not found")
                if session["farmer_id"] not in (None, payload.farmer_id):
                    raise HTTPException(409, "Session is linked to a different farmer")
                if session["farmer_id"] is None:
                    cur.execute(
                        """UPDATE public.call_sessions SET farmer_id = %s
                           WHERE session_id = %s AND is_test AND farmer_id IS NULL""",
                        (payload.farmer_id, row["session_id"]),
                    )
                    if cur.rowcount != 1:
                        raise HTTPException(409, "Session link has changed")

                # Separate UUID namespace from direct /cases request IDs.
                # The locked intake and unique audit event prevent duplication.
                case_key = uuid5(NAMESPACE_URL, f"pldhe:demo-conversation-case:{intake_id}:{payload.request_id}")
                cur.execute(
                    """
                    INSERT INTO public.service_cases
                        (farmer_id, session_id, service_type, description, idempotency_key, is_test)
                    VALUES (%s, %s, %s, %s, %s, TRUE)
                    RETURNING case_id, status
                    """,
                    (payload.farmer_id, row["session_id"], row["service_type"],
                     row["draft_description"], str(case_key)),
                )
                case = cur.fetchone()
                case_id = case["case_id"]
                cur.execute(
                    """
                    INSERT INTO public.case_status_history
                        (case_id, old_status, new_status, changed_by, reason)
                    VALUES (%s, NULL, %s, 'system', %s)
                    """,
                    (case_id, case["status"],
                     "Demo case created from confirmed conversation; no external dispatch"),
                )

                if row["service_type"] == "vaccination":
                    # Verify the subtype exists (NULL facts are intentionally valid).
                    cur.execute(
                        """SELECT vaccine_name, last_vaccination_date
                           FROM public.conversation_vaccination_details WHERE intake_id = %s""",
                        (intake_id,),
                    )
                    vaccination = cur.fetchone()
                    if vaccination is None:
                        raise HTTPException(409, "Vaccination draft record is missing")
                    cur.execute(
                        """
                        INSERT INTO public.vaccination_requests
                            (case_id, animal_species, vaccine_name, last_vaccination_date)
                        VALUES (%s, %s, %s, %s)
                        """,
                        (case_id, row["animal_species"], vaccination["vaccine_name"],
                         vaccination["last_vaccination_date"]),
                    )
                elif row["service_type"] == "complaint":
                    cur.execute("INSERT INTO public.government_complaints (case_id) VALUES (%s)", (case_id,))

                # FastAPI writes an outbox job. The existing n8n internal router
                # claims it later; this transaction does not perform network I/O.
                cur.execute(
                    """
                    INSERT INTO public.automation_jobs
                        (case_id, workflow_type, idempotency_key)
                    VALUES (%s, 'route_case', %s)
                    """,
                    (case_id, f"case:{case_id}:route_case"),
                )
                cur.execute(
                    """
                    UPDATE public.conversation_intakes
                    SET case_id = %s, state = 'case_created', version = version + 1,
                        updated_at = GREATEST(updated_at, now())
                    WHERE intake_id = %s
                    """,
                    (case_id, intake_id),
                )
                updated = intake.read_intake(cur, intake_id)
                intake.append_event(
                    cur, intake_id=intake_id, request_id=payload.request_id,
                    request_hash=request_hash, version=updated["version"],
                    event_type="case_created", old_state="confirmed", new_state="case_created",
                )
                result = read_handoff(cur, updated)
        return result
    except (psycopg.Error, RuntimeError, ValueError) as exc:
        raise intake.db_error(exc) from None


@router.get("/{intake_id}/case", response_model=HandoffResult)
def get_demo_case(intake_id: UUID):
    """Read the created case and its current internal routing job status."""
    try:
        with connect_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                return read_handoff(cur, intake.read_intake(cur, intake_id))
    except (psycopg.Error, RuntimeError, ValueError) as exc:
        raise intake.db_error(exc) from None
