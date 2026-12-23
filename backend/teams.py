"""团队、入队审批、成员调整和迭代任务分工。"""
from __future__ import annotations

import sqlite3
from datetime import datetime

from flask import Blueprint, current_app, jsonify, request

from backend.audit import audit
from backend.core.access import APIError, abort_json, require_role
from backend.core.common import notify, now_iso, parse_deadline
from backend.core.db import get_db, row, rows
from backend.projects import ensure_project_writable, selected_project


bp = Blueprint("teams", __name__)


def team_size(team_id: int) -> int:
    return int(row("SELECT COUNT(*) AS n FROM team_members WHERE team_id=?", (team_id,))["n"])


def ensure_team_ready(team_id: int):
    size = team_size(team_id)
    if size < 3 or size > 5:
        raise APIError(f"团队当前为 {size} 人，达到 3—5 人后才能执行此操作")


def visible_join_requests(project_id: int, user):
    if user["role"] in ("teacher", "admin"):
        return rows(
            """SELECT r.*,t.name AS team_name,u.name AS user_name FROM team_join_requests r
               JOIN teams t ON t.id=r.team_id JOIN users u ON u.id=r.user_id
               WHERE t.project_id=? ORDER BY r.id DESC""",
            (project_id,),
        )
    if user["role"] == "student":
        leader_team = row(
            """SELECT t.id FROM teams t JOIN team_members tm ON tm.team_id=t.id
               WHERE t.project_id=? AND tm.user_id=? AND tm.is_leader=1""",
            (project_id, user["id"]),
        )
        if leader_team:
            return rows(
                """SELECT r.*,t.name AS team_name,u.name AS user_name FROM team_join_requests r
                   JOIN teams t ON t.id=r.team_id JOIN users u ON u.id=r.user_id
                   WHERE r.team_id=? ORDER BY r.id DESC""",
                (leader_team["id"],),
            )
        return rows(
            """SELECT r.*,t.name AS team_name,u.name AS user_name FROM team_join_requests r
               JOIN teams t ON t.id=r.team_id JOIN users u ON u.id=r.user_id
               WHERE t.project_id=? AND r.user_id=? ORDER BY r.id DESC""",
            (project_id, user["id"]),
        )
    return []


def visible_member_tasks(project_id: int, user):
    base = """SELECT mt.*,i.name AS iteration_name,t.name AS team_name,u.name AS assignee_name
              FROM member_tasks mt JOIN iterations i ON i.id=mt.iteration_id
              JOIN teams t ON t.id=mt.team_id JOIN users u ON u.id=mt.assignee_id"""
    if user["role"] in ("teacher", "assistant", "admin"):
        return rows(base + " WHERE mt.project_id=? ORDER BY mt.due_at,mt.id", (project_id,))
    team = row(
        "SELECT t.id,tm.is_leader FROM teams t JOIN team_members tm ON tm.team_id=t.id WHERE t.project_id=? AND tm.user_id=?",
        (project_id, user["id"]),
    )
    if not team:
        return []
    if team["is_leader"]:
        return rows(base + " WHERE mt.project_id=? AND mt.team_id=? ORDER BY mt.due_at,mt.id", (project_id, team["id"]))
    return rows(base + " WHERE mt.project_id=? AND mt.assignee_id=? ORDER BY mt.due_at,mt.id", (project_id, user["id"]))


@bp.post("/api/teams")
def create_team():
    user, error = require_role("student")
    if error:
        return error
    data = request.get_json(force=True)
    project_id = int(data.get("project_id", 0))
    name = str(data.get("name", "")).strip()
    project = row("SELECT * FROM projects WHERE id=?", (project_id,))
    if not project or not name:
        return abort_json("项目或团队名称无效")
    selected_project(project_id, user)
    try:
        ensure_project_writable(project_id)
    except APIError as exc:
        return abort_json(exc.message, exc.status)
    if row("SELECT 1 FROM team_members tm JOIN teams t ON t.id=tm.team_id WHERE tm.user_id=? AND t.project_id=?", (user["id"], project_id)):
        return abort_json("你已加入该项目的团队")
    if datetime.now() > parse_deadline(project["team_deadline"]):
        return abort_json("已超过组队截止时间")
    db = get_db()
    try:
        db.execute("INSERT INTO teams(project_id,name,status,created_at) VALUES(?,?,?,?)", (project_id, name, "forming", now_iso()))
        team_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]
        db.execute("INSERT INTO team_members VALUES(?,?,?)", (team_id, user["id"], 1))
        audit(user["id"], "create", "team", team_id, f"创建团队：{name}", project_id)
        db.commit()
    except sqlite3.IntegrityError:
        return abort_json("团队名称已存在")
    return jsonify({"ok": True, "message": "团队创建成功"})


