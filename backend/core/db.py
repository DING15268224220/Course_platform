"""在同一次应用上下文中共享连接，在上下文结束时关闭。"""
from __future__ import annotations

import sqlite3

from flask import current_app, g


def get_db():
    if "db" not in g:
        current_app.config["DATA_DIR"].mkdir(parents=True, exist_ok=True)
        current_app.config["UPLOAD_DIR"].mkdir(parents=True, exist_ok=True)
        if current_app.config["CLUSTER"]:
            from backend.cluster_db import Postgres

            g.db = Postgres()
            return g.db
        g.db = sqlite3.connect(current_app.config["DB_PATH"])
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


def close_db(_error=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def rows(query: str, params=()):
    return [dict(row) for row in get_db().execute(query, params).fetchall()]


def row(query: str, params=()):
    result = get_db().execute(query, params).fetchone()
    return dict(result) if result else None
