"""Services used only by the Docker deployment."""
import json
import os
import subprocess
import time
import urllib.request

import redis
import urllib3
from flask import Response, g, request
from minio import Minio
from minio.error import S3Error
from werkzeug.utils import secure_filename
from urllib.parse import quote

NODE = os.getenv("NODE_NAME")
WEB = ("web1", "web2")
WORKERS = ("worker1", "worker2")
BUCKET = "submissions"


def storage_client(timeout):
    http = urllib3.PoolManager(timeout=urllib3.Timeout(connect=1, read=timeout), retries=False)
    return Minio("storage:9000", access_key="courseapp", secret_key=os.environ["S3_SECRET"],
                 secure=False, region="us-east-1", http_client=http)


store = storage_client(30)
storage_probe = storage_client(1)
cache = redis.Redis(host="cache", decode_responses=True, socket_timeout=.4, socket_connect_timeout=.4)


def init_storage():
    for attempt in range(30):
        try:
            if not store.bucket_exists(BUCKET):
                store.make_bucket(BUCKET)
            return
        except Exception:
            if attempt == 29:
                raise
            time.sleep(2)


def upload(path):
    try:
        store.fput_object(BUCKET, path.name, str(path))
        return path.name
    finally:
        path.unlink(missing_ok=True)


def download(key, name):
    try:
        stream = store.get_object(BUCKET, key)
    except S3Error as exc:
        if exc.code == "NoSuchKey":
            return {"ok": False, "message": "文件不存在"}, 404
        raise

    def chunks():
        try:
            yield from stream.stream(128 * 1024)
        finally:
            stream.close()
            stream.release_conn()

    result = Response(chunks(), mimetype="application/octet-stream")
    result.content_length = int(stream.headers["Content-Length"])
    result.headers.set("Content-Disposition", "attachment", filename=secure_filename(name) or "file",
                       **{"filename*": "UTF-8''" + quote(name, safe="")})
    return result


def backup(path):
    temp = path.with_suffix(".tmp")
    try:
        subprocess.run(["pg_dump", "-Fc", "-f", str(temp)], timeout=90, check=True)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def snapshot(publication_id, load):
    # Only immutable snapshots are cached. Authorization and active version are checked in SQL.
    key = f"grades:{publication_id}"
    try:
        data = cache.get(key)
        cache.hincrby("stats", "hits" if data else "misses", 1)
        if data:
            return json.loads(data)
    except redis.RedisError:
        return load()
    result = load()
    try:
        cache.setex(key, 600, json.dumps(result))
    except redis.RedisError:
        pass
    return result


def instrument(app):
    @app.before_request
    def start_timer():
        g.started = time.perf_counter()

    @app.after_request
    def record(response):
        response.headers["X-Platform-Node"] = NODE
        if request.path.startswith("/api/") and request.path not in ("/api/admin/cluster", "/api/health"):
            elapsed = round((time.perf_counter() - g.started) * 1000)
            try:
                pipe = cache.pipeline()
                pipe.hincrby("stats", NODE, 1)
                pipe.hincrby("stats", NODE + ":ms", elapsed)
                pipe.hincrby("stats", NODE + ":errors", int(response.status_code >= 500))
                pipe.execute()
            except redis.RedisError:
                pass
        return response


def probe(node):
    if node == NODE:
        return True
    try:
        with urllib.request.urlopen(f"http://{node}:8080/api/health", timeout=.8) as r:
            return json.load(r).get("ok") is True
    except (OSError, ValueError):
        return False


def monitor(db):
    try:
        stats = {k: int(v) for k, v in cache.hgetall("stats").items()}
    except redis.RedisError:
        stats = None
    def count(key):
        return stats.get(key, 0) if stats is not None else None

    nodes = []
    for name in WEB:
        n = count(name)
        nodes.append(dict(name=name, online=probe(name), requests=n, errors=count(name + ":errors"),
                          ms=round(count(name + ":ms") / n, 1) if n else None))
    workers = {r["node"]: r for r in db.execute(
        "SELECT node,seen>now()-interval '5 seconds' AS online,completed FROM worker_status").fetchall()}
    queue = {r["status"]: r["n"] for r in db.execute(
        "SELECT status,count(*) AS n FROM delivery_jobs GROUP BY status").fetchall()}
    try:
        storage = storage_probe.bucket_exists(BUCKET)
    except Exception:
        storage = False
    return dict(ok=True, mode="cluster", current=NODE, nodes=nodes, queue=queue,
                workers=[dict(name=k, online=bool(k in workers and workers[k]["online"]),
                              completed=workers[k]["completed"] if k in workers else 0) for k in WORKERS],
                services={"PostgreSQL": True, "Redis": stats is not None, "RustFS": storage},
                hits=count("hits"), misses=count("misses"))
