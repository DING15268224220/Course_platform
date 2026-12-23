"""Regression checks for route ownership and app-wide authentication."""
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import app


def test_blueprint_routes():
    examples = {
        "auth": "/api/login",
        "assistant": "/api/assistant/ask",
        "projects": "/api/projects",
        "teams": "/api/teams",
        "submissions": "/api/submissions/1",
        "reviews": "/api/reviews",
        "grades": "/api/projects/1/publish-grades",
        "audit": "/api/admin/backup",
    }
    adapter = app.url_map.bind("localhost")
    for module, url in examples.items():
        endpoint, _ = adapter.match(url, method="POST")
        assert endpoint.startswith(module + "."), url
        assert app.view_functions[endpoint].__module__ == "backend." + module


def test_unauthenticated_requests_across_blueprints():
    public = {"/api/login", "/api/health", "/api/demo-users", "/api/session"}
    client = app.test_client()
    for rule in app.url_map.iter_rules():
        if not rule.rule.startswith("/api/") or rule.rule in public:
            continue
        url = re.sub(r"<[^>]+>", "1", rule.rule)
        for method in rule.methods - {"HEAD", "OPTIONS"}:
            response = client.open(url, method=method)
            assert response.status_code == 401, (method, url)
