-- PLDHE Saraiki AI Agent: Foundation schema v1
-- Run against pldhe_db, not automation_db.
BEGIN;
CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE TABLE IF NOT EXISTS farmers (
 farmer_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
 full_name text,
 preferred_language text NOT NULL DEFAULT 'skr',
 created_at timestamptz NOT NULL DEFAULT now(),
 updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS farmer_contacts (
 contact_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
 farmer_id uuid NOT NULL REFERENCES farmers(farmer_id) ON DELETE CASCADE,
 phone_e164 varchar(16) NOT NULL,
 is_primary boolean NOT NULL DEFAULT false,
 verified_at timestamptz,
 created_at timestamptz NOT NULL DEFAULT now(),
 CONSTRAINT phone_e164_format CHECK (phone_e164 ~ '^\+[1-9][0-9]{7,14}$'),
 UNIQUE (farmer_id, phone_e164)
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_farmer_primary_contact ON farmer_contacts(farmer_id) WHERE is_primary;
CREATE INDEX IF NOT EXISTS idx_farmer_contact_phone ON farmer_contacts(phone_e164);

CREATE TABLE IF NOT EXISTS farmer_locations (
 location_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
 farmer_id uuid NOT NULL REFERENCES farmers(farmer_id) ON DELETE CASCADE,
 address_text text,
 village text,
 tehsil text,
 district text,
 province text DEFAULT 'Punjab',
 latitude numeric(9,6),
 longitude numeric(9,6),
 is_primary boolean NOT NULL DEFAULT false,
 created_at timestamptz NOT NULL DEFAULT now(),
 CONSTRAINT valid_coordinates CHECK ((latitude IS NULL AND longitude IS NULL) OR (latitude BETWEEN -90 AND 90 AND longitude BETWEEN -180 AND 180))
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_farmer_primary_location ON farmer_locations(farmer_id) WHERE is_primary;

CREATE TABLE IF NOT EXISTS veterinary_centers (
 center_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
 name text NOT NULL,
 district text NOT NULL,
 tehsil text,
 address_text text,
 official_email text,
 official_phone text,
 verified_at timestamptz,
 active boolean NOT NULL DEFAULT true,
 created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS veterinary_staff (
 staff_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
 center_id uuid NOT NULL REFERENCES veterinary_centers(center_id),
 full_name text NOT NULL,
 role text NOT NULL CHECK (role IN ('doctor','officer','administrator')),
 official_email text,
 official_phone text,
 verified_at timestamptz,
 active boolean NOT NULL DEFAULT true
);
CREATE INDEX IF NOT EXISTS idx_staff_center ON veterinary_staff(center_id);

CREATE TABLE IF NOT EXISTS call_sessions (
 session_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
 caller_id uuid NOT NULL DEFAULT gen_random_uuid() UNIQUE,
 farmer_id uuid REFERENCES farmers(farmer_id),
 channel text NOT NULL DEFAULT 'android' CHECK (channel IN ('android','phone','web')),
 started_at timestamptz NOT NULL DEFAULT now(),
 ended_at timestamptz,
 CONSTRAINT valid_session_times CHECK (ended_at IS NULL OR ended_at >= started_at)
);
CREATE INDEX IF NOT EXISTS idx_sessions_farmer_started ON call_sessions(farmer_id, started_at DESC);

CREATE TABLE IF NOT EXISTS service_cases (
 case_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
 tracking_id text NOT NULL UNIQUE DEFAULT ('PLDHE-' || upper(encode(gen_random_bytes(10),'hex'))),
 farmer_id uuid NOT NULL REFERENCES farmers(farmer_id),
 session_id uuid REFERENCES call_sessions(session_id),
 service_type text NOT NULL CHECK (service_type IN ('sick_animal','vaccination','complaint')),
 description text NOT NULL,
 status text NOT NULL DEFAULT 'received' CHECK (status IN ('received','routing','submitted','assigned','in_progress','resolved','closed','failed')),
 idempotency_key text UNIQUE,
 created_at timestamptz NOT NULL DEFAULT now(),
 updated_at timestamptz NOT NULL DEFAULT now(),
 closed_at timestamptz
);
CREATE INDEX IF NOT EXISTS idx_cases_farmer_created ON service_cases(farmer_id,created_at DESC);
CREATE INDEX IF NOT EXISTS idx_cases_status_created ON service_cases(status,created_at);

CREATE TABLE IF NOT EXISTS case_status_history (
 history_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
 case_id uuid NOT NULL REFERENCES service_cases(case_id),
 old_status text,
 new_status text NOT NULL,
 changed_by text NOT NULL,
 reason text,
 created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_case_history ON case_status_history(case_id,created_at DESC);

CREATE TABLE IF NOT EXISTS doctor_assignments (
 assignment_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
 case_id uuid NOT NULL REFERENCES service_cases(case_id),
 staff_id uuid NOT NULL REFERENCES veterinary_staff(staff_id),
 assigned_by text NOT NULL,
 status text NOT NULL DEFAULT 'requested' CHECK (status IN ('requested','accepted','declined','completed','cancelled')),
 assigned_at timestamptz NOT NULL DEFAULT now(),
 responded_at timestamptz,
 UNIQUE (case_id,staff_id)
);

CREATE TABLE IF NOT EXISTS government_complaints (
 complaint_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
 case_id uuid NOT NULL UNIQUE REFERENCES service_cases(case_id),
 authority_name text,
 submission_channel text,
 official_reference text,
 submission_status text NOT NULL DEFAULT 'pending' CHECK (submission_status IN ('pending','submitted','acknowledged','rejected','failed')),
 submitted_at timestamptz,
 acknowledged_at timestamptz,
 verified_response text
);
CREATE TABLE IF NOT EXISTS vaccination_requests (
 vaccination_request_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
 case_id uuid NOT NULL UNIQUE REFERENCES service_cases(case_id),
 animal_species text,
 vaccine_name text,
 last_vaccination_date date,
 verified_guidance_source text,
 guidance_verified_at timestamptz
);
CREATE TABLE IF NOT EXISTS notifications (
 notification_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
 case_id uuid NOT NULL REFERENCES service_cases(case_id),
 recipient_type text NOT NULL CHECK (recipient_type IN ('farmer','staff','authority')),
 recipient_address text NOT NULL,
 channel text NOT NULL CHECK (channel IN ('sms','email','app','voice')),
 delivery_status text NOT NULL DEFAULT 'queued' CHECK (delivery_status IN ('queued','sent','delivered','failed')),
 provider_reference text,
 created_at timestamptz NOT NULL DEFAULT now(),
 sent_at timestamptz
);
CREATE INDEX IF NOT EXISTS idx_notifications_queue ON notifications(delivery_status,created_at);

CREATE TABLE IF NOT EXISTS automation_jobs (
 job_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
 case_id uuid NOT NULL REFERENCES service_cases(case_id),
 workflow_type text NOT NULL,
 idempotency_key text NOT NULL UNIQUE,
 status text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','running','succeeded','failed','retrying')),
 attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
 last_error text,
 created_at timestamptz NOT NULL DEFAULT now(),
 updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_automation_jobs_status ON automation_jobs(status,created_at);
COMMIT;
