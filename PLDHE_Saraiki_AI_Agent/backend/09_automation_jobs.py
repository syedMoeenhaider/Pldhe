"""PLDHE authenticated internal automation worker API.

Claims one routing job with a 120-second lease. A successful completion is
only an internal routing decision, never evidence of external dispatch.
Requires migration 03_automation_queue_upgrade.sql.

The existing local-only farmer-facing routes are not authenticated by this
module. Do not expose the development application publicly.
"""

import logging
import os
import secrets
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

import psycopg
from psycopg.rows import dict_row
from fastapi import APIRouter, Depends, HTTPException, Security
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, ConfigDict

logger = logging.getLogger(__name__)
LEASE_SECONDS = 120
SERVICE_ROUTES = {
    "sick_animal": "veterinary",
    "vaccination": "vaccination",
    "complaint": "complaint",
}
Route = Literal["veterinary", "vaccination", "complaint"]
ReasonCode = Literal["workflow_error", "temporary_failure", "routing_error"]
api_key_scheme = APIKeyHeader(
    name="X-PLDHE-Automation-Key", scheme_name="PLDHEAutomationKey", auto_error=False
)


def require_automation_key(provided: Annotated[str | None, Security(api_key_scheme)]):
    expected = os.getenv("PLDHE_AUTOMATION_API_KEY", "")
    if len(expected) < 32:
        raise HTTPException(status_code=503, detail="Automation authentication is not configured")
    if provided is None or not secrets.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(status_code=401, detail="Invalid or missing automation key")


router = APIRouter(
    prefix="/internal/automation",
    tags=["Automation Jobs"],
    dependencies=[Depends(require_automation_key)],
)


class ClaimedJob(BaseModel):
    job_id: UUID
    case_id: UUID
    tracking_id: str
    service_type: Literal["sick_animal", "vaccination", "complaint"]
    workflow_type: Literal["route_case"]
    status: Literal["running"]
    lease_token: UUID
    lease_expires_at: datetime
    attempts: int
    max_attempts: int


class ClaimResponse(BaseModel):
    job: ClaimedJob | None


class CompleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    lease_token: UUID
    route: Route


class FailRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    lease_token: UUID
    reason_code: ReasonCode


class JobResult(BaseModel):
    job_id: UUID
    case_id: UUID
    status: str
    attempts: int
    max_attempts: int
    result_code: str | None
    available_at: datetime
    completed_at: datetime | None
    last_error: str | None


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
    logger.warning("Automation database operation failed: %s (SQLSTATE=%s)",
                   type(exc).__name__, getattr(exc, "sqlstate", None))
    return HTTPException(503, "Automation service temporarily unavailable")


def transition_case(cur, case_id: UUID, new_status: str, reason: str, *, strict: bool = False):
    """Update a case and its audit trail inside the caller's transaction."""
    cur.execute("SELECT status FROM public.service_cases WHERE case_id = %s FOR UPDATE", (case_id,))
    row = cur.fetchone()
    if row is None:
        raise HTTPException(404, "Case not found")
    previous = row["status"]
    if previous == new_status:
        return
    if previous not in {"received", "routing"}:
        if strict:
            raise HTTPException(409, "Case is no longer eligible for routing")
        return
    cur.execute(
        "UPDATE public.service_cases SET status = %s, updated_at = clock_timestamp() WHERE case_id = %s",
        (new_status, case_id),
    )
    cur.execute(
        """
        INSERT INTO public.case_status_history
            (case_id, old_status, new_status, changed_by, reason)
        VALUES (%s, %s, %s, %s, %s)
        """,
        (case_id, previous, new_status, "n8n_worker", reason),
    )


