-- PLDHE migration 03: durable automation queue and worker leases.
-- Target: pldhe_db only. No cases or jobs are deleted or dispatched.
-- Run as the existing database/table owner with psql ON_ERROR_STOP=1.

BEGIN;

SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

DO $guard$
BEGIN
    IF current_database() <> 'pldhe_db' THEN
        RAISE EXCEPTION 'This migration must be run against pldhe_db';
    END IF;
    IF to_regclass('public.automation_jobs') IS NULL THEN
        RAISE EXCEPTION 'The automation_jobs foundation table does not exist';
    END IF;
END;
$guard$;

ALTER TABLE public.automation_jobs
    ADD COLUMN IF NOT EXISTS available_at timestamptz NOT NULL DEFAULT now(),
    ADD COLUMN IF NOT EXISTS max_attempts integer NOT NULL DEFAULT 5,
    ADD COLUMN IF NOT EXISTS lease_token uuid,
    ADD COLUMN IF NOT EXISTS lease_expires_at timestamptz,
    ADD COLUMN IF NOT EXISTS completed_at timestamptz,
    ADD COLUMN IF NOT EXISTS result_code text;

-- Preserve queued jobs. If an unexpected old worker has a running job without
-- a valid lease, fail the entire migration rather than silently reset that job.
DO $constraints$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'public.automation_jobs'::regclass
          AND conname = 'automation_jobs_max_attempts_check'
    ) THEN
        ALTER TABLE public.automation_jobs
            ADD CONSTRAINT automation_jobs_max_attempts_check
            CHECK (max_attempts BETWEEN 1 AND 20);
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'public.automation_jobs'::regclass
          AND conname = 'automation_jobs_lease_state_check'
    ) THEN
        ALTER TABLE public.automation_jobs
            ADD CONSTRAINT automation_jobs_lease_state_check
            CHECK (
                (status = 'running'
                 AND lease_token IS NOT NULL
                 AND lease_expires_at IS NOT NULL)
                OR
                (status <> 'running' AND lease_expires_at IS NULL)
            );
    END IF;
END;
$constraints$;

-- Eligible queued/retrying jobs, ordered for efficient claiming.
CREATE INDEX IF NOT EXISTS idx_automation_jobs_ready_to_claim
    ON public.automation_jobs
       (workflow_type, available_at, created_at, job_id)
    WHERE status IN ('queued', 'retrying');

-- Running jobs whose ownership lease may expire.
CREATE INDEX IF NOT EXISTS idx_automation_jobs_expired_lease
    ON public.automation_jobs
       (workflow_type, lease_expires_at, job_id)
    WHERE status = 'running';

COMMENT ON COLUMN public.automation_jobs.available_at IS
    'Earliest time a queued or retrying job is eligible for processing.';
COMMENT ON COLUMN public.automation_jobs.max_attempts IS
    'Maximum worker claims permitted before terminal failure.';
COMMENT ON COLUMN public.automation_jobs.lease_token IS
    'Unique token of the latest claim. Retained after completion for idempotent acknowledgments.';
COMMENT ON COLUMN public.automation_jobs.lease_expires_at IS
    'Deadline for the active worker claim. Null when not running.';
COMMENT ON COLUMN public.automation_jobs.completed_at IS
    'Set when the job succeeds or reaches terminal failure.';
COMMENT ON COLUMN public.automation_jobs.result_code IS
    'Internal structured routing result; not proof of any external submission.';

COMMIT;
