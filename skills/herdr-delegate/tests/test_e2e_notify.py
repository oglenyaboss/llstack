from __future__ import annotations

import hashlib
import json
import os
import queue
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from conftest import HdEnv

SKILL = Path(__file__).resolve().parents[1]
HD_PATH = SKILL / "hd"
REPO = Path(__file__).resolve().parents[3]
EXTENSION = REPO / "harnesses" / "pi" / "extensions" / "lead-notify.ts"
BRIDGE = REPO / "harnesses" / "pi" / "tests" / "notify-bridge.ts"
BUN = shutil.which("bun") or shutil.which("bun.exe")
SENTINEL = "SENTINEL-SECRET-DO-NOT-LEAK"

SITE_CODE = r"""
import json, os, socket
from pathlib import Path
if os.environ.get("HD_FAKE_DELIVERY") == "1":
    try:
        from hdlib.delivery import DeliveryAdapter, RunResult
        import hdlib.delivery as _mod
        class _Handle:
            def __init__(self, rc=0):
                self.returncode = rc; self.reason = ""
            def wait(self, timeout=None):
                return self.returncode
        def _gate(sock_path):
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(30)
            sock.connect(sock_path)
            sock.sendall(b"held\n")
            data = b""
            while not data.endswith(b"\n"):
                chunk = sock.recv(4096)
                if not chunk:
                    raise TimeoutError("barrier closed without release")
                data += chunk
            sock.close()
            if data.strip() != b"release":
                raise TimeoutError("barrier release missing")
        class _FakeRunner:
            def __init__(self):
                self._gated = False
            def _cfg(self):
                p = os.environ.get("HD_FAKE_CONFIG", "")
                try:
                    return json.loads(Path(p).read_text(encoding="utf-8"))
                except Exception:
                    return {}
            def _log(self, kind, argv):
                p = os.environ.get("HD_FAKE_LOG", "")
                if p:
                    path = Path(p); path.parent.mkdir(parents=True, exist_ok=True)
                    with path.open("a", encoding="utf-8") as h:
                        h.write(json.dumps({"kind": kind, "argv": list(argv)}) + "\n")
            def run(self, argv, *, timeout, workspace_id=None):
                argv = list(argv); self._log("run", argv); cfg = self._cfg()
                if argv[:3] == ["herdr", "pane", "list"]:
                    sock_path = os.environ.get("HD_FOCUS_SOCK", "")
                    if sock_path and not self._gated:
                        self._gated = True
                        _gate(sock_path)
                    panes = cfg.get("panes") or [{
                        "pane_id": os.environ.get("HERDR_PANE_ID", "test:p0"),
                        "focused": False,
                        "workspace_id": os.environ.get("HERDR_WORKSPACE_ID", "w1"),
                    }]
                    return RunResult(0, stdout=json.dumps({"result": {"panes": panes}}))
                if argv[:3] == ["herdr", "workspace", "list"]:
                    ws = cfg.get("workspaces", [])
                    return RunResult(0, stdout=json.dumps({"result": {"workspaces": ws}}))
                if argv[:3] == ["sheprd", "window", "list"]:
                    return RunResult(0, stdout=json.dumps(cfg.get("windows", [])))
                if argv[:3] == ["sheprd", "worktree", "status"]:
                    wt = cfg.get("worktree") or {"returncode": 5, "stdout": ""}
                    return RunResult(
                        wt.get("returncode", 5),
                        stdout=wt.get("stdout", ""),
                        timed_out=bool(wt.get("timed_out", False)),
                    )
                return RunResult(5)
            def launch(self, argv):
                self._log("launch", list(argv)); return _Handle(0)
        def _factory(env=None):
            return DeliveryAdapter(
                enabled=True, runner=_FakeRunner(), platform="linux", env=env
            )
        _mod.create_delivery_adapter = _factory
    except Exception:
        pass
"""

WRAPPER_CODE = r"""
import json, os, socket, subprocess, sys
data = sys.stdin.buffer.read()
real = os.environ["HD_REAL_PATH"]
try:
    event = json.loads(data or b"{}")
except Exception:
    event = {}
result_path = os.environ.get("HD_NOTIFY_RESULT", "")
def _record(returncode, stdout, stderr, timed_out=False):
    if not result_path:
        return
    with open(result_path, "a", encoding="utf-8") as handle:
        record = {
            "kind": event.get("kind"),
            "id": event.get("id"),
            "returncode": returncode,
            "stdout": stdout.decode("utf-8", "replace"),
            "stderr": stderr.decode("utf-8", "replace"),
            "timed_out": timed_out,
        }
        handle.write(json.dumps(record) + "\n")
sock_path = os.environ.get("HD_CLAIM_SOCK", "")
if sock_path and event.get("kind") not in (None, "start"):
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(30)
        sock.connect(sock_path)
        sock.sendall(b"held\n")
        data_in = b""
        while not data_in.endswith(b"\n"):
            chunk = sock.recv(4096)
            if not chunk:
                raise TimeoutError("barrier closed without release")
            data_in += chunk
        sock.close()
        if data_in.strip() != b"release":
            raise TimeoutError("barrier release missing")
    except (OSError, TimeoutError) as error:
        message = f"hd-wrapper barrier: {error}\n"
        _record(124, b"", message.encode())
        sys.stderr.write(message)
        raise SystemExit(124) from None
try:
    result = subprocess.run([real, "notify"], input=data, capture_output=True, timeout=30)
except subprocess.TimeoutExpired as error:
    stdout = error.stdout or b""
    stderr = error.stderr or b""
    _record(124, stdout, stderr, True)
    sys.stdout.buffer.write(stdout)
    sys.stderr.buffer.write(stderr)
    raise SystemExit(124) from None
_record(result.returncode, result.stdout, result.stderr)
sys.stdout.buffer.write(result.stdout)
sys.stderr.buffer.write(result.stderr)
raise SystemExit(result.returncode)
"""

