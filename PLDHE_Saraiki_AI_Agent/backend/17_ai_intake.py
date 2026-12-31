"""PLDHE AI intake — LLM understanding layer for the Saraiki agent.

Endpoints (automation-key protected, same as the rest of the internal API):
    GET  /internal/ai/health   provider/model + reachability
    POST /internal/ai/extract  farmer utterance (Saraiki/Urdu/Roman Urdu)
                               -> structured JSON the state machine can use
    POST /internal/ai/reply    short spoken-style reply in Saraiki/Urdu

Safety rules baked into the prompts: the model never diagnoses, never
prescribes medicine or dosage, never invents facts the farmer did not say,
and routes sick animals to a veterinarian and service problems to a
complaint — exactly like the deterministic intake in 13_conversational_intake.
"""
from __future__ import annotations

from importlib import import_module
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

automation = import_module("backend.09_automation_jobs")
llm = import_module("backend.16_llm_client")
require_automation_key = automation.require_automation_key

router = APIRouter(
    prefix="/internal/ai",
    tags=["AI Intake (LLM)"],
    dependencies=[Depends(require_automation_key)],
)

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=4000)]
Language = Literal["skr", "ur", "roman"]


class RequestModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ExtractRequest(RequestModel):
    text: Text
    language_code: Language = "skr"


class ExtractResult(BaseModel):
    service_type: Literal["sick_animal", "vaccination", "complaint", "unknown"]
    animal_species: Literal["cattle", "buffalo", "sheep", "goat", "camel", "other", "unknown"]
    description: str
    vaccine_name: str | None = None
    urgency: Literal["emergency", "normal", "unknown"] = "unknown"
    confidence: float = Field(ge=0.0, le=1.0)
    missing_fields: list[str]
    next_question_saraiki: str | None = None
    provider: str
    model: str


class ReplyRequest(RequestModel):
    text: Text
    language_code: Language = "skr"
    context: str | None = None


class ReplyResult(BaseModel):
    reply: str
    provider: str
    model: str


EXTRACT_SYSTEM = """You are the understanding layer of PLDHE, a livestock helpline for Saraiki/Urdu-speaking farmers in Punjab, Pakistan.
The farmer may speak Saraiki, Urdu, or Roman Urdu. Extract ONLY what they actually said. Never invent facts, never diagnose, never suggest medicine.
Return ONLY a JSON object with exactly these keys:
{"service_type": "sick_animal"|"vaccination"|"complaint"|"unknown",
 "animal_species": "cattle"|"buffalo"|"sheep"|"goat"|"camel"|"other"|"unknown",
 "description": "short summary of the problem in simple Urdu",
 "vaccine_name": string or null,
 "urgency": "emergency"|"normal"|"unknown",
 "confidence": number between 0 and 1,
 "missing_fields": [names of still-needed fields among description, animal_species, vaccine_name],
 "next_question_saraiki": "one short polite question in Saraiki (Urdu script) asking for the first missing field, or null if nothing is missing"}
Rules: sick/injured animal -> sick_animal. Vaccination request or missed vaccination visit -> vaccination (or complaint if they are complaining about staff/service). Staff behaviour, missed doctor visit, service failure -> complaint. If unsure, service_type unknown and confidence below 0.5."""

REPLY_SYSTEM = """You are PLDHE's Saraiki voice assistant for livestock farmers in Punjab.
Reply in the same language the farmer used (Saraiki in Urdu script by default), in 1-3 short spoken sentences, warm and simple.
You may collect information and explain next steps (a veterinarian will be assigned, a complaint will be registered).
You must NEVER diagnose a disease, NEVER name medicine or dosage, and never promise a doctor's arrival time. For a sick animal, say the case is being sent to the veterinarian."""


@router.get("/health")
def ai_health():
    return llm.health()


@router.post("/extract", response_model=ExtractResult)
def extract(payload: ExtractRequest):
    try:
        data, provider, model = llm.chat_json([
            {"role": "system", "content": EXTRACT_SYSTEM},
            {"role": "user", "content": payload.text},
        ])
    except llm.LLMError as exc:
        raise HTTPException(503, f"LLM unavailable: {exc}") from exc
    data.setdefault("missing_fields", [])
    try:
        return ExtractResult(**data, provider=provider, model=model)
    except Exception as exc:  # model returned out-of-schema values
        raise HTTPException(502, "LLM returned an invalid extraction") from exc


@router.post("/reply", response_model=ReplyResult)
def reply(payload: ReplyRequest):
    user = payload.text if not payload.context else \
        f"Context: {payload.context}\nFarmer: {payload.text}"
    try:
        text, provider, model = llm.chat([
            {"role": "system", "content": REPLY_SYSTEM},
            {"role": "user", "content": user},
        ], temperature=0.4)
    except llm.LLMError as exc:
        raise HTTPException(503, f"LLM unavailable: {exc}") from exc
    return ReplyResult(reply=text.strip(), provider=provider, model=model)
