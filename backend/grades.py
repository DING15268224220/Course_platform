"""评分、成绩快照、成绩发布与撤回、导出和申诉。"""
from __future__ import annotations

import csv
import hashlib
import io

from flask import Blueprint, Response, current_app, jsonify, request
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from backend.audit import audit
from backend.core.access import APIError, abort_json, require_role
from backend.core.common import notify, now_iso
from backend.core.db import get_db, row, rows
from backend.projects import selected_project
from backend.teams import ensure_team_ready


bp = Blueprint("grades", __name__)


def active_publication(project_id: int):
    return row(
        "SELECT * FROM grade_publications WHERE project_id=? AND active=1 ORDER BY version DESC,id DESC LIMIT 1",
        (project_id,),
    )


def visible_grade_appeals(project_id: int, user):
    base = """SELECT ga.*,u.name AS user_name,r.name AS resolver_name FROM grade_appeals ga
              JOIN users u ON u.id=ga.user_id LEFT JOIN users r ON r.id=ga.resolved_by"""
    if user["role"] in ("teacher", "admin"):
        return rows(base + " WHERE ga.project_id=? ORDER BY ga.id DESC", (project_id,))
    if user["role"] == "student":
        return rows(base + " WHERE ga.project_id=? AND ga.user_id=? ORDER BY ga.id DESC", (project_id, user["id"]))
    return []


def live_gradebook(project_id: int):
    project = row("SELECT * FROM projects WHERE id=?", (project_id,))
    if not project:
        return []
    teams = rows("SELECT * FROM teams WHERE project_id=? ORDER BY id", (project_id,))
    result = []
    for team in teams:
        peer_rows = rows(
            "SELECT score FROM peer_reviews WHERE project_id=? AND target_team_id=? AND status='submitted' ORDER BY score ASC",
            (project_id, team["id"]),
        )
        scores = [r["score"] for r in peer_rows]
        count = len(scores)
        peer_warning = None
        if count >= 3:
            # 3 份及以上：去掉一个最高分、一个最低分后取算术平均（AC-04 极值剔除）
            valid_scores = scores[1:-1]
            peer_score = round(sum(valid_scores) / len(valid_scores), 1)
        elif count == 2:
            # 仅 2 份互评：样本不足无法剔除极值，直接取算术平均
            peer_score = round(sum(scores) / count, 1)
        else:
            # 有效互评不足 2 份：暂停互评分计算，标记数据异常，提示教师介入复核（BR-09）
            peer_score = None
            peer_warning = "有效互评不足2份，互评分暂缺，需教师介入复核"

        process = row("SELECT score FROM process_scores WHERE project_id=? AND team_id=?", (project_id, team["id"]))
        final = row("SELECT score FROM final_scores WHERE project_id=? AND team_id=?", (project_id, team["id"]))

        process_score = process["score"] if process else None
        final_score = final["score"] if final else None
        total = None
        if None not in (peer_score, process_score, final_score):
            total = round(
                peer_score * project["peer_weight"]
                + process_score * project["process_weight"]
                + final_score * project["final_weight"],
                2,
            )
        members = rows(
            """SELECT u.id AS user_id,u.name AS user_name FROM team_members tm
               JOIN users u ON u.id=tm.user_id WHERE tm.team_id=? ORDER BY u.id""",
            (team["id"],),
        )
        individuals = []
        for member in members:
            adjustment = row(
                """SELECT coefficient,manual_deduction,reason FROM individual_grade_adjustments
                   WHERE project_id=? AND user_id=?""",
                (project_id, member["user_id"]),
            ) or {"coefficient": 1.0, "manual_deduction": 0.0, "reason": "默认规则"}
            assignment_counts = row(
                """SELECT COUNT(*) AS assigned,
                          SUM(CASE WHEN status='completed' THEN 1 ELSE 0 END) AS completed
                   FROM review_assignments WHERE project_id=? AND reviewer_id=?""",
                (project_id, member["user_id"]),
            )
            assigned = int(assignment_counts["assigned"] or 0)
            completed = int(assignment_counts["completed"] or 0)
            missing_penalty = 10.0 if assigned > completed else 0.0
            manual_deduction = float(adjustment["manual_deduction"])
            coefficient = float(adjustment["coefficient"])
            individual_score = None if total is None else round(max(0, min(100, total * coefficient - manual_deduction - missing_penalty)), 2)
            individuals.append(
                {
                    **member,
                    "coefficient": coefficient,
                    "manual_deduction": manual_deduction,
                    "missing_review_penalty": missing_penalty,
                    "deduction": manual_deduction + missing_penalty,
                    "individual_score": individual_score,
                    "adjustment_reason": adjustment["reason"],
                }
            )
        result.append(
            {
                "team_id": team["id"],
                "team_name": team["name"],
                "peer_score": peer_score,
                "peer_count": count,
                "peer_warning": peer_warning,
                "process_score": process_score,
                "final_score": final_score,
                "total": total,
                "individuals": individuals,
            }
        )
    return result


