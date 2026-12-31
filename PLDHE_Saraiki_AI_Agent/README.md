# PLDHE Saraiki AI Agent

Saraiki-first AI calling and complaint agent module of the Punjab Livestock Digital Health Ecosystem (PLDHE), final-year project of Syed Moeen Haider, University of Layyah.

## Contents

- `backend/` — FastAPI backend modules: farmer registration and location, call sessions, case tracking, automation jobs, veterinary directory and referrals, service details, conversational intake and handoff, farmer case status.
- `database/` — PostgreSQL setup scripts, run in numbered order (01 to 07).
- `n8n/` — n8n workflow exports: connection test, internal case router, demo service reports, veterinary referral, officer/doctor assignment, doctor response tracking.
- `start_backend.ps1` — Windows PowerShell start script.

## Configuration

Database credentials are read from environment variables, never hard-coded:

- `PLDHE_DB_PASSWORD` (required)
- `PLDHE_DB_HOST` (default `127.0.0.1`)
- `PLDHE_DB_PORT` (default `5432`)
- `PLDHE_DB_NAME` (default `pldhe_db`)
- `PLDHE_DB_USER` (default `pldhe_app`)
- `PLDHE_AUTOMATION_API_KEY` (for automation job endpoints)

## Run locally

1. Create the database and run the SQL files in `database/` in order.
2. Set the environment variables above.
3. Start the backend with `start_backend.ps1` on Windows, or run uvicorn against the main module in `backend/`.
4. Import the workflows in `n8n/` into n8n and point them at the backend.

## AI / LLM layer

The understanding layer (`backend/16_llm_client.py`, `backend/17_ai_intake.py`)
uses a **free cloud API — no heavy local model**:

- **Primary: Google Gemini 2.5 Flash** — best free option for Saraiki/Urdu
  understanding and strict JSON extraction. Free key, no credit card:
  https://aistudio.google.com/apikey (free quota is modest, roughly
  10 requests/min and ~250/day; exact limits show in AI Studio).
  Free-tier inputs may be used by Google to improve its products, so do
  not send sensitive personal data.
- **Fallback: Groq + Qwen3.8 27B** — free tier, very fast, strong Urdu.
  Free key: https://console.groq.com/keys
- OpenRouter free models and local Ollama models are also supported by
  changing `PLDHE_LLM_PROVIDER` — see `.env.example`.

Endpoints (send header `X-PLDHE-Automation-Key`):

- `GET /internal/ai/health` — provider, model, reachability
- `POST /internal/ai/extract` — `{"text": "meri gaye bimar hai..."}` returns
  structured JSON: service type, species, description, urgency, confidence,
  missing fields, and the next question to ask in Saraiki
- `POST /internal/ai/reply` — short spoken-style Saraiki/Urdu reply

The model never diagnoses or prescribes; sick animals are routed to a
veterinarian and service problems to a complaint.
