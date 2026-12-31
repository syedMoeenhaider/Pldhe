"""Internal, read-only DEMO tracking summary for a future farmer voice agent.

Requires migrations 05-07. A tracking ID is a lookup key, not authentication.
Use the existing automation header credential. Real farmer authentication,
production status verification and external notifications are intentionally omitted.
"""
from importlib import import_module
from datetime import datetime
import logging
from typing import Annotated, Literal
from uuid import UUID

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import BaseModel, Field

automation = import_module("backend.09_automation_jobs")
connect_db = automation.connect_db
require_automation_key = automation.require_automation_key
logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/internal/tracking/demo",
    tags=["Demo Farmer Case Status"],
    dependencies=[Depends(require_automation_key)],
)
TrackingID = Annotated[str, Path(min_length=1, max_length=100)]
Service = Literal["sick_animal", "vaccination", "complaint"]

# Deterministic messages with explicit synthetic status. The future voice
# layer may translate them but must not invent clinical or official outcomes.
MESSAGES = {
    "routing_job_missing": "Demo request is recorded, but the internal routing job is missing. Review is needed.",
    "routing_queued": "Demo request is recorded and waiting for internal routing.",
    "routing_running": "Demo request is being internally routed.",
    "routing_retrying": "Demo routing is waiting for another attempt.",
    "routing_failed": "Demo routing could not be completed and needs review.",
    "review_required": "Demo records require review before giving a further status update.",
    "demo_referral_pending": "Demo veterinary routing is complete; the officer-review record has not yet been created.",
    "demo_officer_review_pending": "Demo referral is waiting for the simulated officer decision.",
    "demo_officer_approved_waiting_assignment": "The simulated officer approved the demo referral. Doctor assignment is pending.",
    "demo_doctor_response_pending": "Demo doctor assignment is waiting for simulated acceptance.",
    "demo_doctor_accepted": "The demo doctor accepted the simulated assignment. Completion has not been recorded.",
    "demo_doctor_declined": "The demo doctor declined. Another simulated assignment requires officer review.",
    "demo_referral_completed": "The simulated veterinary referral and assignment are completed. No real visit or treatment has been verified.",
    "demo_referral_rejected": "The simulated referral was rejected. Further review is needed.",
    "demo_referral_cancelled": "The simulated referral was cancelled.",
    "demo_vaccination_information_needed": "Some demo vaccination facts are unknown. Ask the farmer for clarification without guessing.",
    "demo_vaccination_guidance_needed": "Demo vaccination facts are recorded. Verified vaccination guidance is still needed.",
    "demo_vaccination_guidance_review": "Guidance metadata exists in the demo record but must be reviewed before giving advice.",
    "demo_complaint_draft_pending": "The demo complaint is recorded as a draft. It has not been submitted to a government authority.",
    "demo_complaint_review_required": "Unexpected complaint submission metadata requires review. No real submission is verified.",
}


class FarmerCaseStatus(BaseModel):
    tracking_id: str
    case_id: UUID
    service_type: Service
    is_test: Literal[True] = True
    case_status: str
    routing_status: str | None
    routing_attempts: int | None
    status_code: str
    status_message: str
    next_action: str
    referral_status: str | None = None
    doctor_assignment_status: str | None = None
    demo_completion_at: datetime | None = None
    vaccination_guidance_status: str | None = None
    missing_fields: list[str] = Field(default_factory=list)
    complaint_submission_status: str | None = None
    actual_official_submission_verified: Literal[False] = False
    actual_visit_verified: Literal[False] = False
    actual_notification_sent: Literal[False] = False
    dispatch_allowed: Literal[False] = False


def render_status(base: dict, code: str, next_action: str, **details) -> FarmerCaseStatus:
    return FarmerCaseStatus(
        **base, status_code=code, status_message=MESSAGES[code], next_action=next_action,
        **details,
    )


def veterinary_status(cur, base: dict) -> FarmerCaseStatus:
    # Active referral first; otherwise the most recent historical referral.
    # The unique partial index from migration 05 prevents two active referrals.
    cur.execute(
        """
        SELECT referral_id, status, officer_decided_at, closed_at
        FROM public.veterinary_referrals
        WHERE case_id = %s AND is_test
        ORDER BY CASE WHEN status IN ('pending_officer_review','officer_approved','doctor_assigned')
                      THEN 0 ELSE 1 END,
                 created_at DESC, referral_id DESC
        LIMIT 1
        """,
        (base["case_id"],),
    )
    referral = cur.fetchone()
    if referral is None:
        return render_status(base, "demo_referral_pending", "prepare_demo_referral")

    cur.execute(
        """
        SELECT status, responded_at, completed_at
        FROM public.doctor_assignments
        WHERE referral_id = %s AND case_id = %s AND is_test
        ORDER BY CASE WHEN status IN ('requested','accepted') THEN 0
                      WHEN status = 'completed' THEN 1 ELSE 2 END,
                 assigned_at DESC, assignment_id DESC
        LIMIT 1
        """,
        (referral["referral_id"], base["case_id"]),
    )
    assignment = cur.fetchone()
    rs = referral["status"]
    ds = assignment["status"] if assignment else None
    details = {"referral_status": rs, "doctor_assignment_status": ds}

    if rs == "pending_officer_review" and assignment is None:
        return render_status(base, "demo_officer_review_pending", "await_demo_officer_decision", **details)
    if rs == "officer_approved" and referral["officer_decided_at"] is not None:
        if ds == "declined":
            return render_status(base, "demo_doctor_declined", "review_another_demo_doctor", **details)
        if ds is None or ds == "cancelled":
            return render_status(base, "demo_officer_approved_waiting_assignment", "assign_demo_doctor", **details)
    if rs == "doctor_assigned" and referral["officer_decided_at"] is not None:
        if ds == "requested":
            return render_status(base, "demo_doctor_response_pending", "await_demo_doctor_decision", **details)
        if ds == "accepted" and assignment["responded_at"] is not None:
            return render_status(base, "demo_doctor_accepted", "await_explicit_demo_completion", **details)
    if rs == "completed" and ds == "completed" and referral["closed_at"] is not None:
        if assignment["responded_at"] is not None and assignment["completed_at"] is not None:
            return render_status(
                base, "demo_referral_completed", "demo_track_only",
                demo_completion_at=assignment["completed_at"], **details,
            )
    if rs == "rejected":
        return render_status(base, "demo_referral_rejected", "review_demo_case", **details)
    if rs == "cancelled":
        return render_status(base, "demo_referral_cancelled", "review_demo_case", **details)
    return render_status(base, "review_required", "review_demo_case", **details)


