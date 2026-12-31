"""PLDHE simulated officer referral and doctor assignment lifecycle.

Requires migration 05_veterinary_referral_setup.sql.
Only explicit test cases, inactive demo centers, and inactive demo staff are
eligible. Authentication identifies an internal test operator, not a real
officer/doctor. No outbound message, true assignment, or visit occurs.
The original service case status is deliberately not changed.
"""

import logging
from datetime import datetime
from importlib import import_module
from typing import Annotated, Literal
from uuid import UUID

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, StringConstraints

automation = import_module("backend.09_automation_jobs")
connect_db = automation.connect_db
require_automation_key = automation.require_automation_key
logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/internal/veterinary/demo/referrals",
    tags=["Demo Veterinary Referrals"],
    dependencies=[Depends(require_automation_key)],
)
TrackingID = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


class RequestModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CreateReferral(RequestModel):
    tracking_id: TrackingID
    center_id: UUID
    officer_staff_id: UUID
    idempotency_key: UUID


class OfficerDecision(RequestModel):
    officer_staff_id: UUID
    decision: Literal["approved", "rejected"]


class AssignDoctor(RequestModel):
    officer_staff_id: UUID
    doctor_staff_id: UUID


class DoctorDecision(RequestModel):
    doctor_staff_id: UUID
    decision: Literal["accepted", "declined"]


class CompleteAssignment(RequestModel):
    doctor_staff_id: UUID


class ReferralRecord(BaseModel):
    referral_id: UUID
    case_id: UUID
    center_id: UUID
    officer_staff_id: UUID
    is_test: Literal[True]
    status: str
    created_at: datetime
    updated_at: datetime
    officer_decided_at: datetime | None
    closed_at: datetime | None
    dispatch_allowed: Literal[False] = False


class AssignmentRecord(BaseModel):
    assignment_id: UUID
    referral_id: UUID
    case_id: UUID
    staff_id: UUID
    is_test: Literal[True]
    assigned_by: str
    status: str
    assigned_at: datetime
    responded_at: datetime | None
    completed_at: datetime | None
    dispatch_allowed: Literal[False] = False


class ReferralEvent(BaseModel):
    event_id: UUID
    assignment_id: UUID | None
    event_type: str
    old_status: str | None
    new_status: str
    actor_role: str
    actor_staff_id: UUID | None
    reason: str | None
    created_at: datetime


class ReferralDetail(BaseModel):
    referral: ReferralRecord
    assignments: list[AssignmentRecord]
    events: list[ReferralEvent]


def database_error(exc):
    logger.warning("Demo referral database operation failed: %s (SQLSTATE=%s)",
                   type(exc).__name__, getattr(exc, "sqlstate", None))
    return HTTPException(503, "Demo referral service temporarily unavailable")


def lock_referral(cur, referral_id):
    cur.execute(
        "SELECT * FROM public.veterinary_referrals WHERE referral_id = %s AND is_test FOR UPDATE",
        (referral_id,),
    )
    row = cur.fetchone()
    if row is None:
        raise HTTPException(404, "Demo referral not found")
    return row


def lock_assignment(cur, referral_id, assignment_id):
    cur.execute(
        """SELECT * FROM public.doctor_assignments
           WHERE referral_id = %s AND assignment_id = %s AND is_test FOR UPDATE""",
        (referral_id, assignment_id),
    )
    row = cur.fetchone()
    if row is None:
        raise HTTPException(404, "Demo doctor assignment not found")
    return row


def validate_demo_staff(cur, staff_id, center_id, role):
    cur.execute(
        """SELECT staff_id FROM public.veterinary_staff
           WHERE staff_id = %s AND center_id = %s AND role = %s
             AND is_test AND NOT active AND verified_at IS NULL
           FOR SHARE""",
        (staff_id, center_id, role),
    )
    if cur.fetchone() is None:
        raise HTTPException(409, "Requested staff member is not an eligible demo staff record")


def validate_officer(cur, referral, officer_id):
    if referral["officer_staff_id"] != officer_id:
        raise HTTPException(409, "Officer does not match this demo referral")
    validate_demo_staff(cur, officer_id, referral["center_id"], "officer")