def reap_exhausted(cur):
    """Fail a bounded number of expired/exhausted jobs without double-claiming."""
    cur.execute(
        """
        WITH exhausted AS (
            SELECT job_id
            FROM public.automation_jobs
            WHERE workflow_type = 'route_case'
              AND attempts >= max_attempts
              AND (
                (status IN ('queued', 'retrying') AND available_at <= clock_timestamp())
                OR (status = 'running' AND lease_expires_at <= clock_timestamp())
              )
            ORDER BY created_at, job_id
            LIMIT 50
            FOR UPDATE SKIP LOCKED
        )
        UPDATE public.automation_jobs AS j
        SET status = 'failed',
            result_code = NULL,
            last_error = 'attempt_limit_reached',
            lease_expires_at = NULL,
            completed_at = clock_timestamp(),
            updated_at = clock_timestamp()
        FROM exhausted
        WHERE j.job_id = exhausted.job_id
        RETURNING j.case_id
        """
    )
    exhausted_cases = cur.fetchall()
    for row in exhausted_cases:
        transition_case(cur, row["case_id"], "failed", "Internal routing attempt limit reached")


def lock_job(cur, job_id: UUID):
    cur.execute(
        """
        SELECT j.job_id, j.case_id, j.status, j.attempts, j.max_attempts,
               j.lease_token, j.lease_expires_at, j.result_code, j.available_at,
               j.completed_at, j.last_error, c.service_type
        FROM public.automation_jobs AS j
        JOIN public.service_cases AS c ON c.case_id = j.case_id
        WHERE j.job_id = %s AND j.workflow_type = 'route_case'
        FOR UPDATE OF j
        """,
        (job_id,),
    )
    row = cur.fetchone()
    if row is None:
        raise HTTPException(404, "Routing job not found")
    return row


