"""PLDHE live backend — merged schema (Backend B 18 tables + Backend A animals/
vaccinations/helpline_calls/outbreak_alerts = 22 tables), FastAPI + SQLAlchemy.
Automation (triage, dispatch, auto-assign, referral, outbreak check) runs in
this backend; n8n workflow JSONs stay in repo, n8n itself is not hosted here.
Gemini is used only if GEMINI_API_KEY env is set on the host; otherwise a
labelled rule-based fallback answers extract/reply. No diagnosis/medicine advice.
"""
import os, re, secrets, uuid
from datetime import date, datetime, timezone, timedelta
from typing import Optional, List

import json as _json, urllib.request
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
try:
    from mangum import Mangum
except Exception:
    Mangum=None
from pydantic import BaseModel
from sqlalchemy import (JSON, Boolean, Column, Date, DateTime, Float, ForeignKey,
                        Integer, String, Text, create_engine, func, select)
from sqlalchemy.dialects.postgresql import JSONB as _JSONB, UUID as _UUID
JSONB = _JSONB().with_variant(JSON(), "sqlite")
UUID = _UUID
from sqlalchemy.orm import declarative_base, sessionmaker
from sqlalchemy.pool import NullPool

DATABASE_URL = os.environ.get("DATABASE_URL", "sqlite:////tmp/pldhe.db")
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql+psycopg2://", 1)
elif DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = DATABASE_URL.replace("postgresql://", "postgresql+psycopg2://", 1)
engine = create_engine(DATABASE_URL, poolclass=NullPool, pool_pre_ping=True)
Session = sessionmaker(bind=engine, expire_on_commit=False)
Base = declarative_base()
def uid(): return Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
def now(): return datetime.now(timezone.utc)
def ts(): return Column(DateTime(timezone=True), default=now)

class Farmer(Base):
    __tablename__ = "farmers"
    id = uid(); full_name = Column(String(120), nullable=False)
    cnic = Column(String(20)); preferred_language = Column(String(10), default="saraiki")
    is_test = Column(Boolean, default=False); created_at = ts()
class FarmerContact(Base):
    __tablename__ = "farmer_contacts"
    id = uid(); farmer_id = Column(UUID(as_uuid=True), ForeignKey("farmers.id"), index=True)
    phone_e164 = Column(String(20), unique=True, index=True); is_primary = Column(Boolean, default=True)
    verified_at = Column(DateTime(timezone=True)); created_at = ts()
class FarmerLocation(Base):
    __tablename__ = "farmer_locations"
    id = uid(); farmer_id = Column(UUID(as_uuid=True), ForeignKey("farmers.id"), index=True)
    address_text = Column(String(300)); village = Column(String(200)); tehsil = Column(String(100))
    district = Column(String(100), default="Layyah"); province = Column(String(60), default="Punjab")
    latitude = Column(Float); longitude = Column(Float); is_primary = Column(Boolean, default=True)
class CallSession(Base):
    __tablename__ = "call_sessions"
    id = uid(); caller_id = Column(String(60), unique=True, index=True)
    farmer_id = Column(UUID(as_uuid=True), ForeignKey("farmers.id"), nullable=True)
    channel = Column(String(30), default="app_voice"); started_at = ts(); ended_at = Column(DateTime(timezone=True))
class ServiceCase(Base):
    __tablename__ = "service_cases"
    id = uid(); tracking_id = Column(String(40), unique=True, index=True)
    farmer_id = Column(UUID(as_uuid=True), ForeignKey("farmers.id"), index=True)
    session_id = Column(UUID(as_uuid=True), ForeignKey("call_sessions.id"), nullable=True)
    animal_id = Column(UUID(as_uuid=True), ForeignKey("animals.id"), nullable=True)
    service_type = Column(String(30), nullable=False)  # sick_animal|vaccination|complaint
    description = Column(Text); transcript_original = Column(Text); transcript_language = Column(String(10))
    symptoms_detected = Column(JSONB); suspected_disease = Column(String(120))
    suspected_disease_ur = Column(String(120)); risk_level = Column(String(20), index=True)
    triage_confidence = Column(Float); triage_explanation = Column(Text)
    dispatch_path = Column(String(30)); status = Column(String(40), default="RECEIVED", index=True)
    tehsil_resolved = Column(String(100)); village_text = Column(String(200))
    address_professional = Column(String(300)); farmer_consent = Column(Boolean)
    assigned_staff_id = Column(UUID(as_uuid=True), ForeignKey("veterinary_staff.id"), nullable=True)
    complaint_tracking_no = Column(String(40), index=True)
    idempotency_key = Column(String(80), unique=True, nullable=True)
    created_at = ts(); updated_at = Column(DateTime(timezone=True), default=now, onupdate=now)
class CaseStatusHistory(Base):
    __tablename__ = "case_status_history"
    id = uid(); case_id = Column(UUID(as_uuid=True), ForeignKey("service_cases.id"), index=True)
    old_status = Column(String(40)); new_status = Column(String(40)); changed_by = Column(String(60))
    reason = Column(Text); created_at = ts()
class AutomationJob(Base):
    __tablename__ = "automation_jobs"
    id = uid(); case_id = Column(UUID(as_uuid=True), ForeignKey("service_cases.id"), nullable=True, index=True)
    workflow_type = Column(String(60)); status = Column(String(20), default="pending", index=True)
    attempts = Column(Integer, default=0); max_attempts = Column(Integer, default=3)
    lease_token = Column(String(60)); lease_expires_at = Column(DateTime(timezone=True))
    result = Column(Text); created_at = ts(); completed_at = Column(DateTime(timezone=True))
