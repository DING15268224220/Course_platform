"""匿名互评、任务分配和异常评分预警。"""
from __future__ import annotations

import statistics
import uuid
from datetime import datetime

from flask import Blueprint, current_app, jsonify, request

from backend.audit import audit
from backend.core.access import APIError, abort_json, require_role
from backend.core.common import notify, now_iso, parse_deadline, parse_score
from backend.core.db import get_db, row, rows
from backend.projects import selected_project
from backend.teams import ensure_team_ready


bp = Blueprint("reviews", __name__)


def refresh_review_alert(project_id: int, target_team_id: int):
    scores = [
        float(item["score"])
        for item in rows(
            "SELECT score FROM peer_reviews WHERE project_id=? AND target_team_id=? AND status='submitted'",
            (project_id, target_team_id),
        )
    ]
    if len(scores) < 3:
        return
    deviation = statistics.pstdev(scores)
    if deviation <= 20:
        return
    if row(
        "SELECT 1 FROM review_alerts WHERE project_id=? AND target_team_id=? AND alert_type='high_deviation' AND status='open'",
        (project_id, target_team_id),
    ):
        return
    get_db().execute(
        """INSERT INTO review_alerts(project_id,target_team_id,alert_type,detail,status,created_at)
           VALUES(?,?, 'high_deviation',?, 'open',?)""",
        (project_id, target_team_id, f"互评分标准差为 {deviation:.2f}，疑似存在极端评分", now_iso()),
    )


@bp.post("/api/reviews")
def submit_review():
    user, error = require_role("student")
    if error:
        return error
    data = request.get_json(force=True)
    project_id = int(data.get("project_id", 0))
    assignment_key = str(data.get("assignment_id", "")).strip()
    save_as_draft = str(data.get("status", "submitted")) == "draft"
    dimension_values = []
    for key, label in (
        ("completeness_score", "完成度"),
        ("innovation_score", "创新性"),
        ("documentation_score", "文档质量"),
    ):
        if key in data and data.get(key) not in (None, ""):
            try:
                dimension_values.append((key, parse_score(data.get(key), label)))
            except APIError as exc:
                return abort_json(exc.message, exc.status)
    if dimension_values and len(dimension_values) != 3:
        return abort_json("请完整填写完成度、创新性和文档质量三个评分维度")
    if dimension_values:
        score = round(sum(value for _, value in dimension_values) / 3, 2)
    else:
        try:
            score = float(data.get("score", -1))
        except (TypeError, ValueError):
            return abort_json("评分必须是数字")
    comment = str(data.get("comment", "")).strip()
    project = row("SELECT * FROM projects WHERE id=?", (project_id,))
    if not project:
        return abort_json("项目不存在", 404)
    if project.get("grades_published"):
        return abort_json("成绩已发布，互评已冻结", 403)
    if not project["review_open"]:
        return abort_json("互评尚未开启")

    selected_project(project_id, user)
    if project.get("review_deadline") and datetime.now() > parse_deadline(project["review_deadline"]):
        return abort_json("互评已截止")
    if score < 0 or score > 100 or (not save_as_draft and not comment):
        return abort_json("评分应为 0—100，正式提交时必须填写评语")
    assignment = row(
        "SELECT * FROM review_assignments WHERE project_id=? AND reviewer_id=? AND assignment_key=?",
        (project_id, user["id"], assignment_key),
    )
    if not assignment:
        return abort_json("该团队不在你的互评分配任务中", 403)
    target_team_id = assignment["target_team_id"]
    own = row("SELECT t.id FROM teams t JOIN team_members tm ON tm.team_id=t.id WHERE t.project_id=? AND tm.user_id=?", (project_id, user["id"]))
    if own and own["id"] == target_team_id:
        return abort_json("不能评审自己的团队")
    db = get_db()
    dimensions = dict(dimension_values)
    try:
        db.execute(
            """INSERT INTO peer_reviews(
                   project_id,reviewer_id,target_team_id,completeness_score,innovation_score,
                   documentation_score,score,comment,created_at,status
               ) VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(project_id,reviewer_id,target_team_id)
               DO UPDATE SET completeness_score=excluded.completeness_score,
                   innovation_score=excluded.innovation_score,documentation_score=excluded.documentation_score,
                   score=excluded.score,comment=excluded.comment,created_at=excluded.created_at,status=excluded.status""",
            (
                project_id, user["id"], target_team_id,
                dimensions.get("completeness_score"), dimensions.get("innovation_score"),
                dimensions.get("documentation_score"), score, comment, now_iso(),
                "draft" if save_as_draft else "submitted",
            ),
        )
        db.execute(
            "UPDATE review_assignments SET status=?,completed_at=? WHERE project_id=? AND reviewer_id=? AND target_team_id=?",
            ("pending" if save_as_draft else "completed", None if save_as_draft else now_iso(), project_id, user["id"], target_team_id),
        )
        if not save_as_draft:
            refresh_review_alert(project_id, target_team_id)
        audit(user["id"], "review_draft" if save_as_draft else "review", "team", target_team_id, f"{'保存草稿' if save_as_draft else '提交互评'}：{score}", project_id)
        db.commit()
    except Exception:
        db.rollback()
        current_app.logger.exception("互评提交失败，已回滚")
        return abort_json("互评提交失败，本次操作已回滚，请稍后重试", 500)
    return jsonify({"ok": True, "message": "互评草稿已保存" if save_as_draft else "互评已提交", "score": score})


