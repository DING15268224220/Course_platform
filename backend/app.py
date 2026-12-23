"""课程平台入口。装配蓝图、管理应用生命周期并聚合工作台数据。"""
from __future__ import annotations

import os
import secrets
import sys
from pathlib import Path

from flask import Flask, jsonify, render_template, request, session

BASE_DIR = Path(__file__).resolve().parent           # backend/
PROJECT_ROOT = BASE_DIR.parent                       # 项目根目录
# 脚本启动、Waitress 的 app:app 和项目根目录的 backend.app 使用同一批蓝图。
if not __package__:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend import assistant, audit, auth, grades, projects, reviews, submissions, teams
from backend.core.access import APIError, abort_json, current_user, require_role
from backend.core.common import now_iso
from backend.core.db import close_db, get_db, row, rows
from backend.core.schema import init_db as initialize_schema
from backend.grades import gradebook, live_gradebook, visible_grade_appeals
from backend.projects import sync_deadline_notifications
from backend.submissions import visible_process_checks
from backend.teams import visible_join_requests, visible_member_tasks


# 兼容已使用这些入口的 API 测试与脚本。
__all__ = ["app", "init_db", "get_db", "row", "rows", "now_iso", "gradebook", "live_gradebook"]

RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", PROJECT_ROOT))
FRONTEND_DIR = RESOURCE_DIR / "frontend"
DATA_DIR = Path(os.environ.get("PLATFORM_DATA_DIR", BASE_DIR / "data"))
UPLOAD_DIR = BASE_DIR / "uploads"
if os.environ.get("PLATFORM_DATA_DIR"):
    UPLOAD_DIR = DATA_DIR / "uploads"
DB_PATH = DATA_DIR / "platform.db"
DEMO_PASSWORD = os.environ.get("PLATFORM_DEMO_PASSWORD", "123456")
PLATFORM_VERSION = "4.0.0"
CLUSTER = os.getenv("PLATFORM_CLUSTER") == "1"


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


app = Flask(
    __name__,
    template_folder=str(FRONTEND_DIR),
    static_folder=str(FRONTEND_DIR),
    static_url_path="/static",
)
app.config.update(
    DATA_DIR=DATA_DIR,
    UPLOAD_DIR=UPLOAD_DIR,
    DB_PATH=DB_PATH,
    DEMO_PASSWORD=DEMO_PASSWORD,
    CLUSTER=CLUSTER,
    ASSISTANT_URL=os.environ.get("ASSISTANT_URL", ""),
    MAX_CONTENT_LENGTH=200 * 1024 * 1024,
    JSON_AS_ASCII=False,
    SECRET_KEY=load_secret_key(),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("PLATFORM_HTTPS", "0") == "1",
    DEMO_MODE=os.environ.get("PLATFORM_DEMO_MODE", "1") == "1",
)

if CLUSTER:
    from backend import cluster
    from backend.cluster_db import init_cluster

    app.extensions["cluster"] = cluster
    if os.environ.get("PLATFORM_INIT") != "1":
        cluster.instrument(app)

app.teardown_appcontext(close_db)
for module in (auth, projects, teams, submissions, reviews, grades, audit, assistant):
    app.register_blueprint(module.bp)


def init_db():
    # 本地测试可在初始化前为每个用例指定独立的数据库和上传目录。
    app.config.update(DATA_DIR=DATA_DIR, UPLOAD_DIR=UPLOAD_DIR, DB_PATH=DB_PATH)
    initialize_schema()


@app.after_request
def security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    if app.config.get("SESSION_COOKIE_SECURE"):
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return response


@app.route("/")
def index():
    return render_template("index.html")


@app.get("/api/health")
def health():
    return jsonify({"ok": True, "service": "course-project-platform", "version": PLATFORM_VERSION, "time": now_iso()})


@app.get("/api/admin/cluster")
def cluster_status():
    _, error = require_role("admin")
    if error:
        return error
    data = cluster.monitor(get_db()) if CLUSTER else {"ok": True, "mode": "local"}
    response = jsonify(data)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/api/bootstrap")
