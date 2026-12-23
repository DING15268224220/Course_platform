"""共享的身份、权限与接口错误处理，供所有业务蓝图使用。"""
from __future__ import annotations

from flask import current_app, jsonify, request, session

from backend.core.db import row


class APIError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


def abort_json(message: str, status: int = 400):
    response = jsonify({"ok": False, "message": message})
    response.status_code = status
    return response


def current_user():
    user_id = session.get("user_id")
    if current_app.config.get("TESTING") and request.headers.get("X-User-Id"):
        user_id = request.headers.get("X-User-Id")
    if not user_id:
        raise APIError("请先登录", 401)
    user = row("SELECT id,name,role,active FROM users WHERE id = ?", (user_id,))
    if not user or not user.get("active", 1):
        session.clear()
        raise APIError("登录状态已失效，请重新登录", 401)
    return user


def require_role(*roles):
    user = current_user()
    if user["role"] not in roles:
        return None, abort_json("当前角色无权执行此操作", 403)
    return user, None
