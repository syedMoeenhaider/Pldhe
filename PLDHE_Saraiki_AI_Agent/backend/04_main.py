"""PLDHE Saraiki AI Agent API - local development application.

Run from the project root with start_backend.ps1, or:
    python -m uvicorn backend.04_main:app --host 127.0.0.1 --port 8001 --reload
"""
import os
from contextlib import asynccontextmanager
from importlib import import_module

import psycopg
from fastapi import FastAPI, HTTPException


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield


app = FastAPI(title="PLDHE Saraiki AI Agent API", version="0.1.0", lifespan=lifespan)

# Import numeric-prefixed modules through importlib.
app.include_router(import_module("backend.05_farmer_registration").router)
app.include_router(import_module("backend.06_farmer_location").router)
app.include_router(import_module("backend.07_call_session").router)
app.include_router(import_module("backend.08_case_tracking").router)
app.include_router(import_module("backend.09_automation_jobs").router)
app.include_router(import_module("backend.10_veterinary_directory").router)
app.include_router(import_module("backend.11_veterinary_referrals").router)
app.include_router(import_module("backend.12_service_details").router)
app.include_router(import_module("backend.13_conversational_intake").router)
app.include_router(import_module("backend.14_conversation_handoff").router)
app.include_router(import_module("backend.15_farmer_case_status").router)
app.include_router(import_module("backend.17_ai_intake").router)


def db_config() -> dict:
    password = os.getenv("PLDHE_DB_PASSWORD")
    if not password:
        raise RuntimeError("PLDHE_DB_PASSWORD is not set")
    return {
        "host": os.getenv("PLDHE_DB_HOST", "127.0.0.1"),
        "port": int(os.getenv("PLDHE_DB_PORT", "5432")),
        "dbname": os.getenv("PLDHE_DB_NAME", "pldhe_db"),
        "user": os.getenv("PLDHE_DB_USER", "pldhe_app"),
        "password": password,
        "connect_timeout": 5,
    }


@app.get("/health", tags=["System"])
def health():
    return {"status": "ok", "service": "pldhe-api", "version": "0.1.0"}


@app.get("/ready", tags=["System"])
def ready():
    try:
        with psycopg.connect(**db_config()) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT current_database(), current_user")
                database, user = cur.fetchone()
                cur.execute(
                    "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public'"
                )
                table_count = cur.fetchone()[0]
    except (psycopg.Error, RuntimeError, ValueError):
        raise HTTPException(status_code=503, detail="Database unavailable") from None
    return {"status": "ready", "database": database, "database_user": user, "tables": table_count}