def validate_doctor(cur, referral, assignment, doctor_id):
    if assignment["staff_id"] != doctor_id:
        raise HTTPException(409, "Doctor does not match this demo assignment")
    validate_demo_staff(cur, doctor_id, referral["center_id"], "doctor")


def event(cur, referral_id, kind, old, new, actor, staff_id=None, assignment_id=None, reason=None):
    cur.execute(
        """
        INSERT INTO public.veterinary_referral_events
            (referral_id, assignment_id, event_type, old_status, new_status,
             actor_role, actor_staff_id, reason, created_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, clock_timestamp())
        """,
        (referral_id, assignment_id, kind, old, new, actor, staff_id, reason),
    )


def update_referral(cur, referral_id, new_status, *, officer_decision=False, terminal=False):
    cur.execute(
        """
        UPDATE public.veterinary_referrals
        SET status = %s, updated_at = clock_timestamp(),
            officer_decided_at = CASE WHEN %s THEN clock_timestamp() ELSE officer_decided_at END,
            closed_at = CASE WHEN %s THEN clock_timestamp() ELSE NULL END
        WHERE referral_id = %s AND is_test
        RETURNING *
        """,
        (new_status, officer_decision, terminal, referral_id),
    )
    return cur.fetchone()


@router.post("", response_model=ReferralRecord, status_code=201,
             responses={200: {"description": "Existing demo referral returned on retry"}})
def create_referral(payload: CreateReferral, response: Response):
    """Create a pending officer review for an explicit synthetic sick-animal case."""
    try:
        with connect_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s::text, 0::bigint))",
                    ("demo-referral:" + str(payload.idempotency_key),),
                )
                cur.execute(
                    """
                    SELECT r.*, c.tracking_id
                    FROM public.veterinary_referrals r
                    JOIN public.service_cases c ON c.case_id = r.case_id
                    WHERE r.idempotency_key = %s
                    """,
                    (payload.idempotency_key,),
                )
                existing = cur.fetchone()
                if existing:
                    if (not existing["is_test"] or existing["tracking_id"] != payload.tracking_id
                            or existing["center_id"] != payload.center_id
                            or existing["officer_staff_id"] != payload.officer_staff_id):
                        raise HTTPException(409, "Idempotency key was used for a different referral")
                    response.status_code = 200
                    return ReferralRecord(**existing)

                cur.execute(
                    """
                    SELECT c.case_id, c.is_test, c.service_type, c.status,
                           l.district, l.tehsil
                    FROM public.service_cases c
                    LEFT JOIN public.farmer_locations l
                        ON l.farmer_id = c.farmer_id AND l.is_primary
                    WHERE c.tracking_id = %s
                    FOR UPDATE OF c
                    """,
                    (payload.tracking_id,),
                )
                case = cur.fetchone()
                if case is None:
                    raise HTTPException(404, "Case not found")
                if not case["is_test"] or case["service_type"] != "sick_animal" or case["status"] != "routing":
                    raise HTTPException(409, "Only a routed synthetic sick-animal case is eligible")
                if not (case["district"] and case["district"].strip()
                        and case["tehsil"] and case["tehsil"].strip()):
                    raise HTTPException(409, "A district and tehsil are required")

                cur.execute(
                    """
                    SELECT center_id FROM public.veterinary_centers
                    WHERE center_id = %s AND is_test AND NOT active AND verified_at IS NULL
                      AND lower(btrim(district)) = lower(btrim(%s))
                      AND lower(btrim(tehsil)) = lower(btrim(%s))
                    FOR SHARE
                    """,
                    (payload.center_id, case["district"], case["tehsil"]),
                )
                if cur.fetchone() is None:
                    raise HTTPException(409, "Demo center does not match the case location")
                validate_demo_staff(cur, payload.officer_staff_id, payload.center_id, "officer")

                cur.execute(
                    """SELECT referral_id FROM public.veterinary_referrals
                       WHERE case_id = %s
                         AND status IN ('pending_officer_review', 'officer_approved', 'doctor_assigned')""",
                    (case["case_id"],),
                )
                if cur.fetchone() is not None:
                    raise HTTPException(409, "An active referral already exists for this case")
                cur.execute(
                    """
                    INSERT INTO public.veterinary_referrals
                        (case_id, center_id, officer_staff_id, is_test, idempotency_key)
                    VALUES (%s, %s, %s, TRUE, %s)
                    RETURNING *
                    """,
                    (case["case_id"], payload.center_id, payload.officer_staff_id, payload.idempotency_key),
                )
                row = cur.fetchone()
                event(cur, row["referral_id"], "referral_status", None, row["status"], "system",
                      reason="Demo officer review created; no message sent")
                result = ReferralRecord(**row)
        return result
    except psycopg.errors.UniqueViolation:
        raise HTTPException(409, "A conflicting referral already exists") from None
    except (psycopg.Error, RuntimeError, ValueError) as exc:
        raise database_error(exc) from None


