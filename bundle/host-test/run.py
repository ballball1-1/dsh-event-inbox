"""Run real DSH SDK subprocesses with a local model and fake GitHub."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from acceptance import A, ENV, FakeGitHub, Harness, append, records, webhook

PIN = "841f76d3c51966375ebed9b25512ebce4ac02079"
BUNDLE = Path(__file__).resolve().parents[1]


def main():
    args = sys.argv[1:]
    if not args or len(args) not in (1, 3) or (len(args) == 3 and args[1] != "--installed"):
        raise SystemExit("Usage: python3 -B run.py <upstream-dsh-dir> [--installed <install-dir>]")
    upstream = Path(args[0]).resolve()
    installed = Path(args[2]).resolve() if len(args) == 3 else None
    assert subprocess.check_output(["git", "-C", str(upstream), "rev-parse", "HEAD"],
                                   text=True).strip() == PIN
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    module_dir = upstream / "packages/schedule/tool-schedule/.event-inbox"
    module_dir.mkdir(exist_ok=True)
    if installed is not None:
        package = installed / "dsh-home/profiles/event-inbox/node_modules/dsh-event-inbox"
        assert (installed / "installed-commit").is_file(), f"Missing install marker in {installed}"
        assert (package / "cordis.patch.yml").is_file(), f"Missing installed bundle in {package}"
        root = installed / f"verify-{stamp}"
        root.mkdir(mode=0o700, parents=True)
        for name in ("client.mjs", "tools.mjs", "wake.mjs"):
            stale = module_dir / name
            if stale.exists():
                stale.unlink()
    else:
        root = BUNDLE.parent / ".local-dsh" / f"run-{stamp}"
        root.mkdir(mode=0o700, parents=True)
        for name in ("client.mjs", "tools.mjs", "wake.mjs"):
            shutil.copyfile(BUNDLE / "cordis" / name, module_dir / name)
    for name in ("driver.mjs", "policy.mjs"):
        shutil.copyfile(BUNDLE / "host-test" / name, module_dir / name)
    print(f"Evidence directory: {root}", flush=True)

    def dsh(stage, inbox_port):
        env = {key: ENV[key] for key in ("PATH", "AGENT_TOKEN", "WAKE_TOKEN")}
        if installed is not None:
            env["DSH_HOST_PROFILE"] = "event-inbox"
            env["DSH_HOST_HOME"] = str(installed / "dsh-home")
            env["DSH_HOST_AGENTS_HOME"] = str(installed / "agents")
        path = root / f"{stage}.log"
        with path.open("w") as log:
            result = subprocess.run(
                [os.environ.get("NODE_BINARY", "node"), "--import", "tsx/esm",
                 str(module_dir / "driver.mjs"), stage, str(root), str(inbox_port)],
                cwd=upstream, env=env, stdout=log, stderr=subprocess.STDOUT, timeout=130)
        if result.returncode:
            raise RuntimeError(path.read_text())
        lines = [line for line in path.read_text().splitlines() if line.startswith("DSH_HOST_PASS")]
        assert len(lines) == 1, path.read_text()
        print(lines[0], flush=True)

    fake = FakeGitHub(root)
    with fake.run() as port:
        host = Harness(root, port, lease=120)
        with host.serve(expose_port=True) as (call, inbox_port):
            dsh("setup", inbox_port)
            append(fake.file, {"id": 1, "user": {"id": 3}, "body": "Earlier timeline decision"})
            webhook(call, "host-e2e", A)
            dsh("review", inbox_port)
            assert host.rows("SELECT generation,result FROM work") == [
                (1, "Verified review from fixed DSH Session")]
            assert host.rows("SELECT state FROM outbox") == [("ready",)]
            fake.mode = "hold_after_create"
            with host.start("publish") as publisher:
                try:
                    assert fake.created.wait(8)
                    assert host.rows("SELECT state,comment_id FROM outbox") == [("unknown", None)]
                finally:
                    publisher.kill()
                    publisher.communicate(timeout=10)
                assert publisher.returncode == -9
            fake.drop.set()
        with host.serve(expose_port=True) as (call, inbox_port):
            assert webhook(call, "host-e2e", A)["duplicate"]
            dsh("restore", inbox_port)
            before = json.loads((root / "review-schedule.json").read_text())
            after = json.loads((root / "restore-schedule.json").read_text())
            assert before["id"] == after["id"] == (root / "task-id").read_text()
            assert before["lastDelivery"] == after["lastDelivery"]
            host.publish()
            assert len(records(fake.posts)) == 1
            assert host.rows("SELECT state,comment_id FROM outbox") == [("sent", 1001)]
            assert len(records(fake.file)) == 2
    print("DSH_HOST_PASS end-to-end: one accepted result, one POST, ID 1001 recovered", flush=True)


if __name__ == "__main__":
    main()