@bp.post("/api/teams/<int:team_id>/join")
def join_team(team_id: int):
    user, error = require_role("student")
    if error:
        return error
    team = row("SELECT t.*, p.team_deadline FROM teams t JOIN projects p ON p.id=t.project_id WHERE t.id=?", (team_id,))
    if not team:
        return abort_json("团队不存在", 404)
    try:
        ensure_project_writable(team["project_id"])
    except APIError as exc:
        return abort_json(exc.message, exc.status)
    if datetime.now() > parse_deadline(team["team_deadline"]):
        return abort_json("已超过组队截止时间")
    if row("SELECT 1 FROM team_members tm JOIN teams t ON t.id=tm.team_id WHERE tm.user_id=? AND t.project_id=?", (user["id"], team["project_id"])):
        return abort_json("你已加入该项目的团队")
    if row(
        """SELECT 1 FROM team_join_requests r JOIN teams t ON t.id=r.team_id
           WHERE r.user_id=? AND t.project_id=? AND r.status='pending'""",
        (user["id"], team["project_id"]),
    ):
        return abort_json("你已有一条待审核的入队申请")
    count = row("SELECT COUNT(*) AS n FROM team_members WHERE team_id=?", (team_id,))["n"]
    if count >= 5:
        return abort_json("团队已达到 5 人上限")
    selected_project(team["project_id"], user)
    db = get_db()
    db.execute(
        """INSERT INTO team_join_requests(team_id,user_id,status,requested_at)
           VALUES(?,?,'pending',?) ON CONFLICT(team_id,user_id) DO UPDATE SET
           status='pending',requested_at=excluded.requested_at,decided_at=NULL,decided_by=NULL""",
        (team_id, user["id"], now_iso()),
    )
    leader = row("SELECT user_id FROM team_members WHERE team_id=? AND is_leader=1", (team_id,))
    if leader:
        notify(leader["user_id"], "新的入队申请", f"{user['name']} 申请加入“{team['name']}”", "team", "teams")
    audit(user["id"], "request_join", "team", team_id, f"申请加入团队：{team['name']}", team["project_id"])
    db.commit()
    return jsonify({"ok": True, "message": "入队申请已提交，等待组长审核"})


@bp.post("/api/team-join-requests/<int:request_id>/decision")
def decide_join_request(request_id: int):
    user, error = require_role("student")
    if error:
        return error
    data = request.get_json(silent=True) or {}
    decision = str(data.get("decision", "")).strip()
    if decision not in ("approved", "rejected"):
        return abort_json("审核结果必须为同意或拒绝")
    if current_app.config["CLUSTER"]:
        scope = row("""SELECT t.project_id FROM team_join_requests r
                       JOIN teams t ON t.id=r.team_id WHERE r.id=?""", (request_id,))
        if scope:
            get_db().lock(1, scope["project_id"])
    join_request = row(
        """SELECT r.*,t.project_id,t.name AS team_name,p.team_deadline FROM team_join_requests r
           JOIN teams t ON t.id=r.team_id JOIN projects p ON p.id=t.project_id WHERE r.id=?""",
        (request_id,),
    )
    if not join_request or join_request["status"] != "pending":
        return abort_json("入队申请不存在或已处理", 404)
    leader = row("SELECT 1 FROM team_members WHERE team_id=? AND user_id=? AND is_leader=1", (join_request["team_id"], user["id"]))
    if not leader:
        return abort_json("只有团队负责人可以审核入队申请", 403)
    if datetime.now() > parse_deadline(join_request["team_deadline"]):
        return abort_json("组队截止后不能审核新成员")
    db = get_db()
    if decision == "approved":
        if team_size(join_request["team_id"]) >= 5:
            return abort_json("团队已达到 5 人上限")
        if row(
            """SELECT 1 FROM team_members tm JOIN teams t ON t.id=tm.team_id
               WHERE tm.user_id=? AND t.project_id=?""",
            (join_request["user_id"], join_request["project_id"]),
        ):
            return abort_json("该学生已经加入本项目的其他团队")
        db.execute("INSERT INTO team_members(team_id,user_id,is_leader) VALUES(?,?,0)", (join_request["team_id"], join_request["user_id"]))
        db.execute(
            """UPDATE team_join_requests SET status='rejected',decided_at=?,decided_by=?
               WHERE user_id=? AND id<>? AND status='pending' AND team_id IN
               (SELECT id FROM teams WHERE project_id=?)""",
            (now_iso(), user["id"], join_request["user_id"], request_id, join_request["project_id"]),
        )
    db.execute(
        "UPDATE team_join_requests SET status=?,decided_at=?,decided_by=? WHERE id=?",
        (decision, now_iso(), user["id"], request_id),
    )
    notify(join_request["user_id"], "入队申请已处理", f"“{join_request['team_name']}”的申请结果：{'已同意' if decision == 'approved' else '已拒绝'}", "team", "teams")
    audit(user["id"], "decide_join", "team", join_request["team_id"], f"{'同意' if decision == 'approved' else '拒绝'}入队申请 #{request_id}", join_request["project_id"])
    db.commit()
    return jsonify({"ok": True, "message": "入队申请已处理"})


