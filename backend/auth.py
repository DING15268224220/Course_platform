"""身份认证、登录会话、密码管理与全局 API 保护。"""
from __future__ import annotations

import secrets
from datetime import datetime, timedelta

from flask import Blueprint, current_app, jsonify, request, session
from werkzeug.security import check_password_hash, generate_password_hash

from backend.audit import audit
from backend.core.access import APIError, current_user
from backend.core.common import parse_deadline
from backend.core.db import get_db, row, rows


bp = Blueprint("auth", __name__)
PUBLIC_API_PATHS = {"/api/health", "/api/demo-users", "/api/login", "/api/session"}


@bp.before_app_request
def protect_api():
    if not request.path.startswith("/api/") or request.path in PUBLIC_API_PATHS:
        return None
    current_user()
    if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        if current_app.config.get("TESTING") and request.headers.get("X-User-Id"):
            return None
        if not secrets.compare_digest(request.headers.get("X-CSRF-Token", ""), session.get("csrf_token", "")):
            raise APIError("安全校验失败，请刷新页面后重试", 403)
    return None


@bp.get("/api/demo-users")
def demo_users():
    if not current_app.config.get("DEMO_MODE"):
        return jsonify({"ok": True, "users": []})
    return jsonify(
        {
            "ok": True,
            "users": rows(
                "SELECT id,name,role FROM users WHERE active=1 ORDER BY CASE role WHEN 'admin' THEN 1 WHEN 'teacher' THEN 2 WHEN 'assistant' THEN 3 ELSE 4 END,id"
            ),
            "password_hint": "初始演示密码：123456（如已修改请使用新密码）" if current_app.config["DEMO_PASSWORD"] == "123456" else "请使用管理员配置的演示密码",
        }
    )


@bp.get("/api/session")
def session_status():
    user_id = session.get("user_id")
    if not user_id:
        return jsonify({"ok": True, "authenticated": False})
    user = row("SELECT id,name,role,active FROM users WHERE id=?", (user_id,))
    if not user or not user["active"]:
        session.clear()
        return jsonify({"ok": True, "authenticated": False})
    return jsonify({"ok": True, "authenticated": True, "current_user": user, "csrf_token": session.get("csrf_token")})


@bp.post("/api/login")
def login():
    data = request.get_json(silent=True) or {}
    user_id = str(data.get("user_id", "")).strip()
    password = str(data.get("password", ""))
    user = row("SELECT * FROM users WHERE id=?", (user_id,))
    if user and user.get("locked_until"):
        try:
            locked_until = parse_deadline(user["locked_until"])
        except ValueError:
            locked_until = datetime.min
        if locked_until > datetime.now():
            raise APIError(f"账号已临时锁定，请在 {locked_until.strftime('%H:%M')} 后重试", 423)
        get_db().execute("UPDATE users SET failed_attempts=0,locked_until=NULL WHERE id=?", (user_id,))
        get_db().commit()
        user["failed_attempts"] = 0
        user["locked_until"] = None
    if not user or not user.get("active", 1) or not check_password_hash(user.get("password_hash") or "", password):
        if user and user.get("active", 1):
            attempts = int(user.get("failed_attempts") or 0) + 1
            locked_until = (datetime.now() + timedelta(minutes=15)).replace(microsecond=0).isoformat(sep=" ") if attempts >= 5 else None
            db = get_db()
            db.execute("UPDATE users SET failed_attempts=?,locked_until=? WHERE id=?", (attempts, locked_until, user_id))
            audit(user_id, "login_failed", "user", user_id, f"登录失败第 {attempts} 次" + ("，账号锁定 15 分钟" if locked_until else ""))
            db.commit()
        raise APIError("账号或密码错误", 401)
    get_db().execute("UPDATE users SET failed_attempts=0,locked_until=NULL WHERE id=?", (user_id,))
    audit(user["id"], "login", "user", user["id"], "登录成功")
    get_db().commit()
    session.clear()
    session["user_id"] = user["id"]
    session["csrf_token"] = secrets.token_urlsafe(24)
    return jsonify(
        {
            "ok": True,
            "message": "登录成功",
            "current_user": {key: user[key] for key in ("id", "name", "role")},
            "csrf_token": session["csrf_token"],
        }
    )


@bp.post("/api/logout")
def logout():
    session.clear()
    return jsonify({"ok": True, "message": "已安全退出"})


@bp.post("/api/change-password")
def change_password():
    user = current_user()
    data = request.get_json(silent=True) or {}
    old_password = str(data.get("old_password", ""))
    new_password = str(data.get("new_password", ""))
    confirm_password = str(data.get("confirm_password", ""))

    if not old_password or not new_password:
        raise APIError("请填写原密码和新密码")
    if len(new_password) < 6 or len(new_password) > 64:
        raise APIError("新密码长度必须为 6—64 位")
    if new_password != confirm_password:
        raise APIError("两次输入的新密码不一致")
    if new_password == old_password:
        raise APIError("新密码不能与原密码相同")

    record = row("SELECT password_hash FROM users WHERE id=?", (user["id"],))
    if not record or not check_password_hash(record.get("password_hash") or "", old_password):
        raise APIError("原密码不正确")

    db = get_db()
    db.execute(
        "UPDATE users SET password_hash=?,failed_attempts=0,locked_until=NULL WHERE id=?",
        (generate_password_hash(new_password), user["id"]),
    )
    audit(user["id"], "change_password", "user", user["id"], "修改登录密码")
    db.commit()
    return jsonify({"ok": True, "message": "密码修改成功"})
