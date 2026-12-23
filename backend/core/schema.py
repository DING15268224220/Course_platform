"""建表、兼容历史字段与准备演示数据。仅由应用入口触发。"""
from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, timedelta

from flask import current_app
from werkzeug.security import generate_password_hash

from backend.audit import audit
from backend.core.common import notify, now_iso
from backend.core.db import get_db


def ensure_column(db: sqlite3.Connection, table: str, name: str, definition: str):
    if current_app.config["CLUSTER"]:
        db.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {name} {definition}")
        return
    if name not in {item[1] for item in db.execute(f"PRAGMA table_info({table})").fetchall()}:
        db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")


def init_db():
    db = get_db()
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            role TEXT NOT NULL CHECK(role IN ('teacher','assistant','student','admin')),
            password_hash TEXT,
            active INTEGER NOT NULL DEFAULT 1,
            failed_attempts INTEGER NOT NULL DEFAULT 0,
            locked_until TEXT
        );
        CREATE TABLE IF NOT EXISTS courses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            term TEXT NOT NULL,
            teacher_id TEXT NOT NULL REFERENCES users(id)
        );
        CREATE TABLE IF NOT EXISTS course_members (
            course_id INTEGER NOT NULL REFERENCES courses(id),
            user_id TEXT NOT NULL REFERENCES users(id),
            PRIMARY KEY(course_id, user_id)
        );
        CREATE TABLE IF NOT EXISTS projects (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            course_id INTEGER NOT NULL REFERENCES courses(id),
            title TEXT NOT NULL,
            description TEXT NOT NULL,
            team_deadline TEXT NOT NULL,
            overall_deadline TEXT NOT NULL,
            peer_weight REAL NOT NULL,
            process_weight REAL NOT NULL,
            final_weight REAL NOT NULL,
            status TEXT NOT NULL DEFAULT 'published',
            review_open INTEGER NOT NULL DEFAULT 0,
            grades_published INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            review_deadline TEXT,
            published_at TEXT,
            updated_at TEXT
        );
        CREATE TABLE IF NOT EXISTS iterations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            name TEXT NOT NULL,
            deadline TEXT NOT NULL,
            requirements TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS teams (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            name TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'forming',
            created_at TEXT NOT NULL,
            UNIQUE(project_id, name)
        );
        CREATE TABLE IF NOT EXISTS team_members (
            team_id INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
            user_id TEXT NOT NULL REFERENCES users(id),
            is_leader INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(team_id, user_id)
        );
        CREATE TABLE IF NOT EXISTS submissions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            team_id INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
            iteration_id INTEGER NOT NULL REFERENCES iterations(id) ON DELETE CASCADE,
            file_name TEXT NOT NULL,
            file_path TEXT,
            submitted_at TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'submitted',
            version INTEGER NOT NULL DEFAULT 1,
            lock_version INTEGER NOT NULL DEFAULT 1,
            returned_reason TEXT,
            received_at TEXT,
            received_by TEXT REFERENCES users(id),
            UNIQUE(team_id, iteration_id)
        );
        CREATE TABLE IF NOT EXISTS peer_reviews (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            reviewer_id TEXT NOT NULL REFERENCES users(id),
            target_team_id INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
            completeness_score REAL,
            innovation_score REAL,
            documentation_score REAL,
            score REAL NOT NULL,
            comment TEXT NOT NULL,
            created_at TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'submitted',
            UNIQUE(project_id, reviewer_id, target_team_id)
        );
        CREATE TABLE IF NOT EXISTS process_scores (
            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            team_id INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
            assistant_id TEXT NOT NULL REFERENCES users(id),
            score REAL NOT NULL,
            comment TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY(project_id, team_id)
        );
        CREATE TABLE IF NOT EXISTS final_scores (
            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            team_id INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
            teacher_id TEXT NOT NULL REFERENCES users(id),
            score REAL NOT NULL,
            comment TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY(project_id, team_id)
        );
        CREATE TABLE IF NOT EXISTS notifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL REFERENCES users(id),
            title TEXT NOT NULL,
            content TEXT NOT NULL,
            is_read INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            kind TEXT NOT NULL DEFAULT 'info',
            target_page TEXT NOT NULL DEFAULT 'overview'
        );
        CREATE TABLE IF NOT EXISTS audit_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL REFERENCES users(id),
            action TEXT NOT NULL,
            entity TEXT NOT NULL,
            entity_id TEXT NOT NULL,
            detail TEXT NOT NULL,
            created_at TEXT NOT NULL,
            project_id INTEGER REFERENCES projects(id),
            previous_hash TEXT,
            entry_hash TEXT
        );
        CREATE TABLE IF NOT EXISTS submission_versions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            submission_id INTEGER NOT NULL REFERENCES submissions(id) ON DELETE CASCADE,
            version INTEGER NOT NULL,
            file_name TEXT NOT NULL,
            file_path TEXT,
            submitted_at TEXT NOT NULL,
            UNIQUE(submission_id, version)
        );
        CREATE TABLE IF NOT EXISTS review_assignments (
            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            reviewer_id TEXT NOT NULL REFERENCES users(id),
            target_team_id INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT NOT NULL,
            completed_at TEXT,
            PRIMARY KEY(project_id, reviewer_id, target_team_id)
        );
        CREATE TABLE IF NOT EXISTS grade_publications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            published_by TEXT NOT NULL REFERENCES users(id),
            published_at TEXT NOT NULL,
            version INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS individual_grade_adjustments (
            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            team_id INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
            user_id TEXT NOT NULL REFERENCES users(id),
            coefficient REAL NOT NULL DEFAULT 1.0,
            manual_deduction REAL NOT NULL DEFAULT 0,
            reason TEXT NOT NULL,
            updated_by TEXT NOT NULL REFERENCES users(id),
            updated_at TEXT NOT NULL,
            PRIMARY KEY(project_id,user_id)
        );
        CREATE TABLE IF NOT EXISTS team_grade_snapshots (
            publication_id INTEGER NOT NULL REFERENCES grade_publications(id) ON DELETE CASCADE,
            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            team_id INTEGER NOT NULL REFERENCES teams(id),
            team_name TEXT NOT NULL,
            peer_score REAL NOT NULL,
            peer_count INTEGER NOT NULL,
            process_score REAL NOT NULL,
            final_score REAL NOT NULL,
            total REAL NOT NULL,
            PRIMARY KEY(publication_id,team_id)
        );
        CREATE TABLE IF NOT EXISTS individual_grade_snapshots (
            publication_id INTEGER NOT NULL REFERENCES grade_publications(id) ON DELETE CASCADE,
            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            team_id INTEGER NOT NULL REFERENCES teams(id),
            user_id TEXT NOT NULL REFERENCES users(id),
            user_name TEXT NOT NULL,
            peer_score REAL NOT NULL,
            coefficient REAL NOT NULL,
            manual_deduction REAL NOT NULL,
            missing_review_penalty REAL NOT NULL,
            final_score REAL NOT NULL,
            PRIMARY KEY(publication_id,user_id)
        );
        CREATE TABLE IF NOT EXISTS team_join_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            team_id INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
            user_id TEXT NOT NULL REFERENCES users(id),
            status TEXT NOT NULL DEFAULT 'pending',
            requested_at TEXT NOT NULL,
            decided_at TEXT,
            decided_by TEXT REFERENCES users(id),
            UNIQUE(team_id,user_id)
        );
        CREATE TABLE IF NOT EXISTS member_tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            iteration_id INTEGER NOT NULL REFERENCES iterations(id) ON DELETE CASCADE,
            team_id INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
            assignee_id TEXT NOT NULL REFERENCES users(id),
            title TEXT NOT NULL,
            description TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'todo',
            due_at TEXT NOT NULL,
            created_by TEXT NOT NULL REFERENCES users(id),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS process_checks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            iteration_id INTEGER NOT NULL REFERENCES iterations(id) ON DELETE CASCADE,
            team_id INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
            assistant_id TEXT NOT NULL REFERENCES users(id),
            action TEXT NOT NULL,
            score REAL,
            comment TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS review_alerts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            target_team_id INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
            alert_type TEXT NOT NULL,
            detail TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'open',
            created_at TEXT NOT NULL,
            resolved_at TEXT,
            resolved_by TEXT REFERENCES users(id),
            resolution TEXT
        );
        CREATE TABLE IF NOT EXISTS grade_appeals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            user_id TEXT NOT NULL REFERENCES users(id),
            reason TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            result TEXT,
            created_at TEXT NOT NULL,
            resolved_at TEXT,
            resolved_by TEXT REFERENCES users(id)
        );
        CREATE TABLE IF NOT EXISTS notification_events (
            event_key TEXT PRIMARY KEY,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS iteration_extensions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            iteration_id INTEGER NOT NULL REFERENCES iterations(id) ON DELETE CASCADE,
            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            old_deadline TEXT NOT NULL,
            new_deadline TEXT NOT NULL,
            reason TEXT NOT NULL,
            extended_by TEXT NOT NULL REFERENCES users(id),
            created_at TEXT NOT NULL
        );
        """
    )
    ensure_column(db, "users", "password_hash", "TEXT")
    ensure_column(db, "users", "active", "INTEGER NOT NULL DEFAULT 1")
    ensure_column(db, "users", "failed_attempts", "INTEGER NOT NULL DEFAULT 0")
    ensure_column(db, "users", "locked_until", "TEXT")
    ensure_column(db, "projects", "review_deadline", "TEXT")
    ensure_column(db, "projects", "published_at", "TEXT")
    ensure_column(db, "projects", "updated_at", "TEXT")
    ensure_column(db, "notifications", "kind", "TEXT NOT NULL DEFAULT 'info'")
    ensure_column(db, "notifications", "target_page", "TEXT NOT NULL DEFAULT 'overview'")
    ensure_column(db, "audit_logs", "project_id", "INTEGER")
    ensure_column(db, "audit_logs", "previous_hash", "TEXT")
    ensure_column(db, "audit_logs", "entry_hash", "TEXT")
    ensure_column(db, "review_assignments", "assignment_key", "TEXT")
    ensure_column(db, "grade_publications", "active", "INTEGER NOT NULL DEFAULT 1")
    ensure_column(db, "grade_publications", "withdrawn_at", "TEXT")
    ensure_column(db, "grade_publications", "withdrawn_by", "TEXT")
    ensure_column(db, "grade_publications", "withdrawal_reason", "TEXT")
    ensure_column(db, "submissions", "lock_version", "INTEGER NOT NULL DEFAULT 1")
    ensure_column(db, "submissions", "returned_reason", "TEXT")
    ensure_column(db, "submissions", "received_at", "TEXT")
    ensure_column(db, "submissions", "received_by", "TEXT")
    ensure_column(db, "peer_reviews", "completeness_score", "REAL")
    ensure_column(db, "peer_reviews", "innovation_score", "REAL")
    ensure_column(db, "peer_reviews", "documentation_score", "REAL")
    ensure_column(db, "peer_reviews", "status", "TEXT NOT NULL DEFAULT 'submitted'")
    for assignment in db.execute(
        "SELECT project_id,reviewer_id,target_team_id FROM review_assignments WHERE assignment_key IS NULL OR assignment_key=''"
    ).fetchall():
        db.execute(
            "UPDATE review_assignments SET assignment_key=? WHERE project_id=? AND reviewer_id=? AND target_team_id=?",
            (uuid.uuid4().hex, assignment["project_id"], assignment["reviewer_id"], assignment["target_team_id"]),
        )
    db.executescript(
        """
        CREATE INDEX IF NOT EXISTS idx_teams_project ON teams(project_id);
        CREATE INDEX IF NOT EXISTS idx_submissions_iteration ON submissions(iteration_id);
        CREATE INDEX IF NOT EXISTS idx_notifications_user ON notifications(user_id,is_read);
        CREATE INDEX IF NOT EXISTS idx_logs_project ON audit_logs(project_id,created_at);
        CREATE UNIQUE INDEX IF NOT EXISTS idx_review_assignment_key ON review_assignments(assignment_key);
        CREATE INDEX IF NOT EXISTS idx_grade_publications_active ON grade_publications(project_id,active,version);
        CREATE INDEX IF NOT EXISTS idx_join_requests_team ON team_join_requests(team_id,status);
        CREATE INDEX IF NOT EXISTS idx_member_tasks_assignee ON member_tasks(assignee_id,status,due_at);
        CREATE INDEX IF NOT EXISTS idx_process_checks_project ON process_checks(project_id,iteration_id,team_id);
        CREATE INDEX IF NOT EXISTS idx_review_alerts_project ON review_alerts(project_id,status);
        CREATE INDEX IF NOT EXISTS idx_grade_appeals_project ON grade_appeals(project_id,status);
        CREATE INDEX IF NOT EXISTS idx_iteration_extensions_iteration ON iteration_extensions(iteration_id);
        """
    )
    if current_app.config["DEMO_MODE"] and not db.execute("SELECT 1 FROM users LIMIT 1").fetchone():
        seed_demo_data(db)
    demo_hash = generate_password_hash(current_app.config["DEMO_PASSWORD"])
    db.execute("UPDATE users SET password_hash=? WHERE password_hash IS NULL OR password_hash=''", (demo_hash,))
    db.execute("UPDATE users SET active=1 WHERE active IS NULL")
    db.execute(
        """INSERT OR IGNORE INTO submission_versions(submission_id,version,file_name,file_path,submitted_at)
           SELECT id,version,file_name,file_path,submitted_at FROM submissions"""
    )
    db.execute(
        """INSERT OR IGNORE INTO review_assignments(project_id,reviewer_id,target_team_id,status,created_at,completed_at)
           SELECT project_id,reviewer_id,target_team_id,'completed',created_at,created_at FROM peer_reviews"""
    )
    if not current_app.config["CLUSTER"] and current_app.config.get("DEMO_MODE"):
        normalize_demo_teams(db)
    db.commit()


def normalize_demo_teams(db: sqlite3.Connection):
    project = db.execute("SELECT id,course_id FROM projects WHERE title=? ORDER BY id LIMIT 1", ("高校课程项目协作与评审平台",)).fetchone()
    if not project:
        return
    additions = [
        ("代码之神", "s9", "孙同学"),
        ("飞鹰队", "s10", "吴同学"),
        ("独角兽", "s11", "郑同学"),
        ("开拓者", "s12", "钱同学"),
    ]
    for team_name, user_id, user_name in additions:
        team = db.execute("SELECT id FROM teams WHERE project_id=? AND name=?", (project["id"], team_name)).fetchone()
        if not team:
            continue
        size = db.execute("SELECT COUNT(*) FROM team_members WHERE team_id=?", (team["id"],)).fetchone()[0]
        if size != 2:
            continue
        db.execute(
            "INSERT OR IGNORE INTO users(id,name,role,password_hash,active) VALUES(?,?, 'student',?,1)",
            (user_id, user_name, generate_password_hash(current_app.config["DEMO_PASSWORD"])),
        )
        db.execute("INSERT OR IGNORE INTO course_members(course_id,user_id) VALUES(?,?)", (project["course_id"], user_id))
        db.execute("INSERT OR IGNORE INTO team_members(team_id,user_id,is_leader) VALUES(?,?,0)", (team["id"], user_id))


def seed_demo_data(db: sqlite3.Connection):
    def demo_date(days):
        return (datetime.now() + timedelta(days=days)).strftime("%Y-%m-%d 23:59:00")

    demo_users = [
        ("a1", "教务管理员", "admin"),
        ("t1", "张老师", "teacher"),
        ("ta1", "王助教", "assistant"),
        ("s1", "丁沈昊", "student"),
        ("s2", "余容", "student"),
        ("s3", "蒋奇纯", "student"),
        ("s4", "李根", "student"),
        ("s5", "陈同学", "student"),
        ("s6", "刘同学", "student"),
        ("s7", "周同学", "student"),
        ("s8", "赵同学", "student"),
        ("s9", "孙同学", "student"),
        ("s10", "吴同学", "student"),
        ("s11", "郑同学", "student"),
        ("s12", "钱同学", "student"),
    ]
    db.executemany(
        "INSERT INTO users(id,name,role,password_hash,active) VALUES(?,?,?,?,1)",
        [(uid, name, role, generate_password_hash(current_app.config["DEMO_PASSWORD"])) for uid, name, role in demo_users],
    )
    db.execute("INSERT INTO courses(name, term, teacher_id) VALUES(?,?,?)", ("软件工程", "2026 秋", "t1"))
    course_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]
    db.executemany(
        "INSERT INTO course_members(course_id, user_id) VALUES(?,?)",
        [(course_id, uid) for uid, _, role in demo_users if role in ("assistant", "student")],
    )
    db.execute(
        """INSERT INTO projects(course_id,title,description,team_deadline,overall_deadline,
           peer_weight,process_weight,final_weight,status,review_open,grades_published,created_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            course_id,
            "高校课程项目协作与评审平台",
            "完成需求分析、迭代成果提交、同伴互评与综合评分闭环。",
            demo_date(7),
            demo_date(52),
            0.25,
            0.25,
            0.50,
            "published",
            1,
            0,
            now_iso(),
        ),
    )
    project_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]
    db.executemany(
        "INSERT INTO iterations(project_id,name,deadline,requirements) VALUES(?,?,?,?)",
        [
            (project_id, "迭代 1：需求分析", demo_date(17), "提交需求规格说明书与模型附件"),
            (project_id, "迭代 2：设计与实现", demo_date(42), "提交设计文档、代码包与演示视频"),
        ],
    )
    iteration_id = db.execute("SELECT id FROM iterations WHERE project_id=? ORDER BY id LIMIT 1", (project_id,)).fetchone()[0]
    team_specs = [
        ("代码之神", ["s1", "s2", "s9"], 85, 90, 92),
        ("飞鹰队", ["s3", "s4", "s10"], 78, 82, 85),
        ("独角兽", ["s5", "s6", "s11"], 90, 88, 87),
        ("开拓者", ["s7", "s8", "s12"], 82, 79, 80),
    ]
    team_ids = []
    for name, members, peer, process, final in team_specs:
        db.execute(
            "INSERT INTO teams(project_id,name,status,created_at) VALUES(?,?,?,?)",
            (project_id, name, "active", now_iso()),
        )
        team_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]
        team_ids.append(team_id)
        db.executemany(
            "INSERT INTO team_members(team_id,user_id,is_leader) VALUES(?,?,?)",
            [(team_id, uid, 1 if idx == 0 else 0) for idx, uid in enumerate(members)],
        )
        db.execute(
            "INSERT INTO submissions(team_id,iteration_id,file_name,file_path,submitted_at,status,version) VALUES(?,?,?,?,?,?,?)",
            (team_id, iteration_id, f"{name}-需求分析演示.pdf", None, now_iso(), "reviewing", 1),
        )
        db.execute(
            "INSERT INTO process_scores VALUES(?,?,?,?,?,?)",
            (project_id, team_id, "ta1", process, "演示过程分", now_iso()),
        )
        db.execute(
            "INSERT INTO final_scores VALUES(?,?,?,?,?,?)",
            (project_id, team_id, "t1", final, "演示终评分", now_iso()),
        )
        student_ids = [f"s{index}" for index in range(1, 13)]

    score_offsets = (-2, 0, 2)
    for student_id in student_ids:
        own_team_index = -1
        for i, (_, members, _, _, _) in enumerate(team_specs):
            if student_id in members:
                own_team_index = i
                break
        other_team_indices = [i for i in range(len(team_specs)) if i != own_team_index]
        for task_index, target_index in enumerate(other_team_indices):
            target_team_id = team_ids[target_index]
            target_team_name = team_specs[target_index][0]
            base_score = team_specs[target_index][2]
            score = base_score + score_offsets[(int(student_id[1:]) + task_index) % len(score_offsets)]
            score = max(0, min(100, score))
            db.execute(
                """INSERT INTO review_assignments(
                       project_id,reviewer_id,target_team_id,status,created_at,completed_at,assignment_key
                   ) VALUES(?,?,?,'completed',?,?,?)""",
                (project_id, student_id, target_team_id, now_iso(), now_iso(), uuid.uuid4().hex),
            )
            db.execute(
                "INSERT INTO peer_reviews(project_id,reviewer_id,target_team_id,score,comment,created_at) VALUES(?,?,?,?,?,?)",
                (project_id, student_id, target_team_id, score, f"评价 {target_team_name} 的成果，完成度不错，建议继续细化。", now_iso()),
            )
    for uid in student_ids:
        notify(uid, "互评已开启", "需求分析迭代已进入同伴互评阶段，请完成分配任务。", "review", "reviews")

    # 给教师和助教补充演示通知
    notify("t1", "系统提示", "欢迎使用课程项目协作平台，演示项目已初始化完毕。", "info", "overview")
    notify("t1", "成绩待发布", "各团队互评及评分已基本完成，请前往评分与成绩页面确认并发布。", "grade", "grades")
    notify("ta1", "过程分待录", "请及时查收各团队提交成果并录入过程分。", "grade", "grades")
    audit("t1", "publish", "project", str(project_id), "发布演示项目并设置默认权重 25%/25%/50%")
