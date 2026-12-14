"""Local owner control plane. SQLite transactions arbitrate every approval decision."""
import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone

MODES = {"allow", "ask", "deny"}
KEYS = {"read", "write"}
TTL = 600


class Problem(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def stamp(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec="milliseconds")


def normalized_policy(cid, data):
    read = data.get("read")
    write = data.get("write")
    # Only the current {read,write,connectionId} shape may keep an explicit write allow.
    # Legacy rows that once carried write:"allow" fall back to ask so history cannot auto-approve.
    if set(data) != KEYS | {"connectionId"}:
        write = None
    return {"connectionId": cid, "read": read if read in MODES else "deny",
            "write": write if write in MODES else "ask"}


class Store:
    def __init__(self, path):
        self.path = path
        with self.tx() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS connections(id TEXT PRIMARY KEY,label TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS catalogs(instance TEXT PRIMARY KEY,data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS current_links(instance TEXT,cid TEXT,PRIMARY KEY(instance,cid));
                CREATE TABLE IF NOT EXISTS policies(cid TEXT,project TEXT,revision INTEGER,data TEXT,
                    PRIMARY KEY(cid,project));
                CREATE TABLE IF NOT EXISTS approvals(
                    id TEXT PRIMARY KEY, instance TEXT, cid TEXT, project TEXT, action TEXT,
                    targets TEXT, impact TEXT, diff TEXT, args TEXT, snapshot TEXT, revision INTEGER,
                    created REAL, expires REAL, status TEXT, result TEXT);
                CREATE INDEX IF NOT EXISTS approvals_state ON approvals(instance,status);
                CREATE TABLE IF NOT EXISTS activity(
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, aid TEXT, cid TEXT, project TEXT,
                    action TEXT, status TEXT, created REAL, summary TEXT, log TEXT);
                CREATE TABLE IF NOT EXISTS active_tool_calls(
                    instance TEXT NOT NULL, id TEXT NOT NULL, project TEXT NOT NULL,
                    action TEXT NOT NULL, started REAL NOT NULL, summary TEXT,
                    PRIMARY KEY(instance,id));
                CREATE TABLE IF NOT EXISTS last_tool_calls(
                    instance TEXT PRIMARY KEY, id TEXT NOT NULL, project TEXT NOT NULL,
                    action TEXT NOT NULL, status TEXT NOT NULL, finished REAL NOT NULL, summary TEXT);
            """)
        with self.tx() as db:
            for table in ("active_tool_calls", "last_tool_calls"):
                if not any(row["name"] == "summary" for row in db.execute(f"PRAGMA table_info({table})")):
                    db.execute(f"ALTER TABLE {table} ADD COLUMN summary TEXT")

    @contextmanager
    def tx(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            with db:
                db.execute("BEGIN IMMEDIATE")
                yield db
        finally:
            db.close()

    def register_catalog(self, instance, config):
        with self.tx() as db:
            db.execute("DELETE FROM active_tool_calls")
            db.execute("DELETE FROM current_links WHERE instance<>?", (instance,))
            # Pending legacy requests may have shown only a truncated diff or no diff at all.
            for row in db.execute("SELECT * FROM approvals WHERE status IN ('pending','approved','running')").fetchall():
                self.finish(db, row, "stale", "服务已重启，请重新发起审批。")
                db.execute("UPDATE approvals SET diff=NULL WHERE id=?", (row["id"],))
            previous = db.execute("SELECT data FROM catalogs WHERE instance=?", (instance,)).fetchone()
            old = json.loads(previous[0])["projects"] if previous else config["projects"]
            for row in db.execute("SELECT * FROM policies").fetchall():
                cid, project = row["cid"], row["project"]
                before, after = old.get(project), config["projects"].get(project)
                if not before or not after or before["root"] != after["root"]:
                    db.execute("DELETE FROM policies WHERE cid=? AND project=?", (cid, project))
                    continue
                data = json.loads(row["data"])
                policy = normalized_policy(cid, data)
                if policy != data:
                    db.execute("UPDATE policies SET revision=revision+1,data=? WHERE cid=? AND project=?",
                               (json.dumps(policy), cid, project))
            db.execute("INSERT OR REPLACE INTO catalogs VALUES (?,?)", (instance, json.dumps(config)))

    def catalog(self, instance):
        with self.tx() as db:
            row = db.execute("SELECT data FROM catalogs WHERE instance=?", (instance,)).fetchone()
        if not row:
            raise Problem("unavailable", "无法读取正在运行的服务的项目清单。")
        return json.loads(row[0])

    def sync_links(self, instance, links):
        with self.tx() as db:
            db.execute("DELETE FROM current_links WHERE instance=?", (instance,))
            db.executemany("INSERT OR REPLACE INTO connections VALUES (?,?)", links.items())
            db.executemany("INSERT INTO current_links VALUES (?,?)", ((instance, cid) for cid in links))

    @staticmethod
    def policy(db, cid, project):
        row = db.execute(
            "SELECT revision,data FROM policies WHERE cid=? AND project=?", (cid, project)
        ).fetchone()
        return (row[0], normalized_policy(cid, json.loads(row[1]))) if row else (0, normalized_policy(cid, {}))

    def save(self, project, policy, revision, instance):
        if (not isinstance(project, str) or not isinstance(policy, dict)
                or set(policy) != KEYS | {"connectionId"} or type(revision) is not int
                or not isinstance(policy["connectionId"], str) or policy["read"] not in MODES
                or policy["write"] not in MODES):
            raise Problem("invalid_policy", "Invalid permission names, modes or revision.")
        cid = policy["connectionId"]
        with self.tx() as db:
            row = db.execute("SELECT data FROM catalogs WHERE instance=?", (instance,)).fetchone()
            if row is None or project not in json.loads(row[0])["projects"]:
                raise Problem("invalid_policy", "Unknown project.")
            if not db.execute("SELECT 1 FROM current_links WHERE cid=? AND instance=?", (cid, instance)).fetchone():
                raise Problem("unknown_connection", "Unknown connection.")
            if self.policy(db, cid, project)[0] != revision:
                raise Problem("revision_conflict", "权限已被修改，请刷新后再保存。")
            db.execute("INSERT OR REPLACE INTO policies VALUES (?,?,?,?)",
                       (cid, project, revision + 1, json.dumps(policy)))
            self.event(db, None, cid, project, "policy.save", "succeeded", f"已保存项目权限，版本 {revision + 1}。")
            self.stale_approvals(db, cid, project)
        return {"projectId": project, "policy": policy, "revision": revision + 1}

    def stale_approvals(self, db, cid, project):
        for row in db.execute(
            """SELECT * FROM approvals
            WHERE cid=? AND project=? AND status IN ('pending','approved')""",
            (cid, project),
        ).fetchall():
            self.finish(db, row, "stale", "项目权限已更新，请重新发起请求。")

    @staticmethod
    def event(db, aid, cid, project, action, status, summary, log=None):
        db.execute(
            "INSERT INTO activity(aid,cid,project,action,status,created,summary,log) VALUES (?,?,?,?,?,?,?,?)",
            (aid, cid, project, action, status, time.time(), summary, log),
        )

    def finish(self, db, row, status, summary, result=None, log=None):
        db.execute(
            "UPDATE approvals SET status=?,result=?,args=NULL,snapshot=NULL WHERE id=?",
            (status, result, row["id"]),
        )
        self.event(db, row["id"], row["cid"], row["project"], row["action"], status, summary, log)

    def expire(self, db):
        for row in db.execute(
            "SELECT * FROM approvals WHERE expires<=? AND status IN ('pending','approved')",
            (time.time(),),
        ).fetchall():
            self.finish(db, row, "expired", "审批已过期。")

    def enqueue(
        self, db, instance, cid, project, action, targets, impact, diff, args, signature, revision,
    ):
        self.expire(db)
        if (
            db.execute(
                "SELECT count(*) FROM approvals WHERE status IN ('pending','approved','running')"
            ).fetchone()[0]
            >= 64
        ):
            raise Problem("queue_full", "审批队列已满。")
        aid, now = uuid.uuid4().hex, time.time()
        db.execute(
            "INSERT INTO approvals VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL)",
            (
                aid,
                instance,
                cid,
                project,
                action,
                json.dumps(targets),
                impact,
                diff,
                json.dumps(args),
                json.dumps(signature),
                revision,
                now,
                now + TTL,
                "pending",
            ),
        )
        self.event(db, aid, cid, project, action, "pending", impact)
        return aid

    @staticmethod
    def item(row):
        item = {
            "id": row["id"],
            "connectionId": row["cid"],
            "source": row["label"],
            "action": row["action"],
            "projectId": row["project"],
            "targets": json.loads(row["targets"]),
            "diff": row["diff"],
            "impact": row["impact"],
            "detail": row["impact"],
            "createdAt": stamp(row["created"]),
            "expiresAt": stamp(row["expires"]),
            "status": "running" if row["status"] == "approved" else row["status"],
        }
        return item

    def decide(self, aid, decision, *, instance, caller=None):
        state = {"allow_once": "approved", "deny_once": "denied", "cancel": "cancelled"}.get(decision)
        if not state or (caller is not None and decision != "cancel"):
            raise Problem("invalid_decision", "Unknown decision.")
        with self.tx() as db:
            self.expire(db)
            query = "SELECT a.*,c.label FROM approvals a JOIN connections c ON c.id=a.cid WHERE a.id=?"
            row = db.execute(query, (aid,)).fetchone()
            if not row or row["instance"] != instance or (caller is not None and row["cid"] != caller):
                raise Problem("not_found", "Unknown approval.")
            if row["status"] != "pending":
                raise Problem("already_decided", "审批已处理或过期。")
            if state == "approved":
                db.execute("UPDATE approvals SET status=? WHERE id=?", (state, aid))
                self.event(
                    db, aid, row["cid"], row["project"], row["action"], "approved",
                    "已批准（仅本次）。",
                )
            else:
                self.finish(db, row, state, "请求已拒绝。" if state == "denied" else "请求已取消。")
            return self.item(db.execute(query, (aid,)).fetchone())

    @staticmethod
    def start_tool_call(db, instance, project, action, summary=None):
        call_id = uuid.uuid4().hex
        db.execute("INSERT INTO active_tool_calls(instance,id,project,action,started,summary) VALUES (?,?,?,?,?,?)",
                   (instance, call_id, project, action, time.time(), summary))
        return call_id

    def finish_tool_call(self, instance, call_id, status):
        with self.tx() as db:
            row = db.execute("SELECT * FROM active_tool_calls WHERE instance=? AND id=?", (instance, call_id)).fetchone()
            if row is not None:
                db.execute("DELETE FROM active_tool_calls WHERE instance=? AND id=?", (instance, call_id))
                db.execute("INSERT OR REPLACE INTO last_tool_calls(instance,id,project,action,status,finished,summary)"
                           " VALUES (?,?,?,?,?,?,?)",
                           (instance, call_id, row["project"], row["action"], status, time.time(), row["summary"]))

    def dashboard(self, instance):
        with self.tx() as db:
            self.expire(db)
            last = db.execute("SELECT * FROM last_tool_calls WHERE instance=?", (instance,)).fetchone()
            return {
                "activeCalls": [
                    {
                        "id": row["id"], "action": row["action"], "projectId": row["project"],
                        "startedAt": stamp(row["started"]),
                        **({"summary": row["summary"]} if row["summary"] else {}),
                    }
                    for row in db.execute(
                        "SELECT * FROM active_tool_calls WHERE instance=? ORDER BY started DESC,id", (instance,),
                    )
                ],
                "lastToolCall": {
                    "id": last["id"], "action": last["action"], "projectId": last["project"],
                    "status": last["status"], "createdAt": stamp(last["finished"]),
                    **({"summary": last["summary"]} if last["summary"] else {}),
                } if last is not None else None,
                "connections": [
                    dict(r)
                    for r in db.execute(
                        "SELECT * FROM connections WHERE id IN (SELECT cid FROM current_links) ORDER BY label,id"
                    )
                ],
                "policies": [
                    {
                        "projectId": r["project"],
                        "policy": normalized_policy(r["cid"], json.loads(r["data"])),
                        "revision": r["revision"],
                    }
                    for r in db.execute(
                        "SELECT * FROM policies WHERE cid IN (SELECT cid FROM current_links)"
                    )
                ],
                "pendingCount": db.execute(
                    "SELECT count(*) FROM approvals WHERE status='pending'"
                ).fetchone()[0],
            }

    def approvals(self, cursor=None):
        bound = self.cursor_bound(cursor)
        items, size, last = [], 0, None
        with self.tx() as db:
            self.expire(db)
            rows = db.execute(
                """WITH recent AS (
                SELECT rowid AS seq,id,cid,project,action,targets,diff,impact,created,expires,status FROM approvals
                ORDER BY (status IN ('pending','approved','running')) DESC,created DESC LIMIT 80)
                SELECT r.*,c.label FROM recent r JOIN connections c ON c.id=r.cid
                WHERE r.seq<? ORDER BY r.seq DESC""",
                (bound,),
            )
            for row in rows:
                item = self.item(row)
                size += len(json.dumps(item))
                if size > 800_000 and items:
                    return {"items": items, "nextCursor": last}
                items.append(item)
                last = str(row["seq"])
        return {"items": items, "nextCursor": None}

    @staticmethod
    def cursor_bound(cursor):
        if cursor is not None and (
            not isinstance(cursor, str)
            or not cursor.isascii()
            or not cursor.isdigit()
            or len(cursor) > 18
        ):
            raise Problem("invalid_cursor", "Invalid cursor.")
        return int(cursor) if cursor else 2**63 - 1

    def activity(self, cursor):
        bound = self.cursor_bound(cursor)
        with self.tx() as db:
            rows = db.execute(
                """SELECT a.*,c.label FROM activity a JOIN connections c ON c.id=a.cid
                WHERE seq<? ORDER BY seq DESC LIMIT 31""",
                (bound,),
            ).fetchall()
        return {
            "items": [
                {
                    "id": str(r["seq"]),
                    "approvalId": r["aid"],
                    "connectionId": r["cid"],
                    "source": r["label"],
                    "projectId": r["project"],
                    "action": r["action"],
                    "status": r["status"],
                    "createdAt": stamp(r["created"]),
                    "summary": r["summary"],
                    "log": r["log"],
                }
                for r in rows[:30]
            ],
            "nextCursor": str(rows[29]["seq"]) if len(rows) > 30 else None,
        }
