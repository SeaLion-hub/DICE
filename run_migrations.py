#!/usr/bin/env python3
"""
Apply SQL migrations in order. Skips already-applied files (recorded in schema_migrations).
Run from backend directory: python run_migrations.py
"""
import os
import sys

import psycopg2

from config import settings

# 적용 순서 (의존성 반영)
MIGRATIONS = [
    "000_init.sql",
    "001_add_ai_fields.sql",
    "002_auth.sql",
    "003_user_profiles.sql",
    "004_search_trgm.sql",
    "005_search_fts.sql",
    "006_hashtags_gin_index.sql",
    "007_link_health.sql",
    "008_detailed_hashtags.sql",
    "009_add_raw_text.sql",
    "015_update_keyword_whitelist.sql",
    "016_add_manual_edit_flag.sql",
    "017_notification_settings.sql",
    "018_add_user_role.sql",
]

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))


def main():
    dsn = settings.database_url
    if not dsn:
        print("DATABASE_URL not set", file=sys.stderr)
        sys.exit(1)

    with psycopg2.connect(dsn) as conn, conn.cursor() as cur:
        # 이력 테이블 생성 (없으면)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS schema_migrations (
                filename TEXT PRIMARY KEY,
                applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
            );
        """)
        conn.commit()

        for filename in MIGRATIONS:
            path = os.path.join(SCRIPT_DIR, filename)
            if not os.path.exists(path):
                print(f"  Skip (file not found): {filename}")
                continue

            cur.execute("SELECT 1 FROM schema_migrations WHERE filename = %s", (filename,))
            if cur.fetchone():
                print(f"  Skip (already applied): {filename}")
                continue

            with open(path, "r", encoding="utf-8") as f:
                ddl = f.read()

            try:
                cur.execute(ddl)
                cur.execute(
                    "INSERT INTO schema_migrations (filename) VALUES (%s)",
                    (filename,),
                )
                conn.commit()
                print(f"  Applied: {filename}")
            except Exception as e:
                conn.rollback()
                print(f"  FAILED: {filename} - {e}", file=sys.stderr)
                sys.exit(1)

    print("Migrations finished.")


if __name__ == "__main__":
    main()
