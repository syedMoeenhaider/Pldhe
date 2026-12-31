-- PLDHE migration 07: identify an explicit synthetic farmer for demo handoff.
-- No real identity verification, external communication, or production consent.
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

DO $guard$
BEGIN
    IF current_database() <> 'pldhe_db' THEN
        RAISE EXCEPTION 'This migration must be run against pldhe_db';
    END IF;
    IF to_regclass('public.conversation_intakes') IS NULL THEN
        RAISE EXCEPTION 'Run migration 06 first';
    END IF;
END;
$guard$;

ALTER TABLE public.farmers
    ADD COLUMN IF NOT EXISTS is_test boolean NOT NULL DEFAULT false;

-- Mark only the existing synthetic fixture established in this local project.
-- Do not label arbitrary farmers, or a farmer with a non-test case, as demo.
DO $demo$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM public.farmers f
        WHERE f.farmer_id = '7cbaf564-8737-4bc0-82c7-e9972332a102'::uuid
          AND f.full_name = 'Test Farmer'
          AND EXISTS (
              SELECT 1 FROM public.service_cases c
              WHERE c.farmer_id = f.farmer_id AND c.is_test
                AND c.tracking_id = 'PLDHE-31CD89B430AFE8926EBF'
          )
          AND NOT EXISTS (
              SELECT 1 FROM public.service_cases c
              WHERE c.farmer_id = f.farmer_id AND NOT c.is_test
          )
    ) THEN
        RAISE EXCEPTION 'Existing synthetic farmer could not be verified; do not relabel a different record';
    END IF;

    UPDATE public.farmers
    SET is_test = TRUE
    WHERE farmer_id = '7cbaf564-8737-4bc0-82c7-e9972332a102'::uuid
      AND NOT is_test;
END;
$demo$;

COMMENT ON COLUMN public.farmers.is_test IS
    'Explicit synthetic demo profile flag. This does not verify a real farmer or authorize contact.';

COMMIT;
