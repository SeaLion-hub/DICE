import psycopg2
from psycopg2.extras import RealDictCursor

from config import settings

url = settings.database_url

with psycopg2.connect(url) as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
    cur.execute("SELECT college_key, title, published_at FROM notices ORDER BY published_at DESC LIMIT 10;")
    for row in cur.fetchall():
        print(row)
