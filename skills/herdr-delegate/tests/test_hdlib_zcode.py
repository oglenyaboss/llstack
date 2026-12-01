from __future__ import annotations

import json
import os
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import hdlib.ask as ask
import hdlib.cli as cli
import hdlib.env as hd_env
import hdlib.spawn as spawn
import hdlib.state as state
import hdlib.wait as wait
import hdlib.zcode as zcode
import pytest
from hdlib.errors import HdError
from hdlib.herdr import HerdrClient
from hdlib.zcode_iface import ZCodeAdapter

SECRET = "TOP_SECRET_PROVIDER_KEY"
HOOK = hd_env.skill_dir() / "hdlib" / "zcode_hook.py"
LAUNCHER = hd_env.skill_dir() / "hdlib" / "zcode_launch.py"


def completed(
    stdout: str = "", returncode: int = 0, stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


def write_script(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


def provider_document(secret: str = SECRET) -> dict[str, Any]:
    return {
        "schemaVersion": 1,
        "config": {
            "providerOrder": ["local"],
            "providerConfigRules": {
                "providerRules": [
                    {
                        "providerId": "local",
                        "providerName": "Local",
                        "config": {
                            "access": {"type": "api-key", "apiKey": secret},
                            "api": {
                                "type": "openai-chat-completions",
                                "baseUrl": "http://127.0.0.1:1/v1",
                                "headers": {"X-Trace": "keep"},
                            },
                            "personalModelIds": ["base", "vendor/model"],
                        },
                    }
                ]
            },
            "modelConfigRules": {"providerModelRules": [], "manualProviderModelRules": []},
            "defaultModelSelection": {
                "providerId": "local",
                "modelId": "base",
                "options": {"reasoningLevel": "low"},
            },
        },
    }


@dataclass(frozen=True)
class Paths:
    tmp: Path
    home: Path
    cache: Path
    repo: Path
    config: Path
    provider: Path
    bin: Path
    run_dir: Path
    run_root: Path


@pytest.fixture
def paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Paths:
    root = tmp_path.resolve()
    home = root / "home"
    home.mkdir()
    cache = root / "cache"
    repo = root / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
    (repo / "tracked.txt").write_text("original\n", encoding="utf-8")
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@e", "-C", str(repo), "add", "-A"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@e", "-C", str(repo), "commit", "-qm", "i"],
        check=True,
        capture_output=True,
    )
    config = root / "config.json"
    config.write_text(
        json.dumps({"default": {"harness": "zcode", "model": "local/base"}}), encoding="utf-8"
    )
    provider = root / "provider.json"
    provider.write_text(json.dumps(provider_document()), encoding="utf-8")
    bin_dir = root / "bin"
    bin_dir.mkdir()
    write_script(bin_dir / "zcode", "#!/usr/bin/env bash\nexit 0\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(root / "config-home"))
    monkeypatch.setenv("HD_CONFIG", str(config))
    monkeypatch.setenv("HERDR_ENV", "1")
    monkeypatch.setenv("HERDR_PANE_ID", "test:p0")
    monkeypatch.setenv("HERDR_WORKSPACE_ID", "w1")
    monkeypatch.setenv("ZCODE_PERSONAL_PROVIDER_CONFIG_FILE", str(provider))
    monkeypatch.delenv("ZCODE_DATA_BASE_DIR", raising=False)
    monkeypatch.delenv("HERDR_BIN_PATH", raising=False)
    for var in ("HD_HARNESS", "HD_MODEL", "HD_THINKING", "HD_PI_EXTENSIONS"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.chdir(repo)
    return Paths(
        tmp=root,
        home=home,
        cache=cache,
        repo=repo,
        config=config,
        provider=provider,
        bin=bin_dir,
        run_dir=cache / "herdr-delegate" / "test_p0",
        run_root=cache / "herdr-delegate",
    )


@dataclass
class FakeHerdr:
    panes: set[str] = field(default_factory=lambda: {"p1"})
    agents: set[str] = field(default_factory=lambda: {"p1"})
    status: str = "idle"
    get_delay: float = 0.0
    send_text_rc: int = 0
    send_keys_rc: int = 0
    run_rc: int = 0
    ready_rc: int = 0
    pane_read_output: str = "SCREEN\n"
    calls: list[list[str]] = field(default_factory=list)
    runs: list[tuple[str, str]] = field(default_factory=list)
    sent: list[tuple[str, str]] = field(default_factory=list)
    keys: list[tuple[str, str]] = field(default_factory=list)
    reports: list[tuple[str, str]] = field(default_factory=list)
    releases: list[str] = field(default_factory=list)
    renames: list[tuple[str, str]] = field(default_factory=list)
    hook: Callable[[str, str], None] | None = None
    send_hook: Callable[[], None] | None = None

    def _call(self, *args: str) -> None:
        self.calls.append(list(args))

    def pane_get(
        self, pane: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        self._call("pane", "get", pane)
        return completed(returncode=0 if pane in self.panes else 1)

    def pane_run(
        self, pane: str, command: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        self._call("pane", "run", pane, command)
        if self.run_rc != 0:
            return completed(returncode=self.run_rc, stderr="run failed")
        self.runs.append((pane, command))
        if self.hook is not None:
            self.hook(pane, command)
        return completed()

    def pane_wait_output(
        self,
        pane: str,
        *,
        match: str | None = None,
        timeout_ms: int | None = None,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        self._call("pane", "wait-output", pane, match or "", str(timeout_ms))
        return completed(returncode=self.ready_rc)

    def pane_read(
        self, pane: str, *, source: str = "visible", timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        self._call("pane", "read", pane, source)
        return completed(self.pane_read_output)

    def pane_send_text(
        self, pane: str, text: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        self._call("pane", "send-text", pane, text)
        if self.send_text_rc == 0:
            self.sent.append((pane, text))
            if self.send_hook is not None:
                self.send_hook()
        return completed(returncode=self.send_text_rc)

    def pane_send_keys(
        self, pane: str, *keys: str, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        self._call("pane", "send-keys", pane, *keys)
        if self.send_keys_rc == 0:
            self.keys.extend((pane, key) for key in keys)
        return completed(returncode=self.send_keys_rc)

    def pane_report_agent(
        self,
        pane: str,
        *,
        source: str,
        agent: str,
        state: str,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        self._call("pane", "report-agent", pane, source, agent, state)
        self.reports.append((pane, state))
        return completed()

    def pane_release_agent(
        self, pane: str, *, source: str, agent: str, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        self._call("pane", "release-agent", pane)
        self.releases.append(pane)
        self.agents.discard(pane)
        return completed()

    def pane_close(
        self, pane: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        self._call("pane", "close", pane)
        self.panes.discard(pane)
        self.agents.discard(pane)
        return completed()

    def agent_get(
        self, target: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        self._call("agent", "get", target)
        if target not in self.agents:
            return completed(returncode=1, stderr=f"agent target {target} not found")
        if self.get_delay:
            budget = timeout
            if budget is not None and budget < self.get_delay:
                time.sleep(max(0.0, budget))
                raise subprocess.TimeoutExpired(cmd="herdr", timeout=budget)
            time.sleep(self.get_delay)
        payload = {"agent_status": self.status, "pane_id": target}
        return completed(json.dumps({"result": {"agent": payload}}))

    def agent_rename(
        self, target: str, new_target: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        self._call("agent", "rename", target, new_target)
        self.renames.append((target, new_target))
        return completed()

    def agent_read(
        self,
        target: str,
        *,
        source: str = "recent-unwrapped",
        lines: int = 40,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        self._call("agent", "read", target)
        return completed(self.pane_read_output)

    def pane_list(
        self, workspace: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        self._call("pane", "list", workspace)
        return completed(json.dumps({"result": {"panes": []}}))

    def tab_create(
        self,
        workspace: str,
        *,
        cwd: str,
        label: str,
        no_focus: bool = True,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        self._call("tab", "create", workspace, cwd)
        return completed(
            json.dumps({"result": {"tab": {"tab_id": "t1"}, "root_pane": {"pane_id": "p1"}}})
        )

    def workspace_list(self, *, timeout: float | None = None) -> subprocess.CompletedProcess[str]:
        self._call("workspace", "list")
        return completed(json.dumps({"result": {"workspaces": []}}))


@pytest.fixture
def fake() -> FakeHerdr:
    return FakeHerdr()


def client(fake: FakeHerdr) -> HerdrClient:
    return cast(HerdrClient, fake)


def place(value: str = "p1") -> Callable[[str], str]:
    def callback(cwd: str, /) -> str:
        return value

    return callback


def executor(fake: FakeHerdr | None = None) -> zcode.ZCodeExecutor:
    return zcode.ZCodeExecutor(client=client(fake) if fake is not None else None)


def zstate(paths: Paths, name: str = "w1") -> Path:
    return paths.run_dir / f"{name}.zcode"


def spawn_zcode(
    paths: Paths,
    fake: FakeHerdr,
    name: str = "w1",
    *,
    role: str = "worker",
    model: str = "",
    thinking: str = "",
    slot: str = "",
) -> str:
    return executor(fake).spawn(
        name=name,
        role=role,
        cwd=str(paths.repo),
        model=model,
        thinking=thinking,
        session="",
        slot=slot or role,
        fallback="[]",
        keep_ask_state=False,
        place=place(),
        record=spawn.record_spawn,
    )


def make_state(paths: Paths, name: str = "w1", *, pane: str = "p1") -> Path:
    state.write_role(name, "worker")
    state.write_slot(name, "worker")
    state.write_kind(name, "zcode")
    state.write_cwd(name, str(paths.repo))
    state.write_raw(name, "fallback", "[]\n")
    directive = zstate(paths, name)
    directive.mkdir(parents=True, exist_ok=True)
    (directive / "pane").write_text(f"{pane}\n", encoding="utf-8")
    return directive


def append(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload) + "\n")


def prompt_and_stop(
    directive: Path, request: Path, text: str | None, session: str = "sess", turn: str = "turn"
) -> None:
    events = directive / "events.jsonl"
    append(
        events,
        {
            "hookEventName": "UserPromptSubmit",
            "sessionId": session,
            "turnId": turn,
            "prompt": f"Read the brief in {json.dumps(str(request))} and execute it.",
        },
    )
    append(
        events,
        {
            "hookEventName": "Stop",
            "sessionId": session,
            "turnId": turn,
            "responseText": text,
            "responsePreview": "preview",
        },
    )


def log_event(directive: Path, **payload: Any) -> None:
    append(directive / "log" / "zcode-test.jsonl", dict(payload))


def settled_case(paths: Paths, name: str, text: str) -> Path:
    directive = make_state(paths, name)
    request = directive / "requests" / "01-ask.md"
    request.parent.mkdir(parents=True)
    request.write_text("Do the work.\n", encoding="utf-8")
    (directive / "request").write_text(str(request), encoding="utf-8")
    (directive / "turn").write_text("sess turn\n", encoding="utf-8")
    (directive / "settled").write_text("completed\n", encoding="utf-8")
    prompt_and_stop(directive, request, text)
    log_event(
        directive,
        level="info",
        event="turn.completed",
        status="completed",
        sessionId="sess",
        turnId="turn",
    )
    out = paths.run_dir / f"{name}-01.md"
    out.write_text("payload\n", encoding="utf-8")
    state.write_out(name, str(out))
    return directive


def test_render_provider_switches_model_and_resets_foreign_options() -> None:
    rendered = zcode.render_provider(provider_document(), "local/new", "high")
    selection = rendered["config"]["defaultModelSelection"]
    assert selection == {
        "providerId": "local",
        "modelId": "new",
        "options": {"reasoningLevel": "high"},
    }
    rules = rendered["config"]["providerConfigRules"]["providerRules"]
    assert rules[0]["config"]["api"]["headers"] == {"X-Trace": "keep"}
    assert rendered["config"]["providerOrder"] == ["local"]
    assert zcode._resolved_model(rendered) == "local/new"
    assert zcode._resolved_thinking(rendered) == "high"


def test_render_provider_keeps_options_for_the_same_model() -> None:
    document = provider_document()
    document["config"]["defaultModelSelection"]["options"] = {
        "reasoningLevel": "low",
        "extra": "keep",
    }
    same = zcode.render_provider(document, "local/base", "high")
    assert same["config"]["defaultModelSelection"] == {
        "providerId": "local",
        "modelId": "base",
        "options": {"reasoningLevel": "high", "extra": "keep"},
    }
    untouched = zcode.render_provider(document, "local/base", "")
    assert untouched["config"]["defaultModelSelection"]["options"] == {
        "reasoningLevel": "low",
        "extra": "keep",
    }
    switched = zcode.render_provider(document, "local/other", "")
    assert switched["config"]["defaultModelSelection"] == {
        "providerId": "local",
        "modelId": "other",
    }
    plain = zcode.render_provider(provider_document(), "", "")
    assert plain["config"]["defaultModelSelection"]["modelId"] == "base"
    raised = zcode.render_provider(provider_document(), "", "medium")
    assert raised["config"]["defaultModelSelection"]["options"] == {"reasoningLevel": "medium"}


def test_render_provider_treats_non_object_options_as_absent() -> None:
    document = provider_document()
    document["config"]["defaultModelSelection"]["options"] = "weird"
    switched = zcode.render_provider(document, "local/base", "high")
    assert switched["config"]["defaultModelSelection"] == {
        "providerId": "local",
        "modelId": "base",
        "options": {"reasoningLevel": "high"},
    }
    rebuilt = zcode.render_provider(document, "local/base", "")
    assert rebuilt["config"]["defaultModelSelection"] == {
        "providerId": "local",
        "modelId": "base",
    }
    untouched = zcode.render_provider(document, "", "")
    assert untouched["config"]["defaultModelSelection"]["options"] == "weird"
    changed = zcode.render_provider(document, "local/other", "")
    assert changed["config"]["defaultModelSelection"] == {
        "providerId": "local",
        "modelId": "other",
    }


def _broken(directive: str) -> Callable[[dict[str, Any]], None]:
    def apply(document: dict[str, Any]) -> None:
        block = document["config"]
        rule = block["providerConfigRules"]["providerRules"][0]
        if directive == "schema":
            document["schemaVersion"] = 2
        elif directive == "no-config":
            document.pop("config")
        elif directive == "no-rules":
            block["providerConfigRules"]["providerRules"] = []
        elif directive == "other-provider":
            rule["providerId"] = "elsewhere"
        elif directive == "oauth":
            rule["config"]["access"] = {"type": "oauth"}
        elif directive == "blank-key":
            rule["config"]["access"]["apiKey"] = "   "
        elif directive == "blank-url":
            rule["config"]["api"]["baseUrl"] = "  "
        else:  # pragma: no cover - guard against a typo in the parametrization
            raise AssertionError(directive)

    return apply


@pytest.mark.parametrize(
    "directive",
    ["schema", "no-config", "no-rules", "other-provider", "oauth", "blank-key", "blank-url"],
)
def test_render_provider_rejects_invalid_configs_without_leaking(directive: str) -> None:
    document = provider_document()
    _broken(directive)(document)
    with pytest.raises(HdError) as raised:
        zcode.render_provider(document, "local/base", "")
    assert str(raised.value) == zcode.PROVIDER_ERROR
    assert SECRET not in str(raised.value)


def test_spawn_rejects_a_malformed_provider_without_leaking(paths: Paths, fake: FakeHerdr) -> None:
    paths.provider.write_text(
        f'{{"schemaVersion":1,"apiKey":"{SECRET}"\n',
        encoding="utf-8",
    )
    with pytest.raises(HdError) as raised:
        spawn_zcode(paths, fake)
    assert str(raised.value) == zcode.PROVIDER_ERROR
    assert SECRET not in str(raised.value)
    assert fake.calls == []
    assert not zstate(paths).exists()


def test_spawn_writes_private_state_runtime_config_and_context(
    paths: Paths, fake: FakeHerdr
) -> None:
    (paths.tmp / "AGENTS.md").write_text("Parent rule: inherit me.\n", encoding="utf-8")
    (paths.repo / "AGENTS.md").write_text("Project rule: keep it brief.\n", encoding="utf-8")
    output = spawn_zcode(paths, fake, model="local/vendor/model", thinking="high")
    directive = zstate(paths)
    assert output == (
        f"spawned w1 role=worker agent=zcode pane=p1 model=local/vendor/model cwd={paths.repo}"
    )
    assert directive.stat().st_mode & 0o777 == 0o700
    provider = directive / "home" / ".zcode" / "v2" / "provider_config.json"
    assert provider.stat().st_mode & 0o777 == 0o600
    document = json.loads(provider.read_text(encoding="utf-8"))
    assert document["config"]["defaultModelSelection"] == {
        "providerId": "local",
        "modelId": "vendor/model",
        "options": {"reasoningLevel": "high"},
    }
    assert (
        document["config"]["providerConfigRules"]["providerRules"][0]["config"]["access"]["apiKey"]
        == SECRET
    )
    assert SECRET not in output

    runtime = directive / "home" / ".zcode" / "cli" / "config.json"
    assert runtime.stat().st_mode & 0o777 == 0o600
    payload = json.loads(runtime.read_text(encoding="utf-8"))
    assert payload["features"] == {
        "mcp": False,
        "subagent": False,
        "memory": False,
        "skill": False,
    }
    assert payload["memory"] == {"use": False}
    assert payload["plugins"] == {"enabled": False}
    assert payload["skills"] == {"enabled": False}
    assert payload["hooks"]["enabled"] is True
    events = payload["hooks"]["events"]
    assert sorted(events) == sorted(zcode.HOOK_EVENTS)
    entries = [entry for groups in events.values() for group in groups for entry in group["hooks"]]
    assert len(entries) == 7
    for entry in entries:
        assert entry["type"] == "process"
        assert entry["command"] == "python3"
        assert entry["args"] == [str(HOOK), str(directive)]
        assert entry["timeoutMs"] == 5000

    context = (directive / "context.md").read_text(encoding="utf-8")
    assert context.index("Parent rule") < context.index("Project rule")
    assert context.index("Project rule") < context.index("# Role: worker")
    assert context.index("# Role: worker") < context.index("## Envelope")
    assert (directive / "model").read_text(encoding="utf-8").strip() == "local/vendor/model"
    assert (directive / "thinking").read_text(encoding="utf-8").strip() == "high"
    assert "ExitPlanMode" in (directive / "disallowed").read_text(encoding="utf-8")
    assert (directive / "zcode-bin").read_text(encoding="utf-8").strip() == str(
        (paths.bin / "zcode").resolve()
    )
    assert (directive / "pane").read_text(encoding="utf-8").strip() == "p1"
    assert fake.runs[0][0] == "p1"
    assert "zcode_launch.py" in fake.runs[0][1]
    assert str(directive) in fake.runs[0][1]
    assert [call[:2] for call in fake.calls if call[:1] == ["agent"]] == [
        ["agent", "get"],
        ["agent", "rename"],
    ]
    assert fake.renames == [("p1", hd_env.target("w1"))]
    assert state.read_kind("w1") == "zcode"
    assert not (directive / "launcher-pid").exists()
    assert not (paths.repo / "zcode.json").exists()


def test_spawn_rejects_every_preflight_failure_without_a_pane(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty = paths.tmp / "empty-bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    with pytest.raises(HdError, match="zcode is not on PATH"):
        spawn_zcode(paths, fake)
    monkeypatch.setenv("PATH", f"{paths.bin}{os.pathsep}{os.environ['PATH']}")

    paths.provider.unlink()
    with pytest.raises(HdError, match="personal provider config"):
        spawn_zcode(paths, fake)
    paths.provider.write_text(json.dumps(provider_document()), encoding="utf-8")

    with pytest.raises(HdError, match="providerId/modelId"):
        spawn_zcode(paths, fake, model="noslash")

    with pytest.raises(HdError, match="no role file"):
        spawn_zcode(paths, fake, role="ghost")

    with pytest.raises(HdError, match="hd resume"):
        executor(fake).spawn(
            name="w1",
            role="worker",
            cwd=str(paths.repo),
            model="",
            thinking="",
            session=str(paths.tmp / "rollout.jsonl"),
            slot="worker",
            fallback="[]",
            keep_ask_state=False,
            place=place(),
            record=spawn.record_spawn,
        )
    assert fake.calls == []
    assert not zstate(paths).exists()


def test_spawn_rejects_an_invalid_name_before_any_herdr_call(paths: Paths, fake: FakeHerdr) -> None:
    victim = paths.cache / "herdr-delegate" / "victim.zcode"
    victim.mkdir(parents=True)
    (victim / "sentinel").write_text("keep\n", encoding="utf-8")
    with pytest.raises(HdError, match="agent name"):
        spawn_zcode(paths, fake, name="../victim")
    assert (victim / "sentinel").read_text(encoding="utf-8") == "keep\n"
    assert fake.calls == []
    with pytest.raises(HdError, match="agent name"):
        spawn_zcode(paths, fake, name="w" * 28)


def test_spawn_reports_a_tui_that_never_becomes_ready(paths: Paths, fake: FakeHerdr) -> None:
    fake.ready_rc = 1
    with pytest.raises(HdError, match="did not become ready"):
        spawn_zcode(paths, fake)


def test_spawn_reports_an_exit_during_startup(paths: Paths, fake: FakeHerdr) -> None:
    directive_holder: dict[str, Path] = {}

    def hook(pane: str, command: str) -> None:
        directive_holder["state"] = Path(command.split()[-1])
        (directive_holder["state"] / "launcher-pid").write_text("777\n", encoding="utf-8")
        (directive_holder["state"] / "launcher-exit.777").write_text(
            "pid=777 status=1\n", encoding="utf-8"
        )

    fake.hook = hook
    with pytest.raises(HdError, match="exited during startup"):
        spawn_zcode(paths, fake)


def test_resume_upgrades_bash_hooks_and_preserves_the_profile(
    paths: Paths, fake: FakeHerdr
) -> None:
    spawn_zcode(paths, fake, model="local/vendor/model", thinking="high")
    directive = zstate(paths)
    provider = directive / "home" / ".zcode" / "v2" / "provider_config.json"
    provider_before = provider.read_bytes()
    runtime = directive / "home" / ".zcode" / "cli" / "config.json"
    runtime.write_text(
        json.dumps(
            {
                "hooks": {
                    "enabled": True,
                    "events": {
                        "Stop": [
                            {
                                "hooks": [
                                    {
                                        "type": "process",
                                        "command": "bash",
                                        "args": [
                                            str(hd_env.skill_dir() / "zcode-hook"),
                                            str(directive),
                                        ],
                                        "timeoutMs": 5000,
                                    }
                                ]
                            }
                        ]
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    (directive / "db").mkdir(parents=True, exist_ok=True)
    (directive / "db" / "db.sqlite").write_text("resume db sentinel\n", encoding="utf-8")
    (directive / "log").mkdir(parents=True, exist_ok=True)
    (directive / "log" / "old.jsonl").write_text('{"event":"turn.completed"}\n', encoding="utf-8")
    append(directive / "events.jsonl", {"hookEventName": "SessionStart", "sessionId": "sess-old"})
    state.write_mark("w1", str(directive / "events.jsonl"), 1)
    for suffix in ("request", "line", "turn", "settled"):
        (directive / suffix).write_text("stale\n", encoding="utf-8")
    fake.panes = set()
    fake.agents = set()

    output = executor(fake).resume(
        "w1", cwd=None, model=None, thinking=None, place=place(), record=spawn.record_spawn
    )
    assert output == (
        f"spawned w1 role=worker agent=zcode pane=p1 model=local/vendor/model cwd={paths.repo}"
    )
    payload = json.loads(runtime.read_text(encoding="utf-8"))
    entries = [
        entry
        for groups in payload["hooks"]["events"].values()
        for group in groups
        for entry in group["hooks"]
    ]
    assert len(entries) == 7
    for entry in entries:
        assert entry["command"] == "python3"
        assert entry["args"] == [str(HOOK), str(directive)]
    assert provider.read_bytes() == provider_before
    assert (directive / "db" / "db.sqlite").read_text(encoding="utf-8") == "resume db sentinel\n"
    assert (directive / "log" / "old.jsonl").is_file()
    assert "sess-old" in (directive / "events.jsonl").read_text(encoding="utf-8")
    assert (directive / "session-id").read_text(encoding="utf-8").strip() == "sess-old"
    for suffix in ("request", "line", "turn", "settled"):
        assert not (directive / suffix).exists(), suffix
    assert state.read_mark("w1") is None
    assert (directive / "model").read_text(encoding="utf-8").strip() == "local/vendor/model"
    assert (directive / "thinking").read_text(encoding="utf-8").strip() == "high"
    assert fake.runs[-1][0] == "p1"


def test_resume_rejects_a_live_agent_and_persisted_overrides(paths: Paths, fake: FakeHerdr) -> None:
    spawn_zcode(paths, fake, model="local/vendor/model", thinking="high")
    with pytest.raises(HdError, match="is still running"):
        executor(fake).resume(
            "w1", cwd=None, model=None, thinking=None, place=place(), record=spawn.record_spawn
        )
    runs = list(fake.runs)
    fake.panes = set()
    fake.agents = set()
    with pytest.raises(HdError, match="persisted model"):
        executor(fake).resume(
            "w1",
            cwd=None,
            model="local/base",
            thinking=None,
            place=place(),
            record=spawn.record_spawn,
        )
    with pytest.raises(HdError, match="persisted thinking"):
        executor(fake).resume(
            "w1",
            cwd=None,
            model=None,
            thinking="low",
            place=place(),
            record=spawn.record_spawn,
        )
    with pytest.raises(HdError, match="no such directory"):
        executor(fake).resume(
            "w1",
            cwd=str(paths.tmp / "gone"),
            model=None,
            thinking=None,
            place=place(),
            record=spawn.record_spawn,
        )
    assert fake.runs == runs
    with pytest.raises(HdError, match="no stopped session"):
        executor(fake).resume(
            "missing", cwd=None, model=None, thinking=None, place=place(), record=spawn.record_spawn
        )


def test_resume_clears_a_stale_launcher_pid_before_launching(paths: Paths, fake: FakeHerdr) -> None:
    spawn_zcode(paths, fake)
    directive = zstate(paths)
    fake.panes = set()
    fake.agents = set()
    (directive / "launcher-pid").write_text("424242\n", encoding="utf-8")
    seen: dict[str, bool] = {}

    def hook(pane: str, command: str) -> None:
        seen["pid_file"] = (directive / "launcher-pid").exists()

    fake.hook = hook
    executor(fake).resume(
        "w1", cwd=None, model=None, thinking=None, place=place(), record=spawn.record_spawn
    )
    assert seen["pid_file"] is False


def test_resume_accepts_a_released_agent_in_a_live_pane(paths: Paths, fake: FakeHerdr) -> None:
    spawn_zcode(paths, fake, model="local/vendor/model", thinking="high")
    directive = zstate(paths)
    provider = directive / "home" / ".zcode" / "v2" / "provider_config.json"
    runtime = directive / "home" / ".zcode" / "cli" / "config.json"
    provider_before = provider.read_bytes()
    runtime_before = runtime.read_bytes()
    append(directive / "events.jsonl", {"hookEventName": "SessionStart", "sessionId": "sess-live"})
    fake.panes = {"p1"}
    fake.agents = set()
    output = executor(fake).resume(
        "w1", cwd=None, model=None, thinking=None, place=place("p2"), record=spawn.record_spawn
    )
    assert output == (
        f"spawned w1 role=worker agent=zcode pane=p2 model=local/vendor/model cwd={paths.repo}"
    )
    assert provider.read_bytes() == provider_before
    assert runtime.read_bytes() == runtime_before
    assert (directive / "pane").read_text(encoding="utf-8").strip() == "p2"
    assert (directive / "session-id").read_text(encoding="utf-8").strip() == "sess-live"
    assert fake.runs[-1][0] == "p2"


def test_resume_refuses_while_the_agent_is_registered(paths: Paths, fake: FakeHerdr) -> None:
    spawn_zcode(paths, fake)
    runs = list(fake.runs)
    fake.panes = {"p1"}
    fake.agents = {"p1"}
    with pytest.raises(HdError, match="is still running"):
        executor(fake).resume(
            "w1", cwd=None, model=None, thinking=None, place=place("p2"), record=spawn.record_spawn
        )
    assert fake.runs == runs


def test_spawn_refuses_a_live_pane_even_with_the_agent_released(
    paths: Paths, fake: FakeHerdr
) -> None:
    spawn_zcode(paths, fake)
    directive = zstate(paths)
    sentinel = directive / "sentinel"
    sentinel.write_text("keep\n", encoding="utf-8")
    fake.panes = {"p1"}
    fake.agents = set()
    with pytest.raises(HdError, match="already exists; stop it first"):
        spawn_zcode(paths, fake)
    assert sentinel.read_text(encoding="utf-8") == "keep\n"


LIFECYCLE_HERDR = """#!/usr/bin/env bash
set -u
printf '%s\\n' "$*" >> "${LIFECYCLE_CALLS}"
"""


def test_resume_after_a_real_launcher_tui_exit(paths: Paths, fake: FakeHerdr) -> None:
    spawn_zcode(paths, fake)
    directive = zstate(paths)
    command = fake.runs[-1][1]
    bin_dir = paths.tmp / "lifecycle-bin"
    bin_dir.mkdir()
    write_script(bin_dir / "herdr", LIFECYCLE_HERDR)
    calls = paths.tmp / "lifecycle.calls"
    environment = dict(os.environ)
    environment.pop("PYTHONPATH", None)
    environment.update(
        HERDR_ENV="1",
        HERDR_PANE_ID="p1",
        HERDR_BIN_PATH=str(bin_dir / "herdr"),
        LIFECYCLE_CALLS=str(calls),
    )
    launched = subprocess.run(
        ["bash", "-c", command],
        env=environment,
        cwd=str(paths.tmp),
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert launched.returncode == 0, launched.stderr
    launcher_pid = (directive / "launcher-pid").read_text(encoding="utf-8").strip()
    assert (directive / f"launcher-exit.{launcher_pid}").is_file()
    assert "pane release-agent --source llstack:zcode --agent zcode p1" in calls.read_text(
        encoding="utf-8"
    )
    fake.panes = {"p1"}
    fake.agents = set()
    output = executor(fake).resume(
        "w1", cwd=None, model=None, thinking=None, place=place("p2"), record=spawn.record_spawn
    )
    assert output.startswith("spawned w1 role=worker agent=zcode pane=p2")


def test_ctx_reads_the_private_sqlite_without_the_sqlite3_binary(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    directive = make_state(paths)
    database = directive / "db" / "db.sqlite"
    database.parent.mkdir(parents=True)
    connection = sqlite3.connect(database)
    connection.executescript(
        "CREATE TABLE model_usage (started_at INTEGER, input_tokens INTEGER);"
        "INSERT INTO model_usage VALUES (100, 120000), (200, 408484), (300, 0);"
    )
    connection.commit()
    connection.close()
    empty = paths.tmp / "no-sqlite-bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    assert shutil.which("sqlite3") is None
    assert executor(fake).ctx("w1") == "408k"
    connection = sqlite3.connect(database)
    connection.execute("DELETE FROM model_usage WHERE input_tokens > 0")
    connection.commit()
    connection.close()
    assert executor(fake).ctx("w1") == ""
    database.unlink()
    assert executor(fake).ctx("w1") == ""


def test_ctx_survives_hash_and_query_in_the_cache_path(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = paths.tmp / "cache#frag?query=1"
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    directive = hd_env.run_dir() / "w1.zcode"
    database = directive / "db" / "db.sqlite"
    database.parent.mkdir(parents=True)
    connection = sqlite3.connect(database)
    connection.executescript(
        "CREATE TABLE model_usage (started_at INTEGER, input_tokens INTEGER);"
        "INSERT INTO model_usage VALUES (100, 408000);"
    )
    connection.commit()
    connection.close()
    state.write_kind("w1", "zcode")
    adapter = executor(fake)
    assert adapter.ctx("w1") == "408k"
    assert state.agent_ctx("w1", client(fake)) == "408k"
    database.unlink()
    assert adapter.ctx("w1") == ""
    assert state.agent_ctx("w1", client(fake)) == ""
    assert not database.exists()


def test_pending_request_and_in_flight_differ(paths: Paths, fake: FakeHerdr) -> None:
    directive = make_state(paths)
    adapter = executor(fake)
    assert adapter.has_pending_request("w1") is False
    assert adapter.in_flight("w1") is False
    (directive / "request").write_text("req\n", encoding="utf-8")
    assert adapter.has_pending_request("w1") is True
    assert adapter.in_flight("w1") is True
    (directive / "settled").write_text("completed\n", encoding="utf-8")
    assert adapter.has_pending_request("w1") is True
    assert adapter.in_flight("w1") is False
    assert adapter.settled_state("w1") == "completed"


def test_exit_marker_and_log_dir_follow_the_current_launcher_pid(
    paths: Paths, fake: FakeHerdr
) -> None:
    directive = make_state(paths)
    adapter = executor(fake)
    assert adapter.exit_marker("w1") == ""
    assert adapter.log_dir("w1") == str(directive / "log")
    (directive / "launcher-pid").write_text("111\n", encoding="utf-8")
    assert adapter.exit_marker("w1") == str(directive / "launcher-exit.111")
    (directive / "launcher-pid").write_text("222\n", encoding="utf-8")
    assert adapter.exit_marker("w1") == str(directive / "launcher-exit.222")
    (directive / "launcher-pid").write_text("not-a-pid\n", encoding="utf-8")
    assert adapter.exit_marker("w1") == ""


def test_wait_turn_prefers_cancelled_over_completed_and_reports_idle(
    paths: Paths, fake: FakeHerdr
) -> None:
    directive = make_state(paths)
    request = directive / "requests" / "01-w1-01.md"
    request.parent.mkdir(parents=True)
    request.write_text("Do the work.\n", encoding="utf-8")
    (directive / "request").write_text(str(request), encoding="utf-8")
    prompt_and_stop(directive, request, "partial\nSTATUS: done")
    log_event(directive, event="turn.failed", status="cancelled", sessionId="sess", turnId="turn")
    log_event(
        directive, event="turn.completed", status="completed", sessionId="sess", turnId="turn"
    )
    fake.status = "working"
    assert executor(fake).wait_turn("w1", 2000) == "cancelled"
    assert (directive / "settled").read_text(encoding="utf-8").strip() == "cancelled"
    assert fake.reports == [("p1", "idle")]
    assert (directive / "turn").read_text(encoding="utf-8").strip() == "sess turn"
    assert (directive / "session-id").read_text(encoding="utf-8").strip() == "sess"


def test_wait_turn_reports_failed_and_no_reply(paths: Paths, fake: FakeHerdr) -> None:
    directive = make_state(paths)
    request = directive / "requests" / "01-w1-01.md"
    request.parent.mkdir(parents=True)
    request.write_text("Do the work.\n", encoding="utf-8")
    (directive / "request").write_text(str(request), encoding="utf-8")
    prompt_and_stop(directive, request, None)
    log_event(
        directive, event="turn.completed", status="completed", sessionId="sess", turnId="turn"
    )
    adapter = executor(fake)
    assert adapter.wait_turn("w1", 2000) == "no_reply"
    assert (directive / "settled").read_text(encoding="utf-8").strip() == "no_reply"
    (directive / "settled").unlink()
    log_event(directive, event="turn.failed", status="failed", sessionId="sess", turnId="turn")
    assert adapter.wait_turn("w1", 2000) == "failed"
    assert (directive / "settled").read_text(encoding="utf-8").strip() == "failed"
    assert adapter.provider_error("w1") == f"ZCode turn failed (diagnostics: {directive / 'log'})"
    assert adapter.reply_text("w1") == ""


def test_wait_turn_does_not_settle_on_a_provisional_stop(paths: Paths, fake: FakeHerdr) -> None:
    directive = make_state(paths)
    request = directive / "requests" / "01-w1-01.md"
    request.parent.mkdir(parents=True)
    request.write_text("Do the work.\n", encoding="utf-8")
    (directive / "request").write_text(str(request), encoding="utf-8")
    prompt_and_stop(directive, request, "PROVISIONAL STOP\nSTATUS: done")
    adapter = executor(fake)
    started = time.monotonic()
    assert adapter.wait_turn("w1", 150) == "timeout"
    assert time.monotonic() - started < 1.0
    assert not (directive / "settled").exists()
    assert adapter.reply_text("w1") == ""
    log_event(
        directive, event="turn.completed", status="completed", sessionId="sess", turnId="turn"
    )
    assert adapter.wait_turn("w1", 2000) == "completed"
    assert "PROVISIONAL STOP" in adapter.reply_text("w1")


def test_wait_turn_reads_the_legacy_one_line_mark(paths: Paths, fake: FakeHerdr) -> None:
    directive = make_state(paths)
    request = directive / "requests" / "01-w1-01.md"
    request.parent.mkdir(parents=True)
    request.write_text("Do the work.\n", encoding="utf-8")
    (directive / "request").write_text(str(request), encoding="utf-8")
    events = directive / "events.jsonl"
    prompt_and_stop(
        directive, request, "OLD TURN\nSTATUS: done", session="sess-old", turn="turn-old"
    )
    log_event(
        directive,
        event="turn.completed",
        status="completed",
        sessionId="sess-old",
        turnId="turn-old",
    )
    (paths.run_dir / "w1.mark").write_text(f"{events} 2\n", encoding="utf-8")
    adapter = executor(fake)
    assert adapter.wait_turn("w1", 150) == "timeout"
    assert not (directive / "settled").exists()
    prompt_and_stop(
        directive, request, "FRESH TURN\nSTATUS: done", session="sess-new", turn="turn-new"
    )
    log_event(
        directive,
        event="turn.completed",
        status="completed",
        sessionId="sess-new",
        turnId="turn-new",
    )
    assert adapter.wait_turn("w1", 2000) == "completed"
    assert "FRESH TURN" in adapter.reply_text("w1")
    assert "OLD TURN" not in adapter.reply_text("w1")


def test_wait_turn_returns_no_request_without_a_request_file(paths: Paths, fake: FakeHerdr) -> None:
    make_state(paths)
    assert executor(fake).wait_turn("w1", 100) == "no_request"


def test_wait_turn_settles_blocked_without_writing_a_verdict(paths: Paths, fake: FakeHerdr) -> None:
    directive = make_state(paths)
    (directive / "request").write_text("req\n", encoding="utf-8")
    fake.status = "blocked"
    assert executor(fake).wait_turn("w1", 500) == "blocked"
    assert not (directive / "settled").exists()


def test_wait_turn_reports_a_launcher_exit(paths: Paths, fake: FakeHerdr) -> None:
    directive = make_state(paths)
    (directive / "request").write_text("req\n", encoding="utf-8")
    (directive / "launcher-pid").write_text("555\n", encoding="utf-8")
    (directive / "launcher-exit.555").write_text("pid=555 status=1\n", encoding="utf-8")
    adapter = executor(fake)
    assert adapter.wait_turn("w1", 500) == "exited"
    assert (directive / "settled").read_text(encoding="utf-8").strip() == "exited"
    output = adapter.print_exit("w1")
    assert output.startswith("STATUS: tui_exited\n")
    assert f"marker: {directive / 'launcher-exit.555'}" in output
    assert "pid=555 status=1" in output
    assert f"diagnostics: {directive / 'log'}" in output
    assert "--- screen tail:" in output
    assert "SCREEN" in output


def test_wait_turn_bounds_a_hung_probe_by_the_deadline(paths: Paths) -> None:
    slow = FakeHerdr(get_delay=1.0)
    directive = make_state(paths)
    (directive / "request").write_text("req\n", encoding="utf-8")
    started = time.monotonic()
    assert executor(slow).wait_turn("w1", 200) == "timeout"
    elapsed = time.monotonic() - started
    assert elapsed < 0.6, elapsed
    assert not (directive / "settled").exists()


def test_dispatch_prompt_writes_the_request_sends_the_line_and_waits(
    paths: Paths, fake: FakeHerdr
) -> None:
    directive = make_state(paths)
    request = directive / "requests" / "01-w1-01.md"

    def respond() -> None:
        prompt_and_stop(directive, request, "did it\nSTATUS: done")
        log_event(
            directive, event="turn.completed", status="completed", sessionId="sess", turnId="turn"
        )

    fake.send_hook = respond
    fake.status = "working"
    verdict = executor(fake).dispatch_prompt(
        "w1", "Do the work.", timeout_ms=2000, tag="w1-01.md", no_wait=False
    )
    assert verdict == "completed"
    assert (directive / "request").read_text(encoding="utf-8") == str(request)
    assert request.is_file()
    assert request.stat().st_mode & 0o777 == 0o600
    assert request.read_text(encoding="utf-8") == "Do the work.\n"
    line = (directive / "line").read_text(encoding="utf-8")
    assert "\n" not in line
    assert json.dumps(str(request)) in line
    assert line.endswith("End with the report envelope.")
    assert fake.sent == [("p1", line)]
    assert fake.keys == [("p1", "enter")]
    assert state.read_mark("w1") == (str(directive / "events.jsonl"), 0)
    assert (directive / "settled").read_text(encoding="utf-8").strip() == "completed"


def test_dispatch_prompt_no_wait_returns_empty_without_waiting(
    paths: Paths, fake: FakeHerdr
) -> None:
    make_state(paths)

    def refuse(target: str, *, timeout: float | None = None) -> Any:
        raise AssertionError("no_wait must not poll herdr")

    fake.agent_get = refuse  # type: ignore[method-assign]
    verdict = executor(fake).dispatch_prompt(
        "w1", "Do the work.", timeout_ms=2000, tag="brief.md", no_wait=True
    )
    assert verdict == ""
    directive = zstate(paths)
    assert (directive / "requests" / "01-brief.md").is_file()
    assert fake.sent and fake.keys == [("p1", "enter")]


def test_dispatch_prompt_raises_when_the_line_cannot_be_delivered(
    paths: Paths, fake: FakeHerdr
) -> None:
    directive = make_state(paths)
    adapter = executor(fake)
    fake.send_text_rc = 1
    with pytest.raises(HdError, match="could not deliver the ZCode request"):
        adapter.dispatch_prompt("w1", "Q", timeout_ms=100, tag="t.md", no_wait=False)
    assert (directive / "request").is_file()
    fake.send_text_rc = 0
    fake.send_keys_rc = 1
    with pytest.raises(HdError, match="could not submit the ZCode request"):
        adapter.dispatch_prompt("w1", "Q", timeout_ms=100, tag="t.md", no_wait=False)
    fake.send_keys_rc = 0
    fake.panes = set()
    with pytest.raises(HdError, match="is not running"):
        adapter.dispatch_prompt("w1", "Q", timeout_ms=100, tag="t.md", no_wait=False)


def test_dispatch_prompt_numbers_request_files(paths: Paths, fake: FakeHerdr) -> None:
    directive = make_state(paths)
    adapter = executor(fake)
    for tag in ("first.md", "second.md"):
        adapter.dispatch_prompt("w1", f"{tag} body", timeout_ms=0, tag=tag, no_wait=False)
    assert sorted(entry.name for entry in (directive / "requests").iterdir()) == [
        "01-first.md",
        "02-second.md",
    ]
    assert (directive / "requests" / "01-first.md").read_text(encoding="utf-8") == "first.md body\n"


def test_save_session_keeps_the_last_hook_session(paths: Paths, fake: FakeHerdr) -> None:
    directive = make_state(paths)
    adapter = executor(fake)
    adapter.save_session("w1")
    assert not (directive / "session-id").exists()
    append(directive / "events.jsonl", {"hookEventName": "SessionStart", "sessionId": "s1"})
    append(directive / "events.jsonl", {"hookEventName": "UserPromptSubmit", "sessionId": "s2"})
    adapter.save_session("w1")
    assert (directive / "session-id").read_text(encoding="utf-8").strip() == "s2"
    assert (directive / "session-id").stat().st_mode & 0o777 == 0o600


BRIEF = """\
Goal: settle one real executor turn.
Context:
- the executor owns the request file.
Decisions:
- D1: keep the brief local.
Requirements:
- R1: the turn settles.
Removes: nothing
Traps:
- none — fixture
Acceptance:
- Seam: hd ask.
- R1: reply → settled
Scope: `src/a.txt`
Check: `test -f tracked.txt`
"""


def test_cmd_ask_settles_a_real_executor_turn(paths: Paths, fake: FakeHerdr) -> None:
    directive = make_state(paths)
    request = directive / "requests" / "01-w1-01.md"

    def respond() -> None:
        prompt_and_stop(directive, request, "did the work\nSTATUS: done")
        log_event(
            directive, event="turn.completed", status="completed", sessionId="sess", turnId="turn"
        )

    fake.send_hook = respond
    output = ask.cmd_ask(["w1", BRIEF, "--timeout", "2000"], client(fake), executor(fake))
    assert "did the work" in output
    assert "STATUS: done" in output
    assert "ctx=" in output
    assert "--- check: test -f tracked.txt" in output
    assert fake.sent and fake.keys == [("p1", "enter")]
    assert state.exists("w1", "ask-end")
    journal = paths.run_root / "journal.jsonl"
    assert journal.is_file()
    events = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()]
    assert events[-1]["agent"] == "zcode"
    assert events[-1]["status"] == "STATUS: done"


def test_two_agent_wait_completes_with_an_eighty_millisecond_probe(
    paths: Paths,
) -> None:
    slow = FakeHerdr(get_delay=0.08, status="idle")
    settled_case(paths, "a", "reply a\nSTATUS: done")
    settled_case(paths, "b", "reply b\nSTATUS: done")
    output = wait.cmd_wait(["a", "b", "--timeout", "5000"], client(slow), executor(slow))
    assert "STATUS: still_working" not in output
    assert "reply a" in output
    assert "reply b" in output
    assert output.index("=== a ===") < output.index("=== b ===")


@pytest.mark.parametrize("slice_ms", [50, None])
def test_wait_detects_a_blocked_agent_only_when_the_slice_outlasts_the_probe(
    paths: Paths, monkeypatch: pytest.MonkeyPatch, slice_ms: int | None
) -> None:
    if slice_ms is not None:
        monkeypatch.setattr(wait, "ZCODE_SLICE_MS", slice_ms)
    blocked = FakeHerdr(get_delay=0.08, status="blocked", pane_read_output="PERMISSION DIALOG\n")
    for name in ("a", "b"):
        directive = make_state(paths, name)
        (directive / "request").write_text("req\n", encoding="utf-8")
        out = paths.run_dir / f"{name}-01.md"
        out.write_text("payload\n", encoding="utf-8")
        state.write_out(name, str(out))
    output = wait.cmd_wait(["a", "b", "--timeout", "400"], client(blocked), executor(blocked))
    assert not state.exists("a", "ask-end")
    assert not state.exists("b", "ask-end")
    if slice_ms is None:
        assert output.count("STATUS: blocked_ui") == 2
        assert "PERMISSION DIALOG" in output
    else:
        assert "STATUS: blocked_ui" not in output
        assert output.count("STATUS: still_working") == 2


SIGNAL_HERDR = """#!/usr/bin/env bash
set -u
printf '%s\\n' "$$" > "${PID_DIR}/$1.$2.$$.pid"
trap '' TERM INT HUP
exec sleep 30
"""

SLOW_WAIT_HELPER = """
import sys
from hdlib.herdr import SubprocessHerdr
from hdlib.wait import cmd_wait
from hdlib.zcode import ZCodeExecutor

client = SubprocessHerdr()
cmd_wait(["a", "b", "--timeout", "30000"], client, ZCodeExecutor(client=client))
"""


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    proc = Path("/proc")
    if not proc.is_dir():
        return True
    try:
        fields = (proc / str(pid) / "stat").read_text(encoding="utf-8").split()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return len(fields) > 2 and fields[2] != "Z"


def test_sigterm_during_a_slow_wait_exits_143_without_live_children(paths: Paths) -> None:
    settled_case(paths, "a", "reply a\nSTATUS: done")
    settled_case(paths, "b", "reply b\nSTATUS: done")
    bin_dir = paths.tmp / "signal-bin"
    bin_dir.mkdir()
    write_script(bin_dir / "herdr", SIGNAL_HERDR)
    pid_dir = paths.tmp / "pids"
    pid_dir.mkdir()
    environment = dict(os.environ)
    existing = environment.get("PYTHONPATH")
    environment["PYTHONPATH"] = str(hd_env.skill_dir()) + (
        os.pathsep + existing if existing else ""
    )
    environment["PATH"] = str(bin_dir) + os.pathsep + environment["PATH"]
    environment["PID_DIR"] = str(pid_dir)
    process = subprocess.Popen(
        [sys.executable, "-c", SLOW_WAIT_HELPER],
        env=environment,
        cwd=str(paths.repo),
    )
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if len(list(pid_dir.iterdir())) >= 2:
                break
            if process.poll() is not None:
                pytest.fail(f"slow wait helper exited early: {process.returncode}")
            time.sleep(0.01)
        assert len(list(pid_dir.iterdir())) >= 2
        started = time.monotonic()
        process.send_signal(signal.SIGTERM)
        code = process.wait(timeout=5)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    elapsed = time.monotonic() - started
    assert code == 143
    assert elapsed < 1.0, elapsed
    pids = [int(path.read_text(encoding="utf-8")) for path in pid_dir.iterdir()]
    deadline = time.monotonic() + 2
    while any(_pid_alive(pid) for pid in pids) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert [pid for pid in pids if _pid_alive(pid)] == []


HOOK_HERDR = """#!/usr/bin/env bash
set -u
printf '%s\\n' "$*" >> "${HOOK_CALLS}"
if [[ -f "${HOOK_STATE}/events.jsonl" ]]; then
  cp -- "${HOOK_STATE}/events.jsonl" "${HOOK_SNAPSHOT}"
else
  : > "${HOOK_SNAPSHOT}"
fi
sleep "${HOOK_SLEEP:-0}"
exit 0
"""


def hook_environment(paths: Paths, directive: Path) -> dict[str, str]:
    bin_dir = paths.tmp / "hook-bin"
    bin_dir.mkdir(exist_ok=True)
    write_script(bin_dir / "herdr", HOOK_HERDR)
    environment = dict(os.environ)
    environment.pop("PYTHONPATH", None)
    environment.update(
        HERDR_ENV="1",
        HERDR_PANE_ID="pane-1",
        HERDR_BIN_PATH=str(bin_dir / "herdr"),
        HOOK_CALLS=str(paths.tmp / "hook.calls"),
        HOOK_SNAPSHOT=str(paths.tmp / "hook.snapshot"),
        HOOK_STATE=str(directive),
    )
    return environment


def run_hook(
    paths: Paths, directive: Path, payload: str, *, environment: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(HOOK), str(directive)],
        input=payload,
        capture_output=True,
        text=True,
        env=environment or hook_environment(paths, directive),
        cwd=str(paths.tmp),
        timeout=20,
    )


def test_hook_cli_canonicalizes_appends_before_reporting_and_prints_context(
    paths: Paths,
) -> None:
    directive = paths.tmp / "hook state dir"
    directive.mkdir()
    (directive / "context.md").write_text("# Role: worker\n\nKeep it brief.\n", encoding="utf-8")
    environment = hook_environment(paths, directive)
    result = run_hook(
        paths,
        directive,
        json.dumps({"hook_event_name": "SessionStart", "session_id": "s1", "sessionId": "s2"}),
        environment=environment,
    )
    assert result.returncode == 0
    assert result.stderr == ""
    output = json.loads(result.stdout)
    assert output == {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": "# Role: worker\n\nKeep it brief.\n",
        }
    }
    appended = (directive / "events.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(appended) == 1
    record = json.loads(appended[0])
    assert record["sessionId"] == "s2"
    assert "session_id" not in record
    assert "hook_event_name" not in record
    calls = (paths.tmp / "hook.calls").read_text(encoding="utf-8")
    assert "--state idle" in calls
    assert "--agent-session-id s2" in calls
    assert f"--agent-session-path {directive / 'events.jsonl'}" in calls
    assert "--source llstack:zcode" in calls
    snapshots = (paths.tmp / "hook.snapshot").read_text(encoding="utf-8").splitlines()
    assert json.loads(snapshots[0])["sessionId"] == "s2"


def test_hook_cli_rejects_malformed_input_without_leaking_or_reporting(paths: Paths) -> None:
    directive = paths.tmp / "hook-invalid"
    directive.mkdir()
    environment = hook_environment(paths, directive)
    bad_inputs = [
        '{"hookEventName":"SessionStart","sessionId":"s","responseText":"TOP_SECRET"',
        json.dumps({"hookEventName": "UnknownEvent", "sessionId": "s", "text": "TOP_SECRET"}),
        json.dumps({"hookEventName": "SessionStart", "text": "TOP_SECRET"}),
        json.dumps({"hookEventName": "UserPromptSubmit", "sessionId": 42}),
        json.dumps(["TOP_SECRET"]),
    ]
    for payload in bad_inputs:
        result = run_hook(paths, directive, payload, environment=environment)
        assert result.returncode == 1, payload
        assert result.stdout == ""
        assert result.stderr == "zcode-hook: invalid hook input\n"
        assert not (directive / "events.jsonl").exists()
        assert not (paths.tmp / "hook.calls").exists()
    missing = subprocess.run(
        [sys.executable, str(HOOK)],
        input="{}",
        capture_output=True,
        text=True,
        env=environment,
        cwd=str(paths.tmp),
        timeout=20,
    )
    assert missing.returncode == 1
    assert missing.stderr == "zcode-hook: invalid hook input\n"


def test_hook_cli_reports_tool_states_without_appending(paths: Paths) -> None:
    directive = paths.tmp / "hook-tools"
    directive.mkdir()
    environment = hook_environment(paths, directive)
    append(directive / "events.jsonl", {"hookEventName": "SessionStart", "sessionId": "base"})
    before = (directive / "events.jsonl").read_text(encoding="utf-8")
    cases = [
        ({"hookEventName": "PermissionRequest", "sessionId": "s"}, "blocked"),
        ({"hookEventName": "PreToolUse", "sessionId": "s"}, "working"),
        ({"hookEventName": "PostToolUse", "sessionId": "s"}, "working"),
        ({"hookEventName": "PostToolUseFailure", "sessionId": "s"}, "working"),
        ({"hook_event_name": "Stop", "session_id": "s", "responseText": "answer"}, "idle"),
    ]
    for payload, expected in cases:
        result = run_hook(paths, directive, json.dumps(payload), environment=environment)
        assert result.returncode == 0, payload
        calls = (paths.tmp / "hook.calls").read_text(encoding="utf-8").splitlines()
        assert f"--state {expected}" in calls[-1]
    assert "Stop" in (directive / "events.jsonl").read_text(encoding="utf-8")
    assert json.loads((directive / "events.jsonl").read_text(encoding="utf-8").splitlines()[0]) == {
        "hookEventName": "SessionStart",
        "sessionId": "base",
    }
    assert before in (directive / "events.jsonl").read_text(encoding="utf-8")


def test_hook_cli_skips_herdr_outside_herdr_and_keeps_the_context(
    paths: Paths,
) -> None:
    directive = paths.tmp / "hook-outside"
    directive.mkdir()
    (directive / "context.md").write_text("Role context.\n", encoding="utf-8")
    environment = hook_environment(paths, directive)
    environment.pop("HERDR_ENV")
    result = run_hook(
        paths,
        directive,
        json.dumps({"hookEventName": "SessionStart", "sessionId": "s"}),
        environment=environment,
    )
    assert result.returncode == 0
    assert json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"] == (
        "Role context.\n"
    )
    assert len((directive / "events.jsonl").read_text(encoding="utf-8").splitlines()) == 1
    assert not (paths.tmp / "hook.calls").exists()


def test_hook_cli_bounds_a_stuck_report(paths: Paths) -> None:
    directive = paths.tmp / "hook-slow"
    directive.mkdir()
    environment = hook_environment(paths, directive)
    environment["HOOK_SLEEP"] = "30"
    started = time.monotonic()
    result = run_hook(
        paths,
        directive,
        json.dumps({"hookEventName": "UserPromptSubmit", "sessionId": "s"}),
        environment=environment,
    )
    elapsed = time.monotonic() - started
    assert result.returncode == 0
    assert elapsed < 5.0, elapsed
    assert len((directive / "events.jsonl").read_text(encoding="utf-8").splitlines()) == 1


def test_hook_cli_requires_exactly_one_state_argument(paths: Paths) -> None:
    directive = paths.tmp / "hook-args"
    directive.mkdir()
    environment = hook_environment(paths, directive)
    for arguments in ([], [str(directive), str(directive)]):
        result = subprocess.run(
            [sys.executable, str(HOOK), *arguments],
            input=json.dumps({"hookEventName": "SessionStart", "sessionId": "s"}),
            capture_output=True,
            text=True,
            env=environment,
            cwd=str(paths.tmp),
            timeout=20,
        )
        assert result.returncode == 1
        assert result.stderr == "zcode-hook: invalid hook input\n"
        assert not (directive / "events.jsonl").exists()


def test_hook_cli_keeps_logging_when_herdr_fails(paths: Paths) -> None:
    directive = paths.tmp / "hook-failing"
    directive.mkdir()
    (directive / "context.md").write_text("Role context.\n", encoding="utf-8")
    environment = hook_environment(paths, directive)
    failing = write_script(
        paths.tmp / "failing-herdr",
        "#!/usr/bin/env bash\nprintf 'noise\\n'\nprintf 'error\\n' >&2\nexit 1\n",
    )
    environment["HERDR_BIN_PATH"] = str(failing)
    result = run_hook(
        paths,
        directive,
        json.dumps({"hookEventName": "SessionStart", "sessionId": "s"}),
        environment=environment,
    )
    assert result.returncode == 0
    assert result.stderr == ""
    assert json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"] == (
        "Role context.\n"
    )
    assert len((directive / "events.jsonl").read_text(encoding="utf-8").splitlines()) == 1


def test_hook_cli_prints_nothing_without_a_context_file(paths: Paths) -> None:
    directive = paths.tmp / "hook-no-context"
    directive.mkdir()
    result = run_hook(
        paths,
        directive,
        json.dumps({"hookEventName": "SessionStart", "sessionId": "s"}),
        environment=hook_environment(paths, directive),
    )
    assert result.returncode == 0
    assert result.stdout == ""
    assert len((directive / "events.jsonl").read_text(encoding="utf-8").splitlines()) == 1


def test_hook_cli_writes_private_events_under_a_permissive_umask(paths: Paths) -> None:
    directive = paths.tmp / "hook-mode"
    directive.mkdir()
    environment = hook_environment(paths, directive)
    command = (
        f"umask 000; exec {shlex.quote(sys.executable)} {shlex.quote(str(HOOK))}"
        f" {shlex.quote(str(directive))}"
    )
    first = subprocess.run(
        ["bash", "-c", command],
        input=json.dumps({"hookEventName": "UserPromptSubmit", "sessionId": "s"}),
        capture_output=True,
        text=True,
        env=environment,
        cwd=str(paths.tmp),
        timeout=20,
    )
    assert first.returncode == 0, first.stderr
    events = directive / "events.jsonl"
    assert events.stat().st_mode & 0o777 == 0o600
    events.chmod(0o644)
    second = subprocess.run(
        ["bash", "-c", command],
        input=json.dumps({"hookEventName": "Stop", "sessionId": "s", "responseText": "done"}),
        capture_output=True,
        text=True,
        env=environment,
        cwd=str(paths.tmp),
        timeout=20,
    )
    assert second.returncode == 0, second.stderr
    assert events.stat().st_mode & 0o777 == 0o600
    assert len(events.read_text(encoding="utf-8").splitlines()) == 2


LAUNCH_ZCODE = """#!/usr/bin/env bash
set -u
printf '%s\\n' "$@" > "${ZCODE_LAUNCH_DIR}/zcode.args"
{
  printf 'HOME=%s\\n' "${HOME:-}"
  printf 'USERPROFILE=%s\\n' "${USERPROFILE:-}"
  printf 'ZCODE_DATA_BASE_DIR=%s\\n' "${ZCODE_DATA_BASE_DIR:-}"
  printf 'ZCODE_PERSONAL_PROVIDER_CONFIG_FILE=%s\\n' "${ZCODE_PERSONAL_PROVIDER_CONFIG_FILE:-}"
  printf 'ZCODE_SESSION_DB_PATH=%s\\n' "${ZCODE_SESSION_DB_PATH:-}"
  printf 'ZCODE_STORAGE_DIR=%s\\n' "${ZCODE_STORAGE_DIR:-}"
  printf 'ZCODE_LOG_DIR=%s\\n' "${ZCODE_LOG_DIR:-}"
} > "${ZCODE_LAUNCH_DIR}/zcode.env"
if [[ -n "${ZCODE_STARTED:-}" ]]; then : > "${ZCODE_STARTED}"; fi
if [[ -n "${ZCODE_RELEASE:-}" ]]; then
  while [[ ! -f "${ZCODE_RELEASE}" ]]; do sleep 0.01; done
fi
exit "${ZCODE_EXIT_CODE:-0}"
"""


def launcher_state(paths: Paths, name: str = "w1") -> Path:
    directive = make_state(paths, name)
    (directive / "zcode-bin").write_text(
        str(write_script(paths.tmp / "zcode-launch-bin", LAUNCH_ZCODE)) + "\n", encoding="utf-8"
    )
    (directive / "cwd").write_text(f"{paths.repo}\n", encoding="utf-8")
    (directive / "disallowed").write_text("Agent Task\n", encoding="utf-8")
    (directive / "session-id").write_text("sess-1\n", encoding="utf-8")
    (directive / "home" / ".zcode" / "cli").mkdir(parents=True, exist_ok=True)
    (directive / "home" / ".zcode" / "cli" / "config.json").write_text("{}\n", encoding="utf-8")
    return directive


def launcher_environment(paths: Paths, pane: str = "pane-1", **extra: str) -> dict[str, str]:
    bin_dir = paths.tmp / "launcher-bin"
    bin_dir.mkdir(exist_ok=True)
    write_script(
        bin_dir / "herdr",
        '#!/usr/bin/env bash\nprintf \'%s\\n\' "$*" >> "${LAUNCH_CALLS}"\n',
    )
    environment = dict(os.environ)
    environment.pop("PYTHONPATH", None)
    environment.update(
        HERDR_ENV="1",
        HERDR_PANE_ID=pane,
        HERDR_BIN_PATH=str(bin_dir / "herdr"),
        LAUNCH_CALLS=str(paths.tmp / "launch.calls"),
        ZCODE_LAUNCH_DIR=str(paths.tmp),
    )
    environment.update(extra)
    return environment


def test_launcher_runs_zcode_with_the_private_state(paths: Paths) -> None:
    directive = launcher_state(paths)
    environment = launcher_environment(paths)
    result = subprocess.run(
        [sys.executable, str(LAUNCHER), str(directive)],
        capture_output=True,
        text=True,
        env=environment,
        cwd=str(paths.tmp),
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    arguments = (paths.tmp / "zcode.args").read_text(encoding="utf-8").splitlines()
    assert arguments == [
        "--locale",
        "en-US",
        "--mode",
        "yolo",
        "--workflow-mode",
        "disabled",
        "--cwd",
        str(paths.repo),
        "--resume",
        "sess-1",
        "--disallowed-tools",
        "Agent Task",
    ]
    exported = (paths.tmp / "zcode.env").read_text(encoding="utf-8").splitlines()
    assert f"HOME={directive / 'home'}" in exported
    assert f"USERPROFILE={directive / 'home'}" in exported
    assert f"ZCODE_DATA_BASE_DIR={directive / 'home'}" in exported
    assert (
        f"ZCODE_PERSONAL_PROVIDER_CONFIG_FILE="
        f"{directive / 'home' / '.zcode' / 'v2' / 'provider_config.json'}" in exported
    )
    assert f"ZCODE_SESSION_DB_PATH={directive / 'db' / 'db.sqlite'}" in exported
    assert f"ZCODE_STORAGE_DIR={directive / 'storage'}" in exported
    assert f"ZCODE_LOG_DIR={directive / 'log'}" in exported
    launcher_pid_file = directive / "launcher-pid"
    assert launcher_pid_file.read_text(encoding="utf-8").strip().isdigit()
    assert launcher_pid_file.stat().st_mode & 0o777 == 0o600
    marker = directive / f"launcher-exit.{(directive / 'launcher-pid').read_text().strip()}"
    assert marker.read_text(encoding="utf-8") == f"pid={marker.name.split('.')[-1]} status=0\n"
    assert marker.stat().st_mode & 0o777 == 0o600
    calls = (paths.tmp / "launch.calls").read_text(encoding="utf-8")
    assert "pane release-agent --source llstack:zcode --agent zcode pane-1" in calls


def test_launcher_skips_resume_and_disallowed_without_state(paths: Paths) -> None:
    directive = launcher_state(paths)
    (directive / "session-id").unlink()
    (directive / "disallowed").unlink()
    result = subprocess.run(
        [sys.executable, str(LAUNCHER), str(directive)],
        capture_output=True,
        text=True,
        env=launcher_environment(paths),
        cwd=str(paths.tmp),
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    arguments = (paths.tmp / "zcode.args").read_text(encoding="utf-8").splitlines()
    assert "--resume" not in arguments
    assert "--disallowed-tools" not in arguments


def test_launcher_rejects_invalid_state_directories(paths: Paths) -> None:
    missing = subprocess.run(
        [sys.executable, str(LAUNCHER)],
        capture_output=True,
        text=True,
        env=launcher_environment(paths),
        cwd=str(paths.tmp),
        timeout=20,
    )
    assert missing.returncode == 1
    assert missing.stderr == "zcode-launch: missing state directory\n"
    directive = launcher_state(paths)
    (directive / "zcode-bin").write_text("/nonexistent/zcode\n", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(LAUNCHER), str(directive)],
        capture_output=True,
        text=True,
        env=launcher_environment(paths),
        cwd=str(paths.tmp),
        timeout=20,
    )
    assert result.returncode == 1
    assert result.stderr == "zcode-launch: zcode executable is missing\n"
    assert not (directive / "launcher-pid").exists()


def test_launcher_writes_its_own_marker_when_a_late_exit_follows(
    paths: Paths,
) -> None:
    directive = launcher_state(paths)
    old_release = paths.tmp / "old.release"
    new_release = paths.tmp / "new.release"
    old = subprocess.Popen(
        [sys.executable, str(LAUNCHER), str(directive)],
        env=launcher_environment(
            paths,
            "pane-a",
            ZCODE_STARTED=str(paths.tmp / "old.started"),
            ZCODE_RELEASE=str(old_release),
            ZCODE_EXIT_CODE="7",
        ),
        cwd=str(paths.tmp),
    )
    new: subprocess.Popen[bytes] | None = None
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not (paths.tmp / "old.started").exists():
            time.sleep(0.01)
        assert (paths.tmp / "old.started").exists()
        old_pid = int((directive / "launcher-pid").read_text(encoding="utf-8"))
        assert old_pid == old.pid
        new = subprocess.Popen(
            [sys.executable, str(LAUNCHER), str(directive)],
            env=launcher_environment(
                paths,
                "pane-b",
                ZCODE_STARTED=str(paths.tmp / "new.started"),
                ZCODE_RELEASE=str(new_release),
            ),
            cwd=str(paths.tmp),
        )
        while time.monotonic() < deadline and not (paths.tmp / "new.started").exists():
            time.sleep(0.01)
        assert (paths.tmp / "new.started").exists()
        new_pid = int((directive / "launcher-pid").read_text(encoding="utf-8"))
        assert new_pid == new.pid
        adapter = executor()
        assert adapter.exit_marker("w1") == str(directive / f"launcher-exit.{new_pid}")
        assert not Path(adapter.exit_marker("w1")).exists()
        old_release.touch()
        assert old.wait(timeout=20) == 7
        marker = directive / f"launcher-exit.{old_pid}"
        assert marker.read_text(encoding="utf-8") == f"pid={old_pid} status=7\n"
        assert not (directive / f"launcher-exit.{new_pid}").exists()
        assert new.poll() is None
        calls = (paths.tmp / "launch.calls").read_text(encoding="utf-8").splitlines()
        assert "pane release-agent --source llstack:zcode --agent zcode pane-a" in calls
        assert "pane release-agent --source llstack:zcode --agent zcode pane-b" not in calls
        new_release.touch()
        assert new.wait(timeout=20) == 0
        assert (directive / f"launcher-exit.{new_pid}").read_text(
            encoding="utf-8"
        ) == f"pid={new_pid} status=0\n"
        calls = (paths.tmp / "launch.calls").read_text(encoding="utf-8").splitlines()
        assert "pane release-agent --source llstack:zcode --agent zcode pane-b" in calls
    finally:
        old_release.touch()
        new_release.touch()
        for process in (old, new):
            if process is not None and process.poll() is None:
                process.kill()
                process.wait()


def test_launcher_writes_the_marker_and_releases_on_sigterm(paths: Paths) -> None:
    directive = launcher_state(paths)
    child_pid_file = paths.tmp / "child.pid"
    script = write_script(
        paths.tmp / "slow-zcode",
        '#!/usr/bin/env bash\nprintf "%s\\n" "$$" > "${ZCODE_CHILD_PID}"\nsleep 30\n',
    )
    (directive / "zcode-bin").write_text(f"{script}\n", encoding="utf-8")
    environment = launcher_environment(paths, ZCODE_CHILD_PID=str(child_pid_file))
    process = subprocess.Popen(
        [sys.executable, str(LAUNCHER), str(directive)],
        env=environment,
        cwd=str(paths.tmp),
    )
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not child_pid_file.exists():
            time.sleep(0.01)
        assert child_pid_file.exists()
        process.send_signal(signal.SIGTERM)
        code = process.wait(timeout=10)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    assert code == 143
    marker = directive / f"launcher-exit.{process.pid}"
    assert marker.read_text(encoding="utf-8") == f"pid={process.pid} status=143\n"
    calls = (paths.tmp / "launch.calls").read_text(encoding="utf-8")
    assert "pane release-agent --source llstack:zcode --agent zcode pane-1" in calls
    child = int(child_pid_file.read_text(encoding="utf-8"))
    deadline = time.monotonic() + 2
    while _pid_alive(child) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not _pid_alive(child)


def test_launcher_reports_missing_working_directory_and_config(paths: Paths) -> None:
    directive = launcher_state(paths)
    (directive / "cwd").write_text("/nonexistent\n", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(LAUNCHER), str(directive)],
        capture_output=True,
        text=True,
        env=launcher_environment(paths),
        cwd=str(paths.tmp),
        timeout=20,
    )
    assert result.returncode == 1
    assert result.stderr == "zcode-launch: working directory is missing\n"
    (directive / "cwd").write_text(f"{paths.repo}\n", encoding="utf-8")
    (directive / "home" / ".zcode" / "cli" / "config.json").unlink()
    result = subprocess.run(
        [sys.executable, str(LAUNCHER), str(directive)],
        capture_output=True,
        text=True,
        env=launcher_environment(paths),
        cwd=str(paths.tmp),
        timeout=20,
    )
    assert result.returncode == 1
    assert result.stderr == "zcode-launch: private config is missing\n"


def test_launcher_bounds_a_stuck_release(paths: Paths) -> None:
    directive = launcher_state(paths)
    bin_dir = paths.tmp / "slow-release-bin"
    bin_dir.mkdir()
    write_script(bin_dir / "herdr", "#!/usr/bin/env bash\nsleep 30\n")
    environment = launcher_environment(paths)
    environment["HERDR_BIN_PATH"] = str(bin_dir / "herdr")
    started = time.monotonic()
    result = subprocess.run(
        [sys.executable, str(LAUNCHER), str(directive)],
        capture_output=True,
        text=True,
        env=environment,
        cwd=str(paths.tmp),
        timeout=20,
    )
    elapsed = time.monotonic() - started
    assert result.returncode == 0, result.stderr
    assert elapsed < 8.0, elapsed
    marker = [path for path in directive.glob("launcher-exit.*")]
    assert len(marker) == 1
    assert "status=0" in marker[0].read_text(encoding="utf-8")


def test_spawn_refuses_to_replace_a_live_agent(paths: Paths, fake: FakeHerdr) -> None:
    spawn_zcode(paths, fake)
    with pytest.raises(HdError, match="already exists; stop it first"):
        spawn_zcode(paths, fake)


def test_cli_main_uses_the_zcode_executor_by_default(
    paths: Paths, fake: FakeHerdr, capsys: pytest.CaptureFixture[str]
) -> None:
    cli.main(["spawn", "w1", "worker"], client=client(fake))
    captured = capsys.readouterr()
    assert captured.out.startswith("spawned w1 role=worker agent=zcode pane=p1")
    assert state.read_kind("w1") == "zcode"
    assert (zstate(paths) / "pane").read_text(encoding="utf-8").strip() == "p1"


def test_cli_main_reports_provider_errors_without_secrets(
    paths: Paths, fake: FakeHerdr, capsys: pytest.CaptureFixture[str]
) -> None:
    paths.provider.write_text(json.dumps({**provider_document(), "config": {"apiKey": SECRET}}))
    with pytest.raises(SystemExit) as raised:
        cli.main(["spawn", "w1", "worker"], client=client(fake))
    assert raised.value.code == 1
    captured = capsys.readouterr()
    assert captured.err.strip() == f"hd: {zcode.PROVIDER_ERROR}"
    assert SECRET not in captured.err
    assert fake.calls == []


def test_adapter_protocol_is_satisfied_by_the_executor(fake: FakeHerdr) -> None:
    adapter: ZCodeAdapter = executor(fake)
    assert adapter.has_pending_request("nothing") is False
    assert adapter.validate_model("local/base") is True
    assert adapter.validate_model("noslash") is False
    assert adapter.validate_model("") is True
