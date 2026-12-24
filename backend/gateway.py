from __future__ import annotations

import os
from pathlib import Path

import requests
from flask import Flask, Response, jsonify, request, send_from_directory, stream_with_context

BASE_DIR = Path(__file__).resolve().parent          # backend/
PROJECT_ROOT = BASE_DIR.parent                      # 项目根目录
FRONTEND_DIR = PROJECT_ROOT / "frontend"

CORE_SERVICE_URL = os.environ.get("CORE_SERVICE_URL", "http://127.0.0.1:5000").rstrip("/")
AUDIT_SERVICE_URL = os.environ.get("AUDIT_SERVICE_URL", "http://127.0.0.1:5001").rstrip("/")

app = Flask(__name__, static_folder=None)

HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "content-length",
    "host",
}


def target_service_for(path: str) -> str:
    """按路径决定转发到审计通知服务还是核心业务服务。"""
    if (
        path.startswith("/api/notifications/")
        or path.startswith("/api/audit/")
        or path == "/api/admin/audit-logs"
        or path.startswith("/api/admin/audit-logs?")
    ):
        return AUDIT_SERVICE_URL
    return CORE_SERVICE_URL


def build_forward_headers():
    headers = {}
    for key, value in request.headers.items():
        if key.lower() in HOP_BY_HOP_HEADERS:
            continue
        headers[key] = value
    headers["X-Forwarded-Host"] = request.host
    headers["X-Forwarded-Proto"] = request.scheme
    return headers


def proxy_request():
    path = request.path
    target_base = target_service_for(path)
    target_url = f"{target_base}{path}"

    # 查询参数原样转发
    query_string = request.query_string.decode("utf-8", errors="ignore")
    if query_string:
        target_url = f"{target_url}?{query_string}"

    headers = build_forward_headers()
    raw_body = request.get_data(cache=False) if request.method not in ("GET", "HEAD") else None

    try:
        upstream = requests.request(
            method=request.method,
            url=target_url,
            headers=headers,
            data=raw_body,
            cookies=request.cookies,
            stream=True,
            timeout=30,
        )
    except requests.RequestException:
        return jsonify({"ok": False, "message": "后端服务暂时不可用"}), 503

    response_headers = []
    for key, value in upstream.headers.items():
        if key.lower() in HOP_BY_HOP_HEADERS:
            continue
        # 多 Set-Cookie 需要保留多行
        if key.lower() == "set-cookie":
            continue
        response_headers.append((key, value))

    flask_response = Response(
        stream_with_context(upstream.iter_content(chunk_size=8192)),
        status=upstream.status_code,
        headers=response_headers,
        content_type=upstream.headers.get("Content-Type"),
    )
    # 保留所有 Set-Cookie
    for cookie in upstream.raw.headers.getlist("Set-Cookie") if hasattr(upstream.raw.headers, "getlist") else []:
        flask_response.headers.add("Set-Cookie", cookie)

    return flask_response


@app.route("/api/health", methods=["GET"])
def gateway_health():
    core_ok = False
    audit_ok = False
    core_detail = None
    audit_detail = None
    try:
        r = requests.get(f"{CORE_SERVICE_URL}/api/health", timeout=2)
        core_ok = r.ok
        core_detail = r.json() if r.ok else {"status": r.status_code}
    except Exception as exc:
        core_detail = {"error": str(exc)}
    try:
        r = requests.get(f"{AUDIT_SERVICE_URL}/health", timeout=2)
        audit_ok = r.ok
        audit_detail = r.json() if r.ok else {"status": r.status_code}
    except Exception as exc:
        audit_detail = {"error": str(exc)}

    return jsonify(
        {
            "ok": core_ok and audit_ok,
            "service": "gateway",
            "core_service": {"ok": core_ok, "detail": core_detail},
            "audit_service": {"ok": audit_ok, "detail": audit_detail},
        }
    )


@app.route("/api/<path:subpath>", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
def api_proxy(subpath: str):
    return proxy_request()


@app.route("/", methods=["GET"])
def index():
    if not (FRONTEND_DIR / "index.html").exists():
        return "frontend/index.html 不存在", 500
    return send_from_directory(FRONTEND_DIR, "index.html")


@app.route("/static/<path:filename>", methods=["GET"])
def static_files(filename: str):
    return send_from_directory(FRONTEND_DIR, filename)


@app.route("/<path:filename>", methods=["GET"])
def fallback_files(filename: str):
    candidate = FRONTEND_DIR / filename
    if candidate.is_file():
        return send_from_directory(FRONTEND_DIR, filename)
    return send_from_directory(FRONTEND_DIR, "index.html")


if __name__ == "__main__":
    port = int(os.environ.get("GATEWAY_PORT", "8000"))
    app.run(host="127.0.0.1", port=port, debug=False, threaded=True)