TRAP_CODE = r"""
import json, os, sys
from pathlib import Path
argv = sys.argv[1:]
name = Path(sys.argv[0]).name
delivery_pairs = (
    ["pane", "list"],
    ["pane", "report-metadata"],
    ["workspace", "list"],
    ["notification", "show"],
)
delivery = name in ("notify-send", "sheprd") or argv[:2] in delivery_pairs
if delivery:
    path = os.environ.get("HD_TRAP_LOG", "")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"argv": sys.argv}) + "\n")
    raise SystemExit(99)
target = os.environ.get("HD_TRAP_TARGET", "")
if target:
    os.execv(target, [target] + argv)
raise SystemExit(99)
"""


class Barrier:
    def __init__(self) -> None:
        self._closed = False
        self._directory = tempfile.TemporaryDirectory(dir="/tmp")
        self.path = Path(self._directory.name) / "s.sock"
        self.conn: socket.socket | None = None
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            self.listener.bind(str(self.path))
            self.listener.listen(1)
            self.listener.settimeout(30)
        except BaseException:
            self.listener.close()
            self._directory.cleanup()
            raise

    def wait_held(self) -> socket.socket:
        try:
            conn, _ = self.listener.accept()
        except socket.timeout:
            raise AssertionError("barrier peer never connected") from None
        conn.settimeout(30)
        data = b""
        try:
            while not data.endswith(b"\n"):
                chunk = conn.recv(4096)
                if not chunk:
                    raise AssertionError("barrier peer closed without held")
                data += chunk
        except socket.timeout:
            conn.close()
            raise AssertionError("barrier held handshake timed out") from None
        assert data.strip() == b"held", data
        self.conn = conn
        return conn

    def release(self) -> None:
        assert self.conn is not None
        self.conn.sendall(b"release\n")
        self.conn.close()
        self.conn = None

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self.conn is not None:
            self.conn.close()
            self.conn = None
        self.listener.close()
        self.path.unlink(missing_ok=True)
        self._directory.cleanup()