class Notification(Base):
    __tablename__ = "notifications"
    id = uid(); case_id = Column(UUID(as_uuid=True), ForeignKey("service_cases.id"), nullable=True, index=True)
    recipient_type = Column(String(30)); recipient_ref = Column(String(120)); channel = Column(String(30), default="in_app")
    message = Column(Text); delivery_status = Column(String(30), default="in_app_only_no_sms_provider")
    provider_reference = Column(String(80)); created_at = ts()
class VaccinationRequest(Base):
    __tablename__ = "vaccination_requests"
    id = uid(); case_id = Column(UUID(as_uuid=True), ForeignKey("service_cases.id"), unique=True)
    animal_species = Column(String(30)); vaccine_name = Column(String(120))
    last_vaccination_date = Column(Date); verified_guidance_source = Column(String(200))
class GovernmentComplaint(Base):
    __tablename__ = "government_complaints"
    id = uid(); case_id = Column(UUID(as_uuid=True), ForeignKey("service_cases.id"), unique=True)
    authority_name = Column(String(160)); submission_channel = Column(String(80))
    official_reference = Column(String(80)); submission_status = Column(String(40), default="draft_not_submitted")
class VeterinaryCenter(Base):
    __tablename__ = "veterinary_centers"
    id = uid(); name = Column(String(200), nullable=False); district = Column(String(100), default="Layyah")
    tehsil = Column(String(100), index=True); official_email = Column(String(160)); official_phone = Column(String(30))
    active = Column(Boolean, default=True); verified_at = Column(DateTime(timezone=True)); created_at = ts()
class VeterinaryStaff(Base):
    __tablename__ = "veterinary_staff"
    id = uid(); center_id = Column(UUID(as_uuid=True), ForeignKey("veterinary_centers.id"), nullable=True)
    role = Column(String(40), default="doctor"); full_name = Column(String(120), nullable=False)
    phone = Column(String(20), index=True); tehsil = Column(String(100), index=True)
    specialty = Column(String(120)); active = Column(Boolean, default=True)
    verification = Column(String(40), default="demo_unverified"); created_at = ts()
class VeterinaryReferral(Base):
    __tablename__ = "veterinary_referrals"
    id = uid(); case_id = Column(UUID(as_uuid=True), ForeignKey("service_cases.id"), index=True)
    center_id = Column(UUID(as_uuid=True), ForeignKey("veterinary_centers.id"), nullable=True)
    officer_staff_id = Column(UUID(as_uuid=True), ForeignKey("veterinary_staff.id"), nullable=True)
    status = Column(String(40), default="awaiting_officer_review"); officer_decided_at = Column(DateTime(timezone=True))
    created_at = ts()
class DoctorAssignment(Base):
    __tablename__ = "doctor_assignments"
    id = uid(); case_id = Column(UUID(as_uuid=True), ForeignKey("service_cases.id"), index=True)
    staff_id = Column(UUID(as_uuid=True), ForeignKey("veterinary_staff.id"), index=True)
    referral_id = Column(UUID(as_uuid=True), ForeignKey("veterinary_referrals.id"), nullable=True)
    status = Column(String(40), default="assigned"); assigned_at = ts()
    responded_at = Column(DateTime(timezone=True)); completed_at = Column(DateTime(timezone=True))
class ReferralEvent(Base):
    __tablename__ = "veterinary_referral_events"
    id = uid(); referral_id = Column(UUID(as_uuid=True), ForeignKey("veterinary_referrals.id"), nullable=True)
    assignment_id = Column(UUID(as_uuid=True), ForeignKey("doctor_assignments.id"), nullable=True)
    event_type = Column(String(60)); old_status = Column(String(40)); new_status = Column(String(40))
    actor_role = Column(String(40)); created_at = ts()
class ConversationIntake(Base):
    __tablename__ = "conversation_intakes"
    id = uid(); session_id = Column(UUID(as_uuid=True), ForeignKey("call_sessions.id"), unique=True, nullable=True)
    service_type = Column(String(30)); state = Column(String(40), default="select_service")
    draft_description = Column(Text); version = Column(Integer, default=1)
    report_revision = Column(Integer, default=0)
    case_id = Column(UUID(as_uuid=True), ForeignKey("service_cases.id"), nullable=True); created_at = ts()
class ConversationVaccinationDetail(Base):
    __tablename__ = "conversation_vaccination_details"
    intake_id = Column(UUID(as_uuid=True), ForeignKey("conversation_intakes.id"), primary_key=True)
    vaccine_name = Column(String(120)); last_vaccination_date = Column(Date)
class ConversationIntakeEvent(Base):
    __tablename__ = "conversation_intake_events"
    id = uid(); intake_id = Column(UUID(as_uuid=True), ForeignKey("conversation_intakes.id"), index=True)
    request_id = Column(String(80), unique=True, nullable=True); request_fingerprint = Column(String(80))
    version = Column(Integer); event_type = Column(String(60)); old_state = Column(String(40))
    new_state = Column(String(40)); created_at = ts()