def bootstrap():
    user = current_user()
    sync_deadline_notifications(user)
    if user["role"] == "admin":
        courses = rows("SELECT id,name,term FROM courses ORDER BY id")
    elif user["role"] == "teacher":
        courses = rows("SELECT id,name,term FROM courses WHERE teacher_id=? ORDER BY id", (user["id"],))
    else:
        courses = rows(
            """SELECT c.id,c.name,c.term FROM courses c JOIN course_members cm ON cm.course_id=c.id
               WHERE cm.user_id=? ORDER BY c.id""",
            (user["id"],),
        )
    course_ids = [item["id"] for item in courses]
    if course_ids:
        placeholders = ",".join("?" for _ in course_ids)
        status_clause = "" if user["role"] in ("teacher", "admin") else " AND p.status='published'"
        projects = rows(
            f"""SELECT p.*,c.name AS course_name,c.term FROM projects p JOIN courses c ON c.id=p.course_id
                 WHERE p.course_id IN ({placeholders}) AND p.status<>'archived'{status_clause} ORDER BY p.id DESC""",
            course_ids,
        )
    else:
        projects = []
    requested_id = request.args.get("project_id", type=int)
    active = next((item for item in projects if item["id"] == requested_id), projects[0] if projects else None)
    for project in projects:
        project["iterations"] = rows("SELECT * FROM iterations WHERE project_id=? ORDER BY id", (project["id"],))
        for iteration in project["iterations"]:
            extension_count = row(
                "SELECT COUNT(*) AS n FROM iteration_extensions WHERE iteration_id=?",
                (iteration["id"],),
            )
            iteration["extension_count"] = int(extension_count["n"]) if extension_count else 0
        project["gradebook"] = []
    teams, submissions, my_team, review_targets, visible_logs = [], [], None, [], []
    if active:
        active_id = active["id"]
        my_team = row(
            """SELECT t.*,tm.is_leader FROM teams t JOIN team_members tm ON tm.team_id=t.id
               WHERE t.project_id=? AND tm.user_id=?""",
            (active_id, user["id"]),
        )
        if user["role"] in ("teacher", "assistant", "admin") or my_team:
            team_scope = "" if user["role"] in ("teacher", "assistant", "admin") else " AND t.id=?"
            team_params = (active_id,) if not team_scope else (active_id, my_team["id"])
            teams = rows(
                f"""SELECT t.*,GROUP_CONCAT(u.name,'、') AS members,COUNT(tm.user_id) AS member_count,
                    MAX(CASE WHEN tm.is_leader=1 THEN u.name END) AS leader_name
                    FROM teams t LEFT JOIN team_members tm ON tm.team_id=t.id LEFT JOIN users u ON u.id=tm.user_id
                    WHERE t.project_id=?{team_scope} GROUP BY t.id ORDER BY t.id""",
                team_params,
            )
        elif user["role"] == "student" and not active["grades_published"]:
            teams = rows(
                """SELECT t.id,t.project_id,t.name,t.status,t.created_at,'' AS members,
                          COUNT(tm.user_id) AS member_count,'成员信息加入后可见' AS leader_name
                   FROM teams t LEFT JOIN team_members tm ON tm.team_id=t.id
                   WHERE t.project_id=? GROUP BY t.id ORDER BY t.id""",
                (active_id,),
            )
        for team in teams:
            if user["role"] in ("teacher", "assistant", "admin") or (my_team and team["id"] == my_team["id"]):
                team["member_details"] = rows(
                    """SELECT u.id,u.name,tm.is_leader FROM team_members tm JOIN users u ON u.id=tm.user_id
                       WHERE tm.team_id=? ORDER BY tm.is_leader DESC,u.id""",
                    (team["id"],),
                )
        if user["role"] in ("teacher", "assistant", "admin"):
            submissions = rows(
                """SELECT s.*,t.name AS team_name,i.name AS iteration_name,i.deadline,
                   (SELECT COUNT(*) FROM submission_versions sv WHERE sv.submission_id=s.id) AS version_count
                   FROM submissions s JOIN teams t ON t.id=s.team_id JOIN iterations i ON i.id=s.iteration_id
                   WHERE t.project_id=? ORDER BY s.submitted_at DESC""",
                (active_id,),
            )
        elif my_team:
            submissions = rows(
                """SELECT s.*,t.name AS team_name,i.name AS iteration_name,i.deadline,
                   (SELECT COUNT(*) FROM submission_versions sv WHERE sv.submission_id=s.id) AS version_count
                   FROM submissions s JOIN teams t ON t.id=s.team_id JOIN iterations i ON i.id=s.iteration_id
                   WHERE t.project_id=? AND t.id=? ORDER BY s.submitted_at DESC""",
                (active_id, my_team["id"]),
            )
        if user["role"] == "student":
            review_targets = rows(
                """SELECT ra.assignment_key AS assignment_id,ra.status,ra.completed_at,
                    pr.score AS current_score,pr.completeness_score,pr.innovation_score,pr.documentation_score,
                    pr.comment AS current_comment,pr.status AS review_status,
                    CASE WHEN pr.status='submitted' THEN 1 ELSE 0 END AS reviewed,
                   EXISTS(SELECT 1 FROM submissions s JOIN iterations i ON i.id=s.iteration_id
                          WHERE s.team_id=ra.target_team_id AND i.project_id=ra.project_id
                            AND s.status<>'withdrawn') AS has_submission
                   FROM review_assignments ra
                   LEFT JOIN peer_reviews pr ON pr.project_id=ra.project_id AND pr.reviewer_id=ra.reviewer_id
                        AND pr.target_team_id=ra.target_team_id
                   WHERE ra.project_id=? AND ra.reviewer_id=? ORDER BY ra.created_at,ra.assignment_key""",
                (active_id, user["id"]),
            )
            for index, target in enumerate(review_targets):
                target["name"] = f"匿名成果 {chr(65 + index)}"
        active_grades = gradebook(active_id)
        if user["role"] in ("teacher", "admin"):
            active["gradebook"] = active_grades
        elif user["role"] == "assistant":
            active["gradebook"] = [
                {
                    "team_id": item["team_id"],
                    "team_name": item["team_name"],
                    "peer_score": item["peer_score"],
                    "peer_count": item["peer_count"],
                    "process_score": item["process_score"],
                }
                for item in active_grades
            ]
        elif active["grades_published"] and my_team:
            own_team = next((item for item in active_grades if item["team_id"] == my_team["id"]), None)
            own_grade = next((item for item in (own_team or {}).get("individuals", []) if item["user_id"] == user["id"]), None)
            if own_team and own_grade:
                active["gradebook"] = [
                    {
                        "team_id": own_team["team_id"],
                        "team_name": own_team["team_name"],
                        "peer_score": own_team["peer_score"],
                        "individual_score": own_grade["individual_score"],
                    }
                ]
        if user["role"] == "admin":
            visible_logs = rows(
                """SELECT l.*,u.name AS user_name,u.role AS user_role,p.title AS project_title
                   FROM audit_logs l JOIN users u ON u.id=l.user_id
                   LEFT JOIN projects p ON p.id=l.project_id
                   ORDER BY l.id DESC LIMIT 100"""
            )
        elif user["role"] in ("teacher", "assistant"):
            visible_logs = rows(
                """SELECT l.*,u.name AS user_name,u.role AS user_role FROM audit_logs l JOIN users u ON u.id=l.user_id
                   WHERE l.project_id=? OR (l.project_id IS NULL AND l.entity_id=?) ORDER BY l.id DESC LIMIT 100""",
                (active_id, str(active_id)),
            )
        elif user["role"] == "student":
            visible_logs = rows(
                """SELECT l.*,u.name AS user_name,u.role AS user_role FROM audit_logs l JOIN users u ON u.id=l.user_id
                   WHERE l.project_id=? AND l.user_id=? ORDER BY l.id DESC LIMIT 100""",
                (active_id, user["id"]),
            )
            visible_logs = rows(
                """SELECT l.*,u.name AS user_name,u.role AS user_role FROM audit_logs l JOIN users u ON u.id=l.user_id
                   WHERE l.project_id=? AND l.user_id=? ORDER BY l.id DESC LIMIT 100""",
                (active_id, user["id"]),
            )
    visible_users = [{key: user[key] for key in ("id", "name", "role")}]
    if active and user["role"] in ("teacher", "admin"):
        visible_users = rows(
            """SELECT u.id,u.name,u.role FROM users u
               WHERE EXISTS(SELECT 1 FROM course_members cm WHERE cm.user_id=u.id AND cm.course_id=?) OR u.id=(SELECT teacher_id FROM courses WHERE id=?) OR u.role='admin'
               ORDER BY CASE u.role WHEN 'admin' THEN 1 WHEN 'teacher' THEN 2 WHEN 'assistant' THEN 3 ELSE 4 END,u.id""",
            (active["course_id"], active["course_id"]),
        )
    return jsonify(
        {
            "ok": True,
            "csrf_token": session.get("csrf_token"),
            "courses": courses,
            "users": visible_users,
            "current_user": user,
            "projects": projects,
            "active_project_id": active["id"] if active else None,
            "teams": teams,
            "submissions": submissions,
            "my_team": my_team,
            "review_targets": review_targets,
            "notifications": rows("SELECT * FROM notifications WHERE user_id=? ORDER BY id DESC LIMIT 20", (user["id"],)),
            "logs": visible_logs,
            "join_requests": visible_join_requests(active["id"], user) if active else [],
            "member_tasks": visible_member_tasks(active["id"], user) if active else [],
            "process_checks": visible_process_checks(active["id"], user) if active else [],
            "review_alerts": rows("SELECT ra.*,t.name AS team_name FROM review_alerts ra JOIN teams t ON t.id=ra.target_team_id WHERE ra.project_id=? ORDER BY ra.id DESC", (active["id"],)) if active and user["role"] in ("teacher", "assistant", "admin") else [],
            "grade_appeals": visible_grade_appeals(active["id"], user) if active else [],
        }
    )


