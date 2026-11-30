from contextlib import contextmanager
import psycopg
from psycopg.rows import dict_row
from api.config import settings


@contextmanager
def get_conn():
    conn = psycopg.connect(settings.DATABASE_URL, row_factory=dict_row)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_system_settings(conn) -> dict:
    with conn.cursor() as cur:
        cur.execute("SELECT key, value FROM system_settings")
        rows = cur.fetchall()
    return {row["key"]: row["value"] for row in rows}
