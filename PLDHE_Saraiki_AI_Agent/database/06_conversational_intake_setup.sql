-- PLDHE migration 06: durable, structured conversational intake (DEMO ONLY).
-- No audio recordings, raw chat transcripts, external dispatch, or real consent.
-- Run against pldhe_db as automation_user, with ON_ERROR_STOP=1.

BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

DO $guard$
BEGIN
    IF current_database() <> 'pldhe_db' THEN
        RAISE EXCEPTION 'This migration must be run against pldhe_db';
    END IF;
    IF to_regclass('public.call_sessions') IS NULL
       OR to_regclass('public.service_cases') IS NULL
       OR to_regclass('public.veterinary_referral_events') IS NULL THEN
        RAISE EXCEPTION 'Run the previous PLDHE migrations first';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = 'service_cases'
          AND column_name = 'is_test'
    ) THEN
        RAISE EXCEPTION 'Migration 05 service_cases.is_test is required';
    END IF;
END;
$guard$;

-- New demo sessions will be explicitly marked by the dedicated intake API.
-- The existing local session API continues to default to false. No existing
-- session is relabelled as demo by this migration.
ALTER TABLE public.call_sessions
    ADD COLUMN IF NOT EXISTS is_test boolean NOT NULL DEFAULT false;

-- Composite keys enforce that intake/case links have the same test mode,
-- same session and service type. Existing data and original PKs are retained.
DO $keys$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'public.call_sessions'::regclass
          AND conname = 'uq_call_session_id_test'
    ) THEN
        ALTER TABLE public.call_sessions
            ADD CONSTRAINT uq_call_session_id_test
            UNIQUE (session_id, is_test);
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'public.service_cases'::regclass
          AND conname = 'uq_service_case_intake_link'
    ) THEN
        ALTER TABLE public.service_cases
            ADD CONSTRAINT uq_service_case_intake_link
            UNIQUE (case_id, session_id, service_type, is_test);
    END IF;
END;
$keys$;

-- One service-selection and review lifecycle per conversation.
-- Farmer identity/contact/location remain in the existing normalized tables.
CREATE TABLE IF NOT EXISTS public.conversation_intakes (
    intake_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    session_id uuid NOT NULL UNIQUE,
    is_test boolean NOT NULL DEFAULT true CHECK (is_test),
    language_code text NOT NULL DEFAULT 'skr'
        CHECK (language_code IN ('skr', 'ur')),
    state text NOT NULL DEFAULT 'select_service'
        CHECK (state IN (
            'select_service', 'collect_details', 'review_report',
            'confirmed', 'case_created', 'cancelled'
        )),
    service_type text
        CHECK (service_type IN ('sick_animal', 'vaccination', 'complaint')),
    animal_species text
        CHECK (animal_species IN (
            'cattle', 'buffalo', 'sheep', 'goat', 'camel', 'other', 'unknown'
        )),
    draft_description text
        CHECK (char_length(btrim(draft_description)) BETWEEN 3 AND 4000),
    -- All mutations advance version. Changes affecting the report advance
    -- report_revision; confirm exactly the report revision displayed.
    version bigint NOT NULL DEFAULT 0 CHECK (version >= 0),
    report_revision bigint NOT NULL DEFAULT 0 CHECK (report_revision >= 0),
    confirmed_revision bigint,
    confirmed_at timestamptz,
    case_id uuid UNIQUE,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT intake_session_mode_fk
        FOREIGN KEY (session_id, is_test)
        REFERENCES public.call_sessions (session_id, is_test),
    CONSTRAINT intake_id_service_key UNIQUE (intake_id, service_type),
    CONSTRAINT intake_case_link_fk
        FOREIGN KEY (case_id, session_id, service_type, is_test)
        REFERENCES public.service_cases (case_id, session_id, service_type, is_test),
    CONSTRAINT intake_service_state_check CHECK (
        (state = 'select_service' AND service_type IS NULL
            AND animal_species IS NULL AND draft_description IS NULL)
        OR (state IN ('collect_details', 'review_report', 'confirmed', 'case_created')
            AND service_type IS NOT NULL)
        OR state = 'cancelled'
    ),
    CONSTRAINT intake_report_state_check CHECK (
        state NOT IN ('review_report', 'confirmed', 'case_created')
        OR (draft_description IS NOT NULL AND report_revision > 0)
    ),
    CONSTRAINT intake_confirmation_check CHECK (
        (state IN ('confirmed', 'case_created')
            AND confirmed_at IS NOT NULL AND confirmed_revision IS NOT NULL
            AND confirmed_revision = report_revision)
        OR (state NOT IN ('confirmed', 'case_created')
            AND confirmed_at IS NULL AND confirmed_revision IS NULL)
    ),
    CONSTRAINT intake_case_state_check CHECK (
        (state = 'case_created' AND case_id IS NOT NULL)
        OR (state <> 'case_created' AND case_id IS NULL)
    ),
    CONSTRAINT intake_revision_check CHECK (report_revision <= version),
    CONSTRAINT intake_timestamp_check CHECK (
        updated_at >= created_at AND
        (confirmed_at IS NULL OR confirmed_at BETWEEN created_at AND updated_at)
    )
);