def _write_executable(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return path


class BridgeDriver:
    def __init__(self, env: dict[str, str], driver_path: Path, stderr_path: Path) -> None:
        assert BUN
        self.stderr_path = stderr_path
        self._stderr_handle = stderr_path.open("w", encoding="utf-8")
        self.process = subprocess.Popen(
            [BUN, str(driver_path)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self._stderr_handle,
            text=True,
            env=env,
            bufsize=1,
        )
        self.lines: queue.Queue[str] = queue.Queue()
        self._seen: list[str] = []
        self._closed = False

        def pump() -> None:
            assert self.process.stdout is not None
            for line in self.process.stdout:
                self.lines.put(line.rstrip("\n"))

        self.thread = threading.Thread(target=pump, daemon=True)
        self.thread.start()

    def send(self, cmd: dict[str, Any]) -> None:
        assert self.process.stdin is not None
        if self.process.poll() is not None:
            self._stderr_handle.flush()
            detail = self.stderr_path.read_text(encoding="utf-8")[-2000:]
            raise AssertionError(
                f"driver exited {self.process.returncode}; "
                f"saw {self._seen[-10:]!r}; stderr={detail!r}"
            )
        self.process.stdin.write(json.dumps(cmd) + "\n")
        self.process.stdin.flush()

    def wait_ok(self, name: str, timeout: float = 60.0) -> None:
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError(f"driver did not finish {name}; saw {self._seen[-5:]!r}")
            try:
                line = self.lines.get(timeout=remaining)
            except queue.Empty:
                raise AssertionError(
                    f"driver did not finish {name}; saw {self._seen[-5:]!r}"
                ) from None
            self._seen.append(line)
            if line == f"OK {name}":
                return
            if line.startswith("OK "):
                continue

    def command(self, cmd: dict[str, Any], timeout: float = 60.0) -> list[str]:
        before = len(self._seen)
        self.send(cmd)
        self.wait_ok(str(cmd["cmd"]), timeout=timeout)
        return self._seen[before:-1]

    def launches(self) -> list[list[str]]:
        lines = self.command({"cmd": "launches"})
        assert lines
        return list(json.loads(lines[0])["launches"])

    def state(self) -> dict[str, Any] | None:
        lines = self.command({"cmd": "state"})
        assert lines
        parsed = json.loads(lines[0])["state"]
        return parsed if isinstance(parsed, dict) else None

    def tools(self) -> list[str]:
        lines = self.command({"cmd": "tools"})
        assert lines
        return list(json.loads(lines[0])["tools"])

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if self.process.stdin is not None:
                self.process.stdin.close()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=10)
        finally:
            try:
                self.thread.join(timeout=10)
            finally:
                if self.process.stdout is not None:
                    self.process.stdout.close()
                self._stderr_handle.close()
                self.thread.join(timeout=10)
        assert self.process.poll() is not None


class Seam:
    def __init__(self, hd_env: HdEnv, name: str = "seam") -> None:
        assert BUN, "bun is required for the Pi bridge seam tests"
        self.env = hd_env
        self.root = hd_env.root / name
        self.root.mkdir(parents=True, exist_ok=True)
        self.cache = self.root / "cache"
        self.cache.mkdir(exist_ok=True)
        self.site = self.root / "site"
        self.site.mkdir(exist_ok=True)
        (self.site / "sitecustomize.py").write_text(SITE_CODE, encoding="utf-8")
        self.config_path = self.root / "config.json"
        self.log_path = self.root / "platform.jsonl"
        self.result_path = self.root / "notify-results.jsonl"
        self.wrapper_path = _write_executable(self.root / "hd-wrapper", WRAPPER_CODE)
        self.set_config({})

    def set_config(self, config: dict[str, Any]) -> None:
        self.config_path.write_text(json.dumps(config), encoding="utf-8")

    def _env_overrides(self) -> dict[str, str | None]:
        return {
            "HD_NOTIFY": None,
            "XDG_CACHE_HOME": str(self.cache),
            "PYTHONPATH": os.pathsep.join([str(self.site), str(SKILL)]),
            "HD_FAKE_DELIVERY": "1",
            "HD_FAKE_CONFIG": str(self.config_path),
            "HD_FAKE_LOG": str(self.log_path),
            "HD_REAL_PATH": str(HD_PATH),
        }

    def base_env(self, **overrides: str | None) -> dict[str, str]:
        env = self.env.child_env(self._env_overrides())
        env["HD_NOTIFY_RESULT"] = str(self.result_path)
        for key, value in overrides.items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
        return env

    def driver_env(self, **overrides: str | None) -> dict[str, str]:
        merged: dict[str, str | None] = {
            "BRIDGE_HD_PATH": str(HD_PATH),
            "BRIDGE_CWD": "/tmp/myproj",
        }
        merged.update(overrides)
        return self.base_env(**merged)

    def driver(self, **overrides: str | None) -> BridgeDriver:
        return BridgeDriver(self.driver_env(**overrides), BRIDGE, self.root / "driver.stderr")

    def hd_notify(
        self, event: dict[str, Any], *, env: dict[str, str] | None = None, timeout: float = 60.0
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(HD_PATH), "notify"],
            input=json.dumps(event),
            cwd=str(self.env.repo),
            env=env or self.base_env(),
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def notify_ok(self, event: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        completed = self.hd_notify(event, **kwargs)
        assert completed.returncode == 0, completed.stdout + completed.stderr
        parsed: dict[str, Any] = json.loads(completed.stdout)
        return parsed

    def start_session(
        self, session: str, event_id: str = "start-1", **kwargs: Any
    ) -> dict[str, Any]:
        return self.notify_ok(
            {"v": 1, "session": session, "id": event_id, "source": "lead", "kind": "start"},
            **kwargs,
        )

    def lead_event(
        self, session: str, generation: int, event_id: str, kind: str, **extra: Any
    ) -> dict[str, Any]:
        return {
            "v": 1,
            "session": session,
            "generation": generation,
            "id": event_id,
            "source": "lead",
            "kind": kind,
            **extra,
        }

    def status_all(self, *, env: dict[str, str] | None = None) -> list[dict[str, Any]]:
        completed = subprocess.run(
            [str(HD_PATH), "status", "--all", "--json"],
            cwd=str(self.env.repo),
            env=env or self.base_env(),
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert completed.returncode == 0, completed.stdout + completed.stderr
        parsed = json.loads(completed.stdout)
        assert isinstance(parsed, list)
        return parsed

    def status(self, session: str) -> dict[str, Any]:
        records = {record["session"]: record for record in self.status_all()}
        assert session in records, records
        return records[session]

    def snapshot(self, session: str) -> dict[str, Any]:
        path = (
            self.cache
            / "herdr-delegate"
            / "notify"
            / f"{hashlib.sha256(session.encode()).hexdigest()}.json"
        )
        snapshot: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        return snapshot

    def platform_calls(self) -> list[list[str]]:
        if not self.log_path.is_file():
            return []
        calls = []
        for line in self.log_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                record = json.loads(line)
                if record.get("kind") == "launch":
                    calls.append(list(record["argv"]))
        return calls

    def notifications(self) -> list[list[str]]:
        return [
            call
            for call in self.platform_calls()
            if call[:1] == ["notify-send"] or call[:3] == ["herdr", "notification", "show"]
        ]

    def notify_results(self) -> list[dict[str, Any]]:
        if not self.result_path.is_file():
            return []
        return [
            json.loads(line)
            for line in self.result_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def barrier_result(self) -> dict[str, Any]:
        records = [
            record for record in self.notify_results() if record.get("kind") == "needs_decision"
        ]
        assert len(records) == 1, records
        assert records[0]["timed_out"] is False, records[0]
        assert records[0]["returncode"] == 0, records[0]
        parsed: dict[str, Any] = json.loads(records[0]["stdout"])
        return parsed

    def progress_launches(self) -> list[list[str]]:
        return [
            call
            for call in self.platform_calls()
            if call[:3] == ["herdr", "pane", "report-metadata"]
        ]

    def spawn(self, name: str, role: str, *extra: str) -> Any:
        result = self.env.hd("spawn", name, role, *extra, env=self._env_overrides())
        assert result.returncode == 0, result.output
        return result

    def hd(self, *args: str, cwd: Path | None = None) -> Any:
        result = self.env.hd(*args, cwd=cwd, env=self._env_overrides())
        assert result.returncode == 0, result.output
        return result


def test_r1_three_roles_worker_question_resolved_by_lead(hd_env: HdEnv) -> None:
    seam = Seam(hd_env, "r1")
    agent_dir = Path(hd_env.env["PI_CODING_AGENT_DIR"])
    state_hook = agent_dir / "extensions" / "herdr-agent-state.ts"
    state_hook.parent.mkdir(parents=True, exist_ok=True)
    state_hook.write_text("// installed state hook fixture\n", encoding="utf-8")
    worker_repo = seam.root / "worker-repo"
    (worker_repo / "src").mkdir(parents=True)
    (worker_repo / "src" / "a.txt").write_text("base\n", encoding="utf-8")
    worker_env = seam.base_env()
    for git_args in (
        ["init", "-q"],
        ["add", "src/a.txt"],
        [
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.com",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "init",
        ],
    ):
        completed_git = subprocess.run(
            ["git", *git_args],
            cwd=str(worker_repo),
            env=worker_env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert completed_git.returncode == 0, completed_git.stderr
    seam.spawn("scout-a", "scout")
    seam.spawn("worker-a", "worker", "--cwd", str(worker_repo))
    seam.spawn("side-a", "sidekick")
    assert f"-e {state_hook}" in hd_env.start_args("worker-a")
    tab_calls = hd_env.calls_matching("tab", "create")
    assert any(
        [call[index + 1] for index, value in enumerate(call) if value == "--env"] == ["HD_WORKER=1"]
        for call in tab_calls
    )
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "write_payload(target)\n"
        "if target.startswith('worker-a') and attempt == 1:\n"
        "    turn(session, 'Which option should I take?\\nSTATUS: needs_decision')\n"
        "else:\n"
        "    turn(session, 'done here\\nSTATUS: done')\n",
    )
    driver = seam.driver()
    try:
        driver.command({"cmd": "session_start"})
        generation = seam.status("test:p0")["generation"]
        assert generation == 1
        for name in ("scout-a", "side-a", "worker-a"):
            asked = seam.hd("ask", name, "Do the work.", "--no-wait")
            assert f"asked {name}" in asked.output
        record = seam.status("test:p0")
        assert len(record["active_asks"]) == 3
        assert seam.progress_launches(), "ask progress must reach the sidebar adapter"
        assert seam.notifications() == []
        driver.command({"cmd": "continuation", "text": "Finished early."})
        assert seam.notifications() == [], "settle while asks are pending must stay silent"
        for name in ("scout-a", "side-a"):
            waited = seam.hd("wait", name, "--timeout", "30000")
            assert "STATUS: done" in waited.output
        record = seam.status("test:p0")
        assert len(record["active_asks"]) == 1
        worker_ask = str(record["active_asks"][0])
        waited_worker = seam.hd("wait", "worker-a", "--timeout", "30000")
        assert "Which option" in waited_worker.output
        assert "needs_decision" in waited_worker.output
        assert seam.status("test:p0")["active_asks"] == []
        answered = seam.hd("ask", "worker-a", "Option A is chosen; finish with that answer.")
        assert "STATUS: done" in answered.output
        assert seam.status("test:p0")["active_asks"] == []
        assert seam.notifications() == []
        driver.command({"cmd": "continuation", "text": f"Final answer with {SENTINEL} hidden."})
        alerts = seam.notifications()
        assert len(alerts) == 1
        assert alerts[0][0] == "notify-send"
        assert SENTINEL not in json.dumps(seam.platform_calls())
        assert SENTINEL not in json.dumps(seam.status_all())
        assert worker_ask
    finally:
        driver.close()


def test_worker_extension_gating_through_bridge(hd_env: HdEnv) -> None:
    seam = Seam(hd_env, "worker-gate")
    driver = seam.driver(HD_WORKER="1")
    try:
        assert driver.tools() == []
        driver.command({"cmd": "session_start"})
        driver.command({"cmd": "run", "text": f"Which option, {SENTINEL}?"})
        assert seam.status_all() == []
        assert seam.notifications() == []
        assert not seam.log_path.exists()
    finally:
        driver.close()


def test_delegate_events_accepted_only_for_registered_ask(hd_env: HdEnv) -> None:
    seam = Seam(hd_env, "delegate")
    seam.spawn("worker-a", "worker")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "write_payload(target)\n",
    )
    driver = seam.driver()
    try:
        driver.command({"cmd": "session_start"})
        seam.hd("ask", "worker-a", "Do the work.", "--no-wait")
        ask_id = str(seam.status("test:p0")["active_asks"][0])
        worker_pane = str(seam.snapshot("test:p0")["active_asks"][0]["pane"])
        accepted = seam.notify_ok(
            {
                "v": 1,
                "session": "test:p0",
                "generation": 1,
                "id": "delegate-question",
                "source": "delegate",
                "kind": "needs_decision",
                "phase": "needs_decision",
                "ask_id": ask_id,
            },
            env=seam.base_env(HERDR_PANE_ID=worker_pane),
        )
        assert accepted["accepted"] is True
        asks = seam.snapshot("test:p0")["active_asks"]
        assert asks[0]["phase"] == "needs_decision"
        assert seam.notifications() == []
        wrong_pane = seam.notify_ok(
            {
                "v": 1,
                "session": "test:p0",
                "generation": 1,
                "id": "delegate-wrong-pane",
                "source": "delegate",
                "kind": "needs_decision",
                "phase": "needs_decision",
                "ask_id": ask_id,
            },
            env=seam.base_env(HERDR_PANE_ID="test:p0"),
        )
        assert wrong_pane["accepted"] is False
        assert wrong_pane["reason"] == "origin_mismatch"
        unregistered = seam.notify_ok(
            {
                "v": 1,
                "session": "test:p0",
                "generation": 1,
                "id": "delegate-unregistered",
                "source": "delegate",
                "kind": "needs_decision",
                "phase": "needs_decision",
                "ask_id": "ask-unregistered",
            },
            env=seam.base_env(HERDR_PANE_ID=worker_pane),
        )
        assert unregistered["accepted"] is False
        assert unregistered["reason"] == "unregistered_ask"
        assert seam.notifications() == []
    finally:
        driver.close()


def test_r2_before_claim_socket_barrier(hd_env: HdEnv) -> None:
    seam = Seam(hd_env, "r2-before")
    barrier = Barrier()
    try:
        driver = seam.driver(BRIDGE_HD_PATH=str(seam.wrapper_path), HD_CLAIM_SOCK=str(barrier.path))
        try:
            driver.command({"cmd": "session_start"})
            assert seam.status("test:p0")["generation"] == 1
            driver.send({"cmd": "run", "text": "Which option?"})
            barrier.wait_held()
            assert seam.snapshot("test:p0")["delivery"]["claim"] is None
            restarted = seam.start_session("test:p0", "restart-1")
            assert restarted["generation"] == 2
            assert restarted["accepted"] is True
            barrier.release()
            driver.wait_ok("run", timeout=30)
            result = seam.barrier_result()
            assert result["accepted"] is False
            assert result["reason"] == "stale_generation"
            assert result["superseded"] is False
            assert result["generation"] == 2
            assert seam.notifications() == []
            assert seam.platform_calls() == []
            snapshot = seam.snapshot("test:p0")
            assert snapshot["delivery"]["receipts"] == []
            assert snapshot["delivery"]["attempts"] == []
            assert snapshot["delivery"]["claim"] is None
            assert seam.status("test:p0")["generation"] == 2
        finally:
            driver.close()
    finally:
        barrier.close()


def test_r2_after_claim_focus_socket_barrier(hd_env: HdEnv) -> None:
    seam = Seam(hd_env, "r2-after")
    barrier = Barrier()
    try:
        driver = seam.driver(BRIDGE_HD_PATH=str(seam.wrapper_path), HD_FOCUS_SOCK=str(barrier.path))
        try:
            driver.command({"cmd": "session_start"})
            assert seam.status("test:p0")["generation"] == 1
            driver.send({"cmd": "run", "text": "Which option?"})
            barrier.wait_held()
            assert seam.snapshot("test:p0")["delivery"]["claim"] is not None
            progress = seam.notify_ok(
                seam.lead_event("test:p0", 1, "new-work", "progress", phase="working")
            )
            assert progress["accepted"] is True
            barrier.release()
            driver.wait_ok("run", timeout=30)
            result = seam.barrier_result()
            assert result["accepted"] is True
            assert result["reason"] == "superseded"
            assert result["superseded"] is True
            assert result["delivery_attempted"] is False
            assert result["delivered"] is False
            assert seam.notifications() == []
            assert seam.platform_calls() == []
            snapshot = seam.snapshot("test:p0")
            assert snapshot["delivery"]["receipts"] == []
            assert snapshot["delivery"]["attempts"] == []
            assert snapshot["delivery"]["claim"] is None
            assert seam.status("test:p0")["delivery_attempts"] == 0
        finally:
            driver.close()
    finally:
        barrier.close()


def test_r2_restart_lead_session_while_ask_pending(hd_env: HdEnv) -> None:
    seam = Seam(hd_env, "r2-restart")
    seam.spawn("worker-a", "worker")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "write_payload(target)\n",
    )
    hd_env.hook(
        "on-wait",
        "target = sys.argv[1]\n"
        "write_payload(target)\n"
        "path = Path(os.environ['FAKE_DIR']) / 'agents' / target / 'session.jsonl'\n"
        "turn(str(path), 'from worker\\nSTATUS: done')\n",
    )
    entries = seam.root / "entries.jsonl"
    driver = seam.driver(BRIDGE_ENTRIES_FILE=str(entries))
    try:
        driver.command({"cmd": "session_start"})
        record = seam.status("test:p0")
        assert record["generation"] == 1
        seam.hd("ask", "worker-a", "Do the work.", "--no-wait")
        first_ask = str(seam.status("test:p0")["active_asks"][0])
        driver.close()
        driver = seam.driver(BRIDGE_ENTRIES_FILE=str(entries))
        driver.command({"cmd": "session_start"})
        record = seam.status("test:p0")
        assert record["generation"] == 2
        assert record["active_asks"] == [first_ask], "restarted lead must adopt the pending ask"
        driver.command({"cmd": "continuation", "text": "Finished early."})
        assert seam.notifications() == [], "early settle on the adopted generation must stay silent"
        assert seam.status("test:p0")["generation"] == 2
        waited = seam.hd("wait", "worker-a", "--timeout", "30000")
        assert "STATUS: done" in waited.output
        assert seam.status("test:p0")["active_asks"] == []
        assert seam.notifications() == []
        driver.command({"cmd": "continuation", "text": "All finished."})
        assert len(seam.notifications()) == 1
        seam.hd("ask", "worker-a", "Do more work.", "--no-wait")
        second_ask = str(seam.status("test:p0")["active_asks"][0])
        assert second_ask != first_ask
        assert seam.status("test:p0")["generation"] == 2
        closed = seam.notify_ok(
            seam.lead_event("test:p0", 2, "late-close", "close", ask_id=first_ask)
        )
        assert closed["accepted"] is True
        record = seam.status("test:p0")
        assert record["generation"] == 2
        assert record["active_asks"] == [second_ask], "late close must not remove the reused name"
    finally:
        driver.close()


def test_r2_two_leads_same_workspace_independent_snapshots(hd_env: HdEnv) -> None:
    seam = Seam(hd_env, "r2-two-leads")
    seam.set_config(
        {
            "panes": [
                {"pane_id": "wA:pA", "focused": False, "workspace_id": "w1"},
                {"pane_id": "wB:pB", "focused": False, "workspace_id": "w1"},
            ],
            "workspaces": [{"workspace_id": "w1", "focused": False}],
            "worktree": {
                "returncode": 0,
                "stdout": json.dumps({"muted": False, "host_muted": False}),
            },
        }
    )
    env_a = seam.base_env(HERDR_PANE_ID="wA:pA")
    env_b = seam.base_env(HERDR_PANE_ID="wB:pB")
    seam.start_session("wA:pA", "start-a", env=env_a)
    seam.start_session("wB:pB", "start-b", env=env_b)
    seam.notify_ok(
        seam.lead_event("wA:pA", 1, "question-a", "needs_decision", attention_id="att-a"),
        env=env_a,
    )
    alerts = seam.notifications()
    assert len(alerts) == 1
    assert alerts[0][:3] == ["herdr", "notification", "show"]
    assert alerts[0][-1] == "request"
    visited_b = seam.notify_ok(seam.lead_event("wB:pB", 1, "visit-b", "visit"), env=env_b)
    assert visited_b["accepted"] is True
    assert visited_b["reason"] is None
    assert seam.snapshot("wB:pB")["visited"] is True
    assert seam.status("wA:pA")["attention_id"] == "att-a"
    woke_b = seam.notify_ok(seam.lead_event("wB:pB", 1, "wake-b", "wake"), env=env_b)
    assert woke_b["accepted"] is True
    assert woke_b["reason"] is None
    snapshot_b = seam.snapshot("wB:pB")
    assert snapshot_b["visited"] is False
    assert {"generation": 1, "id": "wake-b"} in snapshot_b["seen_events"]
    assert seam.status("wA:pA")["attention_id"] == "att-a"
    seam.notify_ok(seam.lead_event("wA:pA", 1, "visit-a", "visit"), env=env_a)
    records = {record["session"]: record for record in seam.status_all()}
    assert set(records) == {"wA:pA", "wB:pB"}
    assert records["wA:pA"]["attention_id"] == "att-a"
    assert records["wA:pA"]["visited"] is True
    assert records["wB:pB"]["attention_id"] is None
    assert records["wB:pB"]["visited"] is False
    assert len(seam.notifications()) == 1
    seam.notify_ok(
        seam.lead_event("wA:pA", 1, "restate-a", "needs_decision", attention_id="att-a"),
        env=env_a,
    )
    assert len(seam.notifications()) == 1, "visit/wake must not clear or re-alert the question"


def _signal_kinds(calls: list[list[str]]) -> list[str]:
    kinds = []
    for call in calls:
        assert call[:3] == ["herdr", "notification", "show"], call
        assert "--sound" in call, call
        kinds.append(call[call.index("--sound") + 1])
    return kinds


def _parity_sequence(
    driver: BridgeDriver,
    reopen: Any,
    count: Any,
    signals: Any,
    set_focus: Any,
    attention_retained: Any,
    attention_cleared: Any,
    visited_check: Any,
) -> list[str]:
    try:
        driver.command({"cmd": "session_start"})
        driver.command({"cmd": "run", "text": f"Which option, {SENTINEL}?"})
        assert count() == 1
        driver.command({"cmd": "wake", "text": "Background finished."})
        assert count() == 1
        driver.command({"cmd": "continuation", "text": "Which option should I take?"})
        assert count() == 1
        set_focus("focused")
        driver.command({"cmd": "session_start"})
        assert count() == 1
        visited_check()
        attention_retained()
        set_focus("away")
        driver.command({"cmd": "continuation", "text": "Which option now?"})
        assert count() == 1
        baseline = count()
        baseline_signals = signals()
        driver.close()
        driver = reopen(baseline, baseline_signals)
        driver.command({"cmd": "session_start"})
        driver.command({"cmd": "continuation", "text": "Still which option?"})
        assert count() == 1, "reload before answer must not re-alert"
        attention_retained()
        driver.command({"cmd": "run", "text": "Option A, decided and done."})
        assert count() == 2
        attention_cleared()
        result: list[str] = signals()
        return result
    finally:
        driver.close()


def test_r3_with_and_without_hd_matching_signals(hd_env: HdEnv) -> None:
    with_hd = Seam(hd_env, "r3-with")
    with_hd.set_config(
        {
            "worktree": {
                "returncode": 0,
                "stdout": json.dumps({"muted": False, "host_muted": False}),
            }
        }
    )
    with_focus = with_hd.root / "focus.txt"
    with_focus.write_text("away", encoding="utf-8")
    with_entries = with_hd.root / "entries.jsonl"
    driver = with_hd.driver(
        BRIDGE_FOCUS_FILE=str(with_focus), BRIDGE_ENTRIES_FILE=str(with_entries)
    )
    with_signals = _parity_sequence(
        driver,
        lambda _baseline, _signals: with_hd.driver(
            BRIDGE_FOCUS_FILE=str(with_focus), BRIDGE_ENTRIES_FILE=str(with_entries)
        ),
        lambda: len(with_hd.notifications()),
        lambda: _signal_kinds(with_hd.notifications()),
        lambda value: with_focus.write_text(value, encoding="utf-8"),
        lambda: _assert_hd_attention(with_hd),
        lambda: _assert_hd_cleared(with_hd),
        lambda: _assert_hd_visited(with_hd),
    )

    standalone = Seam(hd_env, "r3-without")
    solo_focus = standalone.root / "focus.txt"
    solo_focus.write_text("away", encoding="utf-8")
    probe = standalone.root / "probe.json"
    probe.write_text(
        json.dumps({"status": 0, "stdout": json.dumps({"muted": False, "host_muted": False})}),
        encoding="utf-8",
    )
    solo_entries = standalone.root / "entries.jsonl"
    solo_env: dict[str, str | None] = {
        "BRIDGE_HD_PATH": "null",
        "BRIDGE_STANDALONE": "1",
        "BRIDGE_FOCUS_FILE": str(solo_focus),
        "BRIDGE_PROBE_FILE": str(probe),
        "BRIDGE_ENTRIES_FILE": str(solo_entries),
    }
    state_holder: dict[str, BridgeDriver] = {}
    base = {"count": 0}
    signal_base: dict[str, list[str]] = {"signals": []}

    def solo_driver(baseline: int = 0, baseline_signals: list[str] | None = None) -> BridgeDriver:
        base["count"] = baseline
        signal_base["signals"] = list(baseline_signals or [])
        created = standalone.driver(**solo_env)
        state_holder["driver"] = created
        return created

    def solo_count() -> int:
        return base["count"] + len(state_holder["driver"].launches())

    def solo_signals() -> list[str]:
        return signal_base["signals"] + _signal_kinds(state_holder["driver"].launches())

    first = solo_driver()
    solo_result = _parity_sequence(
        first,
        solo_driver,
        solo_count,
        solo_signals,
        lambda value: solo_focus.write_text(value, encoding="utf-8"),
        lambda: _assert_standalone_attention(state_holder["driver"]),
        lambda: _assert_standalone_cleared(state_holder["driver"]),
        lambda: _assert_standalone_visited(state_holder["driver"]),
    )
    assert with_signals == ["request", "done"]
    assert solo_result == with_signals


def _assert_hd_attention(seam: Seam) -> None:
    record = seam.status("test:p0")
    assert record["attention_id"], record


def _assert_hd_visited(seam: Seam) -> None:
    assert seam.status("test:p0")["visited"] is True


def _assert_hd_cleared(seam: Seam) -> None:
    assert seam.status("test:p0")["attention_id"] is None


def _assert_standalone_attention(driver: BridgeDriver) -> None:
    state = driver.state()
    assert state is not None
    assert state["attention"] is not None


def _assert_standalone_visited(driver: BridgeDriver) -> None:
    state = driver.state()
    assert state is not None
    assert state["visited"] is True


def _assert_standalone_cleared(driver: BridgeDriver) -> None:
    state = driver.state()
    assert state is not None
    assert state["attention"] is None


def test_r3_focused_mute_abort_both_paths(hd_env: HdEnv) -> None:
    for mode in ("focused", "mute", "abort"):
        hd_seam = Seam(hd_env, f"r3-{mode}-hd")
        if mode == "focused":
            hd_seam.set_config(
                {
                    "panes": [{"pane_id": "test:p0", "focused": True, "workspace_id": "w1"}],
                    "workspaces": [{"workspace_id": "w1", "focused": True}],
                    "windows": [{"active": True, "workspace": "w1"}],
                    "worktree": {
                        "returncode": 0,
                        "stdout": json.dumps({"muted": False, "host_muted": False}),
                    },
                }
            )
        hd_overrides: dict[str, str | None] = {}
        if mode == "mute":
            hd_overrides["HD_NOTIFY"] = "off"
        driver = hd_seam.driver(**hd_overrides)
        try:
            driver.command({"cmd": "session_start"})
            if mode == "abort":
                driver.command({"cmd": "aborted", "text": "Which option?"})
            else:
                driver.command({"cmd": "run", "text": "Which option?"})
            assert hd_seam.notifications() == [], mode
            assert hd_seam.status("test:p0")["delivery_attempts"] == 0
            if mode == "abort":
                assert hd_seam.status("test:p0")["unread"] is False
        finally:
            driver.close()

        solo = Seam(hd_env, f"r3-{mode}-solo")
        focus = solo.root / "focus.txt"
        focus.write_text("focused" if mode == "focused" else "away", encoding="utf-8")
        probe = solo.root / "probe.json"
        probe.write_text(
            json.dumps({"status": 0, "stdout": json.dumps({"muted": False, "host_muted": False})}),
            encoding="utf-8",
        )
        solo_overrides: dict[str, str | None] = {
            "BRIDGE_HD_PATH": "null",
            "BRIDGE_STANDALONE": "1",
            "BRIDGE_FOCUS_FILE": str(focus),
            "BRIDGE_PROBE_FILE": str(probe),
        }
        if mode == "mute":
            solo_overrides["HD_NOTIFY"] = "off"
        driver = solo.driver(**solo_overrides)
        try:
            driver.command({"cmd": "session_start"})
            if mode == "abort":
                driver.command({"cmd": "aborted", "text": "Which option?"})
            else:
                driver.command({"cmd": "run", "text": "Which option?"})
            assert driver.launches() == [], mode
        finally:
            driver.close()


def test_r3_routes_both_paths(hd_env: HdEnv) -> None:
    hd_seam = Seam(hd_env, "r3-definite-hd")
    hd_seam.set_config({"worktree": {"returncode": 5, "stdout": ""}})
    driver = hd_seam.driver()
    try:
        driver.command({"cmd": "session_start"})
        driver.command({"cmd": "run", "text": f"Finished with {SENTINEL} hidden."})
        alerts = hd_seam.notifications()
        assert len(alerts) == 1
        assert alerts[0][0] == "notify-send"
        assert SENTINEL not in json.dumps(hd_seam.platform_calls())
        assert SENTINEL not in json.dumps(hd_seam.status_all())
    finally:
        driver.close()

    solo = Seam(hd_env, "r3-definite-solo")
    probe = solo.root / "probe.json"
    probe.write_text(json.dumps({"status": 5, "stdout": ""}), encoding="utf-8")
    driver = solo.driver(BRIDGE_HD_PATH="null", BRIDGE_STANDALONE="1", BRIDGE_PROBE_FILE=str(probe))
    try:
        driver.command({"cmd": "session_start"})
        driver.command({"cmd": "run", "text": f"Finished with {SENTINEL} hidden."})
        launches = driver.launches()
        assert len(launches) == 1
        assert launches[0][0] == "notify-send"
        assert SENTINEL not in json.dumps(launches)
    finally:
        driver.close()

    timed_hd = Seam(hd_env, "r3-uncertain-hd")
    timed_hd.set_config({"worktree": {"returncode": None, "timed_out": True}})
    driver = timed_hd.driver()
    try:
        driver.command({"cmd": "session_start"})
        driver.command({"cmd": "run", "text": "Finished."})
        assert timed_hd.notifications() == []
        assert timed_hd.status("test:p0")["delivery_attempts"] == 0
    finally:
        driver.close()

    timed_solo = Seam(hd_env, "r3-uncertain-solo")
    probe = timed_solo.root / "probe.json"
    probe.write_text(json.dumps({"status": 0, "stdout": "", "timedOut": True}), encoding="utf-8")
    driver = timed_solo.driver(
        BRIDGE_HD_PATH="null", BRIDGE_STANDALONE="1", BRIDGE_PROBE_FILE=str(probe)
    )
    try:
        driver.command({"cmd": "session_start"})
        driver.command({"cmd": "run", "text": "Finished."})
        assert driver.launches() == []
    finally:
        driver.close()


def test_r4_documented_readonly_status(hd_env: HdEnv) -> None:
    seam = Seam(hd_env, "r4-status")
    for session in ("test:p0", "wB:pB"):
        driver = seam.driver(HERDR_PANE_ID=session)
        try:
            driver.command({"cmd": "session_start"})
            driver.command({"cmd": "run", "text": f"Which option, {SENTINEL}?"})
        finally:
            driver.close()
    assert len(seam.notifications()) == 2
    shell_env = seam.base_env()
    shell_env["PATH"] = os.pathsep.join([str(SKILL), shell_env["PATH"]])
    outputs = []
    for _ in range(2):
        completed = subprocess.run(
            ["sh", "-c", "hd status --all --json"],
            cwd=str(hd_env.repo),
            env=shell_env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert completed.returncode == 0, completed.stdout + completed.stderr
        outputs.append(completed.stdout)
    assert outputs[0] == outputs[1], "documented status command must be read-only"
    records = json.loads(outputs[0])
    assert {record["session"] for record in records} == {"test:p0", "wB:pB"}
    assert SENTINEL not in outputs[0]


def test_r4_standalone_copied_extension_without_hd(hd_env: HdEnv) -> None:
    root = hd_env.root / "isolated"
    home = root / "home"
    extensions = root / "pi" / "extensions"
    tests_dir = root / "pi" / "tests"
    extensions.mkdir(parents=True)
    tests_dir.mkdir(parents=True)
    home.mkdir(parents=True)
    shutil.copyfile(EXTENSION, extensions / "lead-notify.ts")
    shutil.copyfile(BRIDGE, tests_dir / "notify-bridge.ts")
    env = {
        "PATH": "",
        "HOME": str(home),
        "BRIDGE_STANDALONE": "1",
        "BRIDGE_CWD": str(root),
        "BRIDGE_SESSION": "iso-session",
    }
    driver = BridgeDriver(env, tests_dir / "notify-bridge.ts", root / "driver.stderr")
    try:
        driver.command({"cmd": "session_start"})
        driver.command({"cmd": "run", "text": f"Finished with {SENTINEL} hidden."})
        launches = driver.launches()
        assert len(launches) == 1
        assert launches[0][0] == "notify-send"
        assert SENTINEL not in json.dumps(launches)
    finally:
        driver.close()
    assert not (home / ".agents" / "skills" / "herdr-delegate" / "hd").exists()


def test_default_delivery_stays_disabled_without_shim(hd_env: HdEnv) -> None:
    seam = Seam(hd_env, "r-default")
    trap_dir = seam.root / "trap"
    trap_dir.mkdir()
    trap_log = seam.root / "trap.jsonl"
    for name in ("herdr", "sheprd", "notify-send"):
        _write_executable(trap_dir / name, TRAP_CODE)
    env = seam.base_env(PYTHONPATH=None, HD_FAKE_DELIVERY=None)
    env["PYTHONPATH"] = str(SKILL)
    env["PATH"] = os.pathsep.join([str(trap_dir), env["PATH"]])
    env["HD_TRAP_LOG"] = str(trap_log)
    env["HD_TRAP_TARGET"] = str(Path(__file__).resolve().parent / "pyfake" / "herdr")
    factory_code = (
        "import json, os\n"
        "from hdlib.delivery import create_delivery_adapter\n"
        "adapter = create_delivery_adapter(env=dict(os.environ))\n"
        "print(json.dumps({'enabled': adapter.enabled, 'reason': adapter.publish({}).reason}))\n"
    )
    factory = subprocess.run(
        [sys.executable, "-c", factory_code],
        cwd=str(hd_env.repo),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert factory.returncode == 0, factory.stdout + factory.stderr
    assert json.loads(factory.stdout) == {"enabled": False, "reason": "disabled"}
    start = seam.notify_ok(
        {"v": 1, "session": "test:p0", "id": "start-1", "source": "lead", "kind": "start"},
        env=env,
    )
    assert start["accepted"] is True
    done = seam.notify_ok(seam.lead_event("test:p0", 1, "done-1", "done"), env=env)
    assert done["accepted"] is True
    assert done["reason"] is None
    assert done["delivered"] is False
    assert done["delivery_attempted"] is False
    trap_calls = (
        []
        if not trap_log.is_file()
        else [json.loads(line) for line in trap_log.read_text(encoding="utf-8").splitlines()]
    )
    assert trap_calls == []
    assert not seam.log_path.exists()