class Animal(Base):
    __tablename__ = "animals"
    id = uid(); farmer_id = Column(UUID(as_uuid=True), ForeignKey("farmers.id"), index=True)
    species = Column(String(30), nullable=False); breed = Column(String(60))
    age_years = Column(Float); sex = Column(String(10)); tag_id = Column(String(40)); created_at = ts()
class Vaccination(Base):
    __tablename__ = "vaccinations"
    id = uid(); animal_id = Column(UUID(as_uuid=True), ForeignKey("animals.id"), index=True)
    vaccine_name = Column(String(120), nullable=False); date_given = Column(Date, nullable=False)
    next_due = Column(Date); created_at = ts()
class HelplineCall(Base):
    __tablename__ = "helpline_calls"
    id = uid(); case_id = Column(UUID(as_uuid=True), ForeignKey("service_cases.id"), index=True)
    provider = Column(String(30), default="none"); provider_call_id = Column(String(80))
    status = Column(String(30), default="not_placed"); transcript = Column(Text)
    tracking_number_extracted = Column(String(40)); started_at = ts(); ended_at = Column(DateTime(timezone=True))
class OutbreakAlert(Base):
    __tablename__ = "outbreak_alerts"
    id = uid(); tehsil = Column(String(100), index=True); disease = Column(String(120))
    case_count = Column(Integer); threshold = Column(Integer); window_hours = Column(Integer, default=72)
    notified = Column(Boolean, default=False); alerted_at = ts()

TABLES = [Farmer, FarmerContact, FarmerLocation, CallSession, ServiceCase, CaseStatusHistory,
          AutomationJob, Notification, VaccinationRequest, GovernmentComplaint, VeterinaryCenter,
          VeterinaryStaff, VeterinaryReferral, DoctorAssignment, ReferralEvent, ConversationIntake,
          ConversationVaccinationDetail, ConversationIntakeEvent, Animal, Vaccination,
          HelplineCall, OutbreakAlert]
_tables_ready = False
DB_MODE = "postgres" if DATABASE_URL.startswith("postgresql") else "sqlite"
def ensure_tables():
    global _tables_ready, engine, Session, DB_MODE
    if _tables_ready: return
    try:
        Base.metadata.create_all(engine)
    except Exception:
        # Env DB unreachable (e.g. paused Supabase): labelled ephemeral fallback
        engine = create_engine("sqlite:////tmp/pldhe.db", poolclass=NullPool)
        Session = sessionmaker(bind=engine, expire_on_commit=False)
        DB_MODE = "sqlite_fallback_env_db_unreachable_ephemeral"
        Base.metadata.create_all(engine)
    _tables_ready = True

# ---- triage (deterministic, explainable; adapted from Backend A rules) ----
RULES = [
 ("Foot and Mouth Disease","منہ کھر کی بیماری (FMD)","EMERGENCY",["munh se jhaag","منہ سے جھاگ","khur mein zakham","کھر میں زخم","munh mein chhalay","langra","لنگڑا","foot and mouth","fmd"]),
 ("Hemorrhagic Septicemia","گل گھوٹو (HS)","EMERGENCY",["galay mein sujan","گلے میں سوجن","gal ghoto","گل گھوٹو","saans mein dikkat","سانس میں دقت","tez bukhar","تیز بخار","hemorrhagic septicemia"]),
 ("Lumpy Skin Disease","لمپی اسکن بیماری (LSD)","HIGH",["jism par danay","موٹے دانے","ganth","گانٹھ","lumpy skin","lsd","doodh bilkul band","دودھ بند"]),
 ("Bloat (Afra)","افرا (Bloat)","HIGH",["pait phool","پیٹ پھول","afra","افرا","bloat","pait mein gas"]),
 ("Mastitis","سوزشِ پستان (Mastitis)","MEDIUM",["than mein sujan","تھن میں سوجن","doodh mein khoon","دودھ میں خون","than garam","mastitis"]),
 ("Fever / General Infection","بخار / عام انفیکشن","MEDIUM",["bukhar","بخار","fever","khana na khana","chara nahi kha","nahi kha raha","sust","سست","kamzor","کمزور"]),
 ("Milk Drop / Nutritional","دودھ میں کمی","LOW",["doodh kam","دودھ کم","milk drop","wazan kam"]),
]
SEV = {"EMERGENCY":4,"HIGH":3,"MEDIUM":2,"LOW":1}
def triage(text):
    t = " ".join((text or "").lower().split()); best=None; hits=[]
    for en,ur,risk,kws in RULES:
        h=[k for k in kws if k.lower() in t]
        if h and (best is None or SEV[risk]>SEV[best[2]] or (SEV[risk]==SEV[best[2]] and len(h)>len(hits))):
            best=(en,ur,risk); hits=h
    if not t:
        return dict(disease_en=None,disease_ur=None,risk="LOW",confidence=0.0,symptoms=[],explanation="Koi wazeh alamat nahi mili.")
    if best is None:
        return dict(disease_en="Unknown — needs vet review",disease_ur="نامعلوم — ڈاکٹر سے معائنہ کرائیں",
                    risk="MEDIUM",confidence=0.2,symptoms=[],explanation="Alamat match nahi hui, ehtiyatan vet review.")
    return dict(disease_en=best[0],disease_ur=best[1],risk=best[2],
                confidence=round(min(0.55+0.15*len(hits),0.95),2),symptoms=hits,
                explanation=f"{best[0]} ki alamat mili: {', '.join(hits)}")
