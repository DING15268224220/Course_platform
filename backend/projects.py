"""课程与项目、迭代截止时间、项目访问边界和到期提醒。"""
from __future__ import annotations

from datetime import datetime, timedelta

from flask import Blueprint, current_app, jsonify, request

from backend.audit import audit
from backend.core.access import APIError, abort_json, current_user, require_role
from backend.core.common import notify, notify_once, now_iso, parse_deadline
from backend.core.db import get_db, row, rows


bp = Blueprint("projects", __name__)


def selected_project(project_id: int, user=None, *, read_only=False):
    user = user or current_user()
    if not read_only and current_app.config["CLUSTER"] and request.method == "POST":
        get_db().lock(1, int(project_id))
    project = row(
        """SELECT p.*,c.name AS course_name,c.term,c.teacher_id
           FROM projects p JOIN courses c ON c.id=p.course_id WHERE p.id=?""",
        (project_id,),
    )
    if not project:
        raise APIError("项目不存在", 404)
    if user["role"] == "admin":
        allowed = True
    elif user["role"] == "teacher":
        allowed = project["teacher_id"] == user["id"]
    else:
        allowed = bool(row("SELECT 1 FROM course_members WHERE course_id=? AND user_id=?", (project["course_id"], user["id"])))
    if not allowed:
        raise APIError("无权访问该课程项目", 403)
    return project


def ensure_project_writable(project_id: int):
    project = row("SELECT grades_published FROM projects WHERE id=?", (project_id,))
    if not project:
        raise APIError("项目不存在", 404)
    if project["grades_published"]:
        raise APIError("成绩已发布，项目已进入只读归档状态", 403)


def sync_deadline_notifications(user):
    if user["role"] == "admin":
        projects = rows("SELECT p.* FROM projects p WHERE p.status='published' AND p.grades_published=0")
    elif user["role"] == "teacher":
        projects = rows(
            """SELECT p.* FROM projects p JOIN courses c ON c.id=p.course_id
               WHERE c.teacher_id=? AND p.status='published' AND p.grades_published=0""",
            (user["id"],),
        )
    else:
        projects = rows(
            """SELECT p.* FROM projects p JOIN course_members cm ON cm.course_id=p.course_id
               WHERE cm.user_id=? AND p.status='published' AND p.grades_published=0""",
            (user["id"],),
        )
    now = datetime.now()
    for project in projects:
        deadlines = [
            ("team", "组队截止", project["team_deadline"], "teams"),
            ("review", "互评截止", project.get("review_deadline"), "reviews"),
            ("overall", "项目截止", project["overall_deadline"], "submissions"),
        ]
        for kind, label, value, page in deadlines:
            if not value:
                continue
            try:
                deadline = parse_deadline(value)
            except ValueError:
                continue
            remaining = deadline - now
            if timedelta(0) < remaining <= timedelta(hours=24):
                notify_once(
                    f"deadline:{project['id']}:{kind}:24h:{user['id']}", user["id"],
                    f"{label}即将到期", f"项目“{project['title']}”将在 24 小时内到达{label}时间。",
                    "warning", page,
                )
            elif remaining <= timedelta(0):
                notify_once(
                    f"deadline:{project['id']}:{kind}:expired:{user['id']}", user["id"],
                    f"{label}已到期", f"项目“{project['title']}”的{label}时间已到。",
                    "warning", page,
                )
    get_db().commit()


@bp.post("/api/courses")
def create_course():
    user, error = require_role("teacher")
    if error:
        return error
    data = request.get_json(silent=True) or {}
    name = str(data.get("name", "")).strip()
    term = str(data.get("term", "")).strip()
    if not name or not term:
        return abort_json("请填写课程名称和开课学期")
    db = get_db()
    db.execute("INSERT INTO courses(name,term,teacher_id) VALUES(?,?,?)", (name, term, user["id"]))
    course_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]
    audit(user["id"], "create", "course", course_id, f"创建课程：{name}（{term}）")
    db.commit()
    return jsonify({"ok": True, "message": "课程创建成功", "course_id": course_id})