@bp.post("/api/teams/<int:team_id>/members/adjust")
def adjust_team_member(team_id: int):
    user, error = require_role("teacher", "admin")
    if error:
        return error
    data = request.get_json(silent=True) or {}
    action = str(data.get("action", "")).strip()
    target_user_id = str(data.get("user_id", "")).strip()
    reason = str(data.get("reason", "")).strip()
    if action not in ("add", "remove") or not target_user_id or not reason:
        return abort_json("请选择调整动作和学生，并填写调整理由")
    team = row("SELECT * FROM teams WHERE id=?", (team_id,))
    if not team:
        return abort_json("团队不存在", 404)
    project = selected_project(team["project_id"], user)
    student = row("SELECT id,name FROM users WHERE id=? AND role='student'", (target_user_id,))
    if not student:
        return abort_json("学生不存在")
    db = get_db()
    if action == "add":
        if team_size(team_id) >= 5:
            return abort_json("团队已达到 5 人上限")
        if row("SELECT 1 FROM team_members tm JOIN teams t ON t.id=tm.team_id WHERE tm.user_id=? AND t.project_id=?", (target_user_id, team["project_id"])):
            return abort_json("该学生已加入本项目团队")
        db.execute("INSERT INTO team_members(team_id,user_id,is_leader) VALUES(?,?,0)", (team_id, target_user_id))
    else:
        membership = row("SELECT is_leader FROM team_members WHERE team_id=? AND user_id=?", (team_id, target_user_id))
        if not membership:
            return abort_json("该学生不在此团队")
        if membership["is_leader"]:
            return abort_json("请先指定其他负责人，再移除当前组长")
        db.execute("DELETE FROM team_members WHERE team_id=? AND user_id=?", (team_id, target_user_id))
    audit(user["id"], "adjust_member", "team", team_id, f"教师例外{'加入' if action == 'add' else '移除'}成员 {student['name']}；理由：{reason}", project["id"])
    db.commit()
    return jsonify({"ok": True, "message": "团队成员已调整并留痕"})