def dispatch_path(service, risk):
    if service=="vaccination": return "VACCINATION_CHECK"
    if service=="complaint": return "HELPLINE_PROXY"
    return {"EMERGENCY":"LOCAL_VET","HIGH":"LOCAL_VET","MEDIUM":"VACCINATION_CHECK","LOW":"HOME_REMEDY"}[risk]

TEHSILS = ["Layyah","Kot Sultan","Chowk Azam","Fatehpur","Karor Lal Esan","Choubara"]
def resolve_tehsil(text):
    if not text: return None
    for t in TEHSILS:
        if t.lower() in text.lower(): return t
    return text.strip() if text.strip() in TEHSILS else None
def norm_phone(p):
    d = re.sub(r"\D","",p or "")
    return d[-10:] if len(d)>=10 else d
def get_or_create_farmer(db, name, phone, village=None, tehsil=None):
    key = norm_phone(phone)
    if len(key)<10: raise HTTPException(422,"Valid mobile number lazmi hai")
    contact = None
    for c in db.execute(select(FarmerContact)).scalars():
        if norm_phone(c.phone_e164)==key: contact=c; break
    if contact:
        farmer = db.get(Farmer, contact.farmer_id)
        if name and farmer.full_name in ("Na-maloom Kashtkar","",None): farmer.full_name=name
    else:
        farmer = Farmer(full_name=name or "Na-maloom Kashtkar"); db.add(farmer); db.flush()
        db.add(FarmerContact(farmer_id=farmer.id, phone_e164=phone.strip()))
    if village or tehsil:
        loc = db.execute(select(FarmerLocation).where(FarmerLocation.farmer_id==farmer.id)).scalars().first()
        if not loc:
            db.add(FarmerLocation(farmer_id=farmer.id, village=village, tehsil=resolve_tehsil(tehsil) or tehsil,
                                  address_text=", ".join([x for x in [village,tehsil,"District Layyah","Punjab","Pakistan"] if x])))
    db.flush(); return farmer
def farmer_phone(db, farmer_id):
    c=db.execute(select(FarmerContact).where(FarmerContact.farmer_id==farmer_id)).scalars().first()
    return c.phone_e164 if c else None
def case_out(db, c):
    staff = db.get(VeterinaryStaff, c.assigned_staff_id) if c.assigned_staff_id else None
    farmer = db.get(Farmer, c.farmer_id)
    return dict(id=str(c.id), tracking_id=c.tracking_id, complaint_tracking_no=c.complaint_tracking_no,
        service_type=c.service_type, status=c.status, dispatch_path=c.dispatch_path,
        risk_level=c.risk_level, suspected_disease=c.suspected_disease, suspected_disease_ur=c.suspected_disease_ur,
        triage_confidence=c.triage_confidence, triage_explanation=c.triage_explanation,
        symptoms_detected=c.symptoms_detected, description=c.description, transcript_original=c.transcript_original,
        tehsil=c.tehsil_resolved, village=c.village_text, farmer_name=farmer.full_name if farmer else None,
        farmer_phone=farmer_phone(db,c.farmer_id), assigned_doctor=staff.full_name if staff else None,
        assigned_doctor_id=str(staff.id) if staff else None, farmer_consent=c.farmer_consent,
        created_at=c.created_at.isoformat() if c.created_at else None)
def run_automation(db, case):
    """Backend-run automation: auto-assign same-tehsil active doctor, else referral;
    notification rows (in-app only), outbreak threshold check. Returns summary."""
    summary={}
    job = AutomationJob(case_id=case.id, workflow_type="route_case", status="running", attempts=1,
                        lease_token=secrets.token_hex(8), lease_expires_at=now()+timedelta(minutes=5))
    db.add(job); db.flush()
    if case.service_type=="sick_animal" and case.dispatch_path=="LOCAL_VET" and not case.assigned_staff_id:
        doctor = db.execute(select(VeterinaryStaff).where(
            VeterinaryStaff.role=="doctor", VeterinaryStaff.active.is_(True),
            func.lower(VeterinaryStaff.tehsil)==(case.tehsil_resolved or "").lower())).scalars().first()
        if doctor:
            case.assigned_staff_id=doctor.id; case.status="DISPATCHED"; case.farmer_consent=True
            a=DoctorAssignment(case_id=case.id, staff_id=doctor.id); db.add(a); db.flush()
            db.add(ReferralEvent(assignment_id=a.id,event_type="auto_assigned",new_status="assigned",actor_role="automation"))
            db.add(Notification(case_id=case.id,recipient_type="doctor",recipient_ref=doctor.phone,
                                message=f"Nayi complaint {case.tracking_id}: {case.suspected_disease or case.description or ''}"))
            summary["auto_assigned_doctor"]=doctor.full_name
        else:
            center=db.execute(select(VeterinaryCenter).where(
                func.lower(VeterinaryCenter.tehsil)==(case.tehsil_resolved or "").lower())).scalars().first()
            r=VeterinaryReferral(case_id=case.id, center_id=center.id if center else None); db.add(r); db.flush()
            db.add(ReferralEvent(referral_id=r.id,event_type="referral_created",new_status=r.status,actor_role="automation"))
            case.status="AWAITING_CONSENT"; summary["referral"]="awaiting_officer_review_no_doctor_in_tehsil"
    # outbreak: >=5 same disease+tehsil in 72h
    if case.suspected_disease and case.tehsil_resolved:
        since=now()-timedelta(hours=72)
        cnt=db.execute(select(func.count()).select_from(ServiceCase).where(
            ServiceCase.suspected_disease==case.suspected_disease,
            ServiceCase.tehsil_resolved==case.tehsil_resolved, ServiceCase.created_at>=since)).scalar()
        if cnt>=5:
            db.add(OutbreakAlert(tehsil=case.tehsil_resolved,disease=case.suspected_disease,case_count=cnt,threshold=5))
            summary["outbreak_alert"]=cnt
    db.add(Notification(case_id=case.id,recipient_type="farmer",recipient_ref=farmer_phone(db,case.farmer_id),
                        message=f"Case darj ho gaya. Tracking: {case.tracking_id}. Status: {case.status}"))
    job.status="completed"; job.completed_at=now(); job.result=str(summary)
    return summary

