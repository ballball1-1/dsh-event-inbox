"""Fault-injection acceptance. All traffic stays on loopback."""
from contextlib import contextmanager
import hashlib
import hmac
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import queue
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlsplit

HERE = Path(__file__).resolve().parent
A, B = "a" * 40, "b" * 40
ENV = dict(os.environ, WEBHOOK_SECRET="local-webhook", WAKE_TOKEN="local-wake",
           AGENT_TOKEN="local-agent")


def append(path, value):
    with path.open("a") as stream:
        stream.write(json.dumps(value) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def records(path):
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


class FakeGitHub:
    def __init__(self, root):
        self.file = root / "github-comments.jsonl"
        self.posts = root / "github-posts.jsonl"
        self.head = A
        self.mode = "normal"
        self.created = threading.Event()
        self.drop = threading.Event()

    @contextmanager
    def run(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def respond(self, status, value):
                data = json.dumps(value).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                url = urlsplit(self.path)
                if url.path == "/repos/org/repo/pulls/7":
                    self.respond(200, {"head": {"sha": fake.head}, "state": "open"})
                elif url.path == "/repos/org/repo/issues/7/comments":
                    page = int(parse_qs(url.query)["page"][0])
                    self.respond(200, records(fake.file)[(page - 1) * 100:page * 100])
                else:
                    self.respond(404, {})

            def do_POST(self):
                if self.path != "/repos/org/repo/issues/7/comments":
                    self.respond(404, {})
                    return
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["body"]
                append(fake.posts, body)
                comment = {"id": 1000 + len(records(fake.posts)), "user": {"id": 42}, "body": body}
                if fake.mode == "normal":
                    append(fake.file, comment)
                    self.respond(201, comment)
                    return
                if fake.mode == "hold_after_create":
                    append(fake.file, comment)
                    fake.created.set()
                    fake.drop.wait(8)
                self.close_connection = True

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                yield server.server_port
            finally:
                self.drop.set()
                server.shutdown()
                thread.join()


class Harness:
    def __init__(self, root, port, *, lease=1.5):
        self.root = root
        self.db = root / "inbox.sqlite"
        self.port = port
        self.lease = lease

    def start(self, mode):
        return subprocess.Popen(
            [sys.executable, str(HERE / "inbox.py"), mode, "--db", str(self.db),
             "--github-port", str(self.port), "--author", "42", "--lease", str(self.lease)],
            env=ENV, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    @contextmanager
    def serve(self, *, expose_port=False):
        with self.start("serve") as child:
            lines = queue.Queue()
            threading.Thread(target=lambda: lines.put(child.stdout.readline()),
                             daemon=True).start()
            try:
                port = int(lines.get(timeout=10))
                def call(path, payload=None, headers=None, expected=200):
                    return self.request(port, path, payload, headers, expected)

                yield (call, port) if expose_port else call
            finally:
                if child.poll() is None:
                    child.kill()
                child.communicate(timeout=10)

    def publish(self):
        with self.start("publish") as child:
            _, errors = child.communicate(timeout=10)
            assert child.returncode == 0, errors

    @staticmethod
    def request(port, path, payload, headers, expected):
        body = json.dumps({} if payload is None else payload).encode()
        with_connection = http.client.HTTPConnection("127.0.0.1", port, timeout=8)
        try:
            with_connection.request("POST", path, body, headers or {})
            response = with_connection.getresponse()
            result = json.loads(response.read())
            assert response.status == expected, (path, response.status, result)
            return result
        finally:
            with_connection.close()

    def rows(self, sql):
        with sqlite3.connect(self.db) as db:
            return db.execute(sql).fetchall()


def webhook(call, identity, head, *, event="pull_request", payload=None, good=True, expected=200):
    if payload is None:
        payload = {"action": "synchronize", "repository": {"full_name": "Org/Repo"}, "number": 7,
                   "pull_request": {"head": {"sha": head}}}
    signature = hmac.new(ENV["WEBHOOK_SECRET"].encode(), json.dumps(payload).encode(),
                         hashlib.sha256).hexdigest()
    return call("/webhook", payload, {"X-GitHub-Event": event, "X-GitHub-Delivery": identity,
                "X-Hub-Signature-256": "sha256=" + (signature if good else "0" * 64)}, expected)


AGENT = {"Authorization": "Bearer " + ENV["AGENT_TOKEN"]}
WAKE = {"Authorization": "Bearer " + ENV["WAKE_TOKEN"]}


def claim(call):
    return call("/agent/claim", headers=AGENT)["work"]


def complete(call, work, result):
    return call("/agent/complete", {"work_id": work["work_id"], "generation": work["generation"],
                                   "result": result}, AGENT)["status"]


def publisher_fault(created):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        fake = FakeGitHub(root)
        with fake.run() as port:
            host = Harness(root, port)
            with host.serve() as call:
                first = webhook(call, "first", A)
                work = claim(call)
                assert first["work_id"] == work["work_id"]
                assert complete(call, work, "Review") == "committed"
                assert host.rows("SELECT state FROM outbox") == [("ready",)]
                fake.mode = "hold_after_create" if created else "drop_without_create"
                if created:
                    with host.start("publish") as publisher:
                        try:
                            assert fake.created.wait(6)
                            assert host.rows("SELECT state FROM outbox") == [("unknown",)]
                            assert len(records(fake.file)) == 1
                        finally:
                            publisher.kill()
                            publisher.communicate(timeout=10)
                        assert publisher.returncode == -9
                    fake.drop.set()
                else:
                    host.publish()
            with host.serve() as call:
                assert webhook(call, "first", A)["duplicate"]
                assert claim(call) is None
                for _ in range(2):
                    host.publish()
                assert len(records(fake.posts)) == 1
                assert host.rows("SELECT state,comment_id FROM outbox") == (
                    [("sent", 1001)] if created else [("unknown", None)])
                assert host.rows("SELECT count(*) FROM delivery") == [(1,)]
    print("PASS POST created, publisher SIGKILL + inbox restart: one POST, ID 1001 recovered"
          if created else "PASS POST response lost, no match after restart: unknown, one POST")


def session_window():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        fake = FakeGitHub(root)
        with fake.run() as port:
            host = Harness(root, port)
            session = root / "session.jsonl"
            receipt = root / "schedule-receipts.jsonl"
            def wake(port, mode, expected=0):
                child = subprocess.run(
                    [os.environ.get("NODE_BINARY", "node"), str(HERE / "cordis/acceptance-schedule.mjs"),
                     str(port), str(session), str(receipt), mode],
                    env=ENV, capture_output=True, text=True, timeout=10)
                assert child.returncode == expected, child.stderr

            with host.serve(expose_port=True) as (call, inbox_port):
                webhook(call, "bad-signature", A, good=False, expected=401)
                assert host.rows("SELECT count(*) FROM delivery") == [(0,)]
                call("/agent/claim", headers=WAKE, expected=403)
                call("/wake/pending", headers=AGENT, expected=403)
                original = webhook(call, "same", A)
                assert webhook(call, "different", A)["work_id"] == original["work_id"]
                webhook(call, "same", B, expected=409)
                assert call("/wake/pending", headers=WAKE)["pending"]
                wake(inbox_port, "wrong-target")
                assert not session.exists()
                wake(inbox_port, "crash", expected=-9)
                assert len(records(session)) == 1 and not receipt.exists()
            with host.serve(expose_port=True) as (call, inbox_port):
                assert webhook(call, "same", A)["duplicate"]
                assert call("/wake/pending", headers=WAKE)["pending"]
                wake(inbox_port, "resume")
                first = claim(call)
                assert claim(call) is None
                assert complete(call, first, "Review") == "committed"
                assert complete(call, first, "Review") == "already_committed"
                assert not call("/wake/pending", headers=WAKE)["pending"]
                assert host.rows("SELECT count(*) FROM work WHERE result IS NOT NULL") == [(1,)]
                assert host.rows("SELECT count(*) FROM outbox") == [(1,)]
                assert host.rows("SELECT count(*) FROM delivery") == [(2,)]
                assert len(records(session)) == 2 and len(records(receipt)) == 1
    print("PASS signature/capability checks, delivery replay, separate business dedup, "
          "Session flush before receipt (2 wakes, 1 receipt, 1 result/intent)")


def order_and_lease():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        fake = FakeGitHub(root)
        with fake.run() as port:
            host = Harness(root, port)
            with host.serve() as call:
                webhook(call, "old", A)
                old = claim(call)
                fake.head = B
                append(fake.file, {"id": 1, "user": {"id": 3}, "body": "Earlier decision"})
                payload = {"action": "created", "repository": {"full_name": "org/repo"},
                           "issue": {"number": 7, "pull_request": {}},
                           "comment": {"id": 1, "user": {"id": 3}}}
                new = webhook(call, "timeline-comment", None, event="issue_comment", payload=payload)
                assert webhook(call, "new", B)["work_id"] == new["work_id"]
                assert webhook(call, "old-late", A)["work_id"] == old["work_id"]
                assert complete(call, old, "Old result") == "head_changed"
                generation1 = claim(call)
                assert generation1["head"] == B
                assert generation1["comments"][0]["body"] == "Earlier decision"
                time.sleep(1.6)
                generation2 = claim(call)
                assert generation2["generation"] == generation1["generation"] + 1
                assert complete(call, generation1, "Late result") == "lease_rejected"
                assert complete(call, generation2, "Current result") == "committed"
                assert host.rows("SELECT head,result FROM work ORDER BY rowid") == [
                    (A, None), (B, "Current result")]
                host.publish()
                assert len(records(fake.posts)) == 1 and B in records(fake.posts)[0]
                assert host.rows("SELECT state FROM outbox") == [("sent",)]
    print("PASS timeline comment input, old/new SHA disorder, expired generation rejected, "
          "only current SHA published")


if __name__ == "__main__":
    publisher_fault(True)
    publisher_fault(False)
    session_window()
    order_and_lease()
