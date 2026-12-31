"""PLDHE call session API, compatible with the existing PostgreSQL schema.

Every new conversation is assigned a database-generated session_id and caller_id.
A session can initially be anonymous and linked to a registered farmer later.
This is a localhost development API, not an authenticated public endpoint.
"""

import logging
import os
from datetime import datetime
from typing import Literal
from uuid import UUID

import psycopg
from psycopg.rows import dict_row
from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/sessions", tags=["Call Sessions"])


class SessionCreateRequest(BaseModel):
    farmer_id: UUID | None = None
    channel: Literal["android", "phone", "web"] = "android"


class SessionFarmerRequest(BaseModel):
    farmer_id: UUID


class SessionResponse(BaseModel):
    session_id: UUID
    caller_id: UUID
    farmer_id: UUID | None
    channel: Literal["android", "phone", "web"]
    started_at: datetime
    ended_at: datetime | None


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
    # Keep passwords, request data and internal database error details out of logs.
    logger.warning(
        "Call session database operation failed: %s (SQLSTATE=%s)",
        type(exc).__name__,
        getattr(exc, "sqlstate", None),
    )
    return HTTPException(
        status_code=503, detail="Call session service temporarily unavailable"
    )


@router.post("", response_model=SessionResponse, status_code=status.HTTP_201_CREATED)
def create_session(payload: SessionCreateRequest):
    """Start one conversation. PostgreSQL generates unique IDs and start time."""
    try:
        with connect_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO public.call_sessions (farmer_id, channel)
                    VALUES (%s, %s)
                    RETURNING session_id, caller_id, farmer_id, channel,
                              started_at, ended_at
                    """,
                    (payload.farmer_id, payload.channel),
                )
                result = SessionResponse(**cur.fetchone())
        return result
    except psycopg.errors.ForeignKeyViolation:
        raise HTTPException(status_code=404, detail="Farmer not found") from None
    except (psycopg.Error, RuntimeError, ValueError) as exc:
        raise database_error(exc) from None


@router.get("/{session_id}", response_model=SessionResponse)
def get_session(session_id: UUID):
    """Retrieve a conversation's current state."""
    try:
        with connect_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT session_id, caller_id, farmer_id, channel,
                           started_at, ended_at
                    FROM public.call_sessions
                    WHERE session_id = %s
                    """,
                    (session_id,),
                )
                row = cur.fetchone()
                if row is None:
                    raise HTTPException(status_code=404, detail="Session not found")
                result = SessionResponse(**row)
        return result
    except (psycopg.Error, RuntimeError, ValueError) as exc:
        raise database_error(exc) from None


@router.put("/{session_id}/farmer", response_model=SessionResponse)
def link_farmer(session_id: UUID, payload: SessionFarmerRequest):
    """Link an open, anonymous session to a registered farmer.

    Repeating the same association is safe. Reassigning a linked session to
    another farmer is prohibited.
    """
    try:
        with connect_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT session_id, caller_id, farmer_id, channel,
                           started_at, ended_at
                    FROM public.call_sessions
                    WHERE session_id = %s
                    FOR UPDATE
                    """,
                    (session_id,),
                )
                row = cur.fetchone()
                if row is None:
                    raise HTTPException(status_code=404, detail="Session not found")
                if row["farmer_id"] == payload.farmer_id:
                    return SessionResponse(**row)
                if row["farmer_id"] is not None:
                    raise HTTPException(status_code=409, detail="Session already belongs to another farmer")
                if row["ended_at"] is not None:
                    raise HTTPException(status_code=409, detail="Session has already ended")
                cur.execute(
                    """
                    UPDATE public.call_sessions
                    SET farmer_id = %s
                    WHERE session_id = %s
                    RETURNING session_id, caller_id, farmer_id, channel,
                              started_at, ended_at
                    """,
                    (payload.farmer_id, session_id),
                )
                result = SessionResponse(**cur.fetchone())
        return result
    except psycopg.errors.ForeignKeyViolation:
        raise HTTPException(status_code=404, detail="Farmer not found") from None
    except (psycopg.Error, RuntimeError, ValueError) as exc:
        raise database_error(exc) from None


@router.patch("/{session_id}/end", response_model=SessionResponse)
def end_session(session_id: UUID):
    """End a session using database time; retries preserve the original end time."""
    try:
        with connect_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE public.call_sessions
                    SET ended_at = COALESCE(ended_at, GREATEST(started_at, clock_timestamp()))
                    WHERE session_id = %s
                    RETURNING session_id, caller_id, farmer_id, channel,
                              started_at, ended_at
                    """,
                    (session_id,),
                )
                row = cur.fetchone()
                if row is None:
                    raise HTTPException(status_code=404, detail="Session not found")
                result = SessionResponse(**row)
        return result
    except (psycopg.Error, RuntimeError, ValueError) as exc:
        raise database_error(exc) from None