app = FastAPI(title="PLDHE Live Backend", version="1.0")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])
@app.on_event("startup")
def _startup():
    try: ensure_tables()
    except Exception: pass

class FarmerIn(BaseModel):
    name: str; phone: str; village: Optional[str]=None; tehsil: Optional[str]=None
class DoctorIn(BaseModel):
    name: str; phone: str; tehsil: Optional[str]=None; specialty: Optional[str]=None; center_name: Optional[str]=None
class HospitalIn(BaseModel):
    name: str; tehsil: str; phone: Optional[str]=None; email: Optional[str]=None
class CaseIn(BaseModel):
    farmer_name: Optional[str]=None; phone: str; village: Optional[str]=None; tehsil: Optional[str]=None
    service_type: str="sick_animal"; description: Optional[str]=None; transcript: Optional[str]=None
    species: Optional[str]=None; breed: Optional[str]=None; consent: Optional[bool]=None
    vaccine_name: Optional[str]=None; authority_name: Optional[str]=None; idempotency_key: Optional[str]=None
class StatusIn(BaseModel):
    status: str; note: Optional[str]=None; changed_by: Optional[str]="doctor"
class AssignIn(BaseModel):
    doctor_id: str
class VaccIn(BaseModel):
    phone: str; farmer_name: Optional[str]=None; species: str="cow"; breed: Optional[str]=None
    vaccine_name: str; date_given: str; next_due: Optional[str]=None
class AIIn(BaseModel):
    utterance: Optional[str]=None; state: Optional[str]=None; facts: Optional[dict]=None

@app.get("/")
def root(): return {"service":"PLDHE Live Backend","health":"/health","docs":"/docs"}
@app.get("/health")
@app.get("/api/v1/health")
def health():
    ensure_tables()
    with Session() as db:
        counts={t.__tablename__: db.execute(select(func.count()).select_from(t)).scalar() for t in TABLES}
    return {"status":"ok","database":DB_MODE,"tables":len(TABLES),"table_counts":counts,
            "automation":"backend-run (triage+dispatch+auto-assign); n8n not hosted",
            "gemini_configured": bool(os.environ.get("GEMINI_API_KEY"))}
@app.post("/api/v1/farmers")
def create_farmer(body: FarmerIn):
    ensure_tables()
    with Session() as db:
        f=get_or_create_farmer(db,body.name,body.phone,body.village,body.tehsil); db.commit()
        return {"id":str(f.id),"name":f.full_name,"phone":body.phone,"village":body.village,"tehsil":body.tehsil}
@app.get("/api/v1/farmers")
def list_farmers(phone: Optional[str]=None):
    ensure_tables()
    with Session() as db:
        out=[]
        for f in db.execute(select(Farmer).order_by(Farmer.created_at.desc()).limit(200)).scalars():
            p=farmer_phone(db,f.id)
            if phone and norm_phone(p)!=norm_phone(phone): continue
            loc=db.execute(select(FarmerLocation).where(FarmerLocation.farmer_id==f.id)).scalars().first()
            out.append({"id":str(f.id),"name":f.full_name,"phone":p,
                        "village":loc.village if loc else None,"tehsil":loc.tehsil if loc else None})
        return out
@app.post("/api/v1/doctors")
def create_doctor(body: DoctorIn):
    ensure_tables()
    with Session() as db:
        key=norm_phone(body.phone); doctor=None
        for s in db.execute(select(VeterinaryStaff).where(VeterinaryStaff.role=="doctor")).scalars():
            if norm_phone(s.phone)==key: doctor=s; break
        center=None
        if body.center_name:
            center=VeterinaryCenter(name=body.center_name,tehsil=resolve_tehsil(body.tehsil) or body.tehsil)
            db.add(center); db.flush()
        if doctor:
            doctor.full_name=body.name; doctor.tehsil=resolve_tehsil(body.tehsil) or body.tehsil
            doctor.specialty=body.specialty; doctor.active=True
            if center: doctor.center_id=center.id
        else:
            doctor=VeterinaryStaff(full_name=body.name,phone=body.phone,tehsil=resolve_tehsil(body.tehsil) or body.tehsil,
                                   specialty=body.specialty,center_id=center.id if center else None)
            db.add(doctor)
        db.flush()
        # doctor signup auto-receives waiting cases in his tehsil
        assigned=[]
        if doctor.tehsil:
            waiting=db.execute(select(ServiceCase).where(ServiceCase.assigned_staff_id.is_(None),
                ServiceCase.dispatch_path=="LOCAL_VET",
                func.lower(ServiceCase.tehsil_resolved)==doctor.tehsil.lower())).scalars().all()
            for c in waiting:
                c.assigned_staff_id=doctor.id; c.status="DISPATCHED"; c.farmer_consent=True
                db.add(DoctorAssignment(case_id=c.id,staff_id=doctor.id)); assigned.append(c.tracking_id)
        db.commit()
        return {"id":str(doctor.id),"name":doctor.full_name,"phone":doctor.phone,"tehsil":doctor.tehsil,
                "specialty":doctor.specialty,"auto_received_cases":assigned,
                "auth":"demo phone login, no password/OTP"}
