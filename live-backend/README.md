# PLDHE Live Backend
Merged FastAPI backend: 22 tables (18 Saraiki-agent + animals, vaccinations, helpline_calls, outbreak_alerts).
Automation (triage, dispatch, auto-assign, referral, outbreak check) runs in backend.
n8n workflows remain in repo; n8n is not hosted in this deployment.
Env: DATABASE_URL (Postgres), optional GEMINI_API_KEY (host env only, never commit).
Run: uvicorn api.index:app --host 0.0.0.0 --port $PORT
Health: /health