@router.get("/{referral_id}", response_model=ReferralDetail)
def get_referral(referral_id: UUID):
    """Read the simulated referral, doctor assignments, and append-only history."""
    try:
        with connect_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                cur.execute(
                    "SELECT * FROM public.veterinary_referrals WHERE referral_id = %s AND is_test",
                    (referral_id,),
                )
                referral = cur.fetchone()
                if referral is None:
                    raise HTTPException(404, "Demo referral not found")
                cur.execute(
                    """SELECT * FROM public.doctor_assignments
                       WHERE referral_id = %s AND is_test ORDER BY assigned_at, assignment_id""",
                    (referral_id,),
                )
                assignments = cur.fetchall()
                cur.execute(
                    """SELECT event_id, assignment_id, event_type, old_status, new_status,
                              actor_role, actor_staff_id, reason, created_at
                       FROM public.veterinary_referral_events WHERE referral_id = %s
                       ORDER BY created_at, event_id""",
                    (referral_id,),
                )
                result = ReferralDetail(referral=referral, assignments=assignments, events=cur.fetchall())
        return result
    except (psycopg.Error, RuntimeError, ValueError) as exc:
        raise database_error(exc) from None


@router.post("/{referral_id}/officer-decision", response_model=ReferralRecord)
def officer_decision(referral_id: UUID, payload: OfficerDecision):
    """Simulate approval or rejection by the selected demo officer."""
    try:
        with connect_db() as conn:
            with conn.cursor() as cur:
                referral = lock_referral(cur, referral_id)
                validate_officer(cur, referral, payload.officer_staff_id)
                current = referral["status"]
                new = "officer_approved" if payload.decision == "approved" else "rejected"
                if current == new or (payload.decision == "approved" and current in {"doctor_assigned", "completed"}
                                      and referral["officer_decided_at"] is not None):
                    return ReferralRecord(**referral)
                if current != "pending_officer_review":
                    raise HTTPException(409, "Referral is not awaiting an officer decision")
                row = update_referral(cur, referral_id, new, officer_decision=True, terminal=(new == "rejected"))
                event(cur, referral_id, "referral_status", current, new, "demo_officer",
                      payload.officer_staff_id, reason="Simulated officer decision; not an actual government response")
                result = ReferralRecord(**row)
        return result
    except (psycopg.Error, RuntimeError, ValueError) as exc:
        raise database_error(exc) from None


@router.post("/{referral_id}/assign-doctor", response_model=AssignmentRecord, status_code=201,
             responses={200: {"description": "Existing demo assignment returned on retry"}})
def assign_doctor(referral_id: UUID, payload: AssignDoctor, response: Response):
    """Simulate assigning a test doctor only after officer approval."""
    try:
        with connect_db() as conn:
            with conn.cursor() as cur:
                referral = lock_referral(cur, referral_id)
                validate_officer(cur, referral, payload.officer_staff_id)
                validate_demo_staff(cur, payload.doctor_staff_id, referral["center_id"], "doctor")
                cur.execute(
                    """SELECT * FROM public.doctor_assignments
                       WHERE referral_id = %s AND staff_id = %s AND is_test""",
                    (referral_id, payload.doctor_staff_id),
                )
                existing = cur.fetchone()
                if existing and existing["status"] in {"requested", "accepted", "completed"}:
                    response.status_code = 200
                    return AssignmentRecord(**existing)
                if existing:
                    raise HTTPException(409, "This demo doctor has already declined or been cancelled")
                if referral["status"] != "officer_approved":
                    raise HTTPException(409, "Demo officer approval is required before assignment")
                cur.execute(
                    """
                    INSERT INTO public.doctor_assignments
                        (case_id, staff_id, assigned_by, referral_id, is_test)
                    VALUES (%s, %s, %s, %s, TRUE)
                    RETURNING *
                    """,
                    (referral["case_id"], payload.doctor_staff_id,
                     "demo_officer:" + str(payload.officer_staff_id), referral_id),
                )
                assignment = cur.fetchone()
                update_referral(cur, referral_id, "doctor_assigned")
                event(cur, referral_id, "referral_status", "officer_approved", "doctor_assigned",
                      "demo_officer", payload.officer_staff_id, reason="Simulated doctor selection")
                event(cur, referral_id, "doctor_assignment_status", None, "requested",
                      "demo_officer", payload.officer_staff_id, assignment["assignment_id"],
                      "Simulated assignment request; no notification sent")
                result = AssignmentRecord(**assignment)
        return result
    except psycopg.errors.UniqueViolation:
        raise HTTPException(409, "A conflicting doctor assignment already exists") from None
    except (psycopg.Error, RuntimeError, ValueError) as exc:
        raise database_error(exc) from None