@bp.post("/api/teams/<int:team_id>/leave")
def leave_team(team_id: int):
    user, error = require_role("student")
    if error:
        return error
    membership = row(
        """SELECT tm.is_leader,t.project_id,t.name FROM team_members tm JOIN teams t ON t.id=tm.team_id
           WHERE tm.team_id=? AND tm.user_id=?""",
        (team_id, user["id"]),
    )
    if not membership:
        return abort_json("你不在该团队中", 404)
    project = selected_project(membership["project_id"], user)
    try:
        ensure_project_writable(membership["project_id"])
    except APIError as exc:
        return abort_json(exc.message, exc.status)
    if datetime.now() > parse_deadline(project["team_deadline"]):
        return abort_json("组队截止后不能退出团队")
    if row("SELECT 1 FROM submissions WHERE team_id=? AND status<>'withdrawn'", (team_id,)):
        return abort_json("团队已有提交记录，不能直接退出")
    db = get_db()
    if membership["is_leader"] and team_size(team_id) > 1:
        successor = row("SELECT user_id FROM team_members WHERE team_id=? AND user_id<>? ORDER BY user_id LIMIT 1", (team_id, user["id"]))
        db.execute("UPDATE team_members SET is_leader=1 WHERE team_id=? AND user_id=?", (team_id, successor["user_id"]))
    db.execute("DELETE FROM team_members WHERE team_id=? AND user_id=?", (team_id, user["id"]))
    if team_size(team_id) == 0:
        db.execute("DELETE FROM teams WHERE id=?", (team_id,))
    audit(user["id"], "leave", "team", team_id, f"退出团队：{membership['name']}", membership["project_id"])
    db.commit()
    return jsonify({"ok": True, "message": "已退出团队"})


@bp.post("/api/member-tasks")
def create_member_task():
    user, error = require_role("student")
    if error:
        return error
    data = request.get_json(silent=True) or {}
    project_id = int(data.get("project_id", 0))
    iteration_id = int(data.get("iteration_id", 0))
    assignee_id = str(data.get("assignee_id", "")).strip()
    title = str(data.get("title", "")).strip()
    description = str(data.get("description", "")).strip()
    due_at = str(data.get("due_at", "")).strip()
    if not assignee_id or not title or not description or not due_at:
        return abort_json("请完整填写任务负责人、任务内容和截止时间")
    team = row(
        """SELECT t.id FROM teams t JOIN team_members tm ON tm.team_id=t.id
           WHERE t.project_id=? AND tm.user_id=? AND tm.is_leader=1""",
        (project_id, user["id"]),
    )
    if not team:
        return abort_json("只有团队负责人可以分配成员任务", 403)
    iteration = row("SELECT * FROM iterations WHERE id=? AND project_id=?", (iteration_id, project_id))
    if not iteration:
        return abort_json("迭代不存在")
    if not row("SELECT 1 FROM team_members WHERE team_id=? AND user_id=?", (team["id"], assignee_id)):
        return abort_json("负责人不属于当前团队")
    try:
        if parse_deadline(due_at) > parse_deadline(iteration["deadline"]):
            return abort_json("成员任务截止时间不能晚于迭代截止时间")
    except ValueError:
        return abort_json("截止时间格式无效")
    db = get_db()
    db.execute(
        """INSERT INTO member_tasks(project_id,iteration_id,team_id,assignee_id,title,description,status,due_at,created_by,created_at,updated_at)
           VALUES(?,?,?,?,?,?,'todo',?,?,?,?)""",
        (project_id, iteration_id, team["id"], assignee_id, title, description, due_at, user["id"], now_iso(), now_iso()),
    )
    task_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]
    notify(assignee_id, "新的迭代任务", title, "task", "teams")
    audit(user["id"], "assign_task", "member_task", task_id, f"分配任务：{title}", project_id)
    db.commit()
    return jsonify({"ok": True, "message": "成员任务已分配"})


@bp.patch("/api/member-tasks/<int:task_id>")
def update_member_task(task_id: int):
    user, error = require_role("student")
    if error:
        return error
    task = row("SELECT * FROM member_tasks WHERE id=?", (task_id,))
    if not task:
        return abort_json("任务不存在", 404)
    leader = row("SELECT 1 FROM team_members WHERE team_id=? AND user_id=? AND is_leader=1", (task["team_id"], user["id"]))
    if task["assignee_id"] != user["id"] and not leader:
        return abort_json("无权修改该成员任务", 403)
    status = str((request.get_json(silent=True) or {}).get("status", "")).strip()
    if status not in ("todo", "doing", "done"):
        return abort_json("任务状态无效")
    get_db().execute("UPDATE member_tasks SET status=?,updated_at=? WHERE id=?", (status, now_iso(), task_id))
    audit(user["id"], "update_task", "member_task", task_id, f"更新任务状态为 {status}", task["project_id"])
    get_db().commit()
    return jsonify({"ok": True, "message": "任务状态已更新"})
