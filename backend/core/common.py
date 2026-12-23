"""共用的时间、分值校验和站内通知操作。"""
from __future__ import annotations

from datetime import datetime

from backend.core.access import APIError
from backend.core.db import get_db


def now_iso() -> str:
    return datetime.now().replace(microsecond=0).isoformat(sep=" ")


def parse_deadline(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=None)


def parse_score(value, label="评分") -> float:
    try:
        score = float(value)
    except (TypeError, ValueError):
        raise APIError(f"{label}必须是数字")
    if not 0 <= score <= 100:
        raise APIError(f"{label}应为 0—100")
    return score


def notify(user_id: str, title: str, content: str, kind="info", target_page="overview"):
    get_db().execute(
        "INSERT INTO notifications(user_id, title, content, is_read, created_at, kind, target_page) VALUES(?,?,?,?,?,?,?)",
        (user_id, title, content, 0, now_iso(), kind, target_page),
    )


def notify_once(event_key: str, user_id: str, title: str, content: str, kind="info", target_page="overview"):
    db = get_db()
    inserted = db.execute(
        "INSERT OR IGNORE INTO notification_events(event_key,created_at) VALUES(?,?)",
        (event_key, now_iso()),
    )
    if inserted.rowcount:
        notify(user_id, title, content, kind, target_page)
