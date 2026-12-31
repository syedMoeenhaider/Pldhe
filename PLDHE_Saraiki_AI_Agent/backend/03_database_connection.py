"""PLDHE database smoke test for the referral foundation and later migrations.

Checks required table names, rather than enforcing an exact table count.
No writes or database credentials are printed.
"""
import os
import sys

try:
    import psycopg
except ImportError:
    sys.exit('Missing dependency. Run: python -m pip install "psycopg[binary]>=3.2,<4"')

REQUIRED_TABLES = {
    "farmers", "farmer_contacts", "farmer_locations", "call_sessions",
    "veterinary_centers", "veterinary_staff", "service_cases",
    "case_status_history", "doctor_assignments", "government_complaints",
    "vaccination_requests", "notifications", "automation_jobs",
    "veterinary_referrals", "veterinary_referral_events",
}


def main() -> None:
    password = os.getenv("PLDHE_DB_PASSWORD")
    if not password:
        sys.exit("PLDHE_DB_PASSWORD is missing. Set it in PowerShell before running.")

    try:
        with psycopg.connect(
            host=os.getenv("PLDHE_DB_HOST", "127.0.0.1"),
            port=int(os.getenv("PLDHE_DB_PORT", "5432")),
            dbname=os.getenv("PLDHE_DB_NAME", "pldhe_db"),
            user=os.getenv("PLDHE_DB_USER", "pldhe_app"),
            password=password,
            connect_timeout=5,
        ) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT current_database(), current_user")
                db_name, db_user = cur.fetchone()
                cur.execute(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = 'public' AND table_type = 'BASE TABLE'"
                )
                tables = {row[0] for row in cur.fetchall()}

        print(f"Connected: database={db_name}, user={db_user}, tables={len(tables)}")
        missing = REQUIRED_TABLES - tables
        if missing:
            sys.exit("Missing required PLDHE tables: " + ", ".join(sorted(missing)))
        print("PLDHE database connection test PASSED")
    except (psycopg.Error, ValueError) as exc:
        print(f"Connection failed: {type(exc).__name__}. Check credentials, port and container status.")
        sys.exit(1)


if __name__ == "__main__":
    main()
