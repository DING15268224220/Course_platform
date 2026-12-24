from __future__ import annotations

import hashlib
import os
import secrets
import sqlite3
from datetime import datetime
from pathlib import Path

from flask import Flask, jsonify, request, session

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("PLATFORM_DATA_DIR", BASE_DIR / "data"))
AUDIT_DB_PATH = DATA_DIR / "audit.db"
PLATFORM_DB_PATH = DATA_DIR / "platform.db"


def load_secret_key() -> str:
    configured = os.environ.get("PLATFORM_SECRET_KEY")
    if configured:
        return configured
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    secret_file = DATA_DIR / ".secret-key"
    if secret_file.exists():
        return secret_file.read_text(encoding="utf-8").strip()
    value = secrets.token_hex(32)
    secret_file.write_text(value, encoding="utf-8")
    return value


app = Flask(__name__)
app.config.update(
    JSON_AS_ASCII=False,
    SECRET_KEY=load_secret_key(),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
)


def now_iso() -> str:
    return datetime.now().replace(microsecond=0).isoformat(sep=" ")


def get_db() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(AUDIT_DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def rows(query: str, params=()):
    conn = get_db()
    try:
        return [dict(item) for item in conn.execute(query, params).fetchall()]
    finally:
        conn.close()


def row(query: str, params=()):
    conn = get_db()
    try:
        result = conn.execute(query, params).fetchone()
        return dict(result) if result else None
    finally:
        conn.close()


def init_audit_db():
    conn = get_db()
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS users_ref (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            role TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS projects_ref (
            id INTEGER PRIMARY KEY,
            title TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS notifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL,
            title TEXT NOT NULL,
            content TEXT NOT NULL,
            is_read INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            kind TEXT NOT NULL DEFAULT 'info',
            target_page TEXT NOT NULL DEFAULT 'overview'
        );
        CREATE TABLE IF NOT EXISTS audit_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL,
            action TEXT NOT NULL,
            entity TEXT NOT NULL,
            entity_id TEXT NOT NULL,
            detail TEXT NOT NULL,
            created_at TEXT NOT NULL,
            project_id INTEGER,
            previous_hash TEXT,
            entry_hash TEXT
        );
        CREATE TABLE IF NOT EXISTS notification_events (
            event_key TEXT PRIMARY KEY,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_notifications_user ON notifications(user_id,is_read);
        CREATE INDEX IF NOT EXISTS idx_audit_logs_project ON audit_logs(project_id,created_at);
        """
    )
    conn.commit()
    migrate_from_platform_db(conn)
    conn.close()


def migrate_from_platform_db(conn: sqlite3.Connection):
    if not PLATFORM_DB_PATH.exists():
        return

    try:
        old = sqlite3.connect(PLATFORM_DB_PATH)
        old.row_factory = sqlite3.Row
    except sqlite3.Error:
        return

    try:
        # 1. 用户/项目引用同步
        try:
            for item in old.execute("SELECT id,name,role FROM users").fetchall():
                conn.execute(
                    "INSERT OR REPLACE INTO users_ref(id,name,role) VALUES(?,?,?)",
                    (item["id"], item["name"], item["role"]),
                )
        except sqlite3.Error:
            pass

        try:
            for item in old.execute("SELECT id,title FROM projects").fetchall():
                conn.execute(
                    "INSERT OR REPLACE INTO projects_ref(id,title) VALUES(?,?)",
                    (item["id"], item["title"]),
                )
        except sqlite3.Error:
            pass

        # 2. 首次迁移审计日志（保留原 id 和哈希链字段）
        audit_count = conn.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0]
        if audit_count == 0:
            try:
                old_rows = old.execute(
                    """SELECT id,user_id,action,entity,entity_id,detail,created_at,
                              project_id,previous_hash,entry_hash
                       FROM audit_logs ORDER BY id"""
                ).fetchall()
                for item in old_rows:
                    conn.execute(
                        """INSERT INTO audit_logs(
                               id,user_id,action,entity,entity_id,detail,created_at,
                               project_id,previous_hash,entry_hash
                           ) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                        (
                            item["id"],
                            item["user_id"],
                            item["action"],
                            item["entity"],
                            item["entity_id"],
                            item["detail"],
                            item["created_at"],
                            item["project_id"],
                            item["previous_hash"],
                            item["entry_hash"],
                        ),
                    )
            except sqlite3.Error:
                pass

        # 3. 首次迁移通知
        notify_count = conn.execute("SELECT COUNT(*) FROM notifications").fetchone()[0]
        if notify_count == 0:
            try:
                old_rows = old.execute(
                    """SELECT id,user_id,title,content,is_read,created_at,kind,target_page
                       FROM notifications ORDER BY id"""
                ).fetchall()
                for item in old_rows:
                    conn.execute(
                        """INSERT INTO notifications(
                               id,user_id,title,content,is_read,created_at,kind,target_page
                           ) VALUES(?,?,?,?,?,?,?,?)""",
                        (
                            item["id"],
                            item["user_id"],
                            item["title"],
                            item["content"],
                            item["is_read"],
                            item["created_at"],
                            item["kind"],
                            item["target_page"],
                        ),
                    )
            except sqlite3.Error:
                pass

        # 4. 首次迁移通知事件
        event_count = conn.execute("SELECT COUNT(*) FROM notification_events").fetchone()[0]
        if event_count == 0:
            try:
                old_rows = old.execute(
                    "SELECT event_key,created_at FROM notification_events ORDER BY event_key"
                ).fetchall()
                for item in old_rows:
                    conn.execute(
                        "INSERT OR IGNORE INTO notification_events(event_key,created_at) VALUES(?,?)",
                        (item["event_key"], item["created_at"]),
                    )
            except sqlite3.Error:
                pass

        conn.commit()
    finally:
        old.close()


def write_audit(user_id: str, action: str, entity: str, entity_id: str, detail: str, project_id=None):
    conn = get_db()
    created_at = now_iso()
    previous = conn.execute(
        "SELECT entry_hash FROM audit_logs WHERE entry_hash IS NOT NULL ORDER BY id DESC LIMIT 1"
    ).fetchone()
    previous_hash = previous["entry_hash"] if previous else "GENESIS"
    payload = "|".join(
        str(item)
        for item in (
            previous_hash,
            user_id,
            action,
            entity,
            entity_id,
            detail,
            created_at,
            project_id or "",
        )
    )
    entry_hash = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    conn.execute(
        """INSERT INTO audit_logs(
               user_id,action,entity,entity_id,detail,created_at,
               project_id,previous_hash,entry_hash
           ) VALUES(?,?,?,?,?,?,?,?,?)""",
        (
            user_id,
            action,
            entity,
            str(entity_id),
            detail,
            created_at,
            project_id,
            previous_hash,
            entry_hash,
        ),
    )
    conn.commit()
    conn.close()


def verify_audit_chain():
    entries = rows(
        """SELECT id,user_id,action,entity,entity_id,detail,created_at,
                  project_id,previous_hash,entry_hash
           FROM audit_logs WHERE entry_hash IS NOT NULL ORDER BY id"""
    )
    previous_hash = "GENESIS"
    for entry in entries:
        if entry["previous_hash"] != previous_hash:
            return False, entry["id"]
        payload = "|".join(
            str(item)
            for item in (
                previous_hash,
                entry["user_id"],
                entry["action"],
                entry["entity"],
                entry["entity_id"],
                entry["detail"],
                entry["created_at"],
                entry["project_id"] or "",
            )
        )
        expected = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        if not secrets.compare_digest(expected, entry["entry_hash"]):
            return False, entry["id"]
        previous_hash = entry["entry_hash"]
    return True, None


def current_session_user():
    user_id = session.get("user_id")
    if not user_id:
        return None
    return row("SELECT id,name,role FROM users_ref WHERE id=?", (user_id,))


def require_admin():
    user = current_session_user()
    if not user:
        return None, (jsonify({"ok": False, "message": "请先登录"}), 401)
    if user["role"] != "admin":
        return None, (jsonify({"ok": False, "message": "当前角色无权执行此操作"}), 403)
    return user, None


@app.get("/health")
def health():
    return jsonify({"ok": True, "service": "audit-notify-service", "time": now_iso()})


@app.post("/internal/audit")
def internal_audit():
    data = request.get_json(silent=True) or {}
    user_id = str(data.get("user_id", "")).strip()
    action = str(data.get("action", "")).strip()
    entity = str(data.get("entity", "")).strip()
    entity_id = str(data.get("entity_id", "")).strip()
    detail = str(data.get("detail", "")).strip()
    project_id = data.get("project_id")
    if not user_id or not action or not entity or not entity_id:
        return jsonify({"ok": False, "message": "审计参数不完整"}), 400
    write_audit(user_id, action, entity, entity_id, detail, project_id)
    return jsonify({"ok": True})


@app.post("/internal/notify")
def internal_notify():
    data = request.get_json(silent=True) or {}
    user_id = str(data.get("user_id", "")).strip()
    title = str(data.get("title", "")).strip()
    content = str(data.get("content", "")).strip()
    kind = str(data.get("kind", "info")).strip() or "info"
    target_page = str(data.get("target_page", "overview")).strip() or "overview"
    event_key = str(data.get("event_key", "")).strip()

    if not user_id or not title:
        return jsonify({"ok": False, "message": "通知参数不完整"}), 400

    conn = get_db()
    inserted = True
    if event_key:
        cur = conn.execute(
            "INSERT OR IGNORE INTO notification_events(event_key,created_at) VALUES(?,?)",
            (event_key, now_iso()),
        )
        inserted = cur.rowcount > 0

    if inserted:
        conn.execute(
            """INSERT INTO notifications(user_id,title,content,is_read,created_at,kind,target_page)
               VALUES(?,?,?,?,?,?,?)""",
            (user_id, title, content, 0, now_iso(), kind, target_page),
        )
    conn.commit()
    conn.close()
    return jsonify({"ok": True, "inserted": inserted})


@app.get("/internal/notifications")
def internal_notifications():
    user_id = str(request.args.get("user_id", "")).strip()
    limit = max(1, min(100, request.args.get("limit", 20, type=int) or 20))
    if not user_id:
        return jsonify({"ok": False, "message": "缺少 user_id"}), 400
    items = rows(
        "SELECT * FROM notifications WHERE user_id=? ORDER BY id DESC LIMIT ?",
        (user_id, limit),
    )
    return jsonify({"ok": True, "items": items})


@app.get("/internal/audit-logs")
def internal_audit_logs():
    project_id = request.args.get("project_id", type=int)
    user_id = str(request.args.get("user_id", "")).strip()
    limit = max(1, min(200, request.args.get("limit", 100, type=int) or 100))

    conditions = []
    params = []

    if project_id is not None:
        conditions.append("(l.project_id=? OR (l.project_id IS NULL AND l.entity_id=?))")
        params.extend([project_id, str(project_id)])
    if user_id:
        conditions.append("l.user_id=?")
        params.append(user_id)

    where_sql = (" WHERE " + " AND ".join(conditions)) if conditions else ""
    items = rows(
        f"""SELECT l.*,u.name AS user_name,u.role AS user_role,p.title AS project_title
            FROM audit_logs l
            LEFT JOIN users_ref u ON u.id=l.user_id
            LEFT JOIN projects_ref p ON p.id=l.project_id
            {where_sql}
            ORDER BY l.id DESC LIMIT ?""",
        (*params, limit),
    )
    return jsonify({"ok": True, "items": items})


@app.post("/api/notifications/<int:notification_id>/read")
def mark_notification_read(notification_id: int):
    user = current_session_user()
    if not user:
        return jsonify({"ok": False, "message": "请先登录"}), 401
    conn = get_db()
    cur = conn.execute(
        "UPDATE notifications SET is_read=1 WHERE id=? AND user_id=?",
        (notification_id, user["id"]),
    )
    conn.commit()
    conn.close()
    if cur.rowcount == 0:
        return jsonify({"ok": False, "message": "通知不存在"}), 404
    return jsonify({"ok": True, "message": "通知已读"})


@app.post("/api/notifications/read-all")
def mark_all_notifications_read():
    user = current_session_user()
    if not user:
        return jsonify({"ok": False, "message": "请先登录"}), 401
    conn = get_db()
    conn.execute("UPDATE notifications SET is_read=1 WHERE user_id=?", (user["id"],))
    conn.commit()
    conn.close()
    return jsonify({"ok": True, "message": "已全部标为已读"})


@app.get("/api/audit/verify")
def verify_audit_log():
    _, error = require_admin()
    if error:
        return error
    valid, broken_id = verify_audit_chain()
    return jsonify(
        {
            "ok": True,
            "valid": valid,
            "broken_log_id": broken_id,
            "message": "审计链完整" if valid else f"审计链在日志 #{broken_id} 处校验失败",
        }
    )


@app.get("/api/admin/audit-logs")
def admin_audit_logs():
    _, error = require_admin()
    if error:
        return error

    page = max(1, request.args.get("page", 1, type=int) or 1)
    page_size = max(1, min(100, request.args.get("page_size", 50, type=int) or 50))

    project_id = str(request.args.get("project_id", "")).strip()
    user_id = str(request.args.get("user_id", "")).strip()
    action = str(request.args.get("action", "")).strip()
    entity = str(request.args.get("entity", "")).strip()
    keyword = str(request.args.get("keyword", "")).strip()
    start_date = str(request.args.get("start_date", "")).strip()
    end_date = str(request.args.get("end_date", "")).strip()

    conditions = []
    params = []

    if project_id == "none":
        conditions.append("l.project_id IS NULL")
    elif project_id:
        try:
            conditions.append("l.project_id = ?")
            params.append(int(project_id))
        except ValueError:
            return jsonify({"ok": False, "message": "项目筛选参数无效"}), 400

    if user_id:
        conditions.append("l.user_id = ?")
        params.append(user_id)
    if action:
        conditions.append("l.action = ?")
        params.append(action)
    if entity:
        conditions.append("l.entity = ?")
        params.append(entity)
    if keyword:
        conditions.append("(l.detail LIKE ? OR l.entity_id LIKE ? OR u.name LIKE ?)")
        like = f"%{keyword}%"
        params.extend([like, like, like])
    if start_date:
        conditions.append("l.created_at >= ?")
        params.append(start_date + " 00:00:00")
    if end_date:
        conditions.append("l.created_at <= ?")
        params.append(end_date + " 23:59:59")

    where_sql = (" WHERE " + " AND ".join(conditions)) if conditions else ""
    base_sql = """FROM audit_logs l
                  LEFT JOIN users_ref u ON u.id=l.user_id
                  LEFT JOIN projects_ref p ON p.id=l.project_id"""

    conn = get_db()
    total = conn.execute(f"SELECT COUNT(*) AS n {base_sql}{where_sql}", params).fetchone()["n"]
    offset = (page - 1) * page_size
    items = [
        dict(item)
        for item in conn.execute(
            f"""SELECT l.*,u.name AS user_name,u.role AS user_role,p.title AS project_title
                {base_sql}{where_sql}
                ORDER BY l.id DESC LIMIT ? OFFSET ?""",
            (*params, page_size, offset),
        ).fetchall()
    ]
    conn.close()

    total_pages = max(1, (total + page_size - 1) // page_size)
    return jsonify(
        {
            "ok": True,
            "items": items,
            "total": total,
            "page": page,
            "page_size": page_size,
            "total_pages": total_pages,
            "users": rows("SELECT id,name,role FROM users_ref ORDER BY id"),
            "projects": rows("SELECT id,title FROM projects_ref ORDER BY id"),
            "actions": rows("SELECT DISTINCT action FROM audit_logs ORDER BY action"),
        }
    )


with app.app_context():
    init_audit_db()


if __name__ == "__main__":
    port = int(os.environ.get("AUDIT_PORT", "5001"))
    app.run(host="127.0.0.1", port=port, debug=False, threaded=True)