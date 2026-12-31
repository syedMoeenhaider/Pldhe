-- PLDHE migration 05: normalized veterinary referral and audit foundation.
-- Demo-only at this stage. No external contact, real assignment or visit is made.
-- Run only against pldhe_db as the table owner, using psql ON_ERROR_STOP=1.

BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

DO $guard$
BEGIN
    IF current_database() <> 'pldhe_db' THEN
        RAISE EXCEPTION 'This migration must be run against pldhe_db';
    END IF;
    IF to_regclass('public.service_cases') IS NULL
       OR to_regclass('public.veterinary_centers') IS NULL
       OR to_regclass('public.veterinary_staff') IS NULL
       OR to_regclass('public.doctor_assignments') IS NULL THEN
        RAISE EXCEPTION 'Required PLDHE foundation tables are missing';
    END IF;
END;
$guard$;

-- Explicitly separate demo cases from real case records.
ALTER TABLE public.service_cases
    ADD COLUMN IF NOT EXISTS is_test boolean NOT NULL DEFAULT false;

-- These are precisely the three synthetic cases previously created in testing.
-- The session, tracking IDs and test descriptions guard against broad edits.
UPDATE public.service_cases
SET is_test = true
WHERE session_id = '808de54e-d650-4fa4-aa0f-c7f30cd3e10d'
  AND tracking_id IN (
      'PLDHE-31CD89B430AFE8926EBF',
      'PLDHE-21CA532AEDBB6EE9307F',
      'PLDHE-8FF0C29117C01B0B27B0'
  )
  AND description LIKE 'Test%'
  AND NOT is_test;

-- Composite candidate keys let foreign keys enforce case, center and demo
-- consistency without storing duplicate farmer or officer contact details.
DO $keys$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
        WHERE conrelid = 'public.service_cases'::regclass
          AND conname = 'uq_service_case_id_test') THEN
        ALTER TABLE public.service_cases
            ADD CONSTRAINT uq_service_case_id_test UNIQUE (case_id, is_test);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
        WHERE conrelid = 'public.veterinary_centers'::regclass
          AND conname = 'uq_vet_center_id_test') THEN
        ALTER TABLE public.veterinary_centers
            ADD CONSTRAINT uq_vet_center_id_test UNIQUE (center_id, is_test);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
        WHERE conrelid = 'public.veterinary_staff'::regclass
          AND conname = 'uq_vet_staff_id_test') THEN
        ALTER TABLE public.veterinary_staff
            ADD CONSTRAINT uq_vet_staff_id_test UNIQUE (staff_id, is_test);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
        WHERE conrelid = 'public.veterinary_staff'::regclass
          AND conname = 'uq_vet_staff_center_test') THEN
        ALTER TABLE public.veterinary_staff
            ADD CONSTRAINT uq_vet_staff_center_test UNIQUE (staff_id, center_id, is_test);
    END IF;
END;
$keys$;