@router.post("/{referral_id}/assignments/{assignment_id}/decision", response_model=AssignmentRecord)
def doctor_decision(referral_id: UUID, assignment_id: UUID, payload: DoctorDecision):
    """Simulate the demo doctor's acceptance or decline."""
    try:
        with connect_db() as conn:
            with conn.cursor() as cur:
                referral = lock_referral(cur, referral_id)
                assignment = lock_assignment(cur, referral_id, assignment_id)
                validate_doctor(cur, referral, assignment, payload.doctor_staff_id)
                old = assignment["status"]
                new = payload.decision
                if old == new or (old == "completed" and new == "accepted"):
                    return AssignmentRecord(**assignment)
                if old != "requested" or referral["status"] != "doctor_assigned":
                    raise HTTPException(409, "Assignment is not awaiting a doctor decision")
                cur.execute(
                    """
                    UPDATE public.doctor_assignments
                    SET status = %s, responded_at = clock_timestamp()
                    WHERE assignment_id = %s AND is_test RETURNING *
                    """,
                    (new, assignment_id),
                )
                row = cur.fetchone()
                event(cur, referral_id, "doctor_assignment_status", old, new,
                      "demo_doctor", payload.doctor_staff_id, assignment_id,
                      "Simulated doctor response")
                if new == "declined":
                    update_referral(cur, referral_id, "officer_approved")
                    event(cur, referral_id, "referral_status", "doctor_assigned", "officer_approved",
                          "demo_doctor", payload.doctor_staff_id, reason="Demo doctor declined; review another doctor")
                result = AssignmentRecord(**row)
        return result
    except (psycopg.Error, RuntimeError, ValueError) as exc:
        raise database_error(exc) from None


@router.post("/{referral_id}/assignments/{assignment_id}/complete", response_model=AssignmentRecord)
def complete_assignment(referral_id: UUID, assignment_id: UUID, payload: CompleteAssignment):
    """Simulate completion only after an accepted test assignment."""
    try:
        with connect_db() as conn:
            with conn.cursor() as cur:
                referral = lock_referral(cur, referral_id)
                assignment = lock_assignment(cur, referral_id, assignment_id)
                validate_doctor(cur, referral, assignment, payload.doctor_staff_id)
                if assignment["status"] == "completed" and referral["status"] == "completed":
                    return AssignmentRecord(**assignment)
                if assignment["status"] != "accepted" or referral["status"] != "doctor_assigned":
                    raise HTTPException(409, "Demo assignment must be accepted before completion")
                cur.execute(
                    """
                    UPDATE public.doctor_assignments
                    SET status = 'completed', completed_at = clock_timestamp()
                    WHERE assignment_id = %s AND is_test RETURNING *
                    """,
                    (assignment_id,),
                )
                row = cur.fetchone()
                update_referral(cur, referral_id, "completed", terminal=True)
                event(cur, referral_id, "doctor_assignment_status", "accepted", "completed",
                      "demo_doctor", payload.doctor_staff_id, assignment_id, "Simulated completion; no real visit")
                event(cur, referral_id, "referral_status", "doctor_assigned", "completed",
                      "demo_doctor", payload.doctor_staff_id, reason="Demo referral completed")
                result = AssignmentRecord(**row)
        return result
    except (psycopg.Error, RuntimeError, ValueError) as exc:
        raise database_error(exc) from None
