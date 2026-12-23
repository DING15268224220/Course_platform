"""Competing consumers. Dequeue, notification and acknowledgement share a transaction."""
import logging
import os
import time
from datetime import datetime
from cluster_db import Postgres

NODE = os.environ["NODE_NAME"]


def run_batch(db):
    jobs = db.execute("""SELECT id, publication_id, user_id FROM delivery_jobs
        WHERE status='pending' AND available_at<=now()
        ORDER BY id LIMIT 10 FOR UPDATE SKIP LOCKED""").fetchall()
    done = 0
    for job in jobs:
        db.execute("SAVEPOINT delivery")
        try:
            active = db.execute("SELECT active FROM grade_publications WHERE id=? FOR SHARE",
                                (job["publication_id"],)).fetchone()[0]
            if active:
                db.execute("""INSERT INTO notifications(user_id,title,content,created_at,kind,target_page)
                    VALUES(?,'成绩已发布','项目综合成绩已发布，请进入成绩页面查看。',?,'grade','grades')""",
                           (job["user_id"], datetime.now().isoformat(" ", "seconds")))
            db.execute("UPDATE delivery_jobs SET status=? WHERE id=?",
                       ("done" if active else "cancelled", job["id"]))
            done += int(active)
        except Exception:
            logging.exception("Delivery %s failed", job["id"])
            db.execute("ROLLBACK TO SAVEPOINT delivery")
            db.execute("""UPDATE delivery_jobs SET attempts=attempts+1,
                status=CASE WHEN attempts>=4 THEN 'failed' ELSE 'pending' END,
                available_at=now()+interval '5 seconds' WHERE id=?""", (job["id"],))
        db.execute("RELEASE SAVEPOINT delivery")
    db.execute("""INSERT INTO worker_status(node,seen,completed) VALUES(?,now(),?)
        ON CONFLICT(node) DO UPDATE SET seen=now(),completed=worker_status.completed+excluded.completed""",
               (NODE, done))
    db.commit()
    return len(jobs)


if __name__ == "__main__":
    while True:
        db = None
        try:
            db = Postgres()
            while True:
                if not run_batch(db):
                    time.sleep(1)
        except Exception:
            logging.exception("Worker reconnecting")
            time.sleep(2)
        finally:
            if db:
                db.close()
