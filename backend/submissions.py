"""成果文件、版本、匿名下载、过程检查与催交。"""
from __future__ import annotations

import uuid
from datetime import datetime
from pathlib import Path

from flask import Blueprint, current_app, jsonify, request, send_file
from werkzeug.utils import secure_filename

from backend.audit import audit
from backend.core.access import APIError, abort_json, current_user, require_role
from backend.core.common import notify, now_iso, parse_deadline, parse_score
from backend.core.db import get_db, row, rows
from backend.projects import selected_project
from backend.teams import ensure_team_ready


bp = Blueprint("submissions", __name__)
ALLOWED_EXTENSIONS = {"pdf", "zip", "mp4"}
ALLOWED_MIME_TYPES = {
    "pdf": {"application/pdf", "application/octet-stream"},
    "zip": {"application/zip", "application/x-zip-compressed", "application/octet-stream"},
    "mp4": {"video/mp4", "application/octet-stream"},
}


def file_matches_extension(path: Path, extension: str) -> bool:
    with path.open("rb") as handle:
        header = handle.read(16)
    if extension == "pdf":
        return header.startswith(b"%PDF-")
    if extension == "zip":
        return header.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"))
    if extension == "mp4":
        return len(header) >= 12 and header[4:8] == b"ftyp"
    return False


def visible_process_checks(project_id: int, user):
    base = """SELECT pc.*,i.name AS iteration_name,t.name AS team_name,u.name AS assistant_name
              FROM process_checks pc JOIN iterations i ON i.id=pc.iteration_id
              JOIN teams t ON t.id=pc.team_id JOIN users u ON u.id=pc.assistant_id"""
    if user["role"] in ("teacher", "assistant", "admin"):
        return rows(base + " WHERE pc.project_id=? ORDER BY pc.id DESC", (project_id,))
    team = row("SELECT t.id FROM teams t JOIN team_members tm ON tm.team_id=t.id WHERE t.project_id=? AND tm.user_id=?", (project_id, user["id"]))
    return rows(base + " WHERE pc.project_id=? AND pc.team_id=? ORDER BY pc.id DESC", (project_id, team["id"])) if team else []


def refresh_process_score(project_id: int, team_id: int, assistant_id: str):
    scores = rows(
        "SELECT score FROM process_checks WHERE project_id=? AND team_id=? AND score IS NOT NULL AND action IN ('received','scored')",
        (project_id, team_id),
    )
    if not scores:
        return
    average = round(sum(float(item["score"]) for item in scores) / len(scores), 2)
    get_db().execute(
        """INSERT INTO process_scores(project_id,team_id,assistant_id,score,comment,updated_at)
           VALUES(?,?,?,?,?,?) ON CONFLICT(project_id,team_id) DO UPDATE SET
           assistant_id=excluded.assistant_id,score=excluded.score,comment=excluded.comment,updated_at=excluded.updated_at""",
        (project_id, team_id, assistant_id, average, f"按 {len(scores)} 次迭代过程检查取平均", now_iso()),
    )


def upload_freeze_reason(project):
    """Keep the assistant's read-only explanation in sync with the upload gate."""
    if project and project["grades_published"]:
        return "成绩已发布，不能上传或修改成果"
    if project and project["review_open"]:
        return "互评已经开启，成果已冻结，不能继续修改"
    return None


