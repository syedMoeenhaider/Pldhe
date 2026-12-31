"""PLDHE internal test-only vaccination intake and complaint draft preparation.

Requires the existing case intake and migration 05 (service_cases.is_test).
No vaccination recommendation, official submission, or outbound dispatch occurs.
"""
from datetime import date
from importlib import import_module
import logging
from typing import Annotated, Literal
from uuid import UUID

import psycopg
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, StringConstraints, field_validator

automation = import_module("backend.09_automation_jobs")
connect_db = automation.connect_db
require_automation_key = automation.require_automation_key
logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/internal/services",
    tags=["Demo Service Details"],
    dependencies=[Depends(require_automation_key)],
)

TrackingID = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
VaccineName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Species = Literal["cattle", "buffalo", "sheep", "goat", "camel", "other", "unknown"]


class VaccinationDetails(BaseModel):
    model_config = ConfigDict(extra="forbid")
    animal_species: Species
    vaccine_name: VaccineName | None = None
    last_vaccination_date: date | None = None

    @field_validator("last_vaccination_date")
    @classmethod
    def validate_date(cls, value: date | None) -> date | None:
        if value is not None and value > date.today():
            raise ValueError("Last vaccination date cannot be in the future")
        return value


class VaccinationRecord(BaseModel):
    vaccination_request_id: UUID
    case_id: UUID
    tracking_id: str
    case_status: str
    is_test: Literal[True] = True
    animal_species: str | None
    vaccine_name: str | None
    last_vaccination_date: date | None
    missing_fields: list[str]
    guidance_status: Literal["needs_verified_guidance", "requires_verification_review"]
    dispatch_allowed: Literal[False] = False


class ComplaintDraft(BaseModel):
    complaint_id: UUID
    case_id: UUID
    tracking_id: str
    case_status: str
    is_test: Literal[True] = True
    description: str
    district: str | None
    tehsil: str | None
    draft_status: Literal["review_required"] = "review_required"
    submission_status: Literal["pending"]
    official_reference: None = None
    required_before_dispatch: list[str]
    dispatch_allowed: Literal[False] = False


def database_error(exc: Exception) -> HTTPException:
    logger.warning("Service details database operation failed: %s (SQLSTATE=%s)",
                   type(exc).__name__, getattr(exc, "sqlstate", None))
    return HTTPException(503, "Service details temporarily unavailable")


def get_test_case(cur, tracking_id: str, expected_service: str, *, lock: bool = False):
    # Only the PUT endpoint requests a row lock. GET endpoints are read-only.
    sql = """
        SELECT c.case_id, c.tracking_id, c.service_type, c.status,
               c.is_test, c.description, l.district, l.tehsil
        FROM public.service_cases AS c
        LEFT JOIN public.farmer_locations AS l
          ON l.farmer_id = c.farmer_id AND l.is_primary
        WHERE c.tracking_id = %s
    """
    if lock:
        sql += " FOR UPDATE OF c"
    cur.execute(sql, (tracking_id,))
    case = cur.fetchone()
    if case is None:
        raise HTTPException(404, "Tracking ID not found")
    if not case["is_test"]:
        raise HTTPException(403, "Only explicitly marked test cases are allowed")
    if case["service_type"] != expected_service:
        raise HTTPException(409, "Case service type does not match this endpoint")
    if case["status"] != "routing":
        raise HTTPException(409, "Case must first complete internal routing")
    return case


_VACCINATION_COLUMNS = """
    vaccination_request_id, animal_species, vaccine_name, last_vaccination_date,
    verified_guidance_source, guidance_verified_at
"""


def get_vaccination(cur, case_id: UUID, *, lock: bool = False):
    sql = "SELECT " + _VACCINATION_COLUMNS + " FROM public.vaccination_requests WHERE case_id = %s"
    if lock:
        sql += " FOR UPDATE"
    cur.execute(sql, (case_id,))
    row = cur.fetchone()
    if row is None:
        raise HTTPException(409, "Vaccination intake record is missing")
    return row