def gradebook(project_id: int):
    publication = active_publication(project_id)
    if not publication:
        return live_gradebook(project_id)
    if current_app.config["CLUSTER"]:
        return current_app.extensions["cluster"].snapshot(publication["id"], lambda: read_snapshot(publication))
    return read_snapshot(publication)


def read_snapshot(publication):
    teams = rows(
        """SELECT team_id,team_name,peer_score,peer_count,process_score,final_score,total
           FROM team_grade_snapshots WHERE publication_id=? ORDER BY team_id""",
        (publication["id"],),
    )
    for team in teams:
        team["individuals"] = rows(
            """SELECT user_id,user_name,coefficient,manual_deduction,missing_review_penalty,
                      (manual_deduction+missing_review_penalty) AS deduction,final_score AS individual_score
               FROM individual_grade_snapshots WHERE publication_id=? AND team_id=? ORDER BY user_id""",
            (publication["id"], team["team_id"]),
        )
    return teams


def upsert_score(kind: str):
    roles = ("assistant",) if kind == "process" else ("teacher",)
    user, error = require_role(*roles)
    if error:
        return error
    data = request.get_json(silent=True) or {}
    project_id = int(data.get("project_id", 0))
    team_id = int(data.get("team_id", 0))
    try:
        score = float(data.get("score", -1))
    except (TypeError, ValueError):
        return abort_json("评分必须是数字")
    comment = str(data.get("comment", "")).strip() or "无"
    if score < 0 or score > 100:
        return abort_json("评分应为 0—100")
    project = selected_project(project_id, user)
    if project["grades_published"]:
        return abort_json("成绩已经发布，评分已锁定")
    if not row("SELECT 1 FROM teams WHERE id=? AND project_id=?", (team_id, project_id)):
        return abort_json("团队不属于当前项目", 400)
    table = "process_scores" if kind == "process" else "final_scores"
    actor_column = "assistant_id" if kind == "process" else "teacher_id"
    db = get_db()
    db.execute(
        f"""INSERT INTO {table}(project_id,team_id,{actor_column},score,comment,updated_at)
            VALUES(?,?,?,?,?,?) ON CONFLICT(project_id,team_id)
            DO UPDATE SET {actor_column}=excluded.{actor_column},score=excluded.score,
                          comment=excluded.comment,updated_at=excluded.updated_at""",
        (project_id, team_id, user["id"], score, comment, now_iso()),
    )
    audit(user["id"], "score", "team", team_id, f"记录{'过程' if kind == 'process' else '终评'}分：{score}", project_id)
    db.commit()
    return jsonify({"ok": True, "message": "评分已保存"})


@bp.post("/api/scores/process")
def process_score():
    return upsert_score("process")


@bp.post("/api/scores/final")
def final_score():
    return upsert_score("final")


