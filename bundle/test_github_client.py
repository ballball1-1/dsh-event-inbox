"""Local automated tests for HTTPS GitHub client, auth boundary, pagination, locking, and DSH semver."""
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
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlsplit

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
sys.path.insert(0, str(HERE))
import inbox as inbox_mod  # noqa: E402

SHA_A = "a" * 40
SHA_B = "b" * 40
READ_TOKEN = "ghp_test_read_only_secret_token_98765"
WRITE_TOKEN = "ghp_test_write_only_secret_token_54321"
BASE_ENV = {
    "PATH": os.environ.get("PATH", ""),
    "WEBHOOK_SECRET": "local-webhook-secret-https",
    "WAKE_TOKEN": "local-wake-token-https",
    "AGENT_TOKEN": "local-agent-token-https",
}


def generate_loopback_cert(directory):
    cert = directory / "server.crt"
    key = directory / "server.key"
    cfg = directory / "openssl.cnf"
    cfg.write_text(
        "[req]\n"
        "distinguished_name=dn\n"
        "x509_extensions=v3_req\n"
        "prompt=no\n"
        "[dn]\n"
        "CN=127.0.0.1\n"
        "[v3_req]\n"
        "basicConstraints=CA:TRUE\n"
        "keyUsage=digitalSignature,keyEncipherment,keyCertSign\n"
        "extendedKeyUsage=serverAuth\n"
        "subjectAltName=IP:127.0.0.1,DNS:localhost\n",
        encoding="utf-8",
    )
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", str(key), "-out", str(cert),
            "-days", "1", "-config", str(cfg),
        ],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    return cert, key


class MockHTTPSGitHub:
    def __init__(self, cert, key, *, prefix=""):
        self.cert = cert
        self.key = key
        self.prefix = prefix.rstrip("/")
        self.head = SHA_A
        self.requests = []
        self.posts = []
        self.comments_pages = [[]]
        self.use_link_headers = False
        self.cross_origin_link = None
        self.pull_status = 200
        self.pull_headers = {}
        self.post_status = 201
        self.post_headers = {}
        self.comments_delay = 0.0
        self.comments_started = threading.Event()
        self.port = None

    @contextmanager
    def run(self):
        mock = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def send_json(self, status, value, extra_headers=None):
                data = json.dumps(value).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                for k, v in (extra_headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

            def record(self, method):
                mock.requests.append({
                    "method": method,
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                })

            def do_GET(self):
                self.record("GET")
                url = urlsplit(self.path)
                pull_path = f"{mock.prefix}/repos/org/repo/pulls/7"
                comments_path = f"{mock.prefix}/repos/org/repo/issues/7/comments"
                if url.path == pull_path:
                    if mock.pull_status != 200:
                        self.send_json(mock.pull_status, {"message": "injected"}, mock.pull_headers)
                        return
                    self.send_json(200, {"head": {"sha": mock.head}, "state": "open"})
                    return
                if url.path == comments_path:
                    mock.comments_started.set()
                    if mock.comments_delay:
                        time.sleep(mock.comments_delay)
                    qs = parse_qs(url.query)
                    if "cursor" in qs:
                        idx = int(qs["cursor"][0].lstrip("p")) - 1
                    else:
                        idx = int(qs.get("page", ["1"])[0]) - 1
                    page_items = mock.comments_pages[idx] if 0 <= idx < len(mock.comments_pages) else []
                    headers = {}
                    if mock.cross_origin_link:
                        headers["Link"] = f'<{mock.cross_origin_link}>; rel="next"'
                    elif mock.use_link_headers:
                        links = []
                        if idx + 1 < len(mock.comments_pages):
                            nxt = f"https://127.0.0.1:{mock.port}{comments_path}?cursor=p{idx + 2}"
                            links.append(f'<{nxt}>; rel="next"')
                        if idx > 0:
                            prv = f"https://127.0.0.1:{mock.port}{comments_path}?cursor=p{idx}"
                            links.append(f'<{prv}>; rel="prev"')
                        headers["Link"] = ", ".join(links)
                    self.send_json(200, page_items, headers)
                    return
                self.send_json(404, {"message": "not found"})

            def do_POST(self):
                self.record("POST")
                length = int(self.headers.get("Content-Length", "0"))
                body_obj = json.loads(self.rfile.read(length)) if length else {}
                comments_path = f"{mock.prefix}/repos/org/repo/issues/7/comments"
                if self.path != comments_path:
                    self.send_json(404, {"message": "not found"})
                    return
                mock.posts.append(body_obj.get("body"))
                if mock.post_status != 201:
                    self.send_json(mock.post_status, {"message": "injected"}, mock.post_headers)
                    return
                comment = {
                    "id": 2000 + len(mock.posts),
                    "user": {"id": 42},
                    "body": body_obj["body"],
                }
                mock.comments_pages[-1].append(comment)
                self.send_json(201, comment)

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(certfile=str(self.cert), keyfile=str(self.key))
            server.socket = ctx.wrap_socket(server.socket, server_side=True)
            self.port = server.server_port
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                yield f"https://127.0.0.1:{self.port}{self.prefix}"
            finally:
                server.shutdown()
                thread.join()


@contextmanager
def trap_server(cert, key):
    hits = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            hits.append(("GET", self.path, dict(self.headers)))
            self.send_response(200)
            self.end_headers()

        def do_POST(self):
            hits.append(("POST", self.path, dict(self.headers)))
            self.send_response(200)
            self.end_headers()

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certfile=str(cert), keyfile=str(key))
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"https://127.0.0.1:{server.server_port}", hits
        finally:
            server.shutdown()
            thread.join()


