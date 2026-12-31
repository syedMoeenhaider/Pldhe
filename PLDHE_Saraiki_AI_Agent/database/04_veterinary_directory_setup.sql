-- PLDHE migration 04: verified veterinary directory and isolated demo fixtures.
-- Target: pldhe_db. No external messages are sent; all fixtures are inactive.
-- Run as the table owner with psql ON_ERROR_STOP=1.

BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

DO $guard$
BEGIN
    IF current_database() <> 'pldhe_db' THEN
        RAISE EXCEPTION 'This migration must be run against pldhe_db';
    END IF;
    IF to_regclass('public.veterinary_centers') IS NULL
       OR to_regclass('public.veterinary_staff') IS NULL THEN
        RAISE EXCEPTION 'Veterinary directory foundation tables are missing';
    END IF;
END;
$guard$;

ALTER TABLE public.veterinary_centers
    ADD COLUMN IF NOT EXISTS is_test boolean NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS verification_source text,
    ADD COLUMN IF NOT EXISTS verified_by text;

ALTER TABLE public.veterinary_staff
    ADD COLUMN IF NOT EXISTS is_test boolean NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS verification_source text,
    ADD COLUMN IF NOT EXISTS verified_by text;

-- A verification timestamp without evidence and an accountable verifier is
-- not allowed. Do not silently backfill existing verification information.
DO $constraints$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'public.veterinary_centers'::regclass
          AND conname = 'vet_centers_verification_evidence_check'
    ) THEN
        ALTER TABLE public.veterinary_centers
            ADD CONSTRAINT vet_centers_verification_evidence_check
            CHECK (
                verified_at IS NULL OR (
                    NOT is_test
                    AND verification_source IS NOT NULL
                    AND length(btrim(verification_source)) > 0
                    AND verified_by IS NOT NULL
                    AND length(btrim(verified_by)) > 0
                )
            );
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'public.veterinary_staff'::regclass
          AND conname = 'vet_staff_verification_evidence_check'
    ) THEN
        ALTER TABLE public.veterinary_staff
            ADD CONSTRAINT vet_staff_verification_evidence_check
            CHECK (
                verified_at IS NULL OR (
                    NOT is_test
                    AND verification_source IS NOT NULL
                    AND length(btrim(verification_source)) > 0
                    AND verified_by IS NOT NULL
                    AND length(btrim(verified_by)) > 0
                )
            );
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'public.veterinary_centers'::regclass
          AND conname = 'vet_centers_isolated_test_check'
    ) THEN
        ALTER TABLE public.veterinary_centers
            ADD CONSTRAINT vet_centers_isolated_test_check
            CHECK (
                NOT is_test OR (
                    NOT active AND verified_at IS NULL
                    AND official_email IS NULL AND official_phone IS NULL
                )
            );
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'public.veterinary_staff'::regclass
          AND conname = 'vet_staff_isolated_test_check'
    ) THEN
        ALTER TABLE public.veterinary_staff
            ADD CONSTRAINT vet_staff_isolated_test_check
            CHECK (
                NOT is_test OR (
                    NOT active AND verified_at IS NULL
                    AND official_email IS NULL AND official_phone IS NULL
                )
            );
    END IF;
END;
$constraints$;

-- The eventual live lookup must use only active, non-test, verified records.
-- A district/tehsil match does not establish the nearest physical facility.
CREATE INDEX IF NOT EXISTS idx_vet_centers_verified_location
    ON public.veterinary_centers (lower(btrim(district)), lower(btrim(tehsil)))
    WHERE active AND NOT is_test AND verified_at IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_vet_staff_verified_role
    ON public.veterinary_staff (center_id, role)
    WHERE active AND NOT is_test AND verified_at IS NOT NULL;

-- Reusable synthetic records for demonstrating the directory only.
-- No real facility, real staff name, email, phone, or verification is implied.
INSERT INTO public.veterinary_centers
    (center_id, name, district, tehsil, address_text, active, is_test)
VALUES (
    '161cf49d-352d-460d-a5ca-eb95df4c24a3',
    'PLDHE Demo Veterinary Center (TEST ONLY)',
    'Multan', 'Multan City',
    'Synthetic demonstration record; no physical facility',
    false, true
)
ON CONFLICT (center_id) DO NOTHING;

-- Fail if this reserved fixture UUID happens to identify a non-fixture row.
DO $center_fixture$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM public.veterinary_centers
        WHERE center_id = '161cf49d-352d-460d-a5ca-eb95df4c24a3'
          AND is_test AND NOT active AND verified_at IS NULL
          AND district = 'Multan'
    ) THEN
        RAISE EXCEPTION 'Reserved demo center ID conflicts with an existing record';
    END IF;
END;
$center_fixture$;

INSERT INTO public.veterinary_staff
    (staff_id, center_id, full_name, role, active, is_test)
VALUES
    ('cf997123-2c8f-4085-a4f8-65b6c3c9c86d',
     '161cf49d-352d-460d-a5ca-eb95df4c24a3',
     'PLDHE Demo Officer (TEST ONLY)', 'officer', false, true),
    ('56174d4c-24a3-4c4d-bade-3be0b3c30d46',
     '161cf49d-352d-460d-a5ca-eb95df4c24a3',
     'PLDHE Demo Doctor (TEST ONLY)', 'doctor', false, true)
ON CONFLICT (staff_id) DO NOTHING;

DO $staff_fixture$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM public.veterinary_staff
        WHERE staff_id = 'cf997123-2c8f-4085-a4f8-65b6c3c9c86d'
          AND center_id = '161cf49d-352d-460d-a5ca-eb95df4c24a3'
          AND role = 'officer' AND is_test AND NOT active AND verified_at IS NULL
    ) OR NOT EXISTS (
        SELECT 1 FROM public.veterinary_staff
        WHERE staff_id = '56174d4c-24a3-4c4d-bade-3be0b3c30d46'
          AND center_id = '161cf49d-352d-460d-a5ca-eb95df4c24a3'
          AND role = 'doctor' AND is_test AND NOT active AND verified_at IS NULL
    ) THEN
        RAISE EXCEPTION 'Reserved demo staff ID conflicts with an existing record';
    END IF;
END;
$staff_fixture$;

COMMIT;