@bp.post("/api/projects/<int:project_id>/toggle-review")
def toggle_review(project_id: int):
    user, error = require_role("teacher")
    if error:
        return error
    project = selected_project(project_id, user)
    if project["grades_published"]:
        return abort_json("成绩已发布，不能再变更互评状态", 403)
    new_state = 0 if project["review_open"] else 1
    db = get_db()
    if new_state:
        eligible_teams = rows(
            """SELECT DISTINCT t.id FROM teams t JOIN submissions s ON s.team_id=t.id
               JOIN iterations i ON i.id=s.iteration_id
               WHERE t.project_id=? AND i.project_id=? AND s.status NOT IN ('withdrawn','returned') ORDER BY t.id""",
            (project_id, project_id),
        )
        if len(eligible_teams) < 2:
            return abort_json("至少需要两个团队才能开启互评")
        for team in eligible_teams:
            try:
                ensure_team_ready(team["id"])
            except APIError as exc:
                return abort_json(f"团队 {team['id']}：{exc.message}")
        team_ids = [item["id"] for item in eligible_teams]
        members = rows(
            """SELECT tm.user_id,tm.team_id FROM team_members tm JOIN teams t ON t.id=tm.team_id
               WHERE t.project_id=? ORDER BY tm.user_id""",
            (project_id,),
        )
        for index, member in enumerate(members):
            candidates = [team_id for team_id in team_ids if team_id != member["team_id"]]
            if candidates:
                offset = index % len(candidates)
                candidates = candidates[offset:] + candidates[:offset]
            for target_team_id in candidates[:3]:
                inserted = db.execute(
                    """INSERT OR IGNORE INTO review_assignments(
                           project_id,reviewer_id,target_team_id,status,created_at,assignment_key
                       ) VALUES(?,?,?,'pending',?,?)""",
                    (project_id, member["user_id"], target_team_id, now_iso(), uuid.uuid4().hex),
                )
                if inserted.rowcount:
                    notify(member["user_id"], "新的互评任务", "请在截止时间前完成分配的团队互评。", "review", "reviews")
        placeholders = ",".join("?" for _ in team_ids)
        db.execute(
            f"""UPDATE submissions SET status='reviewing',lock_version=lock_version+1
                WHERE team_id IN ({placeholders}) AND status IN ('submitted','received')""",
            team_ids,
        )
    else:
        db.execute("UPDATE submissions SET status='received' WHERE status='reviewing' AND team_id IN (SELECT id FROM teams WHERE project_id=?)", (project_id,))
    db.execute("UPDATE projects SET review_open=? WHERE id=?", (new_state, project_id))
    audit(user["id"], "toggle_review", "project", project_id, "开启互评" if new_state else "关闭互评", project_id)
    db.commit()
    message = "互评已开启" if new_state else "互评已关闭"
    if new_state and len(team_ids) < 4:
        message += f"；当前仅 {len(team_ids)} 个可评团队，已按实际数量降级轮转分配"
    return jsonify({"ok": True, "message": message})


@bp.post("/api/review-alerts/<int:alert_id>/resolve")
def resolve_review_alert(alert_id: int):
    user, error = require_role("teacher", "assistant")
    if error:
        return error
    data = request.get_json(silent=True) or {}
    resolution = str(data.get("resolution", "")).strip()
    if not resolution:
        return abort_json("请填写复核结论")
    alert = row("SELECT * FROM review_alerts WHERE id=?", (alert_id,))
    if not alert:
        return abort_json("预警不存在", 404)
    selected_project(alert["project_id"], user)
    get_db().execute(
        "UPDATE review_alerts SET status='resolved',resolved_at=?,resolved_by=?,resolution=? WHERE id=?",
        (now_iso(), user["id"], resolution, alert_id),
    )
    audit(user["id"], "resolve_alert", "review_alert", alert_id, f"异常互评复核：{resolution}", alert["project_id"])
    get_db().commit()
    return jsonify({"ok": True, "message": "异常互评预警已处理"})