@contextmanager
def start_serve(db, api_url, ca_file, env):
    proc = subprocess.Popen(
        [
            sys.executable, str(HERE / "inbox.py"), "serve",
            "--db", str(db), "--github-api-url", api_url,
            "--github-ca-file", str(ca_file), "--author", "42", "--lease", "30",
        ],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    lines = queue.Queue()
    threading.Thread(target=lambda: lines.put(proc.stdout.readline()), daemon=True).start()
    try:
        port = int(lines.get(timeout=10))
        yield port, proc
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.communicate(timeout=10)


def post_local(port, path, payload, headers=None, expected=200):
    body = json.dumps(payload).encode("utf-8")
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request("POST", path, body, headers or {})
        resp = conn.getresponse()
        data = json.loads(resp.read())
        assert resp.status == expected, (path, resp.status, data)
        return data
    finally:
        conn.close()


def send_webhook(port, delivery, head, expected=200):
    payload = {
        "action": "synchronize",
        "repository": {"full_name": "Org/Repo"},
        "number": 7,
        "pull_request": {"head": {"sha": head}},
    }
    raw = json.dumps(payload).encode("utf-8")
    sig = "sha256=" + hmac.new(BASE_ENV["WEBHOOK_SECRET"].encode(), raw, hashlib.sha256).hexdigest()
    return post_local(
        port, "/webhook", payload,
        {"X-GitHub-Event": "pull_request", "X-GitHub-Delivery": delivery, "X-Hub-Signature-256": sig},
        expected=expected,
    )


def run_publish(db, api_url, ca_file, env):
    return subprocess.run(
        [
            sys.executable, str(HERE / "inbox.py"), "publish",
            "--db", str(db), "--github-api-url", api_url,
            "--github-ca-file", str(ca_file), "--author", "42",
        ],
        env=env, capture_output=True, text=True, timeout=15,
    )


def test_url_and_tls_validation(cert, key):
    # Non-loopback HTTP must be rejected.
    for bad_url in (
        "http://api.github.com",
        "http://github.example.com/api/v3",
        "https://user:pass@api.github.com",
        "ftp://api.github.com",
        "https://api.github.com?foo=bar",
    ):
        try:
            inbox_mod.GitHub(api_url=bad_url, token="tok")
            raise AssertionError(f"Expected ValueError for {bad_url}")
        except ValueError:
            pass

    # Self-signed HTTPS must fail when CA file is not provided (strict TLS verification).
    mock = MockHTTPSGitHub(cert, key)
    with mock.run() as api_url:
        client = inbox_mod.GitHub(api_url=api_url, token=READ_TOKEN, allow_write=False)
        try:
            client.pull("org/repo", 7)
            raise AssertionError("Expected SSL verification failure without custom CA")
        except ssl.SSLCertVerificationError:
            pass

        # Read-only client must refuse POST even with valid CA.
        ro = inbox_mod.GitHub(api_url=api_url, token=READ_TOKEN, allow_write=False, ca_file=str(cert))
        assert ro.pull("org/repo", 7) == (SHA_A, True)
        assert READ_TOKEN not in repr(ro)
        try:
            ro.request("POST", "/repos/org/repo/issues/7/comments", {"body": "nope"})
            raise AssertionError("Expected PermissionError on read-only client")
        except PermissionError:
            pass

    # Verify HTTPS_PROXY / NO_PROXY resolution and loopback bypass.
    saved = {k: os.environ.get(k) for k in ("HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy")}
    try:
        for k in saved:
            os.environ.pop(k, None)
        os.environ["HTTPS_PROXY"] = "http://127.0.0.1:8888"
        os.environ["NO_PROXY"] = "internal.example"
        assert inbox_mod._https_proxy_for("127.0.0.1") is None
        assert inbox_mod._https_proxy_for("localhost") is None
        assert inbox_mod._https_proxy_for("internal.example") is None
        assert inbox_mod._https_proxy_for("api.github.com") == ("127.0.0.1", 8888, None)
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    print("PASS URL validation, strict TLS cert verification, proxy resolution, and read-only write refusal")


def test_token_separation_headers_and_e2e(root, cert, key):
    db = root / "https-e2e.sqlite"
    mock = MockHTTPSGitHub(cert, key, prefix="/api/v3")
    mock.comments_pages = [[{"id": 11, "user": {"id": 9}, "body": "Prior comment"}]]
    with mock.run() as api_url:
        # Missing GITHUB_READ_TOKEN in serve must fail even if GITHUB_WRITE_TOKEN is set.
        bad_serve = subprocess.run(
            [sys.executable, str(HERE / "inbox.py"), "serve", "--db", str(db),
             "--github-api-url", api_url, "--github-ca-file", str(cert), "--author", "42"],
            env=dict(BASE_ENV, GITHUB_WRITE_TOKEN=WRITE_TOKEN),
            capture_output=True, text=True, timeout=10,
        )
        assert bad_serve.returncode == 2 and "GITHUB_READ_TOKEN" in bad_serve.stderr

        # Missing GITHUB_WRITE_TOKEN in publish must fail even if GITHUB_READ_TOKEN is set.
        bad_pub = run_publish(db, api_url, cert, dict(BASE_ENV, GITHUB_READ_TOKEN=READ_TOKEN))
        assert bad_pub.returncode == 2 and "GITHUB_WRITE_TOKEN" in bad_pub.stderr

        # End-to-end serve (uses ONLY READ_TOKEN) + publish (uses ONLY WRITE_TOKEN).
        both_env = dict(BASE_ENV, GITHUB_READ_TOKEN=READ_TOKEN, GITHUB_WRITE_TOKEN=WRITE_TOKEN)
        with start_serve(db, api_url, cert, both_env) as (port, _):
            assert send_webhook(port, "https-del-1", SHA_A)["duplicate"] is False
            claim_resp = post_local(port, "/agent/claim", {}, {"Authorization": "Bearer " + BASE_ENV["AGENT_TOKEN"]})
            work = claim_resp["work"]
            assert work["comments"] == [{"id": 11, "author": 9, "body": "Prior comment"}]
            assert READ_TOKEN not in json.dumps(claim_resp)
            assert WRITE_TOKEN not in json.dumps(claim_resp)
            comp = post_local(
                port, "/agent/complete",
                {"work_id": work["work_id"], "generation": work["generation"], "result": "Looks good"},
                {"Authorization": "Bearer " + BASE_ENV["AGENT_TOKEN"]},
            )
            assert comp == {"status": "committed"}

        serve_reqs = list(mock.requests)
        assert len(serve_reqs) >= 3
        for req in serve_reqs:
            assert req["method"] == "GET"
            assert req["headers"]["authorization"] == f"Bearer {READ_TOKEN}"
            assert req["headers"]["accept"] == "application/vnd.github+json"
            assert req["headers"]["x-github-api-version"] == "2022-11-28"
            assert req["headers"]["user-agent"] == "dsh-event-inbox/0.1"

        mock.requests.clear()
        pub = run_publish(db, api_url, cert, both_env)
        assert pub.returncode == 0, pub.stderr
        assert READ_TOKEN not in pub.stderr and WRITE_TOKEN not in pub.stderr
        assert len(mock.requests) == 2  # GET pull + POST comment
        for req in mock.requests:
            assert req["headers"]["authorization"] == f"Bearer {WRITE_TOKEN}"
            assert req["headers"]["accept"] == "application/vnd.github+json"
            assert req["headers"]["x-github-api-version"] == "2022-11-28"
            assert req["headers"]["user-agent"] == "dsh-event-inbox/0.1"
        assert mock.requests[1]["method"] == "POST"
        assert mock.requests[1]["headers"]["content-type"] == "application/json"

        with sqlite3.connect(db) as conn:
            assert conn.execute("SELECT state, comment_id FROM outbox").fetchall() == [("sent", 2001)]
        # Verify neither token was persisted anywhere in SQLite or WAL files.
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(db) + suffix)
            if p.exists():
                raw = p.read_bytes()
                assert READ_TOKEN.encode() not in raw and WRITE_TOKEN.encode() not in raw
    print("PASS HTTPS E2E, read/write token separation, standard headers, and zero token persistence")


