"""PLDHE farmer location API. Requires PLDHE_DB_* environment variables.

Register in 04_main.py with:
    app.include_router(import_module('backend.06_farmer_location').router)
"""
import logging
import os
from decimal import Decimal
from uuid import UUID

import psycopg
from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, Field, model_validator

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/farmers", tags=["Farmer Locations"])


class FarmerLocationRequest(BaseModel):
    address_text: str | None = Field(default=None, max_length=1000)
    village: str | None = Field(default=None, max_length=200)
    tehsil: str | None = Field(default=None, max_length=200)
    district: str | None = Field(default=None, max_length=200)
    province: str | None = Field(default="Punjab", max_length=200)
    latitude: Decimal | None = Field(default=None, ge=-90, le=90, decimal_places=6)
    longitude: Decimal | None = Field(default=None, ge=-180, le=180, decimal_places=6)
    is_primary: bool = True

    @model_validator(mode="after")
    def validate_location(self):
        if (self.latitude is None) != (self.longitude is None):
            raise ValueError("Provide both latitude and longitude, or neither")
        for field in ("address_text", "village", "tehsil", "district", "province"):
            value = getattr(self, field)
            if value is not None:
                value = value.strip()
                setattr(self, field, value or None)
        if not any((self.address_text, self.village, self.tehsil, self.district,
                    self.latitude is not None)):
            raise ValueError("Provide at least an address, village, tehsil, district, or GPS coordinates")
        return self


class FarmerLocationResponse(FarmerLocationRequest):
    location_id: UUID
    farmer_id: UUID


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
    )


@router.post("/{farmer_id}/locations", response_model=FarmerLocationResponse,
             status_code=status.HTTP_201_CREATED)
def add_farmer_location(farmer_id: UUID, payload: FarmerLocationRequest):
    """Save a location; serialize primary-location changes per farmer."""
    try:
        with connect_db() as conn:
            with conn.cursor() as cur:
                # Locks the farmer row so concurrent primary-location requests cannot race.
                cur.execute("SELECT farmer_id FROM farmers WHERE farmer_id = %s FOR UPDATE", (farmer_id,))
                if cur.fetchone() is None:
                    raise HTTPException(status_code=404, detail="Farmer not found")
                if payload.is_primary:
                    cur.execute(
                        "UPDATE farmer_locations SET is_primary = FALSE "
                        "WHERE farmer_id = %s AND is_primary = TRUE", (farmer_id,)
                    )
                cur.execute(
                    """INSERT INTO farmer_locations
                       (farmer_id, address_text, village, tehsil, district, province,
                        latitude, longitude, is_primary)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                       RETURNING location_id""",
                    (farmer_id, payload.address_text, payload.village, payload.tehsil,
                     payload.district, payload.province, payload.latitude,
                     payload.longitude, payload.is_primary),
                )
                location_id = cur.fetchone()[0]
        return FarmerLocationResponse(location_id=location_id, farmer_id=farmer_id,
                                      **payload.model_dump())
    except HTTPException:
        raise
    except (psycopg.Error, RuntimeError, ValueError):
        logger.exception("Farmer location database operation failed")
        raise HTTPException(status_code=503, detail="Farmer location service temporarily unavailable") from None