@router.get("/health")
def automation_health():
    """Read queue counts only; do not claim work."""
    try:
        with connect_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT status, count(*) AS count
                    FROM public.automation_jobs
                    WHERE workflow_type = 'route_case'
                    GROUP BY status
                    """
                )
                counts = {s: 0 for s in ("queued", "running", "retrying", "succeeded", "failed")}
                for row in cur.fetchall():
                    counts[row["status"]] = row["count"]
        return {"status": "ok", "queue": counts, "lease_seconds": LEASE_SECONDS}
    except (psycopg.Error, RuntimeError, ValueError) as exc:
        raise database_error(exc) from None


@router.post("/jobs/claim", response_model=ClaimResponse)
def claim_job():
    """Claim one eligible job, or return job:null when the queue is empty."""
    try:
        with connect_db() as conn:
            with conn.cursor() as cur:
                reap_exhausted(cur)
                # Row-level locking and a new lease token fence off concurrent workers.
                cur.execute(
                    """
                    WITH candidate AS (
                        SELECT j.job_id, c.tracking_id, c.service_type
                        FROM public.automation_jobs AS j
                        JOIN public.service_cases AS c ON c.case_id = j.case_id
                        WHERE j.workflow_type = 'route_case'
                          AND c.status IN ('received', 'routing')
                          AND j.attempts < j.max_attempts
                          AND (
                            (j.status IN ('queued', 'retrying')
                             AND j.available_at <= clock_timestamp())
                            OR (j.status = 'running'
                                AND j.lease_expires_at <= clock_timestamp())
                          )
                        ORDER BY
                            CASE WHEN j.status = 'running'
                                 THEN j.lease_expires_at ELSE j.available_at END,
                            j.created_at, j.job_id
                        LIMIT 1
                        FOR UPDATE OF j SKIP LOCKED
                    )
                    UPDATE public.automation_jobs AS j
                    SET status = 'running',
                        attempts = j.attempts + 1,
                        lease_token = gen_random_uuid(),
                        lease_expires_at = clock_timestamp() + (%s * interval '1 second'),
                        completed_at = NULL,
                        result_code = NULL,
                        last_error = NULL,
                        updated_at = clock_timestamp()
                    FROM candidate
                    WHERE j.job_id = candidate.job_id
                    RETURNING j.job_id, j.case_id, candidate.tracking_id,
                              candidate.service_type, j.workflow_type, j.status,
                              j.lease_token, j.lease_expires_at, j.attempts, j.max_attempts
                    """,
                    (LEASE_SECONDS,),
                )
                row = cur.fetchone()
                result = ClaimResponse(job=ClaimedJob(**row) if row else None)
        return result
    except (psycopg.Error, RuntimeError, ValueError) as exc:
        raise database_error(exc) from None


@router.post("/jobs/{job_id}/complete", response_model=JobResult)
def complete_job(job_id: UUID, payload: CompleteRequest):
    """Record only the validated internal routing result; never send a message."""
    try:
        with connect_db() as conn:
            with conn.cursor() as cur:
                job = lock_job(cur, job_id)
                if payload.route != SERVICE_ROUTES.get(job["service_type"]):
                    raise HTTPException(409, "Route does not match case service type")
                if (job["status"] == "succeeded" and job["lease_token"] == payload.lease_token
                        and job["result_code"] == payload.route):
                    return JobResult(**job)
                if job["status"] != "running" or job["lease_token"] != payload.lease_token:
                    raise HTTPException(409, "Invalid or stale job lease")

                # Check expiration at the actual update, using the database clock.
                cur.execute(
                    """
                    UPDATE public.automation_jobs
                    SET status = 'succeeded', result_code = %s,
                        lease_expires_at = NULL, completed_at = clock_timestamp(),
                        last_error = NULL, updated_at = clock_timestamp()
                    WHERE job_id = %s AND lease_token = %s AND status = 'running'
                      AND lease_expires_at > clock_timestamp()
                    RETURNING job_id, case_id, status, attempts, max_attempts,
                              result_code, available_at, completed_at, last_error
                    """,
                    (payload.route, job_id, payload.lease_token),
                )
                row = cur.fetchone()
                if row is None:
                    raise HTTPException(409, "Job lease has expired")
                transition_case(
                    cur, row["case_id"], "routing",
                    f"Internal route selected: {payload.route}; external dispatch not performed",
                    strict=True,
                )
                result = JobResult(**row)
        return result
    except (psycopg.Error, RuntimeError, ValueError) as exc:
        raise database_error(exc) from None


@router.post("/jobs/{job_id}/fail", response_model=JobResult)
def fail_job(job_id: UUID, payload: FailRequest):
    """Retry with bounded backoff, or mark an exhausted routing job failed."""
    try:
        with connect_db() as conn:
            with conn.cursor() as cur:
                job = lock_job(cur, job_id)
                if (job["status"] in {"retrying", "failed"}
                        and job["lease_token"] == payload.lease_token
                        and job["last_error"] == payload.reason_code):
                    return JobResult(**job)
                if job["status"] != "running" or job["lease_token"] != payload.lease_token:
                    raise HTTPException(409, "Invalid or stale job lease")

                terminal = job["attempts"] >= job["max_attempts"]
                new_status = "failed" if terminal else "retrying"
                delay_seconds = 0 if terminal else min(300, 5 * (2 ** min(max(job["attempts"] - 1, 0), 6)))
                cur.execute(
                    """
                    UPDATE public.automation_jobs
                    SET status = %s, last_error = %s, result_code = NULL,
                        available_at = clock_timestamp() + (%s * interval '1 second'),
                        lease_expires_at = NULL,
                        completed_at = CASE WHEN %s THEN clock_timestamp() ELSE NULL END,
                        updated_at = clock_timestamp()
                    WHERE job_id = %s AND lease_token = %s AND status = 'running'
                      AND lease_expires_at > clock_timestamp()
                    RETURNING job_id, case_id, status, attempts, max_attempts,
                              result_code, available_at, completed_at, last_error
                    """,
                    (new_status, payload.reason_code, delay_seconds, terminal, job_id, payload.lease_token),
                )
                row = cur.fetchone()
                if row is None:
                    raise HTTPException(409, "Job lease has expired")
                if terminal:
                    transition_case(cur, row["case_id"], "failed", "Internal routing attempt limit reached")
                result = JobResult(**row)
        return result
    except (psycopg.Error, RuntimeError, ValueError) as exc:
        raise database_error(exc) from None
