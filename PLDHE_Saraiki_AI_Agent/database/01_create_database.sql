
SELECT 'CREATE DATABASE pldhe_db OWNER automation_user'
WHERE NOT EXISTS (
    SELECT 1 FROM pg_database WHERE datname = 'pldhe_db'
)\gexec