@app.get("/api/v1/doctors")
def list_doctors(tehsil: Optional[str]=None):
    ensure_tables()
    with Session() as db:
        q=select(VeterinaryStaff).where(VeterinaryStaff.role=="doctor")
        if tehsil: q=q.where(func.lower(VeterinaryStaff.tehsil)==tehsil.lower())
        return [{"id":str(s.id),"name":s.full_name,"phone":s.phone,"tehsil":s.tehsil,
                 "specialty":s.specialty,"is_active":s.active} for s in db.execute(q).scalars()]
@app.post("/api/v1/hospitals")
def create_hospital(body: HospitalIn):
    ensure_tables()
    with Session() as db:
        c=VeterinaryCenter(name=body.name,tehsil=resolve_tehsil(body.tehsil) or body.tehsil,
                           official_phone=body.phone,official_email=body.email)
        db.add(c); db.commit()
        return {"id":str(c.id),"name":c.name,"tehsil":c.tehsil}
@app.get("/api/v1/hospitals")
def list_hospitals(tehsil: Optional[str]=None):
    ensure_tables()
    with Session() as db:
        q=select(VeterinaryCenter)
        if tehsil: q=q.where(func.lower(VeterinaryCenter.tehsil)==tehsil.lower())
        centers=list(db.execute(q).scalars())
        # tehsil service areas are always listed honestly even with no center row
        areas=[{"tehsil":t,"centers":[{"id":str(c.id),"name":c.name} for c in centers if (c.tehsil or "").lower()==t.lower()]} for t in TEHSILS]
        return {"service_areas":areas}
@app.post("/api/v1/cases")
def create_case(body: CaseIn):
    ensure_tables()
    if body.service_type not in ("sick_animal","vaccination","complaint"):
        raise HTTPException(422,"service_type sick_animal|vaccination|complaint")
    text=body.description or body.transcript or ""
    with Session() as db:
        if body.idempotency_key:
            old=db.execute(select(ServiceCase).where(ServiceCase.idempotency_key==body.idempotency_key)).scalars().first()
            if old: return {**case_out(db,old),"duplicate":True}
        farmer=get_or_create_farmer(db,body.farmer_name,body.phone,body.village,body.tehsil)
        tehsil=resolve_tehsil(body.tehsil) or resolve_tehsil(body.village)
        animal=None
        if body.species:
            animal=Animal(farmer_id=farmer.id,species=body.species,breed=body.breed); db.add(animal); db.flush()
        sess=CallSession(caller_id="app-"+secrets.token_hex(6),farmer_id=farmer.id); db.add(sess); db.flush()
        tr=triage(text) if body.service_type=="sick_animal" else dict(disease_en=None,disease_ur=None,risk=None,confidence=None,symptoms=[],explanation=None)
        tracking=f"PLDHE-{datetime.now().year}-{secrets.randbelow(900000)+100000}"
        case=ServiceCase(tracking_id=tracking,complaint_tracking_no=tracking,farmer_id=farmer.id,session_id=sess.id,
            animal_id=animal.id if animal else None,service_type=body.service_type,description=text,
            transcript_original=body.transcript or text,symptoms_detected=tr["symptoms"],
            suspected_disease=tr["disease_en"],suspected_disease_ur=tr["disease_ur"],risk_level=tr["risk"],
            triage_confidence=tr["confidence"],triage_explanation=tr["explanation"],
            dispatch_path=dispatch_path(body.service_type,tr["risk"] or "LOW"),status="TRIAGED",
            tehsil_resolved=tehsil,village_text=body.village,farmer_consent=body.consent,
            address_professional=", ".join([x for x in [body.village,f"Tehsil {tehsil}" if tehsil else None,"District Layyah","Punjab","Pakistan"] if x]),
            idempotency_key=body.idempotency_key)
        db.add(case); db.flush()
        intake=ConversationIntake(session_id=sess.id,service_type=body.service_type,state="case_created",
                                  draft_description=text,case_id=case.id,report_revision=1)
        db.add(intake); db.flush()
        db.add(ConversationIntakeEvent(intake_id=intake.id,event_type="case_created",old_state="confirmed",new_state="case_created",version=1))
        if body.service_type=="vaccination":
            db.add(VaccinationRequest(case_id=case.id,animal_species=body.species,vaccine_name=body.vaccine_name))
            db.add(ConversationVaccinationDetail(intake_id=intake.id,vaccine_name=body.vaccine_name))
        if body.service_type=="complaint":
            db.add(GovernmentComplaint(case_id=case.id,authority_name=body.authority_name))
        db.add(CaseStatusHistory(case_id=case.id,old_status="RECEIVED",new_status="TRIAGED",changed_by="automation",
                                 reason=tr["explanation"]))
        summary=run_automation(db,case)
        db.add(CaseStatusHistory(case_id=case.id,old_status="TRIAGED",new_status=case.status,changed_by="automation",
                                 reason=str(summary)))
        db.commit()
        return {**case_out(db,case),"automation":summary}
