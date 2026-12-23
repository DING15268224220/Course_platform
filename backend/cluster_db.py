"""PostgreSQL support for the small SQL dialect used by app.py."""
import sqlite3
import psycopg2
from psycopg2.extras import DictCursor


def translate(sql):
    sql = sql.strip().rstrip(";")
    if sql.startswith("INSERT OR IGNORE INTO"):
        sql = sql.replace("INSERT OR IGNORE INTO", "INSERT INTO", 1) + " ON CONFLICT DO NOTHING"
    return (sql.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "SERIAL PRIMARY KEY")
            .replace("last_insert_rowid()", "LASTVAL()")
            .replace("GROUP_CONCAT(", "STRING_AGG(")
            .replace("REAL", "DOUBLE PRECISION")
            .replace("%", "%%").replace("?", "%s"))


class Postgres:
    def __init__(self):
        self.conn = psycopg2.connect(connect_timeout=3, cursor_factory=DictCursor,
                                     options="-c lock_timeout=8000 -c statement_timeout=30000")

    def execute(self, query, params=()):
        cursor = self.conn.cursor()
        try:
            cursor.execute(translate(query), params)
        except psycopg2.IntegrityError as exc:
            raise sqlite3.IntegrityError(str(exc)) from exc
        return cursor

    def executemany(self, query, params):
        with self.conn.cursor() as cursor:
            cursor.executemany(translate(query), params)

    def executescript(self, script):
        with self.conn.cursor() as cursor:
            cursor.execute(translate(script))

    def lock(self, scope, key):
        self.execute("SELECT pg_advisory_xact_lock(?,?)", (scope, key))

    def commit(self):
        self.conn.commit()

    def rollback(self):
        self.conn.rollback()

    def close(self):
        self.conn.close()


def init_cluster(db):
    db.executescript("""
        CREATE UNIQUE INDEX IF NOT EXISTS unique_publication_version
            ON grade_publications(project_id, version);
        CREATE UNIQUE INDEX IF NOT EXISTS one_active_publication
            ON grade_publications(project_id) WHERE active=1;
        CREATE TABLE IF NOT EXISTS delivery_jobs (
            id BIGSERIAL PRIMARY KEY, publication_id INT NOT NULL REFERENCES grade_publications(id),
            user_id TEXT NOT NULL REFERENCES users(id), status TEXT NOT NULL DEFAULT 'pending',
            attempts INT NOT NULL DEFAULT 0, available_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            UNIQUE(publication_id,user_id)
        );
        CREATE INDEX IF NOT EXISTS pending_jobs ON delivery_jobs(available_at,id) WHERE status='pending';
        CREATE TABLE IF NOT EXISTS worker_status (
            node TEXT PRIMARY KEY, seen TIMESTAMPTZ NOT NULL, completed BIGINT NOT NULL DEFAULT 0
        );
    """)
    db.commit()