@app.post("/api/notifications/<int:notification_id>/read")
def mark_notification_read(notification_id: int):
    user = current_user()
    db = get_db()
    result = db.execute("UPDATE notifications SET is_read=1 WHERE id=? AND user_id=?", (notification_id, user["id"]))
    db.commit()
    if result.rowcount == 0:
        return abort_json("通知不存在", 404)
    return jsonify({"ok": True, "message": "通知已读"})


@app.post("/api/notifications/read-all")
def mark_all_notifications_read():
    user = current_user()
    get_db().execute("UPDATE notifications SET is_read=1 WHERE user_id=?", (user["id"],))
    get_db().commit()
    return jsonify({"ok": True, "message": "已全部标为已读"})


@app.errorhandler(413)
def too_large(_error):
    return abort_json("上传文件超过 200MB 限制", 413)


@app.errorhandler(APIError)
def api_error(error):
    return abort_json(error.message, error.status)


@app.errorhandler(404)
def not_found(_error):
    if request.path.startswith("/api/"):
        return abort_json("接口或数据不存在", 404)
    return render_template("index.html"), 404


@app.errorhandler(Exception)
def unexpected_error(error):
    if app.config.get("TESTING"):
        raise error
    app.logger.exception("Unhandled error")
    if request.path.startswith("/api/"):
        return abort_json("服务器处理失败，请稍后重试", 500)
    return "Internal Server Error", 500


if not CLUSTER or os.getenv("PLATFORM_INIT") == "1":
    with app.app_context():
        init_db()
        if CLUSTER:
            init_cluster(get_db())
            cluster.init_storage()


if __name__ == "__main__":
    host = "127.0.0.1"
    port = int(os.environ.get("PORT", "5000"))
    if os.environ.get("PLATFORM_DESKTOP") == "1":
        try:
            from waitress import serve

            serve(app, host=host, port=port, threads=6)
        except ImportError:
            app.run(host=host, port=port, debug=False, threaded=True)
    else:
        app.run(host=host, port=port, debug=False, threaded=True)