@app.get("/api/v1/cases")
def list_cases(phone: Optional[str]=None, doctor_id: Optional[str]=None, tehsil: Optional[str]=None, status: Optional[str]=None):
    ensure_tables()
    with Session() as db:
        q=select(ServiceCase).order_by(ServiceCase.created_at.desc()).limit(200)
        if tehsil: q=q.where(func.lower(ServiceCase.tehsil_resolved)==tehsil.lower())
        if status: q=q.where(ServiceCase.status==status)
        if doctor_id: q=q.where(ServiceCase.assigned_staff_id==uuid.UUID(doctor_id))
        cases=list(db.execute(q).scalars())
        if phone: cases=[c for c in cases if norm_phone(farmer_phone(db,c.farmer_id))==norm_phone(phone)]
        return [case_out(db,c) for c in cases]
@app.get("/api/v1/cases/{tracking}")
def get_case(tracking: str):
    ensure_tables()
    with Session() as db:
        c=db.execute(select(ServiceCase).where((ServiceCase.tracking_id==tracking)|(ServiceCase.complaint_tracking_no==tracking))).scalars().first()
        if not c:
            try: c=db.get(ServiceCase, uuid.UUID(tracking))
            except Exception: c=None
        if not c: raise HTTPException(404,"Case nahi mila")
        return case_out(db,c)
def _find_case(db, ref):
    c=db.execute(select(ServiceCase).where(ServiceCase.tracking_id==ref)).scalars().first()
    if not c:
        try: c=db.get(ServiceCase, uuid.UUID(ref))
        except Exception: c=None
    if not c: raise HTTPException(404,"Case nahi mila")
    return c
@app.patch("/api/v1/cases/{ref}/status")
def update_status(ref: str, body: StatusIn):
    ensure_tables()
    with Session() as db:
        c=_find_case(db,ref); old=c.status; c.status=body.status
        if body.note: c.triage_explanation=(c.triage_explanation or "")+f"\n[{body.changed_by} note] {body.note}"
        db.add(CaseStatusHistory(case_id=c.id,old_status=old,new_status=body.status,changed_by=body.changed_by,reason=body.note))
        if body.status in ("RESOLVED","CLOSED"):
            for a in db.execute(select(DoctorAssignment).where(DoctorAssignment.case_id==c.id)).scalars():
                a.status="completed"; a.completed_at=now()
        db.commit(); return case_out(db,c)
@app.post("/api/v1/cases/{ref}/assign")
def assign_case(ref: str, body: AssignIn):
    ensure_tables()
    with Session() as db:
        c=_find_case(db,ref); doctor=db.get(VeterinaryStaff, uuid.UUID(body.doctor_id))
        if not doctor: raise HTTPException(404,"Doctor nahi mila")
        c.assigned_staff_id=doctor.id; c.status="DISPATCHED"
        db.add(DoctorAssignment(case_id=c.id,staff_id=doctor.id))
        db.add(CaseStatusHistory(case_id=c.id,old_status="TRIAGED",new_status="DISPATCHED",changed_by="admin",reason=f"Assigned {doctor.full_name}"))
        db.add(Notification(case_id=c.id,recipient_type="doctor",recipient_ref=doctor.phone,message=f"Case {c.tracking_id} assign ho gaya"))
        db.commit(); return case_out(db,c)
@app.post("/api/v1/vaccinations")
def create_vaccination(body: VaccIn):
    ensure_tables()
    with Session() as db:
        farmer=get_or_create_farmer(db,body.farmer_name,body.phone)
        animal=db.execute(select(Animal).where(Animal.farmer_id==farmer.id,Animal.species==body.species)).scalars().first()
        if not animal:
            animal=Animal(farmer_id=farmer.id,species=body.species,breed=body.breed); db.add(animal); db.flush()
        v=Vaccination(animal_id=animal.id,vaccine_name=body.vaccine_name,
                      date_given=date.fromisoformat(body.date_given),
                      next_due=date.fromisoformat(body.next_due) if body.next_due else None)
        db.add(v); db.commit()
        return {"id":str(v.id),"animal_id":str(animal.id),"vaccine_name":v.vaccine_name,
                "date_given":str(v.date_given),"next_due":str(v.next_due) if v.next_due else None}
@app.get("/api/v1/vaccinations")
def list_vaccinations(phone: Optional[str]=None):
    ensure_tables()
    with Session() as db:
        out=[]
        for v in db.execute(select(Vaccination).order_by(Vaccination.created_at.desc()).limit(200)).scalars():
            a=db.get(Animal,v.animal_id); p=farmer_phone(db,a.farmer_id) if a else None
            if phone and norm_phone(p)!=norm_phone(phone): continue
            out.append({"id":str(v.id),"species":a.species if a else None,"breed":a.breed if a else None,
                        "farmer_phone":p,"vaccine_name":v.vaccine_name,"date_given":str(v.date_given),
                        "next_due":str(v.next_due) if v.next_due else None})
        return out