-- Vaccination-only draft facts; no dates/schedules are guessed.
-- A null vaccine name or date explicitly means the fact is not yet known.
CREATE TABLE IF NOT EXISTS public.conversation_vaccination_details (
    intake_id uuid PRIMARY KEY,
    service_type text NOT NULL DEFAULT 'vaccination'
        CHECK (service_type = 'vaccination'),
    vaccine_name text
        CHECK (char_length(btrim(vaccine_name)) BETWEEN 1 AND 200),
    last_vaccination_date date,
    CONSTRAINT intake_vaccination_service_fk
        FOREIGN KEY (intake_id, service_type)
        REFERENCES public.conversation_intakes (intake_id, service_type)
);

-- Append-only event history, with an idempotency key for every logical
-- action. The API must insert the event and mutate intake in one transaction,
-- lock the intake, compare its version, and check request hashes on retry.
-- Do not store contact numbers, raw audio, or raw conversation in events.
CREATE TABLE IF NOT EXISTS public.conversation_intake_events (
    event_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    intake_id uuid NOT NULL REFERENCES public.conversation_intakes (intake_id),
    request_id uuid NOT NULL UNIQUE,
    request_fingerprint varchar(64) NOT NULL
        CHECK (request_fingerprint ~ '^[0-9a-f]{64}$'),
    version bigint NOT NULL CHECK (version >= 0),
    event_type text NOT NULL CHECK (event_type IN (
        'started', 'service_selected', 'details_updated', 'report_prepared',
        'report_confirmed', 'case_created', 'cancelled'
    )),
    old_state text,
    new_state text NOT NULL CHECK (new_state IN (
        'select_service', 'collect_details', 'review_report',
        'confirmed', 'case_created', 'cancelled'
    )),
    actor_role text NOT NULL CHECK (actor_role IN ('demo_operator', 'system')),
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT intake_event_version_key UNIQUE (intake_id, version),
    CONSTRAINT intake_event_old_state_check CHECK (
        (event_type = 'started' AND old_state IS NULL AND version = 0)
        OR (event_type <> 'started' AND old_state IS NOT NULL AND version > 0)
    ),
    CONSTRAINT intake_event_transition_check CHECK (
        (event_type = 'started' AND new_state = 'select_service')
        OR (event_type = 'service_selected' AND old_state = 'select_service'
            AND new_state = 'collect_details')
        OR (event_type = 'details_updated' AND old_state IN ('collect_details', 'review_report')
            AND new_state = 'collect_details')
        OR (event_type = 'report_prepared' AND old_state = 'collect_details'
            AND new_state = 'review_report')
        OR (event_type = 'report_confirmed' AND old_state = 'review_report'
            AND new_state = 'confirmed')
        OR (event_type = 'case_created' AND old_state = 'confirmed'
            AND new_state = 'case_created')
        OR (event_type = 'cancelled' AND old_state IN (
            'select_service', 'collect_details', 'review_report') AND new_state = 'cancelled')
    )
);

-- The event unique index already supports ordered history per intake.
CREATE INDEX IF NOT EXISTS idx_intake_state_updated
    ON public.conversation_intakes (state, updated_at);

-- Preserve audit history. This is local application-account access control;
-- it is not a replacement for farmer authentication or production isolation.
GRANT SELECT, INSERT, UPDATE ON public.conversation_intakes TO pldhe_app;
REVOKE DELETE, TRUNCATE ON public.conversation_intakes FROM pldhe_app;
GRANT SELECT, INSERT, UPDATE ON public.conversation_vaccination_details TO pldhe_app;
REVOKE DELETE, TRUNCATE ON public.conversation_vaccination_details FROM pldhe_app;
GRANT SELECT, INSERT ON public.conversation_intake_events TO pldhe_app;
REVOKE UPDATE, DELETE, TRUNCATE ON public.conversation_intake_events FROM pldhe_app;

COMMENT ON TABLE public.conversation_intakes IS
    'Test-only conversation state and structured draft; not real consent or dispatch authorization.';
COMMENT ON COLUMN public.conversation_intakes.confirmed_at IS
    'Simulated report confirmation for the exact draft revision only; not consent to share personal data.';
COMMENT ON TABLE public.conversation_vaccination_details IS
    'Unverified farmer-reported demo vaccination facts; null values are unknown facts.';
COMMENT ON TABLE public.conversation_intake_events IS
    'Append-only demo intake action history, without raw transcripts or contact details.';

COMMIT;