@bp.post("/api/individual-adjustments")
def save_individual_adjustment():
    user, error = require_role("teacher")
    if error:
        return error
    data = request.get_json(silent=True) or {}
    project_id = int(data.get("project_id", 0))
    user_id = str(data.get("user_id", "")).strip()
    reason = str(data.get("reason", "")).strip()
    try:
        coefficient = float(data.get("coefficient", 1))
        manual_deduction = float(data.get("manual_deduction", 0))
    except (TypeError, ValueError):
        return abort_json("折算系数和扣分必须是数字")
    project = selected_project(project_id, user)
    if project["grades_published"]:
        return abort_json("成绩已发布，个人成绩核定已锁定", 403)
    if not 0 <= coefficient <= 1:
        return abort_json("个人折算系数必须在 0—1 之间")
    if not 0 <= manual_deduction <= 100:
        return abort_json("个人扣分必须在 0—100 之间")
    if not reason:
        return abort_json("调整个人成绩必须填写理由")
    member = row(
        """SELECT tm.team_id,u.name FROM team_members tm JOIN teams t ON t.id=tm.team_id
           JOIN users u ON u.id=tm.user_id WHERE t.project_id=? AND tm.user_id=?""",
        (project_id, user_id),
    )
    if not member:
        return abort_json("该学生不属于当前项目", 400)
    db = get_db()
    db.execute(
        """INSERT INTO individual_grade_adjustments(
               project_id,team_id,user_id,coefficient,manual_deduction,reason,updated_by,updated_at
           ) VALUES(?,?,?,?,?,?,?,?)
           ON CONFLICT(project_id,user_id) DO UPDATE SET
               team_id=excluded.team_id,coefficient=excluded.coefficient,
               manual_deduction=excluded.manual_deduction,reason=excluded.reason,
               updated_by=excluded.updated_by,updated_at=excluded.updated_at""",
        (project_id, member["team_id"], user_id, coefficient, manual_deduction, reason, user["id"], now_iso()),
    )
    audit(
        user["id"], "adjust_grade", "user", user_id,
        f"核定个人成绩：系数 {coefficient}，人工扣分 {manual_deduction}，理由：{reason}", project_id,
    )
    db.commit()
    return jsonify({"ok": True, "message": "个人成绩核定已保存"})


