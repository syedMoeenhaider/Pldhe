"""PLDHE case intake and tracking API for the existing 13-table schema.

Creates an internal case, its initial status history, relevant service-specific
record, and one durable routing job in a single PostgreSQL transaction.
The job is queued only; no external notification or submission occurs here.
Local development only: this router is not an authenticated public API.
"""

import logging
import os
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

import psycopg
from psycopg.rows import dict_row
from fastapi import APIRouter, HTTPException, Path, Response, status
from pydantic import BaseModel, ConfigDict, StringConstraints

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/cases", tags=["Case Tracking"])

ServiceType = Literal["sick_animal", "vaccination", "complaint"]
Description = Annotated[str, StringConstraints(
    strip_whitespace=True, min_length=3, max_length=4000
)]
TrackingID = Annotated[str, Path(min_length=1, max_length=100)]


class CaseCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_id: UUID
    service_type: ServiceType
    description: Description
    # Generate once per logical request and reuse on retries.
    idempotency_key: UUID


class CaseResponse(BaseModel):
    case_id: UUID
    tracking_id: str
    farmer_id: UUID
    session_id: UUID | None
    service_type: ServiceType
    description: str
    status: str
    created_at: datetime
    updated_at: datetime
    closed_at: datetime | None


class StatusHistoryResponse(BaseModel):
    old_status: str | None
    new_status: str
    changed_by: str
    reason: str | None
    created_at: datetime


class RoutingJobResponse(BaseModel):
    job_id: UUID
    workflow_type: str
    status: str
    attempts: int
    created_at: datetime
    updated_at: datetime


class CaseTrackingResponse(BaseModel):
    case: CaseResponse
    history: list[StatusHistoryResponse]
    jobs: list[RoutingJobResponse]


def connect_db():
    password = os.getenv("PLDHE_DB_PASSWORD")
    if not password:
        raise RuntimeError("PLDHE_DB_PASSWORD is not configured")
    return psycopg.connect(
        host=os.getenv("PLDHE_DB_HOST", "127.0.0.1"),
        port=int(os.getenv("PLDHE_DB_PORT", "5432")),
        dbname=os.getenv("PLDHE_DB_NAME", "pldhe_db"),
        user=os.getenv("PLDHE_DB_USER", "pldhe_app"),
        password=password,
        connect_timeout=5,
        row_factory=dict_row,
    )


def database_error(exc: Exception) -> HTTPException:
    logger.warning(
        "Case tracking database operation failed: %s (SQLSTATE=%s)",
        type(exc).__name__,
        getattr(exc, "sqlstate", None),
    )
    return HTTPException(status_code=503, detail="Case tracking service temporarily unavailable")


@router.post("", response_model=CaseResponse, status_code=status.HTTP_201_CREATED,
             responses={200: {"model": CaseResponse, "description": "Existing case returned on retry"},
                        404: {"description": "Session not found"},
                        409: {"description": "Conflicting request or unavailable session"}})
