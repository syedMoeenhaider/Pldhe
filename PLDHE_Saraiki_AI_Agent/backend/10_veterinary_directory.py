"""PLDHE internal veterinary directory and dry-run routing preview.

Requires migration 04_veterinary_directory_setup.sql.
All endpoints are read-only and use the existing automation API key.
Demo records are isolated from official directory lookups.
No message is sent and no doctor or officer assignment is created.
"""

import logging
from datetime import datetime
from importlib import import_module
from typing import Annotated, Literal
from uuid import UUID

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pydantic import BaseModel, Field

# Reuse the authentication and database configuration already tested in step 9.
automation = import_module("backend.09_automation_jobs")
connect_db = automation.connect_db
require_automation_key = automation.require_automation_key
logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/internal/veterinary",
    tags=["Veterinary Directory"],
    dependencies=[Depends(require_automation_key)],
)
Mode = Literal["official", "demo"]
LocationText = Annotated[str, Query(min_length=1, max_length=200)]
TrackingID = Annotated[str, Path(min_length=1, max_length=100)]
LIMIT = 100


class CenterRecord(BaseModel):
    center_id: UUID
    name: str
    district: str
    tehsil: str | None
    address_text: str | None
    active: bool
    is_test: bool
    verified_at: datetime | None
    verification_source: str | None


class StaffRecord(BaseModel):
    staff_id: UUID
    center_id: UUID
    full_name: str
    role: Literal["officer", "doctor", "administrator"]
    active: bool
    is_test: bool
    verified_at: datetime | None
    verification_source: str | None
    has_official_email: bool
    has_official_phone: bool


class CentersResponse(BaseModel):
    mode: Mode
    centers: list[CenterRecord]
    truncated: bool


class StaffResponse(BaseModel):
    mode: Mode
    center: CenterRecord
    staff: list[StaffRecord]
    truncated: bool


class RoutingPreview(BaseModel):
    mode: Mode
    case_id: UUID
    tracking_id: str
    case_status: str
    district: str | None
    tehsil: str | None
    status: str
    reason: str
    candidate_centers: list[CenterRecord] = Field(default_factory=list)
    suggested_center: CenterRecord | None = None
    officer_candidates: list[StaffRecord] = Field(default_factory=list)
    suggested_officer: StaffRecord | None = None
    doctor_candidates: list[StaffRecord] = Field(default_factory=list)
    dispatch_allowed: Literal[False] = False


# These are fixed fragments, never supplied by the client.
CENTER_COLUMNS = """
    c.center_id, c.name, c.district, c.tehsil, c.address_text,
    c.active, c.is_test, c.verified_at, c.verification_source
"""
STAFF_COLUMNS = """
    s.staff_id, s.center_id, s.full_name, s.role, s.active, s.is_test,
    s.verified_at, s.verification_source,
    (NULLIF(btrim(s.official_email), '') IS NOT NULL) AS has_official_email,
    (NULLIF(btrim(s.official_phone), '') IS NOT NULL) AS has_official_phone
"""
CENTER_FILTER = {
    "official": """c.active AND NOT c.is_test AND c.verified_at IS NOT NULL
                   AND NULLIF(btrim(c.verification_source), '') IS NOT NULL
                   AND NULLIF(btrim(c.verified_by), '') IS NOT NULL""",
    "demo": "c.is_test AND NOT c.active AND c.verified_at IS NULL",
}
STAFF_FILTER = {
    "official": """s.active AND NOT s.is_test AND s.verified_at IS NOT NULL
                   AND NULLIF(btrim(s.verification_source), '') IS NOT NULL
                   AND NULLIF(btrim(s.verified_by), '') IS NOT NULL""",
    "demo": "s.is_test AND NOT s.active AND s.verified_at IS NULL",
}


def database_error(exc):
    logger.warning("Veterinary directory database operation failed: %s (SQLSTATE=%s)",
                   type(exc).__name__, getattr(exc, "sqlstate", None))
    return HTTPException(status_code=503, detail="Veterinary directory temporarily unavailable")


def begin_read_snapshot(cur):
    cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")


def center_by_id(cur, center_id: UUID, mode: Mode):
    cur.execute(
        f"SELECT {CENTER_COLUMNS} FROM public.veterinary_centers c "
        f"WHERE {CENTER_FILTER[mode]} AND c.center_id = %s",
        (center_id,),
    )
    return cur.fetchone()


def find_centers(cur, district: str, tehsil: str | None, mode: Mode):
    sql = (
        f"SELECT {CENTER_COLUMNS} FROM public.veterinary_centers c "
        f"WHERE {CENTER_FILTER[mode]} AND lower(btrim(c.district)) = lower(btrim(%s))"
    )
    params = [district]
    if tehsil:
        sql += " AND lower(btrim(c.tehsil)) = lower(btrim(%s))"
        params.append(tehsil)
    sql += " ORDER BY c.name, c.center_id LIMIT %s"
    params.append(LIMIT + 1)
    cur.execute(sql, tuple(params))
    rows = cur.fetchall()
    return rows[:LIMIT], len(rows) > LIMIT


def find_staff(cur, center_id: UUID, mode: Mode):
    # The center must also be eligible in the same directory mode.
    cur.execute(
        f"""
        SELECT {STAFF_COLUMNS}
        FROM public.veterinary_staff s
        JOIN public.veterinary_centers c ON c.center_id = s.center_id
        WHERE s.center_id = %s AND {STAFF_FILTER[mode]} AND {CENTER_FILTER[mode]}
        ORDER BY s.role, s.full_name, s.staff_id
        LIMIT %s
        """,
        (center_id, LIMIT + 1),
    )
    rows = cur.fetchall()
    return rows[:LIMIT], len(rows) > LIMIT


