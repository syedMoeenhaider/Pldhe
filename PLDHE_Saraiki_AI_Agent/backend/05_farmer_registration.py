"""PLDHE farmer registration API router.

Add to backend/04_main.py after app creation:
    from importlib import import_module
    app.include_router(import_module("backend.05_farmer_registration").router)

Requires: fastapi, psycopg[binary], pydantic (installed with FastAPI).
Database credentials come from PLDHE_DB_* environment variables.
"""

import os
import re
from uuid import UUID

import psycopg
from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, Field, field_validator

router = APIRouter(prefix="/farmers", tags=["Farmers"])

_PHONE_PATTERN = re.compile(r"^\+[1-9][0-9]{7,14}$")


class FarmerRegistrationRequest(BaseModel):
    full_name: str | None = Field(default=None, max_length=200)
    preferred_language: str = Field(default="skr", min_length=2, max_length=20)
    phone_e164: str

    @field_validator("full_name")
    @classmethod
    def normalize_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        return value or None

    @field_validator("preferred_language")
    @classmethod
    def normalize_language(cls, value: str) -> str:
        return value.strip().lower()

    @field_validator("phone_e164")
    @classmethod
    def validate_phone(cls, value: str) -> str:
        value = value.strip()
        if not _PHONE_PATTERN.fullmatch(value):
            raise ValueError("Use E.164 format, for example +923001234567")
        return value


class FarmerRegistrationResponse(BaseModel):
    farmer_id: UUID
    contact_id: UUID
    full_name: str | None
    preferred_language: str
    phone_e164: str
    is_primary: bool


def database_connection() -> psycopg.Connection:
    password = os.getenv("PLDHE_DB_PASSWORD")
    if not password:
        raise RuntimeError("PLDHE_DB_PASSWORD environment variable is missing")
    return psycopg.connect(
        host=os.getenv("PLDHE_DB_HOST", "127.0.0.1"),
        port=int(os.getenv("PLDHE_DB_PORT", "5432")),
        dbname=os.getenv("PLDHE_DB_NAME", "pldhe_db"),
        user=os.getenv("PLDHE_DB_USER", "pldhe_app"),
        password=password,
        connect_timeout=5,
    )


@router.post("", response_model=FarmerRegistrationResponse, status_code=status.HTTP_201_CREATED)
def register_farmer(payload: FarmerRegistrationRequest) -> FarmerRegistrationResponse:
    """Create a farmer and their primary contact atomically.

    A phone number is NOT globally unique in the existing schema. This endpoint
    creates a new farmer each time; deduplication/verification is a later feature.
    """
    try:
        with database_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO farmers (full_name, preferred_language)
                    VALUES (%s, %s)
                    RETURNING farmer_id
                    """,
                    (payload.full_name, payload.preferred_language),
                )
                farmer_id = cur.fetchone()[0]
                cur.execute(
                    """
                    INSERT INTO farmer_contacts (farmer_id, phone_e164, is_primary)
                    VALUES (%s, %s, TRUE)
                    RETURNING contact_id
                    """,
                    (farmer_id, payload.phone_e164),
                )
                contact_id = cur.fetchone()[0]
        return FarmerRegistrationResponse(
            farmer_id=farmer_id,
            contact_id=contact_id,
            full_name=payload.full_name,
            preferred_language=payload.preferred_language,
            phone_e164=payload.phone_e164,
            is_primary=True,
        )
    except (psycopg.Error, RuntimeError, ValueError):
        # Do not expose database credentials or internal errors in API responses.
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Farmer registration is temporarily unavailable",
        ) from None
