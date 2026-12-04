"""DSH Event Inbox: loopback webhook/agent server and standalone publisher. Run with Python 3.9+."""
import argparse
import base64
from contextlib import contextmanager
import hashlib
import hmac
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
import sqlite3
import ssl
import sys
import time
from urllib.parse import unquote, urlsplit
from urllib.request import getproxies_environment, proxy_bypass_environment
from uuid import uuid4

LIMIT = 1024 * 1024
REPO = re.compile(r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+")
SHA = re.compile(r"[0-9a-f]{40}")
LINK_ENTRY = re.compile(r"<([^>]+)>\s*((?:;\s*[^,]+)*)")
LINK_REL = re.compile(r'(?:^|;)\s*rel\s*=\s*(?:"([^"]*)"|([^;\s,]+))', re.IGNORECASE)

DEFAULT_GITHUB_API_URL = "https://api.github.com"
GITHUB_API_VERSION = "2022-11-28"
USER_AGENT = "dsh-event-inbox/0.1"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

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


def _connect(path):
    db = sqlite3.connect(path, timeout=15, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA busy_timeout=15000")
    db.execute("PRAGMA synchronous=FULL")
    return db


@contextmanager
def read_db(path):
    db = _connect(path)
    try:
        yield db
    finally:
        db.close()


@contextmanager
def transaction(path):
    db = _connect(path)
    try:
        db.execute("BEGIN IMMEDIATE")
        yield db
        db.commit()
    except BaseException:
        if db.in_transaction:
            db.rollback()
        raise
    finally:
        db.close()


class Reject(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class GitHubError(OSError):
    def __init__(self, status, message, *, retry_after=None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


def parse_next_link(header):
    if not header:
        return None
    for match in LINK_ENTRY.finditer(header):
        url, params = match.group(1).strip(), match.group(2)
        for rel_match in LINK_REL.finditer(params):
            raw_rel = rel_match.group(1) if rel_match.group(1) is not None else rel_match.group(2)
            if "next" in raw_rel.lower().split():
                return url
    return None


def _safe_header_hint(value):
    if not value:
        return None
    cleaned = re.sub(r"[^A-Za-z0-9,: -]", "", value.strip())[:64]
    return cleaned or None


def _safe_error_text(exc, token):
    text = str(exc)
    if token:
        text = text.replace(token, "[REDACTED]")
    return text


def _https_proxy_for(hostname):
    if hostname in LOOPBACK_HOSTS:
        return None
    proxies = getproxies_environment()
    proxy_url = proxies.get("https")
    if not proxy_url or proxy_bypass_environment(hostname, proxies=proxies):
        return None
    parsed = urlsplit(proxy_url if "://" in proxy_url else f"http://{proxy_url}")
    if parsed.scheme.lower() != "http" or not parsed.hostname:
        raise ValueError("Unsupported HTTPS_PROXY scheme; expected http://host:port")
    proxy_port = parsed.port or 80
    tunnel_headers = None
    if parsed.username is not None:
        creds = f"{unquote(parsed.username)}:{unquote(parsed.password or '')}".encode("utf-8")
        tunnel_headers = {"Proxy-Authorization": "Basic " + base64.b64encode(creds).decode("ascii")}
    return parsed.hostname, proxy_port, tunnel_headers


class GitHub:
    def __init__(self, port=None, *, api_url=None, token=None, allow_write=False,
                 ca_file=None, timeout=10.0):
        if port is not None and api_url is not None:
            raise ValueError("Specify either port or api_url, not both")
        if port is not None:
            if type(port) is not int or not 1 <= port <= 65535:
                raise ValueError("Invalid GitHub port")
            raw_url = f"http://127.0.0.1:{port}"
        else:
            raw_url = api_url or DEFAULT_GITHUB_API_URL
        parsed = urlsplit(raw_url)
        scheme = parsed.scheme.lower()
        if (scheme not in ("http", "https") or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or parsed.query or parsed.fragment):
            raise ValueError("Invalid GitHub API URL")
        hostname = parsed.hostname.lower()
        resolved_port = parsed.port or (443 if scheme == "https" else 80)
        if not 1 <= resolved_port <= 65535:
            raise ValueError("Invalid GitHub API port")
        is_loopback = hostname in LOOPBACK_HOSTS
        if not is_loopback and scheme != "https":
            raise ValueError("Non-loopback GitHub API URL must use HTTPS")
        if not 0 < timeout <= 60:
            raise ValueError("Invalid GitHub timeout")
        if token is not None:
            if not isinstance(token, str) or not token or "\r" in token or "\n" in token:
                raise ValueError("Invalid GitHub token")
        if ca_file is not None and not os.path.isfile(ca_file):
            raise ValueError("GitHub CA file does not exist")

        self.scheme = scheme
        self.hostname = hostname
        self.port = resolved_port
        self.base_path = parsed.path.rstrip("/")
        self.is_loopback = is_loopback
        self.allow_write = bool(allow_write)
        self.timeout = float(timeout)
        self._token = token
        self._ssl_context = None
        if scheme == "https":
            ctx = ssl.create_default_context(cafile=ca_file)
            ctx.check_hostname = True
            ctx.verify_mode = ssl.CERT_REQUIRED
            self._ssl_context = ctx

    def __repr__(self):
        return (f"GitHub({self.scheme}://{self.hostname}:{self.port}{self.base_path}, "
                f"allow_write={self.allow_write}, token={'set' if self._token else 'unset'})")

    def _validate_same_origin_url(self, url):
        parsed = urlsplit(url)
        scheme = parsed.scheme.lower()
        hostname = (parsed.hostname or "").lower()
        port = parsed.port or (443 if scheme == "https" else 80 if scheme == "http" else None)
        if (scheme != self.scheme or hostname != self.hostname or port != self.port
                or parsed.username is not None or parsed.password is not None
                or not parsed.path.startswith("/")):
            raise GitHubError(0, "Cross-origin Link pagination refused")
        if self.base_path and not (parsed.path == self.base_path
                                   or parsed.path.startswith(self.base_path + "/")):
            raise GitHubError(0, "Out-of-scope Link pagination refused")
        return parsed.path + (f"?{parsed.query}" if parsed.query else "")

    def _request_raw(self, method, full_path, payload=None):
        if method != "GET" and not self.allow_write:
            raise PermissionError("Write operation is disabled for read-only GitHub client")
        if not full_path.startswith("/") or "\r" in full_path or "\n" in full_path:
            raise ValueError("Invalid GitHub request path")
        if self.scheme == "https":
            proxy = _https_proxy_for(self.hostname)
            if proxy is not None:
                proxy_host, proxy_port, tunnel_headers = proxy
                conn = http.client.HTTPSConnection(proxy_host, proxy_port, timeout=self.timeout,
                                                   context=self._ssl_context)
                conn.set_tunnel(self.hostname, self.port, headers=tunnel_headers)
            else:
                conn = http.client.HTTPSConnection(self.hostname, self.port, timeout=self.timeout,
                                                   context=self._ssl_context)
        else:
            conn = http.client.HTTPConnection(self.hostname, self.port, timeout=self.timeout)
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": GITHUB_API_VERSION,
            "User-Agent": USER_AGENT,
        }
        if self._token is not None:
            headers["Authorization"] = f"Bearer {self._token}"
        body = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload).encode("utf-8")
        try:
            conn.request(method, full_path, body, headers)
            response = conn.getresponse()
            expected = 201 if method == "POST" else 200
            if response.status != expected:
                retry_after = response.getheader("Retry-After")
                remaining = response.getheader("X-RateLimit-Remaining")
                reset = response.getheader("X-RateLimit-Reset")
                status = response.status
                if 300 <= status < 400:
                    raise GitHubError(status, f"GitHub redirect refused ({status})")
                if status == 401:
                    raise GitHubError(401, "GitHub authentication failed (401)")
                if status == 403:
                    hint = _safe_header_hint(retry_after or reset)
                    if remaining == "0" or retry_after:
                        suffix = f", retry_after={hint}" if hint else ""
                        raise GitHubError(403, f"GitHub rate limit exceeded (403{suffix})",
                                          retry_after=hint)
                    raise GitHubError(403, "GitHub permission denied (403)")
                if status == 404:
                    raise GitHubError(404, "GitHub resource not found (404)")
                if status == 429:
                    hint = _safe_header_hint(retry_after or reset)
                    suffix = f", retry_after={hint}" if hint else ""
                    raise GitHubError(429, f"GitHub rate limit exceeded (429{suffix})",
                                      retry_after=hint)
                if 500 <= status < 600:
                    raise GitHubError(status, f"GitHub server error ({status})")
                raise GitHubError(status, f"GitHub returned {status}")
            raw = response.read(4 * LIMIT + 1)
            if len(raw) > 4 * LIMIT:
                raise GitHubError(response.status, "GitHub response exceeds local limit")
            try:
                return json.loads(raw), response.headers
            except ValueError as exc:
                raise GitHubError(response.status, "Invalid GitHub response") from exc
        finally:
            conn.close()

    def request(self, method, path, payload=None):
        data, _ = self._request_raw(method, f"{self.base_path}{path}", payload)
        return data

    def pull(self, repo, pr):
        data = self.request("GET", f"/repos/{repo}/pulls/{pr}")
        head = data["head"]["sha"]
        if not SHA.fullmatch(head):
            raise GitHubError(200, "Invalid PR head")
        return head, data["state"] == "open"

    def comments(self, repo, pr):
        next_path = f"{self.base_path}/repos/{repo}/issues/{pr}/comments?per_page=100&page=1"
        seen = set()
        for page in range(1, 1001):
            if next_path in seen:
                raise GitHubError(0, "Comment pagination loop detected")
            seen.add(next_path)
            comments, headers = self._request_raw("GET", next_path)
            if not isinstance(comments, list):
                raise GitHubError(200, "Invalid comments page")
            yield from comments
            link = headers.get("Link")
            if link is not None:
                next_url = parse_next_link(link)
                if next_url is None:
                    return
                next_path = self._validate_same_origin_url(next_url)
            else:
                if len(comments) < 100:
                    return
                next_path = f"{self.base_path}/repos/{repo}/issues/{pr}/comments?per_page=100&page={page + 1}"
        raise GitHubError(0, "Comment pagination limit reached")


class Inbox:
    def __init__(self, path, github, policy, author, lease):
        self.path = path
        self.github = github
        self.policy = policy
        self.author = author
        self.lease = lease
        db = _connect(path)
        try:
            db.execute("PRAGMA journal_mode=WAL")
        finally:
            db.close()
        with transaction(path) as db:
            for statement in SCHEMA.strip().split(";"):
                if statement.strip():
                    db.execute(statement)

    def _parse_event(self, event, payload):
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
        if head is not None and not SHA.fullmatch(head):
            raise Reject(400, "Invalid head SHA")
        return repo, pr, head, observed

    def ingest(self, delivery, event, raw):
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", delivery):
            raise Reject(400, "Invalid delivery ID")
        with read_db(self.path) as db:
            old = db.execute("SELECT * FROM delivery WHERE id=?", (delivery,)).fetchone()
            if old:
                if old["raw"] != raw or old["event"] != event:
                    raise Reject(409, "Delivery ID collision")
                return {"duplicate": True, "work_id": old["work_id"]}
        item = self._parse_event(event, json.loads(raw))
        if item and item[2] is None:
            repo, pr, _, observed = item
            head, _ = self.github.pull(repo, pr)
            if not SHA.fullmatch(head):
                raise Reject(400, "Invalid head SHA")
            item = (repo, pr, head, observed)
        with transaction(self.path) as db:
            old = db.execute("SELECT * FROM delivery WHERE id=?", (delivery,)).fetchone()
            if old:
                if old["raw"] != raw or old["event"] != event:
                    raise Reject(409, "Delivery ID collision")
                return {"duplicate": True, "work_id": old["work_id"]}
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

    def pending(self):
        with read_db(self.path) as db:
            return bool(db.execute("""SELECT 1 FROM work WHERE state='ready'
                    OR (state='leased' AND lease_until<=?) LIMIT 1""", (time.time(),)).fetchone())

    def current(self, row):
        head, opened = self.github.pull(row["repo"], row["pr"])
        return opened and head == row["head"]

    def _park_if_claimable(self, work_id, generation):
        with transaction(self.path) as db:
            db.execute("""UPDATE work SET state='parked'
                WHERE id=? AND generation=? AND (state='ready' OR (state='leased' AND lease_until<=?))""",
                       (work_id, generation, time.time()))

    def claim(self):
        with read_db(self.path) as db:
            rows = db.execute("""SELECT * FROM work WHERE state='ready'
                OR (state='leased' AND lease_until<=?) ORDER BY rowid""", (time.time(),)).fetchall()
        for row in rows:
            if not self.current(row):
                self._park_if_claimable(row["id"], row["generation"])
                continue
            comments = list(self.github.comments(row["repo"], row["pr"]))
            # Recheck after fetching the timeline.
            if not self.current(row):
                self._park_if_claimable(row["id"], row["generation"])
                continue
            now = time.time()
            with transaction(self.path) as db:
                cur = db.execute("""UPDATE work SET state='leased', generation=generation+1,
                    lease_until=? WHERE id=? AND generation=?
                    AND (state='ready' OR (state='leased' AND lease_until<=?))""",
                                 (now + self.lease, row["id"], row["generation"], now))
                if cur.rowcount != 1:
                    continue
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
        with read_db(self.path) as db:
            row = db.execute("SELECT * FROM work WHERE id=?", (work_id,)).fetchone()
        if row and row["state"] == "done" and row["generation"] == generation and row["result"] == result:
            return "already_committed"
        if not row or row["state"] != "leased" or row["generation"] != generation:
            return "lease_rejected"
        if row["lease_until"] <= time.time():
            return "lease_rejected"
        is_current = self.current(row)
        with transaction(self.path) as db:
            row = db.execute("SELECT * FROM work WHERE id=?", (work_id,)).fetchone()
            if row and row["state"] == "done" and row["generation"] == generation and row["result"] == result:
                return "already_committed"
            if not row or row["state"] != "leased" or row["generation"] != generation:
                return "lease_rejected"
            if row["lease_until"] <= time.time():
                return "lease_rejected"
            if not is_current:
                db.execute("UPDATE work SET state='parked' WHERE id=? AND state='leased' AND generation=?",
                           (work_id, generation))
                return "head_changed"
            marker = f"<!-- dsh-inbox:{uuid4().hex} -->"
            body = f"DSH review for `{row['head']}`\n\n{result}\n\n{marker}"
            db.execute("UPDATE work SET state='done',result=? WHERE id=?", (result, work_id))
            db.execute("INSERT INTO outbox(work_id,marker,body,author) VALUES(?,?,?,?)",
                       (work_id, marker, body, self.author))
            return "committed"

    def publish(self):
        """At most one POST attempt per intent. Persist uncertainty before sending."""
        with read_db(self.path) as db:
            rows = db.execute("""SELECT o.*, w.repo,w.pr,w.head FROM outbox o
                JOIN work w ON w.id=o.work_id WHERE o.state IN ('ready','unknown')
                ORDER BY o.rowid""").fetchall()
        for row in rows:
            with read_db(self.path) as db:
                current_row = db.execute("SELECT state FROM outbox WHERE work_id=?",
                                         (row["work_id"],)).fetchone()
            if not current_row or current_row["state"] not in ("ready", "unknown"):
                continue
            state = current_row["state"]
            if state == "ready":
                try:
                    is_current = self.current(row)
                except (OSError, http.client.HTTPException) as exc:
                    print(f"{row['work_id']} remains ready: {_safe_error_text(exc, self.github._token)}",
                          file=sys.stderr)
                    continue
                with transaction(self.path) as db:
                    fresh = db.execute("SELECT state FROM outbox WHERE work_id=?",
                                       (row["work_id"],)).fetchone()
                    if not fresh or fresh["state"] != "ready":
                        continue
                    if not is_current:
                        db.execute("UPDATE outbox SET state='superseded' WHERE work_id=? AND state='ready'",
                                   (row["work_id"],))
                        continue
                    db.execute("UPDATE outbox SET state='unknown' WHERE work_id=? AND state='ready'",
                               (row["work_id"],))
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
                print(f"{row['work_id']} remains unknown: {_safe_error_text(exc, self.github._token)}",
                      file=sys.stderr)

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


def build_github_from_args(parser, args):
    if args.github_port is not None and args.github_api_url is not None:
        parser.error("Use either --github-port or --github-api-url, not both")
    allow_write = args.mode == "publish"
    token_env = "GITHUB_WRITE_TOKEN" if allow_write else "GITHUB_READ_TOKEN"
    raw_token = os.environ.get(token_env, "")
    token = raw_token if raw_token else None
    try:
        client = GitHub(
            args.github_port,
            api_url=args.github_api_url,
            token=token,
            allow_write=allow_write,
            ca_file=args.github_ca_file,
            timeout=args.github_timeout,
        )
    except ValueError as exc:
        parser.error(str(exc))
    if (client.scheme == "https" or not client.is_loopback) and token is None:
        parser.error(f"Configure {token_env} for HTTPS or remote GitHub API access")
    return client


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["serve", "publish"])
    parser.add_argument("--db", required=True)
    parser.add_argument("--github-port", type=int, default=None)
    parser.add_argument("--github-api-url", default=None)
    parser.add_argument("--github-ca-file", default=None)
    parser.add_argument("--github-timeout", type=float, default=10.0)
    parser.add_argument("--author", type=int, required=True)
    parser.add_argument("--policy", default="review-v1")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--lease", type=float, default=300)
    args = parser.parse_args()
    if not 0 < args.lease <= 3600 or args.author < 1 or not args.policy:
        parser.error("Invalid lease, author, or policy")
    os.umask(0o077)
    github = build_github_from_args(parser, args)
    inbox = Inbox(args.db, github, args.policy, args.author, args.lease)
    if args.mode == "publish":
        inbox.publish()
    else:
        secrets = [os.environ[k].encode() for k in ("WEBHOOK_SECRET", "AGENT_TOKEN", "WAKE_TOKEN")]
        if any(not value for value in secrets) or len(set(secrets)) != 3:
            parser.error("Configure three distinct, nonempty capabilities")
        serve(inbox, args.port, *secrets)


if __name__ == "__main__":
    main()
