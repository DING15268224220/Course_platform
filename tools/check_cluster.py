"""Read-only cluster checks after login. Uses only the Python standard library."""
import argparse
import http.cookiejar
import json
from urllib.error import HTTPError
from urllib.request import build_opener, HTTPCookieProcessor, ProxyHandler, Request

parser = argparse.ArgumentParser(description="检查本机 Docker 演示集群")
parser.add_argument("--port", type=int, default=8080)
parser.add_argument("--online", type=int, choices=[1, 2], default=2)
opts = parser.parse_args()
base = f"http://127.0.0.1:{opts.port}/api/"


def login(user):
    client = build_opener(ProxyHandler({}), HTTPCookieProcessor(http.cookiejar.CookieJar()))
    req = Request(base + "login", json.dumps({"user_id": user, "password": "123456"}).encode(),
                  {"Content-Type": "application/json"})
    with client.open(req, timeout=10) as response:
        assert json.load(response)["ok"]
    return client


if __name__ == "__main__":
    admin = login("a1")
    counts = {}
    for _ in range(20):
        with admin.open(base + "session", timeout=10) as response:
            node = response.headers.get("X-Platform-Node")
            assert node and json.load(response)["authenticated"], "登录状态异常"
            counts[node] = counts.get(node, 0) + 1
    print("请求分布", counts)
    with admin.open(base + "admin/cluster", timeout=10) as response:
        status = json.load(response)
    assert status["mode"] == "cluster", "请使用 Docker 网关地址"
    online = {n["name"] for n in status["nodes"] if n["online"]}
    assert set(counts) == online and len(online) == opts.online, status
    assert all(status["services"].values()), status["services"]
    assert all(w["online"] for w in status["workers"]), status["workers"]
    print("基础服务", status["services"], "队列", status["queue"])
    for user in ("t1", "ta1", "s1"):
        client = login(user)
        try:
            client.open(base + "admin/cluster", timeout=10)
        except HTTPError as error:
            assert error.code == 403, error
        else:
            raise AssertionError(f"{user} 不应有监控权限")
    print("检查通过，登录状态、负载分配、服务连接、Worker 心跳和监控权限正常。")