@bp.post("/api/submissions/<int:iteration_id>")
def upload_submission(iteration_id: int):
    user, error = require_role("student")
    if error:
        return error
    iteration = row("SELECT * FROM iterations WHERE id=?", (iteration_id,))
    if not iteration:
        return abort_json("迭代不存在", 404)

    if current_app.config["CLUSTER"]:
        get_db().lock(1, iteration["project_id"])
    project_check = row("SELECT grades_published,review_open FROM projects WHERE id=?", (iteration["project_id"],))
    frozen = upload_freeze_reason(project_check)
    if frozen:
        return abort_json(frozen, 403)

    membership = row(
        """SELECT t.id AS team_id, tm.is_leader FROM teams t JOIN team_members tm ON tm.team_id=t.id
           WHERE t.project_id=? AND tm.user_id=?""",
        (iteration["project_id"], user["id"]),
    )
    assigned = membership and row(
        """SELECT 1 FROM member_tasks WHERE project_id=? AND iteration_id=? AND team_id=?
           AND assignee_id=?""",
        (iteration["project_id"], iteration_id, membership["team_id"], user["id"]),
    )
    if not membership or (not membership["is_leader"] and not assigned):
        return abort_json("只有团队负责人或该迭代的指定成员可以上传成果", 403)
    selected_project(iteration["project_id"], user)
    try:
        ensure_team_ready(membership["team_id"])
    except APIError as exc:
        return abort_json(exc.message, exc.status)
    if datetime.now() > parse_deadline(iteration["deadline"]):
        return abort_json("已超过本轮迭代截止时间")
    uploaded = request.files.get("file")
    if not uploaded or not uploaded.filename:
        return abort_json("请选择文件")
    extension = uploaded.filename.rsplit(".", 1)[-1].lower() if "." in uploaded.filename else ""
    if extension not in ALLOWED_EXTENSIONS:
        return abort_json("仅允许 PDF、ZIP、MP4 文件")
    if uploaded.mimetype and uploaded.mimetype not in ALLOWED_MIME_TYPES[extension]:
        return abort_json("文件类型与扩展名不匹配")
    safe_name = secure_filename(uploaded.filename) or f"submission.{extension}"
    stored_name = f"{uuid.uuid4().hex}-{safe_name}"
    target = current_app.config["UPLOAD_DIR"] / stored_name
    uploaded.save(target)
    if target.stat().st_size > current_app.config["MAX_CONTENT_LENGTH"]:
        target.unlink(missing_ok=True)
        return abort_json("单文件不能超过 200MB")
    if target.stat().st_size == 0 or not file_matches_extension(target, extension):
        target.unlink(missing_ok=True)
        return abort_json("文件内容与扩展名不匹配或文件已损坏")
    db = get_db()
    existing = row("SELECT * FROM submissions WHERE team_id=? AND iteration_id=?", (membership["team_id"], iteration_id))
    if existing:
        expected_lock = request.form.get("lock_version", type=int)
        if expected_lock is not None and expected_lock != int(existing.get("lock_version") or 1):
            target.unlink(missing_ok=True)
            return abort_json("数据已被其他成员修改，请刷新后重新提交", 409)
    file_path = current_app.extensions["cluster"].upload(target) if current_app.config["CLUSTER"] else str(target)
    if existing:
        db.execute(
            """UPDATE submissions SET file_name=?,file_path=?,submitted_at=?,status='submitted',
               version=version+1,lock_version=lock_version+1,returned_reason=NULL WHERE id=?""",
            (uploaded.filename, file_path, now_iso(), existing["id"]),
        )
        submission_id = existing["id"]
        new_version = existing["version"] + 1
    else:
        db.execute(
            "INSERT INTO submissions(team_id,iteration_id,file_name,file_path,submitted_at,status,version) VALUES(?,?,?,?,?,'submitted',1)",
            (membership["team_id"], iteration_id, uploaded.filename, file_path, now_iso()),
        )
        submission_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]
        new_version = 1
    db.execute(
        """INSERT INTO submission_versions(submission_id,version,file_name,file_path,submitted_at)
           VALUES(?,?,?,?,?)""",
        (submission_id, new_version, uploaded.filename, file_path, now_iso()),
    )
    db.execute("UPDATE teams SET status='active' WHERE id=?", (membership["team_id"],))
    audit(user["id"], "submit", "submission", submission_id, f"上传成果 v{new_version}：{uploaded.filename}", iteration["project_id"])
    db.commit()
    return jsonify({"ok": True, "message": "成果提交成功"})