def vaccination_response(case, row) -> VaccinationRecord:
    missing = []
    if row["animal_species"] in (None, "", "unknown"):
        missing.append("animal_species")
    if not row["vaccine_name"]:
        missing.append("vaccine_name")
    if row["last_vaccination_date"] is None:
        missing.append("last_vaccination_date")
    has_guidance = row["verified_guidance_source"] is not None or row["guidance_verified_at"] is not None
    return VaccinationRecord(
        vaccination_request_id=row["vaccination_request_id"],
        case_id=case["case_id"],
        tracking_id=case["tracking_id"],
        case_status=case["status"],
        animal_species=row["animal_species"],
        vaccine_name=row["vaccine_name"],
        last_vaccination_date=row["last_vaccination_date"],
        missing_fields=missing,
        guidance_status="requires_verification_review" if has_guidance else "needs_verified_guidance",
    )


@router.put("/vaccination/{tracking_id}/details", response_model=VaccinationRecord)
def save_vaccination_details(tracking_id: TrackingID, payload: VaccinationDetails):
    """Store test intake facts, not vaccine advice. Supply null for unknown facts."""
    try:
        with connect_db() as conn:
            with conn.cursor() as cur:
                case = get_test_case(cur, tracking_id, "vaccination", lock=True)
                row = get_vaccination(cur, case["case_id"], lock=True)
                # Do not rewrite an intake that already has guidance metadata:
                # it might invalidate the assumptions behind that guidance.
                if row["verified_guidance_source"] is not None or row["guidance_verified_at"] is not None:
                    raise HTTPException(409, "Existing guidance metadata requires review before intake changes")
                cur.execute(
                    """
                    UPDATE public.vaccination_requests
                    SET animal_species = %s, vaccine_name = %s, last_vaccination_date = %s
                    WHERE case_id = %s
                    RETURNING
                    """ + _VACCINATION_COLUMNS,
                    (payload.animal_species, payload.vaccine_name,
                     payload.last_vaccination_date, case["case_id"]),
                )
                result = vaccination_response(case, cur.fetchone())
        return result
    except (psycopg.Error, RuntimeError, ValueError) as exc:
        raise database_error(exc) from None


@router.get("/vaccination/{tracking_id}/details", response_model=VaccinationRecord)
def read_vaccination_details(tracking_id: TrackingID):
    """Return saved test intake and fields that still require clarification."""
    try:
        with connect_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                case = get_test_case(cur, tracking_id, "vaccination")
                return vaccination_response(case, get_vaccination(cur, case["case_id"]))
    except (psycopg.Error, RuntimeError, ValueError) as exc:
        raise database_error(exc) from None


@router.get("/complaints/{tracking_id}/draft", response_model=ComplaintDraft)
def read_complaint_draft(tracking_id: TrackingID):
    """Prepare a read-only structured test draft; never submit a complaint."""
    try:
        with connect_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                case = get_test_case(cur, tracking_id, "complaint")
                cur.execute(
                    """
                    SELECT complaint_id, submission_status, official_reference,
                           submitted_at, acknowledged_at, verified_response
                    FROM public.government_complaints WHERE case_id = %s
                    """,
                    (case["case_id"],),
                )
                row = cur.fetchone()
                if row is None:
                    raise HTTPException(409, "Complaint intake record is missing")
                if row["submission_status"] != "pending" or any(
                    row[field] is not None
                    for field in ("official_reference", "submitted_at", "acknowledged_at", "verified_response")
                ):
                    raise HTTPException(409, "Complaint has an existing submission record; review required")
                return ComplaintDraft(
                    complaint_id=row["complaint_id"],
                    case_id=case["case_id"],
                    tracking_id=case["tracking_id"],
                    case_status=case["status"],
                    description=case["description"],
                    district=case["district"],
                    tehsil=case["tehsil"],
                    submission_status=row["submission_status"],
                    required_before_dispatch=[
                        "Review and confirm the farmer's report and correct any errors",
                        "Verify relevant government authority and official submission channel",
                        "Obtain farmer consent for necessary information sharing",
                        "Confirm recipient authorization and minimize or redact personal details",
                        "Use an authorized production workflow; demo cases cannot be dispatched",
                    ],
                )
    except (psycopg.Error, RuntimeError, ValueError) as exc:
        raise database_error(exc) from None
