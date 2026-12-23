"""记录关键操作、验证审计链，提供管理员查询与数据库备份。"""
from __future__ import annotations

import hashlib
import secrets
import sqlite3
from datetime import datetime

from flask import Blueprint, current_app, jsonify, request

from backend.core.access import abort_json, require_role
from backend.core.common import now_iso
from backend.core.db import get_db, rows


bp = Blueprint("audit", __name__)


def audit(user_id: str, action: str, entity: str, entity_id: str, detail: str, project_id=None):
    db = get_db()
    created_at = now_iso()
    if current_app.config["CLUSTER"]:
        db.lock(2, 0)  # serialize chain tails across the two servers
    previous = db.execute("SELECT entry_hash FROM audit_logs WHERE entry_hash IS NOT NULL ORDER BY id DESC LIMIT 1").fetchone()
    previous_hash = previous[0] if previous else "GENESIS"
    payload = "|".join(str(item) for item in (previous_hash, user_id, action, entity, entity_id, detail, created_at, project_id or ""))
    entry_hash = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    db.execute(
        """INSERT INTO audit_logs(
               user_id,action,entity,entity_id,detail,created_at,project_id,previous_hash,entry_hash
           ) VALUES(?,?,?,?,?,?,?,?,?)""",
        (user_id, action, entity, str(entity_id), detail, created_at, project_id, previous_hash, entry_hash),
    )


def verify_audit_chain():
    entries = rows(
        """SELECT id,user_id,action,entity,entity_id,detail,created_at,project_id,previous_hash,entry_hash
           FROM audit_logs WHERE entry_hash IS NOT NULL ORDER BY id"""
    )
    previous_hash = "GENESIS"
    for entry in entries:
        if entry["previous_hash"] != previous_hash:
            return False, entry["id"]
        payload = "|".join(
            str(item)
            for item in (
                previous_hash, entry["user_id"], entry["action"], entry["entity"], entry["entity_id"],
                entry["detail"], entry["created_at"], entry["project_id"] or "",
            )
        )
        expected = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        if not secrets.compare_digest(expected, entry["entry_hash"]):
            return False, entry["id"]
        previous_hash = entry["entry_hash"]
    return True, None


@bp.get("/api/admin/audit-logs")
def admin_audit_logs():
    user, error = require_role("admin")
    if error:
        return error

    page = max(1, request.args.get("page", 1, type=int) or 1)
    page_size = request.args.get("page_size", 50, type=int) or 50
    page_size = max(1, min(100, page_size))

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
            return abort_json("项目筛选参数无效")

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
                  JOIN users u ON u.id=l.user_id
                  LEFT JOIN projects p ON p.id=l.project_id"""

    db = get_db()
    total = db.execute(
        f"SELECT COUNT(*) AS n {base_sql}{where_sql}",
        params,
    ).fetchone()["n"]

    offset = (page - 1) * page_size
    items = rows(
        f"""SELECT l.*,u.name AS user_name,u.role AS user_role,p.title AS project_title
            {base_sql}{where_sql}
            ORDER BY l.id DESC LIMIT ? OFFSET ?""",
        (*params, page_size, offset),
    )

    total_pages = max(1, (total + page_size - 1) // page_size)

    return jsonify(
        {
            "ok": True,
            "items": items,
            "total": total,
            "page": page,
            "page_size": page_size,
            "total_pages": total_pages,
            "users": rows("SELECT id,name,role FROM users ORDER BY id"),
            "projects": rows("SELECT id,title FROM projects ORDER BY id"),
            "actions": rows("SELECT DISTINCT action FROM audit_logs ORDER BY action"),
        }
    )


@bp.get("/api/audit/verify")
def verify_audit_log():
    user, error = require_role("admin")
    if error:
        return error
    valid, broken_id = verify_audit_chain()
    return jsonify({"ok": True, "valid": valid, "broken_log_id": broken_id, "message": "审计链完整" if valid else f"审计链在日志 #{broken_id} 处校验失败"})


@bp.post("/api/admin/backup")
def create_database_backup():
    user, error = require_role("admin")
    if error:
        return error
    backup_dir = current_app.config["DATA_DIR"] / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup_path = backup_dir / f"platform-{datetime.now().strftime('%Y%m%d-%H%M%S')}.db"
    if current_app.config["CLUSTER"]:
        backup_path = backup_dir / f"platform-{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}.dump"
        current_app.extensions["cluster"].backup(backup_path)
    audit(user["id"], "backup", "database", backup_path.name, "创建数据库全量备份")
    get_db().commit()
    if not current_app.config["CLUSTER"]:
        target = sqlite3.connect(backup_path)
        try:
            get_db().backup(target)
        finally:
            target.close()
    return jsonify({"ok": True, "message": "数据库备份已完成", "file": str(backup_path), "size": backup_path.stat().st_size})
