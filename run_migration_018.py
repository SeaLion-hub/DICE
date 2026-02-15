from urllib.parse import urlparse, unquote

import psycopg2

from config import settings

dsn = settings.database_url

u = urlparse(dsn)
params = dict(
    host=u.hostname,
    port=u.port or 5432,
    dbname=u.path.lstrip("/"),
    user=unquote(u.username) if u.username else None,
    password=unquote(u.password) if u.password else None,
)

with open("018_add_user_role.sql", "r", encoding="utf-8") as f:
    ddl = f.read()

with psycopg2.connect(**params) as conn, conn.cursor() as cur:
    cur.execute(ddl)
    conn.commit()

print("✅ 018_add_user_role.sql applied")