@bp.post("/api/projects")
def create_project():
    user, error = require_role("teacher")
    if error:
        return error
    data = request.get_json(silent=True) or {}
    required = ["title", "description", "team_deadline", "overall_deadline"]
    if any(not str(data.get(key, "")).strip() for key in required):
        return abort_json("请填写项目名称、说明和截止时间")
    try:
        weights = [float(data.get("peer_weight", 25)), float(data.get("process_weight", 25)), float(data.get("final_weight", 50))]
    except (TypeError, ValueError):
        return abort_json("评分权重必须是数字")
    if any(value < 0 or value > 100 for value in weights):
        return abort_json("每项评分权重必须在 0—100% 之间")
    if abs(sum(weights) - 100) > 0.001:
        return abort_json("三项评分权重必须合计 100%")
    try:
        team_deadline = parse_deadline(data["team_deadline"])
        overall_deadline = parse_deadline(data["overall_deadline"])
        review_deadline = parse_deadline(data.get("review_deadline") or data["overall_deadline"])
    except (TypeError, ValueError):
        return abort_json("截止时间格式无效")
    if team_deadline >= overall_deadline or review_deadline > overall_deadline:
        return abort_json("组队截止时间必须早于总截止时间，互评截止时间不能晚于总截止时间")
    db = get_db()
    course_id = int(data.get("course_id") or 0)
    course = row("SELECT id FROM courses WHERE id=? AND teacher_id=?", (course_id, user["id"]))
    if not course:
        course = row("SELECT id FROM courses WHERE teacher_id=? ORDER BY id LIMIT 1", (user["id"],))
    if not course:
        return abort_json("当前教师尚未关联课程")
    course_id = course["id"]
    publish_now = not bool(data.get("save_as_draft"))
    project_status = "published" if publish_now else "draft"
    db.execute(
        """INSERT INTO projects(course_id,title,description,team_deadline,overall_deadline,
           peer_weight,process_weight,final_weight,status,review_open,grades_published,created_at,
           review_deadline,published_at,updated_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            course_id,
            data["title"].strip(),
            data["description"].strip(),
            data["team_deadline"],
            data["overall_deadline"],
            weights[0] / 100,
            weights[1] / 100,
            weights[2] / 100,
            project_status,
            0,
            0,
            now_iso(),
            data.get("review_deadline") or data["overall_deadline"],
            now_iso() if publish_now else None,
            now_iso(),
        ),
    )
    project_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]
    iterations = data.get("iterations") or [
        {
            "name": "迭代 1",
            "deadline": data.get("iteration_deadline") or data["overall_deadline"],
            "requirements": data.get("requirements", "提交阶段成果"),
        }
    ]
    if not isinstance(iterations, list) or not iterations:
        return abort_json("至少需要一个迭代")
    for index, item in enumerate(iterations, 1):
        name = str(item.get("name") or f"迭代 {index}").strip()
        requirements = str(item.get("requirements") or "提交阶段成果").strip()
        deadline = str(item.get("deadline") or data["overall_deadline"])
        try:
            parsed = parse_deadline(deadline)
        except ValueError:
            return abort_json(f"第 {index} 个迭代截止时间无效")
        if parsed > overall_deadline:
            return abort_json(f"第 {index} 个迭代截止时间不能晚于项目总截止时间")
        db.execute(
            "INSERT INTO iterations(project_id,name,deadline,requirements) VALUES(?,?,?,?)",
            (project_id, name, deadline, requirements),
        )
    audit(
        user["id"], "publish" if publish_now else "draft", "project", project_id,
        ("发布项目：" if publish_now else "保存项目草稿：") + data["title"].strip(), project_id,
    )
    if publish_now:
        for member in rows("SELECT user_id FROM course_members WHERE course_id=?", (course_id,)):
            notify(member["user_id"], "新项目已发布", data["title"].strip(), "project", "projects")
    db.commit()
    return jsonify({"ok": True, "message": "项目发布成功" if publish_now else "项目草稿已保存", "project_id": project_id})


@bp.post("/api/projects/<int:project_id>/publish")
def publish_project(project_id: int):
    user, error = require_role("teacher")
    if error:
        return error
    project = selected_project(project_id, user)
    if project["status"] == "published":
        return jsonify({"ok": True, "message": "项目已经发布"})
    if not rows("SELECT id FROM iterations WHERE project_id=?", (project_id,)):
        return abort_json("至少设置一个迭代后才能发布")
    db = get_db()
    db.execute("UPDATE projects SET status='published',published_at=?,updated_at=? WHERE id=?", (now_iso(), now_iso(), project_id))
    for member in rows("SELECT user_id FROM course_members WHERE course_id=?", (project["course_id"],)):
        notify(member["user_id"], "新项目已发布", project["title"], "project", "projects")
    audit(user["id"], "publish", "project", project_id, f"发布项目草稿：{project['title']}", project_id)
    db.commit()
    return jsonify({"ok": True, "message": "项目发布成功"})


@bp.patch("/api/projects/<int:project_id>")
def update_project(project_id: int):
    user, error = require_role("teacher", "admin")
    if error:
        return error
    project = selected_project(project_id, user)
    if project["grades_published"]:
        return abort_json("成绩已发布，不能再修改项目规则")
    data = request.get_json(silent=True) or {}

    # 允许修改权重
    allowed = {"title", "description", "team_deadline", "overall_deadline", "review_deadline", "peer_weight", "process_weight", "final_weight"}
    updates = {key: str(data[key]).strip() for key in allowed if key in data and str(data[key]).strip()}

    if not updates:
        return abort_json("没有可保存的修改")

    # 校验权重逻辑
    if any(k in updates for k in ["peer_weight", "process_weight", "final_weight"]):
        try:
            p_w = float(updates.get("peer_weight", project["peer_weight"] * 100))
            pr_w = float(updates.get("process_weight", project["process_weight"] * 100))
            f_w = float(updates.get("final_weight", project["final_weight"] * 100))
            if any(v < 0 or v > 100 for v in (p_w, pr_w, f_w)) or abs(p_w + pr_w + f_w - 100) > 0.001:
                return abort_json("三项评分权重必须在 0—100% 之间，且合计 100%")
            updates["peer_weight"] = p_w / 100
            updates["process_weight"] = pr_w / 100
            updates["final_weight"] = f_w / 100
        except (ValueError, TypeError):
            return abort_json("权重必须是数字")

    merged = {**project, **updates}
    try:
        if parse_deadline(merged["team_deadline"]) >= parse_deadline(merged["overall_deadline"]):
            return abort_json("组队截止时间必须早于项目总截止时间")
        if parse_deadline(merged.get("review_deadline") or merged["overall_deadline"]) > parse_deadline(merged["overall_deadline"]):
            return abort_json("互评截止时间不能晚于项目总截止时间")
    except ValueError:
        return abort_json("截止时间格式无效")

    assignments = ",".join(f"{key}=?" for key in updates)
    get_db().execute(f"UPDATE projects SET {assignments},updated_at=? WHERE id=?", (*updates.values(), now_iso(), project_id))
    audit(user["id"], "update", "project", project_id, "修改项目基本信息及权重", project_id)
    get_db().commit()
    return jsonify({"ok": True, "message": "项目已更新"})


@bp.post("/api/projects/<int:project_id>/iterations")
def add_iteration(project_id: int):
    user, error = require_role("teacher")
    if error:
        return error
    project = selected_project(project_id, user)
    data = request.get_json(silent=True) or {}
    name = str(data.get("name", "")).strip()
    requirements = str(data.get("requirements", "")).strip()
    deadline = str(data.get("deadline", "")).strip()
    if not name or not requirements or not deadline:
        return abort_json("请完整填写迭代名称、要求与截止时间")
    try:
        if parse_deadline(deadline) > parse_deadline(project["overall_deadline"]):
            return abort_json("迭代截止时间不能晚于项目总截止时间")
    except ValueError:
        return abort_json("迭代截止时间无效")
    db = get_db()
    db.execute("INSERT INTO iterations(project_id,name,deadline,requirements) VALUES(?,?,?,?)", (project_id, name, deadline, requirements))
    iteration_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]
    audit(user["id"], "create", "iteration", iteration_id, f"新增迭代：{name}", project_id)
    db.commit()
    return jsonify({"ok": True, "message": "迭代已添加"})


@bp.post("/api/iterations/<int:iteration_id>/extend")
def extend_iteration(iteration_id: int):
    user, error = require_role("teacher", "admin")
    if error:
        return error

    data = request.get_json(silent=True) or {}
    new_deadline_raw = str(data.get("new_deadline", "")).strip()
    reason = str(data.get("reason", "")).strip()
    if not new_deadline_raw or not reason:
        return abort_json("请填写新的截止时间和延期理由")

    iteration = row("SELECT * FROM iterations WHERE id=?", (iteration_id,))
    if not iteration:
        return abort_json("迭代不存在", 404)

    project = selected_project(iteration["project_id"], user)
    if project["grades_published"]:
        return abort_json("成绩已发布，项目已进入只读归档状态，不能延长迭代", 403)

    try:
        old_deadline = parse_deadline(iteration["deadline"])
        new_deadline = parse_deadline(new_deadline_raw)
        overall_deadline = parse_deadline(project["overall_deadline"])
    except ValueError:
        return abort_json("截止时间格式无效")

    if new_deadline <= old_deadline:
        return abort_json("新的截止时间必须晚于当前截止时间")
    if new_deadline > overall_deadline:
        return abort_json("新的迭代截止时间不能晚于项目总截止时间，请先调整项目总截止时间")

    new_deadline_text = new_deadline.strftime("%Y-%m-%d %H:%M:%S")
    db = get_db()
    db.execute("UPDATE iterations SET deadline=? WHERE id=?", (new_deadline_text, iteration_id))
    db.execute(
        """INSERT INTO iteration_extensions(
               iteration_id,project_id,old_deadline,new_deadline,reason,extended_by,created_at
           ) VALUES(?,?,?,?,?,?,?)""",
        (
            iteration_id,
            project["id"],
            iteration["deadline"],
            new_deadline_text,
            reason,
            user["id"],
            now_iso(),
        ),
    )

    for member in rows("SELECT user_id FROM course_members WHERE course_id=?", (project["course_id"],)):
        notify(
            member["user_id"],
            "迭代截止时间已延长",
            f"项目“{project['title']}”的“{iteration['name']}”截止时间延长至 {new_deadline_text}。理由：{reason}",
            "project",
            "projects",
        )

    audit(
        user["id"],
        "extend_iteration",
        "iteration",
        iteration_id,
        f"迭代“{iteration['name']}”截止时间由 {iteration['deadline']} 延长至 {new_deadline_text}；理由：{reason}",
        project["id"],
    )
    db.commit()
    return jsonify({"ok": True, "message": "迭代截止时间已延长"})