@app.post("/api/v1/automation/run")
def automation_run():
    ensure_tables(); done=0
    with Session() as db:
        pending=db.execute(select(ServiceCase).where(ServiceCase.assigned_staff_id.is_(None),
            ServiceCase.dispatch_path=="LOCAL_VET",ServiceCase.status.in_(["TRIAGED","AWAITING_CONSENT"]))).scalars().all()
        for c in pending:
            run_automation(db,c); done+=1
        db.commit()
        jobs=db.execute(select(func.count()).select_from(AutomationJob)).scalar()
        return {"processed_cases":done,"automation_jobs_total":jobs,
                "note":"Automation backend mein chalti hai; n8n hosted nahi hai, workflows repo mein hain"}
@app.get("/api/v1/automation/jobs")
def automation_jobs():
    ensure_tables()
    with Session() as db:
        return [{"id":str(j.id),"workflow_type":j.workflow_type,"status":j.status,"result":j.result,
                 "created_at":j.created_at.isoformat() if j.created_at else None}
                for j in db.execute(select(AutomationJob).order_by(AutomationJob.created_at.desc()).limit(50)).scalars()]
@app.get("/api/v1/db")
def db_snapshot():
    """7-table compatibility snapshot for the existing frontend database.js shape."""
    ensure_tables()
    with Session() as db:
        farmers=list_farmers(); doctors=list_doctors(); cases=list_cases(); vaccs=list_vaccinations()
        animals=[{"id":str(a.id),"farmer_id":str(a.farmer_id),"species":a.species,"breed":a.breed,
                  "age_years":a.age_years,"sex":a.sex,"tag_id":a.tag_id} for a in db.execute(select(Animal)).scalars()]
        helpline=[{"id":str(h.id),"case_id":str(h.case_id),"status":h.status} for h in db.execute(select(HelplineCall)).scalars()]
        alerts=[{"id":str(o.id),"tehsil":o.tehsil,"disease":o.disease,"case_count":o.case_count} for o in db.execute(select(OutbreakAlert)).scalars()]
        return {"farmers":farmers,"animals":animals,"veterinarians":doctors,"veterinary_cases":cases,
                "vaccinations":vaccs,"helpline_calls":helpline,"outbreak_alerts":alerts}
# ---- AI extract/reply: Gemini if host key set, else labelled rule fallback ----
def gemini(prompt):
    key=os.environ.get("GEMINI_API_KEY")
    if not key: return None
    model=os.environ.get("GEMINI_MODEL","gemini-3.5-flash-lite")
    try:
        req=urllib.request.Request(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
            data=_json.dumps({"contents":[{"parts":[{"text":prompt}]}],
                  "generationConfig":{"responseMimeType":"application/json"}}).encode(),
            headers={"x-goog-api-key":key,"Content-Type":"application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=20) as r:
            return _json.loads(r.read())["candidates"][0]["content"]["parts"][0]["text"]
    except Exception:
        return None
@app.get("/internal/ai/health")
def ai_health():
    return {"gemini_configured":bool(os.environ.get("GEMINI_API_KEY")),
            "mode":"gemini" if os.environ.get("GEMINI_API_KEY") else "rule_fallback_labelled",
            "safety":"no diagnosis, no medicine advice"}
@app.post("/internal/ai/extract")
def ai_extract(body: AIIn):
    u=body.utterance or ""
    g=gemini("Extract JSON only {service_type:sick_animal|vaccination|complaint,symptoms:[],phone,village,tehsil,species,confidence} from Saraiki/Urdu farmer utterance. No diagnosis. Utterance: "+u)
    if g:
        import json as _j
        try: return {"source":"gemini",**_j.loads(g)}
        except Exception: pass
    phone_m=re.search(r"(\+?92|0)?3\d{9}", re.sub(r"[\s-]","",u))
    service="vaccination" if any(k in u.lower() for k in ["vaccination","vaccine","teeka","ٹیکہ"]) else \
            "complaint" if any(k in u.lower() for k in ["shikayat","complaint","شکایت"]) else "sick_animal"
    species="buffalo" if any(k in u.lower() for k in ["majh","bhains","بھینس"]) else \
            "goat" if any(k in u.lower() for k in ["bakri","بکری"]) else "cow"
    tr=triage(u)
    return {"source":"rule_fallback_no_gemini_key_on_host","service_type":service,"species":species,
            "phone":phone_m.group(0) if phone_m else None,"tehsil":resolve_tehsil(u),
            "symptoms":tr["symptoms"],"risk_level":tr["risk"],"confidence":tr["confidence"]}
@app.post("/internal/ai/reply")
def ai_reply(body: AIIn):
    facts=body.facts or {}
    g=gemini(f"Reply in short Saraiki/Urdu as livestock helpline agent. State={body.state} facts={facts}. "
             "No diagnosis, no medicine advice. JSON only {reply}.")
    if g:
        import json as _j
        try: return {"source":"gemini",**_j.loads(g)}
        except Exception: pass
    replies={"greeting":"Assalam-o-Alaikum, PLDHE helpline. Janwar beemar hai, vaccination reh gai hai, ya shikayat darj karni hai?",
             "collect_details":"Janwar ki alamat, apna gaon/tehsil aur mobile number daso.",
             "case_created":f"Case darj ho gaya hai. Tracking number {facts.get('tracking_id','')} hai. Doctor ko ittila de di jayegi.",
             "status":f"Tuhaday case di halat: {facts.get('status','maloom nahi')}."}
    return {"source":"rule_fallback_no_gemini_key_on_host","reply":replies.get(body.state or "greeting",replies["greeting"])}

handler = Mangum(app) if Mangum else app