-- Referral is an officer review record, not a doctor assignment.
CREATE TABLE IF NOT EXISTS public.veterinary_referrals (
    referral_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    case_id uuid NOT NULL,
    center_id uuid NOT NULL,
    officer_staff_id uuid NOT NULL,
    is_test boolean NOT NULL DEFAULT true,
    idempotency_key uuid NOT NULL UNIQUE,
    status text NOT NULL DEFAULT 'pending_officer_review'
        CHECK (status IN (
            'pending_officer_review', 'officer_approved', 'doctor_assigned',
            'completed', 'rejected', 'cancelled'
        )),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    officer_decided_at timestamptz,
    closed_at timestamptz,
    CONSTRAINT veterinary_referrals_demo_only CHECK (is_test),
    CONSTRAINT veterinary_referrals_case_mode_fk
        FOREIGN KEY (case_id, is_test)
        REFERENCES public.service_cases (case_id, is_test),
    CONSTRAINT veterinary_referrals_center_mode_fk
        FOREIGN KEY (center_id, is_test)
        REFERENCES public.veterinary_centers (center_id, is_test),
    CONSTRAINT veterinary_referrals_officer_center_mode_fk
        FOREIGN KEY (officer_staff_id, center_id, is_test)
        REFERENCES public.veterinary_staff (staff_id, center_id, is_test),
    CONSTRAINT veterinary_referrals_case_mode_key UNIQUE (referral_id, case_id, is_test),
    CONSTRAINT veterinary_referrals_close_state_check CHECK (
        (status IN ('completed', 'rejected', 'cancelled') AND closed_at IS NOT NULL)
        OR
        (status NOT IN ('completed', 'rejected', 'cancelled') AND closed_at IS NULL)
    ),
    CONSTRAINT veterinary_referrals_time_check CHECK (
        (officer_decided_at IS NULL OR officer_decided_at >= created_at)
        AND (closed_at IS NULL OR closed_at >= created_at)
    )
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_vet_referral_active_case
    ON public.veterinary_referrals (case_id)
    WHERE status IN ('pending_officer_review', 'officer_approved', 'doctor_assigned');

CREATE INDEX IF NOT EXISTS idx_vet_referrals_officer_status
    ON public.veterinary_referrals (officer_staff_id, status, created_at);

-- Extend the existing assignment table instead of creating duplicate doctors.
ALTER TABLE public.doctor_assignments
    ADD COLUMN IF NOT EXISTS referral_id uuid,
    ADD COLUMN IF NOT EXISTS is_test boolean NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS completed_at timestamptz;

DO $assignment_keys$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
        WHERE conrelid = 'public.doctor_assignments'::regclass
          AND conname = 'doctor_assignments_referral_case_mode_fk') THEN
        ALTER TABLE public.doctor_assignments
            ADD CONSTRAINT doctor_assignments_referral_case_mode_fk
            FOREIGN KEY (referral_id, case_id, is_test)
            REFERENCES public.veterinary_referrals (referral_id, case_id, is_test);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
        WHERE conrelid = 'public.doctor_assignments'::regclass
          AND conname = 'doctor_assignments_case_mode_fk') THEN
        ALTER TABLE public.doctor_assignments
            ADD CONSTRAINT doctor_assignments_case_mode_fk
            FOREIGN KEY (case_id, is_test)
            REFERENCES public.service_cases (case_id, is_test);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
        WHERE conrelid = 'public.doctor_assignments'::regclass
          AND conname = 'doctor_assignments_staff_mode_fk') THEN
        ALTER TABLE public.doctor_assignments
            ADD CONSTRAINT doctor_assignments_staff_mode_fk
            FOREIGN KEY (staff_id, is_test)
            REFERENCES public.veterinary_staff (staff_id, is_test);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
        WHERE conrelid = 'public.doctor_assignments'::regclass
          AND conname = 'doctor_assignments_test_referral_check') THEN
        ALTER TABLE public.doctor_assignments
            ADD CONSTRAINT doctor_assignments_test_referral_check
            CHECK (NOT is_test OR referral_id IS NOT NULL);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
        WHERE conrelid = 'public.doctor_assignments'::regclass
          AND conname = 'doctor_assignments_completion_time_check') THEN
        ALTER TABLE public.doctor_assignments
            ADD CONSTRAINT doctor_assignments_completion_time_check
            CHECK (completed_at IS NULL OR completed_at >= assigned_at);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
        WHERE conrelid = 'public.doctor_assignments'::regclass
          AND conname = 'uq_doctor_assignment_referral_key') THEN
        ALTER TABLE public.doctor_assignments
            ADD CONSTRAINT uq_doctor_assignment_referral_key UNIQUE (assignment_id, referral_id);
    END IF;
END;
$assignment_keys$;

CREATE UNIQUE INDEX IF NOT EXISTS uq_referral_active_doctor_assignment
    ON public.doctor_assignments (referral_id)
    WHERE referral_id IS NOT NULL AND status IN ('requested', 'accepted');

-- Append-only event history for referral and assignment status transitions.
CREATE TABLE IF NOT EXISTS public.veterinary_referral_events (
    event_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    referral_id uuid NOT NULL REFERENCES public.veterinary_referrals (referral_id),
    assignment_id uuid,
    event_type text NOT NULL
        CHECK (event_type IN ('referral_status', 'doctor_assignment_status')),
    old_status text,
    new_status text NOT NULL CHECK (length(btrim(new_status)) > 0),
    actor_role text NOT NULL CHECK (actor_role IN ('system', 'demo_officer', 'demo_doctor')),
    actor_staff_id uuid REFERENCES public.veterinary_staff (staff_id),
    reason text,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT vet_referral_events_assignment_fk
        FOREIGN KEY (assignment_id, referral_id)
        REFERENCES public.doctor_assignments (assignment_id, referral_id),
    CONSTRAINT vet_referral_events_type_check CHECK (
        (event_type = 'referral_status' AND assignment_id IS NULL)
        OR (event_type = 'doctor_assignment_status' AND assignment_id IS NOT NULL)
    ),
    CONSTRAINT vet_referral_events_actor_check CHECK (
        (actor_role = 'system' AND actor_staff_id IS NULL)
        OR (actor_role IN ('demo_officer', 'demo_doctor') AND actor_staff_id IS NOT NULL)
    )
);

CREATE INDEX IF NOT EXISTS idx_vet_referral_events_history
    ON public.veterinary_referral_events (referral_id, created_at, event_id);

-- Restrict deletion of new records by the current application account.
-- The event table is append-only for that account, even if default privileges
-- grant it all four DML permissions on new tables.
GRANT SELECT, INSERT, UPDATE ON public.veterinary_referrals TO pldhe_app;
REVOKE DELETE, TRUNCATE ON public.veterinary_referrals FROM pldhe_app;
GRANT SELECT, INSERT ON public.veterinary_referral_events TO pldhe_app;
REVOKE UPDATE, DELETE, TRUNCATE ON public.veterinary_referral_events FROM pldhe_app;

COMMENT ON CONSTRAINT veterinary_referrals_demo_only ON public.veterinary_referrals IS
    'Live referrals disabled until consent, verified dispatch, and real staff authorization are implemented.';
COMMENT ON COLUMN public.service_cases.is_test IS
    'True for explicit synthetic cases; test cases must not produce real notifications.';

COMMIT;