def vaccination_status(cur, base: dict) -> FarmerCaseStatus:
    cur.execute(
        """
        SELECT animal_species, vaccine_name, last_vaccination_date,
               verified_guidance_source, guidance_verified_at
        FROM public.vaccination_requests WHERE case_id = %s
        """,
        (base["case_id"],),
    )
    row = cur.fetchone()
    if row is None:
        return render_status(base, "review_required", "review_demo_case")
    missing = []
    if row["animal_species"] in (None, "", "unknown"):
        missing.append("animal_species")
    if not row["vaccine_name"]:
        missing.append("vaccine_name")
    if row["last_vaccination_date"] is None:
        missing.append("last_vaccination_date")
    if row["verified_guidance_source"] is not None or row["guidance_verified_at"] is not None:
        return render_status(
            base, "demo_vaccination_guidance_review", "review_verified_guidance",
            vaccination_guidance_status="requires_verification_review", missing_fields=missing,
        )
    return render_status(
        base,
        "demo_vaccination_information_needed" if missing else "demo_vaccination_guidance_needed",
        "clarify_unknown_facts" if missing else "obtain_verified_guidance",
        vaccination_guidance_status="needs_verified_guidance", missing_fields=missing,
    )


def complaint_status(cur, base: dict) -> FarmerCaseStatus:
    cur.execute(
        """
        SELECT submission_status, official_reference, submitted_at, acknowledged_at, verified_response
        FROM public.government_complaints WHERE case_id = %s
        """,
        (base["case_id"],),
    )
    row = cur.fetchone()
    if row is None:
        return render_status(base, "review_required", "review_demo_case")
    if row["submission_status"] == "pending" and all(
        row[k] is None for k in ("official_reference", "submitted_at", "acknowledged_at", "verified_response")
    ):
        return render_status(
            base, "demo_complaint_draft_pending", "review_demo_draft",
            complaint_submission_status="pending",
        )
    # Unexpected metadata does NOT establish a real submission. Do not expose
    # official references or free-form responses through this synthetic endpoint.
    return render_status(base, "demo_complaint_review_required", "review_demo_case")


@router.get("/{tracking_id}", response_model=FarmerCaseStatus)
def get_farmer_case_status(tracking_id: TrackingID):
    """Return a minimal status for a demo case and its corresponding service."""
    try:
        with connect_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                # Check BOTH test markers; no contact, address, description or
                # staff identity is selected or returned.
                cur.execute(
                    """
                    SELECT c.case_id, c.tracking_id, c.service_type, c.status
                    FROM public.service_cases c
                    JOIN public.farmers f ON f.farmer_id = c.farmer_id AND f.is_test
                    WHERE c.tracking_id = %s AND c.is_test
                    """,
                    (tracking_id,),
                )
                case = cur.fetchone()
                if case is None:
                    raise HTTPException(404, "Demo tracking record not found")
                cur.execute(
                    """
                    SELECT status, attempts FROM public.automation_jobs
                    WHERE case_id = %s AND workflow_type = 'route_case' AND idempotency_key = %s
                    """,
                    (case["case_id"], f"case:{case['case_id']}:route_case"),
                )
                job = cur.fetchone()
                base = dict(
                    tracking_id=case["tracking_id"], case_id=case["case_id"],
                    service_type=case["service_type"], case_status=case["status"],
                    routing_status=job["status"] if job else None,
                    routing_attempts=job["attempts"] if job else None,
                )
                if job is None:
                    return render_status(base, "routing_job_missing", "review_demo_case")
                if job["status"] in ("queued", "running", "retrying", "failed"):
                    return render_status(
                        base, "routing_" + job["status"],
                        "review_demo_case" if job["status"] == "failed" else "await_internal_routing",
                    )
                if job["status"] != "succeeded" or case["status"] != "routing":
                    return render_status(base, "review_required", "review_demo_case")
                handlers = {
                    "sick_animal": veterinary_status,
                    "vaccination": vaccination_status,
                    "complaint": complaint_status,
                }
                return handlers[case["service_type"]](cur, base)
    except (psycopg.Error, RuntimeError, ValueError) as exc:
        logger.warning("Demo tracking database operation failed: %s (SQLSTATE=%s)",
                       type(exc).__name__, getattr(exc, "sqlstate", None))
        raise HTTPException(503, "Demo tracking service temporarily unavailable") from None
