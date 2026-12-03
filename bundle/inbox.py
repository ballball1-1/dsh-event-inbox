"""Local-only DSH Event Inbox. Run with Python 3.9+."""
import argparse
from contextlib import contextmanager
import hashlib
import hmac
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
import sqlite3
import sys
import time
from uuid import uuid4

LIMIT = 1024 * 1024
REPO = re.compile(r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+")
SHA = re.compile(r"[0-9a-f]{40}")

SCHEMA = """
CREATE TABLE IF NOT EXISTS work (
  id TEXT PRIMARY KEY, repo TEXT NOT NULL, pr INTEGER NOT NULL,
  head TEXT NOT NULL, policy TEXT NOT NULL, input TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'ready', generation INTEGER NOT NULL DEFAULT 0,
  lease_until REAL NOT NULL DEFAULT 0, result TEXT,
  UNIQUE (repo, pr, head, policy)
);
CREATE TABLE IF NOT EXISTS delivery (
  id TEXT PRIMARY KEY, raw BLOB NOT NULL, event TEXT NOT NULL, work_id TEXT REFERENCES work(id)
);
CREATE TABLE IF NOT EXISTS outbox (
  work_id TEXT PRIMARY KEY REFERENCES work(id), marker TEXT NOT NULL UNIQUE,
  body TEXT NOT NULL, author INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'ready',
  comment_id INTEGER
);
"""


@contextmanager
def transaction(path):
    db = sqlite3.connect(path, timeout=15, isolation_level=None)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA synchronous=FULL")
        db.execute("BEGIN IMMEDIATE")
        yield db
        db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()


class Reject(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class GitHub:
    def __init__(self, port):
        self.port = port

    def request(self, method, path, payload=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(method, path, json.dumps(payload) if payload is not None else None,
                         {"Content-Type": "application/json"})
            response = conn.getresponse()
            if response.status != (201 if method == "POST" else 200):
                raise OSError(f"GitHub returned {response.status}")
            raw = response.read(4 * LIMIT + 1)
            if len(raw) > 4 * LIMIT:
                raise OSError("GitHub response exceeds local limit")
            try:
                return json.loads(raw)
            except ValueError as exc:
                raise OSError("Invalid GitHub response") from exc
        finally:
            conn.close()

    def pull(self, repo, pr):
        data = self.request("GET", f"/repos/{repo}/pulls/{pr}")
        head = data["head"]["sha"]
        if not SHA.fullmatch(head):
            raise OSError("Invalid PR head")
        return head, data["state"] == "open"

    def comments(self, repo, pr):
        path = f"/repos/{repo}/issues/{pr}/comments"
        for page in range(1, 1001):
            comments = self.request("GET", f"{path}?per_page=100&page={page}")
            if not isinstance(comments, list):
                raise OSError("Invalid comments page")
            yield from comments
            if len(comments) < 100:
                return
        raise OSError("Comment pagination limit reached")


class Inbox:
    def __init__(self, path, github, policy, author, lease):
        self.path = path
        self.github = github
        self.policy = policy
        self.author = author
        self.lease = lease
        with transaction(path) as db:
            for statement in SCHEMA.strip().split(";"):
                if statement.strip():
                    db.execute(statement)

    def ingest(self, delivery, event, raw):
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", delivery):
            raise Reject(400, "Invalid delivery ID")
        with transaction(self.path) as db:
            old = db.execute("SELECT * FROM delivery WHERE id=?", (delivery,)).fetchone()
            if old:
                if old["raw"] != raw or old["event"] != event:
                    raise Reject(409, "Delivery ID collision")
                return {"duplicate": True, "work_id": old["work_id"]}
            item = self.event_input(event, json.loads(raw))
            work_id = None
            if item:
                repo, pr, head, observed = item
                db.execute("""INSERT INTO work(id,repo,pr,head,policy,input)
                    VALUES(?,?,?,?,?,?) ON CONFLICT(repo,pr,head,policy) DO UPDATE SET
                    state=CASE WHEN work.state='parked' THEN 'ready' ELSE work.state END""",
                           (uuid4().hex, repo, pr, head, self.policy, json.dumps(observed)))
                work_id = db.execute("""SELECT id FROM work WHERE repo=? AND pr=?
                                      AND head=? AND policy=?""",
                                     (repo, pr, head, self.policy)).fetchone()["id"]
            db.execute("INSERT INTO delivery VALUES(?,?,?,?)", (delivery, raw, event, work_id))
            return {"duplicate": False, "work_id": work_id}

    def event_input(self, event, payload):
        action = payload.get("action")
        if event == "pull_request" and action in ("opened", "reopened", "synchronize"):
            pr = payload["number"]
            head = payload["pull_request"]["head"]["sha"]
            observed = {"event": event, "action": action}
        elif event == "issue_comment" and action == "created":
            issue = payload["issue"]
            comment = payload["comment"]
            if "pull_request" not in issue or comment["user"]["id"] == self.author:
                return None
            pr = issue["number"]
            head = None
            observed = {"event": event, "comment_id": comment["id"]}
        else:
            return None
        repo = payload["repository"]["full_name"].lower()
        if not REPO.fullmatch(repo) or repo.split("/")[1] in (".", "..") or type(pr) is not int or pr < 1:
            raise Reject(400, "Invalid PR identity")
        if head is None:
            head, _ = self.github.pull(repo, pr)
        if not SHA.fullmatch(head):
            raise Reject(400, "Invalid head SHA")
        return repo, pr, head, observed

    def pending(self):
        with transaction(self.path) as db:
            return bool(db.execute("""SELECT 1 FROM work WHERE state='ready'
                    OR (state='leased' AND lease_until<=?) LIMIT 1""", (time.time(),)).fetchone())

    def current(self, row):
        head, opened = self.github.pull(row["repo"], row["pr"])
        return opened and head == row["head"]

    def claim(self):
        with transaction(self.path) as db:
            rows = db.execute("""SELECT * FROM work WHERE state='ready'
                OR (state='leased' AND lease_until<=?) ORDER BY rowid""", (time.time(),))
            for row in rows:
                if not self.current(row):
                    db.execute("UPDATE work SET state='parked' WHERE id=?", (row["id"],))
                    continue
                comments = list(self.github.comments(row["repo"], row["pr"]))
                # Recheck after fetching the timeline.
                if not self.current(row):
                    db.execute("UPDATE work SET state='parked' WHERE id=?", (row["id"],))
                    continue
                db.execute("""UPDATE work SET state='leased', generation=generation+1,
                    lease_until=? WHERE id=?""", (time.time() + self.lease, row["id"]))
                return {"work_id": row["id"], "generation": row["generation"] + 1,
                        "repo": row["repo"], "pr": row["pr"], "head": row["head"],
                        "policy": row["policy"], "trigger": json.loads(row["input"]),
                        "comments": [{"id": c["id"], "author": c["user"]["id"], "body": c["body"]}
                                     for c in comments if c["user"]["id"] != self.author]}
            return None

    def complete(self, work_id, generation, result):
        if not isinstance(result, str) or not result.strip() or len(result) > 60000:
            raise Reject(400, "Expected nonempty review of at most 60000 characters")
        if type(generation) is not int or not isinstance(work_id, str):
            raise Reject(400, "Invalid lease identity")
        with transaction(self.path) as db:
            row = db.execute("SELECT * FROM work WHERE id=?", (work_id,)).fetchone()
            if row and row["state"] == "done" and row["generation"] == generation and row["result"] == result:
                return "already_committed"
            if not row or row["state"] != "leased" or row["generation"] != generation:
                return "lease_rejected"
            if row["lease_until"] <= time.time():
                return "lease_rejected"
            if not self.current(row):
                db.execute("UPDATE work SET state='parked' WHERE id=?", (work_id,))
                return "head_changed"
            if row["lease_until"] <= time.time():
                return "lease_rejected"
            marker = f"<!-- dsh-inbox:{uuid4().hex} -->"
            body = f"DSH review for `{row['head']}`\n\n{result}\n\n{marker}"
            db.execute("UPDATE work SET state='done',result=? WHERE id=?", (result, work_id))
            db.execute("INSERT INTO outbox(work_id,marker,body,author) VALUES(?,?,?,?)",
                       (work_id, marker, body, self.author))
            return "committed"

    def publish(self):
        """At most one POST attempt per intent. Persist uncertainty before sending."""
        with transaction(self.path) as db:
            rows = db.execute("""SELECT o.*, w.repo,w.pr,w.head FROM outbox o
                JOIN work w ON w.id=o.work_id WHERE o.state IN ('ready','unknown')
                ORDER BY o.rowid""").fetchall()
        for row in rows:
            with transaction(self.path) as db:
                state = db.execute("SELECT state FROM outbox WHERE work_id=?",
                                   (row["work_id"],)).fetchone()["state"]
                if state not in ("ready", "unknown"):
                    continue
                if state == "ready":
                    if not self.current(row):
                        db.execute("UPDATE outbox SET state='superseded' WHERE work_id=?",
                                   (row["work_id"],))
                        continue
                    db.execute("UPDATE outbox SET state='unknown' WHERE work_id=?", (row["work_id"],))
            try:
                if state == "ready":
                    path = f"/repos/{row['repo']}/issues/{row['pr']}/comments"
                    comment = self.github.request("POST", path, {"body": row["body"]})
                    matches = [comment] if self.matches(row, comment) else []
                else:
                    matches = [c for c in self.github.comments(row["repo"], row["pr"])
                               if self.matches(row, c)]
                if len(matches) == 1:
                    with transaction(self.path) as db:
                        db.execute("""UPDATE outbox SET state='sent', comment_id=?
                            WHERE work_id=? AND state='unknown'""",
                                   (matches[0]["id"], row["work_id"]))
            except (OSError, http.client.HTTPException) as exc:
                print(f"{row['work_id']} remains unknown: {exc}", file=sys.stderr)

    @staticmethod
    def matches(row, comment):
        return (type(comment.get("id")) is int and comment["id"] > 0
                and comment.get("user", {}).get("id") == row["author"]
                and comment.get("body", "").splitlines()[-1:] == [row["marker"]]
                and comment["body"] == row["body"])


def serve(inbox, port, secret, agent_token, wake_token):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            try:
                status, value = 200, self.dispatch()
            except Reject as exc:
                status, value = exc.status, {"error": str(exc)}
            except (ValueError, TypeError, KeyError, AttributeError):
                status, value = 400, {"error": "Invalid input"}
            except (OSError, sqlite3.Error, http.client.HTTPException):
                status, value = 503, {"error": "Storage or upstream unavailable"}
            data = json.dumps(value).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def dispatch(self):
            self.connection.settimeout(5)
            if self.path not in ("/webhook", "/wake/pending", "/agent/claim", "/agent/complete"):
                raise Reject(404, "Unknown endpoint")
            if self.path != "/webhook":
                token = wake_token if self.path == "/wake/pending" else agent_token
                if not hmac.compare_digest(self.headers.get("Authorization", "").encode(),
                                           b"Bearer " + token):
                    raise Reject(403, "Invalid capability")
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 <= size <= LIMIT or self.headers.get("Transfer-Encoding"):
                raise Reject(413, "Invalid body size or encoding")
            raw = self.rfile.read(size)
            if len(raw) != size:
                raise Reject(400, "Incomplete body")
            if self.path == "/webhook":
                expected = "sha256=" + hmac.new(secret, raw, hashlib.sha256).hexdigest()
                signature = self.headers.get("X-Hub-Signature-256", "")
                if not hmac.compare_digest(expected.encode(), signature.encode()):
                    raise Reject(401, "Invalid signature")
                return inbox.ingest(self.headers.get("X-GitHub-Delivery", ""),
                                    self.headers.get("X-GitHub-Event", ""), raw)
            if self.path == "/wake/pending":
                return {"pending": inbox.pending()}
            if self.path == "/agent/claim":
                return {"work": inbox.claim()}
            args = json.loads(raw)
            return {"status": inbox.complete(args["work_id"], args["generation"], args["result"])}

    with ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
        print(server.server_port, flush=True)
        server.serve_forever()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["serve", "publish"])
    parser.add_argument("--db", required=True)
    parser.add_argument("--github-port", type=int, required=True)
    parser.add_argument("--author", type=int, required=True)
    parser.add_argument("--policy", default="review-v1")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--lease", type=float, default=300)
    args = parser.parse_args()
    if not 0 < args.lease <= 3600 or args.author < 1 or not args.policy:
        parser.error("Invalid lease, author, or policy")
    os.umask(0o077)
    inbox = Inbox(args.db, GitHub(args.github_port), args.policy, args.author, args.lease)
    if args.mode == "publish":
        inbox.publish()
    else:
        secrets = [os.environ[k].encode() for k in ("WEBHOOK_SECRET", "AGENT_TOKEN", "WAKE_TOKEN")]
        if any(not value for value in secrets) or len(set(secrets)) != 3:
            parser.error("Configure three distinct, nonempty capabilities")
        serve(inbox, args.port, *secrets)


if __name__ == "__main__":
    main()