def test_errors_redirect_and_link_reconcile(root, cert, key):
    mock = MockHTTPSGitHub(cert, key)
    with mock.run() as api_url, trap_server(cert, key) as (evil_url, evil_hits):
        client = inbox_mod.GitHub(api_url=api_url, token=WRITE_TOKEN, allow_write=True, ca_file=str(cert))

        # Verify 401, 403 permission, 403 rate limit, 404, 429, 502 error classification & no token leak.
        cases = [
            (401, {}, 401, None),
            (403, {}, 403, None),
            (403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1900000000"}, 403, "1900000000"),
            (404, {}, 404, None),
            (429, {"Retry-After": "42"}, 429, "429"),
            (502, {}, 502, None),
        ]
        for status, hdrs, exp_status, hint in cases:
            mock.pull_status = status
            mock.pull_headers = hdrs
            try:
                client.pull("org/repo", 7)
                raise AssertionError(f"Expected GitHubError for {status}")
            except inbox_mod.GitHubError as exc:
                assert exc.status == exp_status
                assert WRITE_TOKEN not in str(exc)
                if hint == "429":
                    assert exc.retry_after == "42" and "retry_after=42" in str(exc)
                elif hint:
                    assert exc.retry_after == hint

        # Cross-origin 302 redirect on GET and POST must be refused and never hit evil_url.
        mock.pull_status = 302
        mock.pull_headers = {"Location": f"{evil_url}/steal-get"}
        try:
            client.pull("org/repo", 7)
            raise AssertionError("Expected 302 refusal")
        except inbox_mod.GitHubError as exc:
            assert exc.status == 302
        assert evil_hits == []

        mock.pull_status = 200
        mock.pull_headers = {}
        mock.post_status = 302
        mock.post_headers = {"Location": f"{evil_url}/steal-post"}
        try:
            client.request("POST", "/repos/org/repo/issues/7/comments", {"body": "hi"})
            raise AssertionError("Expected 302 refusal on POST")
        except inbox_mod.GitHubError as exc:
            assert exc.status == 302
        assert evil_hits == []

        # Cross-origin Link pagination header must be refused and never hit evil_url.
        mock.comments_pages = [[{"id": 1, "user": {"id": 9}, "body": "x"}]]
        mock.cross_origin_link = f"{evil_url}/steal-link?page=2"
        try:
            list(client.comments("org/repo", 7))
            raise AssertionError("Expected cross-origin Link refusal")
        except inbox_mod.GitHubError:
            pass
        assert evil_hits == []
        mock.cross_origin_link = None

        # Outbox publish: pre-check 429 keeps 'ready'; POST 429 transitions to 'unknown' without blind retry;
        # Link pagination across 3 pages reconciles unique match on page 3!
        db = root / "reconcile-link.sqlite"
        env = dict(BASE_ENV, GITHUB_READ_TOKEN=READ_TOKEN, GITHUB_WRITE_TOKEN=WRITE_TOKEN)
        with start_serve(db, api_url, cert, env) as (port, _):
            send_webhook(port, "reconcile-1", SHA_A)
            work = post_local(port, "/agent/claim", {}, {"Authorization": "Bearer " + BASE_ENV["AGENT_TOKEN"]})["work"]
            assert post_local(
                port, "/agent/complete",
                {"work_id": work["work_id"], "generation": work["generation"], "result": "Paginated review"},
                {"Authorization": "Bearer " + BASE_ENV["AGENT_TOKEN"]},
            ) == {"status": "committed"}

        # 1) Pre-check GET pull fails with 429 -> stays 'ready', no POST attempted, no token in stderr.
        mock.pull_status = 429
        mock.pull_headers = {"Retry-After": "15"}
        mock.posts.clear()
        pub1 = run_publish(db, api_url, cert, env)
        assert pub1.returncode == 0
        assert "remains ready" in pub1.stderr and "429" in pub1.stderr and WRITE_TOKEN not in pub1.stderr
        assert len(mock.posts) == 0
        with sqlite3.connect(db) as conn:
            assert conn.execute("SELECT state, body FROM outbox").fetchone()[0] == "ready"
            expected_body = conn.execute("SELECT body FROM outbox").fetchone()[0]

        # 2) Pre-check succeeds, POST returns 429 -> stays 'unknown', exactly 1 POST, no token in stderr.
        mock.pull_status = 200
        mock.pull_headers = {}
        mock.post_status = 429
        mock.post_headers = {"Retry-After": "30"}
        pub2 = run_publish(db, api_url, cert, env)
        assert pub2.returncode == 0
        assert "remains unknown" in pub2.stderr and "retry_after=30" in pub2.stderr and WRITE_TOKEN not in pub2.stderr
        assert len(mock.posts) == 1
        with sqlite3.connect(db) as conn:
            assert conn.execute("SELECT state, comment_id FROM outbox").fetchall() == [("unknown", None)]

        # 3) Suppose GitHub actually created the comment on page 3 (with Link pagination, <100 per page).
        # Next publish must ONLY GET comments across Link pages (no second POST) and recover ID 3003!
        mock.use_link_headers = True
        mock.comments_pages = [
            [{"id": 3001, "user": {"id": 9}, "body": "page 1 comment"}],
            [{"id": 3002, "user": {"id": 9}, "body": "page 2 comment"}],
            [{"id": 3003, "user": {"id": 42}, "body": expected_body}],
        ]
        pub3 = run_publish(db, api_url, cert, env)
        assert pub3.returncode == 0, pub3.stderr
        assert len(mock.posts) == 1  # Still only 1 POST ever!
        with sqlite3.connect(db) as conn:
            assert conn.execute("SELECT state, comment_id FROM outbox").fetchall() == [("sent", 3003)]
    print("PASS 401/403/404/429/5xx handling, anti-redirect/Link token leak, and multi-page Link reconciliation")


def test_webhook_not_blocked_by_slow_remote_claim(root, cert, key):
    db = root / "lock-concurrency.sqlite"
    mock = MockHTTPSGitHub(cert, key)
    mock.comments_delay = 1.2
    env = dict(BASE_ENV, GITHUB_READ_TOKEN=READ_TOKEN)
    with mock.run() as api_url, start_serve(db, api_url, cert, env) as (port, _):
        send_webhook(port, "lock-1", SHA_A)
        claim_result = {}

        def do_claim():
            claim_result["resp"] = post_local(
                port, "/agent/claim", {}, {"Authorization": "Bearer " + BASE_ENV["AGENT_TOKEN"]}
            )

        t = threading.Thread(target=do_claim)
        t.start()
        assert mock.comments_started.wait(5), "claim did not start fetching remote comments"
        start = time.monotonic()
        wh = send_webhook(port, "lock-2", SHA_B)
        elapsed = time.monotonic() - start
        t.join(timeout=10)
        assert wh["duplicate"] is False and wh["work_id"]
        assert elapsed < 0.5, f"/webhook was blocked for {elapsed:.2f}s by remote GitHub call in claim()"
        assert claim_result["resp"]["work"]["head"] == SHA_A
        assert claim_result["resp"]["work"]["generation"] == 1
    print(f"PASS /webhook completed in {elapsed:.3f}s while claim() waited 1.2s on remote GitHub (no write lock held)")


def test_dsh_version_compatibility(root):
    pkg = json.loads((REPO_ROOT / "package.json").read_text(encoding="utf-8"))
    assert pkg["engines"]["dsh"] == ">=0.2.3-alpha.3 <0.3.0-0"

    # Verify install.sh version gate against fake DSH_BIN binaries.
    existing = root / "already-exists"
    existing.mkdir()
    fake_dsh = root / "fake-dsh"
    node_dir = REPO_ROOT / ".local-dsh/node24/bin"
    pnpm_dir = REPO_ROOT / ".local-dsh/bin"
    path_prefix = ":".join(str(p) for p in (node_dir, pnpm_dir) if p.is_dir())
    test_env = dict(os.environ, PATH=f"{path_prefix}:{os.environ.get('PATH', '')}", DSH_BIN=str(fake_dsh))

    def check_installer_version(ver):
        fake_dsh.write_text(f"#!/bin/sh\necho '{ver}'\n", encoding="utf-8")
        fake_dsh.chmod(0o755)
        return subprocess.run(
            ["sh", str(REPO_ROOT / "install.sh"), "a" * 40, str(existing)],
            env=test_env, capture_output=True, text=True, timeout=10,
        )

    for bad in ("0.2.2", "0.2.3-alpha.2", "0.3.0-alpha.0", "0.3.0", "1.0.0", "not-a-version"):
        res = check_installer_version(bad)
        assert res.returncode != 0 and "Expected DSH matching >=0.2.3-alpha.3 <0.3.0-0" in res.stderr, (bad, res.stderr)

    for good in ("0.2.3-alpha.3", "0.2.3-alpha.4", "0.2.3-rc.1", "0.2.3", "0.2.4-alpha.1", "0.2.4"):
        res = check_installer_version(good)
        # Passes version check and stops safely at the pre-existing unmanaged directory check!
        assert "Expected DSH matching" not in res.stderr, (good, res.stderr)
        assert "not a managed dsh-event-inbox install" in res.stderr, (good, res.stderr)
        if good != "0.2.3-alpha.3":
            assert "within declared compatibility range" in res.stderr, (good, res.stderr)

    # Also cross-check package.json directly against upstream DSH's evaluatePluginCompatibility if available.
    upstream = REPO_ROOT / ".local-dsh/upstream"
    node_bin = REPO_ROOT / ".local-dsh/node24/bin/node"
    if upstream.is_dir() and node_bin.is_file():
        script = (
            'import fs from "node:fs";'
            'import { evaluatePluginCompatibility } from '
            f'{json.dumps(str(upstream / "packages/boot/app-boot/src/plugin-compatibility.ts"))};'
            f'const pkg = JSON.parse(fs.readFileSync({json.dumps(str(REPO_ROOT / "package.json"))}, "utf8"));'
            'const cases = ['
            '  ["0.2.2", false], ["0.2.3-alpha.2", false], ["0.2.3-alpha.3", true],'
            '  ["0.2.3-alpha.4", true], ["0.2.3", true], ["0.2.4", true],'
            '  ["0.3.0-alpha.0", false], ["0.3.0", false]'
            '];'
            'for (const [v, ok] of cases) {'
            '  const issue = evaluatePluginCompatibility(pkg, {}, v);'
            '  if ((issue === undefined) !== ok) throw new Error(`Mismatch for ${v}: ${JSON.stringify(issue)}`);'
            '}'
        )
        res = subprocess.run(
            [str(node_bin), "--import", str(upstream / "node_modules/tsx/dist/esm/index.mjs"), "-e", script],
            env=dict(os.environ, TSX_TSCONFIG_PATH=str(upstream / "apps/cli/tsconfig.json")),
            capture_output=True, text=True, timeout=15,
        )
        assert res.returncode == 0, res.stderr
    print("PASS engines.dsh & install.sh SemVer compatibility checks (>=0.2.3-alpha.3 <0.3.0-0)")


def main():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        cert, key = generate_loopback_cert(root)
        test_url_and_tls_validation(cert, key)
        test_token_separation_headers_and_e2e(root, cert, key)
        test_errors_redirect_and_link_reconcile(root, cert, key)
        test_webhook_not_blocked_by_slow_remote_claim(root, cert, key)
        test_dsh_version_compatibility(root)


if __name__ == "__main__":
    main()