@bp.post("/api/submissions/<int:submission_id>/withdraw")
def withdraw_submission(submission_id: int):
    user, error = require_role("student")
    if error:
        return error
    submission = row(
        """SELECT s.*, i.deadline, tm.user_id, tm.is_leader FROM submissions s
           JOIN iterations i ON i.id=s.iteration_id JOIN team_members tm ON tm.team_id=s.team_id
           WHERE s.id=? AND tm.user_id=?""",
        (submission_id, user["id"]),
    )
    if not submission or not submission["is_leader"]:
        return abort_json("只有团队负责人可以撤回", 403)

    team_proj = row("SELECT project_id FROM teams WHERE id=?", (submission["team_id"],))
    if current_app.config["CLUSTER"]:
        get_db().lock(1, team_proj["project_id"])
    project_check = row("SELECT grades_published,review_open FROM projects WHERE id=?", (team_proj["project_id"],))
    if project_check and project_check["grades_published"]:
        return abort_json("成绩已发布，不能撤回提交", 403)
    if project_check and project_check["review_open"]:
        return abort_json("互评已经开启，成果已冻结，不能撤回", 403)

    if datetime.now() > parse_deadline(submission["deadline"]):
        return abort_json("截止后不可撤回")
    db = get_db()
    db.execute("UPDATE submissions SET status='withdrawn' WHERE id=?", (submission_id,))
    project_id = row("SELECT project_id FROM teams WHERE id=?", (submission["team_id"],))["project_id"]
    audit(user["id"], "withdraw", "submission", submission_id, "撤回成果，保留历史版本", project_id)
    db.commit()
    return jsonify({"ok": True, "message": "已撤回，可重新提交"})


@bp.get("/api/submissions/<int:submission_id>/download")
def download_submission(submission_id: int):
    user = current_user()
    submission = row(
        """SELECT s.*,t.project_id FROM submissions s JOIN teams t ON t.id=s.team_id WHERE s.id=?""",
        (submission_id,),
    )
    if not submission or not submission["file_path"] or (not current_app.config["CLUSTER"] and not Path(submission["file_path"]).exists()):
        return abort_json("演示数据没有实体文件，请上传新文件后再下载", 404)
    selected_project(submission["project_id"], user)
    allowed = user["role"] in ("teacher", "assistant")
    if user["role"] == "student":
        allowed = bool(row("SELECT 1 FROM team_members WHERE team_id=? AND user_id=?", (submission["team_id"], user["id"])))
    if not allowed:
        return abort_json("请通过匿名互评任务下载被分配成果", 403)
    if current_app.config["CLUSTER"]:
        return current_app.extensions["cluster"].download(submission["file_path"], submission["file_name"])
    return send_file(submission["file_path"], as_attachment=True, download_name=submission["file_name"])


@bp.get("/api/review-assignments/<assignment_key>/download")
def download_assigned_submission(assignment_key: str):
    user, error = require_role("student")
    if error:
        return error
    assignment = row(
        """SELECT ra.project_id,ra.target_team_id,p.review_open,p.grades_published
           FROM review_assignments ra JOIN projects p ON p.id=ra.project_id
           WHERE ra.assignment_key=? AND ra.reviewer_id=?""",
        (assignment_key, user["id"]),
    )
    if not assignment:
        return abort_json("互评任务不存在", 404)
    if not assignment["review_open"] or assignment["grades_published"]:
        return abort_json("互评通道当前不可用", 403)
    submission = row(
        """SELECT s.file_path,s.file_name FROM submissions s
           JOIN iterations i ON i.id=s.iteration_id
           WHERE s.team_id=? AND i.project_id=? AND s.status<>'withdrawn'
           ORDER BY s.submitted_at DESC,s.id DESC LIMIT 1""",
        (assignment["target_team_id"], assignment["project_id"]),
    )
    if not submission or not submission["file_path"] or (not current_app.config["CLUSTER"] and not Path(submission["file_path"]).exists()):
        return abort_json("该匿名成果暂无可下载文件", 404)
    extension = Path(submission["file_name"]).suffix.lower()
    anonymous_name = f"anonymous-submission{extension}" if extension else "anonymous-submission"
    if current_app.config["CLUSTER"]:
        return current_app.extensions["cluster"].download(submission["file_path"], anonymous_name)
    return send_file(submission["file_path"], as_attachment=True, download_name=anonymous_name)


@bp.get("/api/submissions/<int:submission_id>/versions")
def submission_versions(submission_id: int):
    user = current_user()
    submission = row("SELECT s.*,t.project_id FROM submissions s JOIN teams t ON t.id=s.team_id WHERE s.id=?", (submission_id,))
    if not submission:
        return abort_json("提交记录不存在", 404)
    selected_project(submission["project_id"], user)
    if user["role"] == "student" and not row("SELECT 1 FROM team_members WHERE team_id=? AND user_id=?", (submission["team_id"], user["id"])):
        return abort_json("只有本团队成员可查看版本历史", 403)
    return jsonify(
        {
            "ok": True,
            "versions": rows(
                "SELECT id,version,file_name,submitted_at FROM submission_versions WHERE submission_id=? ORDER BY version DESC",
                (submission_id,),
            ),
        }
    )