@bp.post("/api/projects/<int:project_id>/publish-grades")
def publish_grades(project_id: int):
    user, error = require_role("teacher")
    if error:
        return error
    project = selected_project(project_id, user)
    if project["grades_published"]:
        return jsonify({"ok": True, "message": "成绩已经发布，无需重复操作"})
    if row("SELECT 1 FROM review_alerts WHERE project_id=? AND status='open'", (project_id,)):
        return abort_json("仍有异常互评分预警未复核，暂不能发布成绩", 409)
    if row("SELECT 1 FROM grade_appeals WHERE project_id=? AND status='pending'", (project_id,)):
        return abort_json("仍有成绩申诉未处理，暂不能重新发布成绩", 409)
    for team in rows("SELECT id FROM teams WHERE project_id=?", (project_id,)):
        try:
            ensure_team_ready(team["id"])
        except APIError as exc:
            return abort_json(f"团队 {team['id']}：{exc.message}")
    grades = live_gradebook(project_id)
    if not grades or any(item["total"] is None or any(person["individual_score"] is None for person in item["individuals"]) for item in grades):
        return abort_json("仍有团队缺少互评、过程分或终评分，暂不能发布")
    db = get_db()
    version = row("SELECT COALESCE(MAX(version),0)+1 AS version FROM grade_publications WHERE project_id=?", (project_id,))["version"]
    db.execute("UPDATE grade_publications SET active=0 WHERE project_id=?", (project_id,))
    db.execute(
        "INSERT INTO grade_publications(project_id,published_by,published_at,version,active) VALUES(?,?,?,?,1)",
        (project_id, user["id"], now_iso(), version),
    )
    publication_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]
    for grade in grades:
        db.execute(
            """INSERT INTO team_grade_snapshots(
                   publication_id,project_id,team_id,team_name,peer_score,peer_count,process_score,final_score,total
               ) VALUES(?,?,?,?,?,?,?,?,?)""",
            (
                publication_id, project_id, grade["team_id"], grade["team_name"], grade["peer_score"],
                grade["peer_count"], grade["process_score"], grade["final_score"], grade["total"],
            ),
        )
        for person in grade["individuals"]:
            db.execute(
                """INSERT INTO individual_grade_snapshots(
                       publication_id,project_id,team_id,user_id,user_name,peer_score,coefficient,
                       manual_deduction,missing_review_penalty,final_score
                   ) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (
                    publication_id, project_id, grade["team_id"], person["user_id"], person["user_name"],
                    grade["peer_score"], person["coefficient"], person["manual_deduction"],
                    person["missing_review_penalty"], person["individual_score"],
                ),
            )
    db.execute("UPDATE projects SET grades_published=1,review_open=0 WHERE id=?", (project_id,))
    db.execute("UPDATE teams SET status='completed' WHERE project_id=?", (project_id,))
    db.execute(
        """UPDATE submissions SET status='archived' WHERE team_id IN
           (SELECT id FROM teams WHERE project_id=?) AND status<>'withdrawn'""",
        (project_id,),
    )
    if current_app.config["CLUSTER"]:
        db.execute("""INSERT INTO delivery_jobs(publication_id,user_id)
            SELECT publication_id,user_id FROM individual_grade_snapshots WHERE publication_id=?
            ON CONFLICT DO NOTHING""", (publication_id,))
    else:
        for team in rows("SELECT id FROM teams WHERE project_id=?", (project_id,)):
            for member in rows("SELECT user_id FROM team_members WHERE team_id=?", (team["id"],)):
                notify(member["user_id"], "成绩已发布", "项目综合成绩已发布，请进入成绩页面查看。", "grade", "grades")
    audit(user["id"], "publish", "grades", project_id, f"发布项目成绩 v{version} 并生成不可变快照", project_id)
    db.commit()
    return jsonify({"ok": True, "message": "成绩已发布", "version": version})


@bp.post("/api/projects/<int:project_id>/unpublish-grades")
def unpublish_grades(project_id: int):
    user, error = require_role("teacher", "admin")
    if error:
        return error
    project = selected_project(project_id, user)
    data = request.get_json(silent=True) or {}
    reason = str(data.get("reason", "")).strip()
    if not project["grades_published"]:
        return abort_json("当前成绩尚未发布")
    if not reason:
        return abort_json("撤回发布必须填写理由")
    publication = active_publication(project_id)
    if not publication:
        return abort_json("未找到当前发布版本", 409)
    db = get_db()
    db.execute(
        """UPDATE grade_publications SET active=0,withdrawn_at=?,withdrawn_by=?,withdrawal_reason=?
           WHERE id=?""",
        (now_iso(), user["id"], reason, publication["id"]),
    )
    db.execute("UPDATE projects SET grades_published=0 WHERE id=?", (project_id,))
    db.execute("UPDATE teams SET status='active' WHERE project_id=?", (project_id,))
    db.execute(
        """UPDATE submissions SET status='submitted' WHERE team_id IN
           (SELECT id FROM teams WHERE project_id=?) AND status='archived'""",
        (project_id,),
    )
    audit(user["id"], "unpublish", "grades", project_id, f"撤回成绩 v{publication['version']}：{reason}", project_id)
    db.commit()
    return jsonify({"ok": True, "message": "成绩发布已撤回，历史快照已保留"})


@bp.get("/api/projects/<int:project_id>/grades.csv")
def export_grades(project_id: int):
    user, error = require_role("teacher", "admin")
    if error:
        return error
    project = selected_project(project_id, user)
    if not project["grades_published"] or not active_publication(project_id):
        return abort_json("请先发布成绩，再导出归档表", 409)
    output = io.StringIO()
    output.write("\ufeff")
    writer = csv.writer(output)
    writer.writerow(["团队", "互评分", "过程分", "终评分", "总分"])
    for item in gradebook(project_id):
        writer.writerow([item["team_name"], item["peer_score"], item["process_score"], item["final_score"], item["total"]])
    audit(user["id"], "export", "grades", project_id, "导出 CSV 成绩表", project_id)
    get_db().commit()
    return Response(
        output.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename=project-{project_id}-grades.csv"},
    )


@bp.get("/api/projects/<int:project_id>/grades.xlsx")
def export_grades_xlsx(project_id: int):
    user, error = require_role("teacher", "admin")
    if error:
        return error
    project = selected_project(project_id, user)
    publication = active_publication(project_id)
    if not project["grades_published"] or not publication:
        return abort_json("请先发布成绩，再导出归档表", 409)
    grades = gradebook(project_id)
    workbook = Workbook()
    summary = workbook.active
    summary.title = "团队汇总"
    summary.append(["团队", "成员名单", "互评分", "过程分", "教师终评", "团队总分"])
    detail = workbook.create_sheet("个人明细")
    detail.append(["团队", "学号", "姓名", "互评分", "折算系数", "人工扣分", "缺评扣分", "个人最终分"])
    metadata = workbook.create_sheet("发布信息")
    metadata.append(["项目", project["title"]])
    metadata.append(["成绩版本", publication["version"]])
    metadata.append(["发布时间", publication["published_at"]])
    metadata.append(["发布人", user["name"]])
    metadata.append(["计算公式", "团队总分×个人折算系数-人工扣分-缺评扣分，结果限制在0-100"])
    for grade in grades:
        member_names = "、".join(person["user_name"] for person in grade["individuals"])
        summary.append([grade["team_name"], member_names, grade["peer_score"], grade["process_score"], grade["final_score"], grade["total"]])
        for person in grade["individuals"]:
            detail.append(
                [
                    grade["team_name"], person["user_id"], person["user_name"], grade["peer_score"],
                    person["coefficient"], person["manual_deduction"], person["missing_review_penalty"],
                    person["individual_score"],
                ]
            )
    for sheet in (summary, detail, metadata):
        sheet.freeze_panes = "A2"
        for cell in sheet[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="3457D5")
            cell.alignment = Alignment(horizontal="center")
        for column in sheet.columns:
            width = min(40, max(12, max(len(str(cell.value or "")) for cell in column) + 2))
            sheet.column_dimensions[column[0].column_letter].width = width
    output = io.BytesIO()
    workbook.save(output)
    content = output.getvalue()
    digest = hashlib.sha256(content).hexdigest()
    audit(user["id"], "export", "grades", project_id, f"导出 Excel 成绩归档 v{publication['version']}，SHA-256 {digest}", project_id)
    get_db().commit()
    filename = f"project-{project_id}-grades-v{publication['version']}.xlsx"
    return Response(
        content,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={filename}", "X-Content-SHA256": digest},
    )


@bp.get("/api/projects/<int:project_id>/grades.pdf")
def export_grades_pdf(project_id: int):
    user, error = require_role("teacher", "admin")
    if error:
        return error
    project = selected_project(project_id, user)
    publication = active_publication(project_id)
    if not project["grades_published"] or not publication:
        return abort_json("请先发布成绩，再导出 PDF 归档表", 409)
    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    output = io.BytesIO()
    document = SimpleDocTemplate(
        output, pagesize=landscape(A4), leftMargin=12 * mm, rightMargin=12 * mm,
        topMargin=12 * mm, bottomMargin=12 * mm,
    )
    styles = getSampleStyleSheet()
    title_style = styles["Title"]
    title_style.fontName = "STSong-Light"
    normal_style = styles["BodyText"]
    normal_style.fontName = "STSong-Light"
    story = [
        Paragraph(f"{project['title']} - 成绩归档表", title_style),
        Paragraph(f"成绩版本：V{publication['version']}　发布时间：{publication['published_at']}", normal_style),
        Spacer(1, 6 * mm),
    ]
    data = [["团队", "成员", "互评分", "过程分", "教师终评", "团队总分", "个人成绩明细"]]
    for grade in gradebook(project_id):
        members = "、".join(person["user_name"] for person in grade["individuals"])
        individuals = "；".join(f"{person['user_name']} {person['individual_score']}" for person in grade["individuals"])
        data.append([
            grade["team_name"], members, grade["peer_score"], grade["process_score"],
            grade["final_score"], grade["total"], individuals,
        ])
    table = Table(data, repeatRows=1, colWidths=[32 * mm, 50 * mm, 22 * mm, 22 * mm, 24 * mm, 24 * mm, 75 * mm])
    table.setStyle(
        TableStyle([
            ("FONTNAME", (0, 0), (-1, -1), "STSong-Light"),
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#3457D5")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#CBD5E1")),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("ALIGN", (2, 1), (5, -1), "CENTER"),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F8FAFC")]),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
            ("TOPPADDING", (0, 0), (-1, -1), 6),
        ])
    )
    story.append(table)
    document.build(story)
    content = output.getvalue()
    digest = hashlib.sha256(content).hexdigest()
    audit(user["id"], "export", "grades", project_id, f"导出 PDF 成绩归档 v{publication['version']}，SHA-256 {digest}", project_id)
    get_db().commit()
    return Response(
        content,
        mimetype="application/pdf",
        headers={"Content-Disposition": f"attachment; filename=project-{project_id}-grades-v{publication['version']}.pdf", "X-Content-SHA256": digest},
    )


@bp.post("/api/grade-appeals")
def create_grade_appeal():
    user, error = require_role("student")
    if error:
        return error
    data = request.get_json(silent=True) or {}
    project_id = int(data.get("project_id", 0))
    reason = str(data.get("reason", "")).strip()
    project = selected_project(project_id, user)
    if not project["grades_published"]:
        return abort_json("成绩发布后才能申请复核")
    if not reason:
        return abort_json("请填写具体复核理由")
    if row("SELECT 1 FROM grade_appeals WHERE project_id=? AND user_id=? AND status='pending'", (project_id, user["id"])):
        return abort_json("你已有一条待处理的成绩复核申请")
    db = get_db()
    db.execute(
        "INSERT INTO grade_appeals(project_id,user_id,reason,status,created_at) VALUES(?,?,?,'pending',?)",
        (project_id, user["id"], reason, now_iso()),
    )
    appeal_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]
    recipients = rows(
        """SELECT c.teacher_id AS user_id FROM courses c JOIN projects p ON p.course_id=c.id WHERE p.id=?
           UNION SELECT id AS user_id FROM users WHERE role='admin' AND active=1""",
        (project_id,),
    )
    for recipient in recipients:
        notify(recipient["user_id"], "新的成绩复核申请", f"{user['name']} 提交了成绩复核申请。", "warning", "grades")
    audit(user["id"], "appeal", "grade", appeal_id, f"申请成绩复核：{reason}", project_id)
    db.commit()
    return jsonify({"ok": True, "message": "成绩复核申请已提交"})


@bp.post("/api/grade-appeals/<int:appeal_id>/resolve")
def resolve_grade_appeal(appeal_id: int):
    user, error = require_role("teacher", "admin")
    if error:
        return error
    data = request.get_json(silent=True) or {}
    decision = str(data.get("decision", "")).strip()
    result = str(data.get("result", "")).strip()
    if decision not in ("approved", "rejected") or not result:
        return abort_json("请选择处理结果并填写复核结论")
    appeal = row("SELECT * FROM grade_appeals WHERE id=?", (appeal_id,))
    if not appeal or appeal["status"] != "pending":
        return abort_json("复核申请不存在或已处理", 404)
    selected_project(appeal["project_id"], user)
    get_db().execute(
        """UPDATE grade_appeals SET status=?,result=?,resolved_at=?,resolved_by=? WHERE id=?""",
        (decision, result, now_iso(), user["id"], appeal_id),
    )
    notify(appeal["user_id"], "成绩复核已处理", result, "grade", "grades")
    audit(user["id"], "resolve_appeal", "grade_appeal", appeal_id, f"{decision}：{result}", appeal["project_id"])
    get_db().commit()
    return jsonify({"ok": True, "message": "成绩复核已处理"})