def create_case(payload: CaseCreateRequest, response: Response):
    """Register a case against an active session linked to a farmer."""
    key = str(payload.idempotency_key)
    try:
        with connect_db() as conn:
            with conn.cursor() as cur:
                # Serialize concurrent submissions with the same idempotency key.
                # The existing UNIQUE constraint remains the persistent safeguard.
                cur.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s::text, 0::bigint))",
                    (key,),
                )
                cur.execute(
                    """
                    SELECT case_id, tracking_id, farmer_id, session_id, service_type,
                           description, status, created_at, updated_at, closed_at
                    FROM public.service_cases
                    WHERE idempotency_key = %s
                    """,
                    (key,),
                )
                existing = cur.fetchone()
                if existing is not None:
                    if (existing["session_id"] != payload.session_id
                            or existing["service_type"] != payload.service_type
                            or existing["description"] != payload.description):
                        raise HTTPException(
                            status_code=409,
                            detail="Idempotency key was already used for a different request",
                        )
                    response.status_code = status.HTTP_200_OK
                    return CaseResponse(**existing)

                # Derive the farmer from the session, rather than trusting a
                # caller-supplied farmer ID. Lock it against concurrent closure.
                cur.execute(
                    """
                    SELECT farmer_id, ended_at
                    FROM public.call_sessions
                    WHERE session_id = %s
                    FOR UPDATE
                    """,
                    (payload.session_id,),
                )
                session = cur.fetchone()
                if session is None:
                    raise HTTPException(status_code=404, detail="Session not found")
                if session["farmer_id"] is None:
                    raise HTTPException(status_code=409, detail="Link a farmer before creating a case")
                if session["ended_at"] is not None:
                    raise HTTPException(status_code=409, detail="Session has already ended")

                # IDs, timestamps and initial status use the database defaults.
                cur.execute(
                    """
                    INSERT INTO public.service_cases
                        (farmer_id, session_id, service_type, description, idempotency_key)
                    VALUES (%s, %s, %s, %s, %s)
                    RETURNING case_id, tracking_id, farmer_id, session_id, service_type,
                              description, status, created_at, updated_at, closed_at
                    """,
                    (session["farmer_id"], payload.session_id, payload.service_type,
                     payload.description, key),
                )
                case_row = cur.fetchone()
                case_id = case_row["case_id"]

                cur.execute(
                    """
                    INSERT INTO public.case_status_history
                        (case_id, old_status, new_status, changed_by, reason)
                    VALUES (%s, NULL, %s, %s, %s)
                    """,
                    (case_id, case_row["status"], "system", "Case received by intake API"),
                )

                # Create only the appropriate subtype; no external information is guessed.
                if payload.service_type == "complaint":
                    cur.execute(
                        "INSERT INTO public.government_complaints (case_id) VALUES (%s)",
                        (case_id,),
                    )
                elif payload.service_type == "vaccination":
                    cur.execute(
                        "INSERT INTO public.vaccination_requests (case_id) VALUES (%s)",
                        (case_id,),
                    )

                # Durable internal handoff for the future routing worker.
                cur.execute(
                    """
                    INSERT INTO public.automation_jobs
                        (case_id, workflow_type, idempotency_key)
                    VALUES (%s, %s, %s)
                    """,
                    (case_id, "route_case", f"case:{case_id}:route_case"),
                )
                result = CaseResponse(**case_row)
        return result
    except (psycopg.Error, RuntimeError, ValueError) as exc:
        raise database_error(exc) from None


@router.get("/{tracking_id}", response_model=CaseTrackingResponse,
            responses={404: {"description": "Tracking ID not found"}})
def get_case(tracking_id: TrackingID):
    """Return the current case, its recorded status history and internal jobs."""
    try:
        with connect_db() as conn:
            with conn.cursor() as cur:
                # Make all three reads share one database snapshot.
                cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                cur.execute(
                    """
                    SELECT case_id, tracking_id, farmer_id, session_id, service_type,
                           description, status, created_at, updated_at, closed_at
                    FROM public.service_cases
                    WHERE tracking_id = %s
                    """,
                    (tracking_id,),
                )
                case_row = cur.fetchone()
                if case_row is None:
                    raise HTTPException(status_code=404, detail="Case not found")
                case_id = case_row["case_id"]
                cur.execute(
                    """
                    SELECT old_status, new_status, changed_by, reason, created_at
                    FROM public.case_status_history
                    WHERE case_id = %s
                    ORDER BY created_at, history_id
                    """,
                    (case_id,),
                )
                history = cur.fetchall()
                cur.execute(
                    """
                    SELECT job_id, workflow_type, status, attempts, created_at, updated_at
                    FROM public.automation_jobs
                    WHERE case_id = %s
                    ORDER BY created_at, job_id
                    """,
                    (case_id,),
                )
                jobs = cur.fetchall()
                result = CaseTrackingResponse(case=case_row, history=history, jobs=jobs)
        return result
    except (psycopg.Error, RuntimeError, ValueError) as exc:
        raise database_error(exc) from None