@bp.post("/api/process-checks")
def create_process_check():
    user, error = require_role("assistant")
    if error:
        return error
    data = request.get_json(silent=True) or {}
    project_id = int(data.get("project_id", 0))
    team_id = int(data.get("team_id", 0))
    iteration_id = int(data.get("iteration_id", 0))
    action = str(data.get("action", "")).strip()
    comment = str(data.get("comment", "")).strip()
    if action not in ("returned", "received", "scored") or not comment:
        return abort_json("请选择查收、退回或评分，并填写检查说明")
    project = selected_project(project_id, user)
    if project["grades_published"]:
        return abort_json("成绩已发布，过程检查已锁定", 403)
    submission = row(
        """SELECT s.id FROM submissions s JOIN iterations i ON i.id=s.iteration_id
           WHERE s.team_id=? AND s.iteration_id=? AND i.project_id=? AND s.status<>'withdrawn'""",
        (team_id, iteration_id, project_id),
    )
    if not submission:
        return abort_json("该团队在当前迭代没有有效提交")
    score = None
    if action in ("received", "scored"):
        try:
            score = parse_score(data.get("score"), "过程检查分")
        except APIError as exc:
            return abort_json(exc.message, exc.status)
    db = get_db()
    db.execute(
        """INSERT INTO process_checks(project_id,iteration_id,team_id,assistant_id,action,score,comment,created_at)
           VALUES(?,?,?,?,?,?,?,?)""",
        (project_id, iteration_id, team_id, user["id"], action, score, comment, now_iso()),
    )
    if action == "returned":
        db.execute("UPDATE submissions SET status='returned',returned_reason=?,lock_version=lock_version+1 WHERE id=?", (comment, submission["id"]))
    else:
        db.execute(
            """UPDATE submissions SET status='received',received_at=?,received_by=?,returned_reason=NULL,
               lock_version=lock_version+1 WHERE id=?""",
            (now_iso(), user["id"], submission["id"]),
        )
        refresh_process_score(project_id, team_id, user["id"])
    for member in rows("SELECT user_id FROM team_members WHERE team_id=?", (team_id,)):
        notify(
            member["user_id"], "成果检查结果",
            "成果已退回修改：" + comment if action == "returned" else f"成果已查收，过程检查分 {score}",
            "warning" if action == "returned" else "grade", "submissions",
        )
    audit(user["id"], "process_check", "submission", submission["id"], f"{action}：{comment}", project_id)
    db.commit()
    return jsonify({"ok": True, "message": "过程检查已记录"})


@bp.post("/api/projects/<int:project_id>/remind-missing")
def remind_missing_submissions(project_id: int):
    user, error = require_role("assistant", "teacher")
    if error:
        return error
    selected_project(project_id, user)
    data = request.get_json(silent=True) or {}
    iteration_id = int(data.get("iteration_id", 0))
    iteration = row("SELECT * FROM iterations WHERE id=? AND project_id=?", (iteration_id, project_id))
    if not iteration:
        return abort_json("请选择有效迭代")
    missing = rows(
        """SELECT t.id,t.name FROM teams t WHERE t.project_id=? AND NOT EXISTS(
               SELECT 1 FROM submissions s WHERE s.team_id=t.id AND s.iteration_id=? AND s.status NOT IN ('withdrawn','returned')
           ) ORDER BY t.id""",
        (project_id, iteration_id),
    )
    for team in missing:
        for member in rows("SELECT user_id FROM team_members WHERE team_id=?", (team["id"],)):
            notify(member["user_id"], "成果催交通知", f"团队“{team['name']}”尚未提交“{iteration['name']}”成果，请及时处理。", "warning", "submissions")
    audit(user["id"], "remind", "iteration", iteration_id, f"批量催交 {len(missing)} 个团队", project_id)
    get_db().commit()
    return jsonify({"ok": True, "message": f"已向 {len(missing)} 个未提交团队发送提醒", "teams": missing})