@router.get("/centers", response_model=CentersResponse)
def list_centers(
    district: LocationText,
    tehsil: Annotated[str | None, Query(max_length=200)] = None,
    mode: Mode = "official",
):
    """List verified official centers, or explicitly request isolated demo centers."""
    district = district.strip()
    tehsil = tehsil.strip() if tehsil else None
    if not district:
        raise HTTPException(422, "District must not be blank")
    try:
        with connect_db() as conn:
            with conn.cursor() as cur:
                begin_read_snapshot(cur)
                centers, truncated = find_centers(cur, district, tehsil, mode)
                result = CentersResponse(mode=mode, centers=centers, truncated=truncated)
        return result
    except (psycopg.Error, RuntimeError, ValueError) as exc:
        raise database_error(exc) from None


@router.get("/centers/{center_id}/staff", response_model=StaffResponse)
def list_center_staff(center_id: UUID, mode: Mode = "official"):
    """Return role-separated staff; never mix demo and official records."""
    try:
        with connect_db() as conn:
            with conn.cursor() as cur:
                begin_read_snapshot(cur)
                center = center_by_id(cur, center_id, mode)
                if center is None:
                    raise HTTPException(404, "Center not found in the selected directory mode")
                staff, truncated = find_staff(cur, center_id, mode)
                result = StaffResponse(mode=mode, center=center, staff=staff, truncated=truncated)
        return result
    except (psycopg.Error, RuntimeError, ValueError) as exc:
        raise database_error(exc) from None


@router.get("/cases/{tracking_id}/routing-preview", response_model=RoutingPreview)
def routing_preview(tracking_id: TrackingID, mode: Mode = "official"):
    """Preview a case's potential center and officer. All modes prohibit dispatch."""
    try:
        with connect_db() as conn:
            with conn.cursor() as cur:
                begin_read_snapshot(cur)
                cur.execute(
                    """
                    SELECT c.case_id, c.tracking_id, c.service_type, c.status,
                           l.district, l.tehsil
                    FROM public.service_cases c
                    LEFT JOIN public.farmer_locations l
                        ON l.farmer_id = c.farmer_id AND l.is_primary
                    WHERE c.tracking_id = %s
                    """,
                    (tracking_id,),
                )
                case = cur.fetchone()
                if case is None:
                    raise HTTPException(404, "Case not found")
                if case["service_type"] != "sick_animal":
                    raise HTTPException(409, "Case is not a sick animal request")
                if case["status"] != "routing":
                    raise HTTPException(409, "Internal case routing is not complete")

                district = (case["district"] or "").strip() or None
                tehsil = (case["tehsil"] or "").strip() or None
                base = dict(mode=mode, case_id=case["case_id"], tracking_id=case["tracking_id"],
                            case_status=case["status"], district=district, tehsil=tehsil)
                if not district:
                    return RoutingPreview(**base, status="needs_location",
                                          reason="A primary farmer district is required")

                # No distance estimates: only exact district/tehsil matching.
                # A district-only fallback is exposed solely for manual review.
                matches, truncated = find_centers(cur, district, tehsil, mode)
                if tehsil and not matches:
                    district_candidates, _ = find_centers(cur, district, None, mode)
                    if district_candidates:
                        return RoutingPreview(
                            **base, status="needs_location_review",
                            reason="No exact tehsil match; district candidates require manual review",
                            candidate_centers=district_candidates,
                        )
                if not matches:
                    return RoutingPreview(
                        **base,
                        status="no_verified_center" if mode == "official" else "no_demo_center",
                        reason="No center is available in the selected directory mode for this location",
                    )
                if not tehsil:
                    return RoutingPreview(
                        **base, status="needs_location_review",
                        reason="A tehsil is required before suggesting a specific center",
                        candidate_centers=matches,
                    )
                if truncated or len(matches) != 1:
                    return RoutingPreview(
                        **base, status="ambiguous_center",
                        reason="Multiple matching centers exist; a responsible reviewer must choose",
                        candidate_centers=matches,
                    )

                center = matches[0]
                staff, staff_truncated = find_staff(cur, center["center_id"], mode)
                # An administrator is not assumed to be an authorized officer.
                officers = [s for s in staff if s["role"] == "officer"
                            and (mode == "demo" or s["has_official_email"])]
                doctors = [s for s in staff if s["role"] == "doctor"]
                details = dict(candidate_centers=matches, suggested_center=center,
                               officer_candidates=officers, doctor_candidates=doctors)
                if staff_truncated or len(officers) > 1:
                    return RoutingPreview(
                        **base, **details, status="ambiguous_officer",
                        reason="Officer selection requires a responsible review",
                    )
                if not officers:
                    return RoutingPreview(
                        **base, **details, status="no_officer",
                        reason="No matching officer is available in the selected directory",
                    )
                return RoutingPreview(
                    **base, **details, suggested_officer=officers[0],
                    status="demo_match" if mode == "demo" else "review_required",
                    reason=(
                        "Synthetic directory match only; no actual facility or person is contacted"
                        if mode == "demo" else
                        "Potential official directory match only; consent and authorized recipient review are required"
                    ),
                )
    except (psycopg.Error, RuntimeError, ValueError) as exc:
        raise database_error(exc) from None
