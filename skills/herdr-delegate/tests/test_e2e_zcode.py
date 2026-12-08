"""Subprocess-level ports of the ZCode and ZCode hook Bash cases.

Every test drives the real ``hd``, ``zcode-hook`` and ``zcode-launch``
executables with the Python fake ``herdr``/``pi`` CLIs, a Python ``zcode``
stub and Python event-file writers. The docstring of each test names the
legacy ``run_case`` it replaces:

* ``test_zcode.sh``: 35 cases, names preserved
* ``test_zcode_hook.sh``: 6 cases, names preserved

The coverage map lives in the issue payload; the ask/gate/error/wait ports live
in ``test_e2e_ask_gates.py`` and the cross-skill template case in
``tests/test_cross_skill.py``.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from conftest import HdEnv, Run, wait_for

SKILL = Path(__file__).resolve().parents[1]
HOOK = SKILL / "zcode-hook"
LAUNCHER = SKILL / "hdlib" / "zcode_launch.py"
HOOK_MODULE = SKILL / "hdlib" / "zcode_hook.py"
PROVIDER_SECRET = "TOP_SECRET_PROVIDER_KEY"

ZCODE_STUB = """import json
import os
import sys
from pathlib import Path

fake = Path(os.environ["FAKE_DIR"])
with (fake / "zcode.args").open("a", encoding="utf-8") as handle:
    handle.write(json.dumps(sys.argv[1:]) + "\\n")
lines = [
    f"{name}={os.environ.get(name, '')}"
    for name in (
        "PWD",
        "HOME",
        "USERPROFILE",
        "ZCODE_DATA_BASE_DIR",
        "ZCODE_SESSION_DB_PATH",
        "ZCODE_STORAGE_DIR",
        "ZCODE_LOG_DIR",
    )
]
with (fake / "zcode.env").open("a", encoding="utf-8") as handle:
    handle.write("\\n".join(lines) + "\\n")
"""

HERDR_SHIM = """import os
import shutil
import sys
from pathlib import Path

fake = Path(os.environ["FAKE_DIR"])
fake.mkdir(parents=True, exist_ok=True)
with (fake / "calls.log").open("a", encoding="utf-8") as handle:
    handle.write("\\t".join(sys.argv[1:]) + "\\n")
state = os.environ.get("HOOK_STATE")
if state:
    events = Path(state) / "events.jsonl"
    target = fake / "events.at-report"
    if events.is_file():
        shutil.copyfile(events, target)
    else:
        target.write_text("", encoding="utf-8")
sys.stdout.write("fake herdr noise\\n")
sys.stderr.write("fake herdr error\\n")
if os.environ.get("FAKE_HERDR_FAIL") == "1":
    raise SystemExit(1)
"""


def provider_document() -> dict[str, object]:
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
                            "access": {"type": "api-key", "apiKey": PROVIDER_SECRET},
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


def write_stub(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return path


def zcode_setup(env: HdEnv, provider: Path | None = None) -> Path:
    target = provider or env.root / "provider.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(provider_document(), separators=(",", ":")), encoding="utf-8")
    binary = env.root / "bin" / "zcode"
    write_stub(binary, ZCODE_STUB)
    prefix = str(binary.parent)
    current = env.env["PATH"]
    if not current.startswith(prefix + os.pathsep):
        env.env["PATH"] = os.pathsep.join([prefix, current])
    env.env["ZCODE_PERSONAL_PROVIDER_CONFIG_FILE"] = str(target)
    env.write_config({"default": {"harness": "zcode", "model": "local/base"}})
    return target


def spawn(env: HdEnv, name: str, role: str = "worker", *extra: str) -> Run:
    result = env.hd("spawn", name, role, *extra)
    assert result.returncode == 0, result.output
    return result


def ask(env: HdEnv, name: str, brief: str, *extra: str) -> Run:
    result = env.hd("ask", name, brief, *extra)
    assert result.returncode == 0, result.output
    return result


def zstate(env: HdEnv, name: str = "w1") -> Path:
    return env.state_file(f"{name}.zcode")


def zc_pane(env: HdEnv, name: str = "w1") -> str:
    return (zstate(env, name) / "pane").read_text(encoding="utf-8").strip()


def read_json(path: Path) -> dict[str, Any]:
    value: object = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    return value


def zc_event(state: Path, record: dict[str, object]) -> None:
    with (state / "events.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")


def zc_log(state: Path, record: dict[str, object]) -> None:
    directory = state / "log"
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "zcode-test.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")


def zc_prompt_event(state: Path, session: str, turn: str, text: str) -> None:
    zc_event(
        state,
        {
            "hookEventName": "UserPromptSubmit",
            "sessionId": session,
            "turnId": turn,
            "prompt": text,
            "cwd": "/tmp",
            "mode": "yolo",
            "timestamp": "2026-01-01T00:00:00Z",
        },
    )


def zc_stop_event(state: Path, session: str, turn: str, text: str) -> None:
    zc_event(
        state,
        {
            "hookEventName": "Stop",
            "sessionId": session,
            "turnId": turn,
            "responseText": text,
            "responsePreview": "preview",
            "stopHookActive": False,
            "toolCallCount": 1,
            "cwd": "/tmp",
            "mode": "yolo",
            "timestamp": "2026-01-01T00:00:01Z",
        },
    )


def zc_completed_log(state: Path, session: str, turn: str) -> None:
    zc_log(
        state,
        {
            "level": "info",
            "event": "turn.completed",
            "module": "core.runtime",
            "status": "completed",
            "sessionId": session,
            "turnId": turn,
            "message": "Turn completed",
        },
    )


def zc_failed_log(state: Path, session: str, turn: str, status: str, message: str) -> None:
    zc_log(
        state,
        {
            "level": "error",
            "event": "turn.failed",
            "module": "core.runtime",
            "status": status,
            "sessionId": session,
            "turnId": turn,
            "message": "Turn failed",
            "error": {"name": "Error", "message": message},
        },
    )


def zc_report(env: HdEnv, pane: str, pane_state: str) -> None:
    env.herdr(
        "pane",
        "report-agent",
        "--source",
        "llstack:zcode",
        "--agent",
        "zcode",
        "--state",
        pane_state,
        pane,
    )


def on_enter(env: HdEnv, body: str) -> None:
    env.hook("on-enter", body)


def send_count(env: HdEnv, pane: str) -> int:
    path = env.fake / "panes" / pane / "send-count"
    if not path.is_file():
        return 0
    return int(path.read_text(encoding="utf-8"))


def mode_of(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def idle_after_first_send(env: HdEnv) -> None:
    sends = 0
    found = False
    for call in env.calls_matching("pane"):
        if call[:2] == ["pane", "send-text"]:
            sends += 1
        if call[:2] == ["pane", "report-agent"]:
            for index, value in enumerate(call):
                if (
                    value == "--state"
                    and index + 1 < len(call)
                    and call[index + 1] == "idle"
                    and sends == 1
                ):
                    found = True
    assert found, "no idle report after the first failed turn"


def run_launcher(env: HdEnv, pane: str, *, cwd: Path | None = None, **overrides: str | None) -> int:
    command = (env.fake / "panes" / pane / "run").read_text(encoding="utf-8")
    values: dict[str, str | None] = {"HERDR_PANE_ID": pane}
    values.update(overrides)
    completed = subprocess.run(
        ["bash", "-c", command],
        cwd=str(cwd or env.repo),
        env=env.child_env(values),
        capture_output=True,
        text=True,
    )
    return completed.returncode


def journal_entry(env: HdEnv) -> dict[str, object]:
    entries = env.journal_entries("ask")
    assert entries
    return entries[-1]


# --- test_zcode.sh ---------------------------------------------------------


def test_zcode_invalid_name(hd_env: HdEnv) -> None:
    """run_case zcode_invalid_name (test_zcode.sh)."""
    zcode_setup(hd_env)
    victim = hd_env.run_root / "victim.zcode"
    victim.mkdir(parents=True)
    (victim / "sentinel").write_text("keep\n", encoding="utf-8")
    result = hd_env.hd("spawn", "../victim", "worker")
    assert result.returncode == 1
    assert (victim / "sentinel").exists()
    assert "agent name" in result.output
    assert all(call[:2] == ["pane", "process-info"] for call in hd_env.calls())


def test_zcode_spawn_tui(hd_env: HdEnv) -> None:
    """run_case zcode_spawn_tui (test_zcode.sh)."""
    provider = zcode_setup(hd_env)
    (hd_env.root / "AGENTS.md").write_text("Parent rule: inherit me.\n", encoding="utf-8")
    (hd_env.repo / "AGENTS.md").write_text("Project rule: keep it brief.\n", encoding="utf-8")
    hd_env.write_config(
        {"default": {"harness": "zcode", "model": "local/vendor/model", "thinking": "high"}}
    )
    source_before = provider.read_text(encoding="utf-8")
    caller = {name: hd_env.env.get(name) for name in ("HOME", "ZCODE_DATA_BASE_DIR")}
    spawned = spawn(hd_env, "w1")
    for name, value in caller.items():
        assert hd_env.env.get(name) == value
    assert os.access(SKILL / "zcode-launch", os.X_OK)
    assert "spawned w1 role=worker agent=zcode" in spawned.output
    assert PROVIDER_SECRET not in spawned.output

    state = zstate(hd_env)
    pane = zc_pane(hd_env)
    assert mode_of(state) == 0o700
    private = state / "home" / ".zcode" / "v2" / "provider_config.json"
    assert mode_of(private) == 0o600
    assert provider.read_text(encoding="utf-8") == source_before
    document = read_json(private)
    config = document["config"]
    assert isinstance(config, dict)
    assert config["defaultModelSelection"] == {
        "providerId": "local",
        "modelId": "vendor/model",
        "options": {"reasoningLevel": "high"},
    }
    rules = config["providerConfigRules"]
    assert isinstance(rules, dict)
    rule = rules["providerRules"][0]
    assert rule["config"]["api"]["headers"]["X-Trace"] == "keep"
    assert config["providerOrder"] == ["local"]

    runtime = read_json(state / "home" / ".zcode" / "cli" / "config.json")
    assert runtime["features"] == {
        "mcp": False,
        "subagent": False,
        "memory": False,
        "skill": False,
    }
    memory = runtime["memory"]
    plugins = runtime["plugins"]
    skills = runtime["skills"]
    hooks = runtime["hooks"]
    assert isinstance(memory, dict) and memory["use"] is False
    assert isinstance(plugins, dict) and plugins["enabled"] is False
    assert isinstance(skills, dict) and skills["enabled"] is False
    assert isinstance(hooks, dict) and hooks["enabled"] is True
    events = hooks["events"]
    assert isinstance(events, dict)
    assert sorted(events) == [
        "PermissionRequest",
        "PostToolUse",
        "PostToolUseFailure",
        "PreToolUse",
        "SessionStart",
        "Stop",
        "UserPromptSubmit",
    ]
    entries = [event[0]["hooks"][0] for event in events.values()]
    assert len(entries) == 7
    for entry in entries:
        assert entry["type"] == "process"
        assert entry["command"] == "python3"
        assert entry["args"] == [str(HOOK_MODULE), str(state)]
    assert not (hd_env.repo / "zcode.json").exists()

    run = (hd_env.fake / "panes" / pane / "run").read_text(encoding="utf-8")
    assert str(LAUNCHER) in run
    assert str(state) in run
    assert "--prompt" not in run
    assert " -p " not in run
    assert "/zcode" in (state / "zcode-bin").read_text(encoding="utf-8")
    assert (state / "cwd").read_text(encoding="utf-8").strip() == str(hd_env.repo)
    disallowed = (state / "disallowed").read_text(encoding="utf-8")
    assert "Agent" in disallowed
    assert "ExitPlanMode" in disallowed

    context = (state / "context.md").read_text(encoding="utf-8").splitlines()
    assert "Parent rule: inherit me." in context
    assert "Project rule: keep it brief." in context
    assert "# Role: worker" in context
    assert "## Envelope" in context
    parent = context.index("Parent rule: inherit me.")
    project = context.index("Project rule: keep it brief.")
    role = context.index("# Role: worker")
    envelope = context.index("## Envelope")
    assert parent < project < role < envelope

    calls = (hd_env.fake / "calls.log").read_text(encoding="utf-8")
    assert "pane\trun" in calls
    assert "pane\twait-output" in calls
    assert "pane\treport-agent" in calls
    assert "agent\trename" in calls
    assert "agent\tstart" not in calls

    listed = hd_env.hd("ls")
    assert listed.returncode == 0, listed.output
    assert "w1 worker idle" in listed.output
    assert "ctx=" in listed.output
    assert "ctx=0" not in listed.output


def test_zcode_spawn_preserves_state(hd_env: HdEnv) -> None:
    """run_case zcode_spawn_preserves_state (test_zcode.sh)."""
    zcode_setup(hd_env)
    hd_env.hook(
        "on-pane-run",
        "pane = sys.argv[1]\n"
        "subprocess.run(\n"
        "    ['herdr', 'pane', 'report-agent', '--source', 'llstack:zcode',\n"
        "     '--agent', 'zcode', '--state', 'working', pane],\n"
        "    stdout=subprocess.DEVNULL,\n"
        "    stderr=subprocess.DEVNULL,\n"
        "    check=False,\n"
        ")\n",
    )
    spawn(hd_env, "w1")
    got = hd_env.herdr("agent", "get", zc_pane(hd_env))
    assert got.returncode == 0, got.stderr
    assert json.loads(got.stdout)["result"]["agent"]["agent_status"] == "working"
    assert "--state\tidle" not in (hd_env.fake / "calls.log").read_text(encoding="utf-8")


def test_zcode_model_selection(hd_env: HdEnv) -> None:
    """run_case zcode_model_selection (test_zcode.sh)."""
    zcode_setup(hd_env)
    spawn(hd_env, "w1", "worker", "--model", "local/vendor/model")
    changed = read_json(zstate(hd_env, "w1") / "home" / ".zcode" / "v2" / "provider_config.json")
    assert changed["config"]["defaultModelSelection"] == {
        "providerId": "local",
        "modelId": "vendor/model",
    }
    spawn(hd_env, "w2", "worker", "--model", "local/base")
    same = read_json(zstate(hd_env, "w2") / "home" / ".zcode" / "v2" / "provider_config.json")
    assert same["config"]["defaultModelSelection"] == {
        "providerId": "local",
        "modelId": "base",
        "options": {"reasoningLevel": "low"},
    }
    spawn(hd_env, "w3")
    default = read_json(zstate(hd_env, "w3") / "home" / ".zcode" / "v2" / "provider_config.json")
    assert default["config"]["defaultModelSelection"] == {
        "providerId": "local",
        "modelId": "base",
        "options": {"reasoningLevel": "low"},
    }


def test_zcode_roles(hd_env: HdEnv) -> None:
    """run_case zcode_roles (test_zcode.sh)."""
    zcode_setup(hd_env)
    spawn(hd_env, "sc", "scout")
    tools = (zstate(hd_env, "sc") / "disallowed").read_text(encoding="utf-8")
    assert "Agent Task AskUserQuestion EnterPlanMode ExitPlanMode" in tools
    assert "ApplyPatch" in tools
    assert "Edit" not in tools
    assert " Bash " not in tools
    spawn(hd_env, "rs", "researcher")
    research = (zstate(hd_env, "rs") / "disallowed").read_text(encoding="utf-8")
    assert "Bash Edit ApplyPatch" in research


def test_zcode_advisor_role(hd_env: HdEnv) -> None:
    zcode_setup(hd_env)
    hd_env.write_config(
        {
            "default": {"harness": "zcode", "model": "local/base"},
            "slots": {
                "advisor": {
                    "role": "advisor",
                    "harness": "zcode",
                    "model": "local/base",
                    "fallback": [],
                }
            },
        }
    )
    spawn(hd_env, "adv", "advisor")
    tools = (zstate(hd_env, "adv") / "disallowed").read_text(encoding="utf-8")
    assert "Agent Task AskUserQuestion EnterPlanMode ExitPlanMode" in tools
    assert "ApplyPatch" in tools
    assert "Edit" not in tools
    assert " Bash " not in tools


def test_zcode_reviewer_role(hd_env: HdEnv) -> None:
    """run_case zcode_reviewer_role (test_zcode.sh)."""
    zcode_setup(hd_env)
    spawn(hd_env, "rv", "reviewer")
    tools = (zstate(hd_env, "rv") / "disallowed").read_text(encoding="utf-8")
    assert "ApplyPatch" in tools
    assert "Edit" not in tools
    assert " Bash " not in tools


def usage_database(state: Path, rows: list[tuple[int, int]]) -> Path:
    import sqlite3

    database = state / "db" / "db.sqlite"
    database.unlink(missing_ok=True)
    connection = sqlite3.connect(database)
    try:
        connection.execute("CREATE TABLE model_usage (started_at INTEGER, input_tokens INTEGER)")
        connection.executemany("INSERT INTO model_usage VALUES (?, ?)", rows)
        connection.commit()
    finally:
        connection.close()
    return database


def sqlite_free_path(env: HdEnv) -> str:
    narrow = env.path_without("sqlite3")
    for directory in narrow.split(os.pathsep):
        assert not (Path(directory) / "sqlite3").exists(), directory
    return narrow


def test_zcode_ctx_model_usage(hd_env: HdEnv) -> None:
    """run_case zcode_ctx_model_usage (test_zcode.sh)."""
    zcode_setup(hd_env)
    spawn(hd_env, "w1")
    state = zstate(hd_env)
    usage_database(state, [(100, 120000), (200, 408484), (300, 0)])
    narrow = sqlite_free_path(hd_env)
    hd_env.env["PATH"] = narrow

    listed = hd_env.hd("ls")
    assert listed.returncode == 0, listed.output
    assert "ctx=408k" in listed.output

    on_enter(
        hd_env,
        "pane = sys.argv[1]\n"
        "state = zstate('w1')\n"
        "event(state, {\n"
        "    'hookEventName': 'UserPromptSubmit',\n"
        "    'sessionId': 'sess-ctx',\n"
        "    'turnId': 'turn-ctx',\n"
        "    'prompt': (state / 'line').read_text(encoding='utf-8').strip(),\n"
        "})\n"
        "event(state, {\n"
        "    'hookEventName': 'Stop',\n"
        "    'sessionId': 'sess-ctx',\n"
        "    'turnId': 'turn-ctx',\n"
        "    'responseText': 'did it\\nSTATUS: done',\n"
        "    'responsePreview': 'did it',\n"
        "    'stopHookActive': False,\n"
        "    'toolCallCount': 1,\n"
        "    'cwd': '/tmp',\n"
        "    'mode': 'yolo',\n"
        "    'timestamp': '2026-01-01T00:00:01Z',\n"
        "})\n"
        "log(state, {\n"
        "    'level': 'info',\n"
        "    'event': 'turn.completed',\n"
        "    'module': 'core.runtime',\n"
        "    'status': 'completed',\n"
        "    'sessionId': 'sess-ctx',\n"
        "    'turnId': 'turn-ctx',\n"
        "})\n"
        "report(pane, 'idle')\n",
    )
    answered = ask(hd_env, "w1", "Do the work.")
    assert "ctx=408k" in answered.output

    result = hd_env.hd("result", "w1")
    assert result.returncode == 0, result.output
    assert "ctx=408k" in result.output
    assert journal_entry(hd_env)["ctx"] == "408k"


def test_zcode_ctx_empty(hd_env: HdEnv) -> None:
    """run_case zcode_ctx_empty (test_zcode.sh)."""
    zcode_setup(hd_env)
    spawn(hd_env, "w1")
    state = zstate(hd_env)
    usage_database(state, [(300, 0)])
    listed = hd_env.hd("ls")
    assert "ctx= model=" in listed.output
    assert "ctx=0" not in listed.output
    hd_env.env["PATH"] = sqlite_free_path(hd_env)
    without = hd_env.hd("ls")
    assert "ctx= model=" in without.output
    assert "ctx=0" not in without.output


def test_zcode_spawn_failure(hd_env: HdEnv) -> None:
    """run_case zcode_spawn_failure (test_zcode.sh)."""
    zcode_setup(hd_env)
    hd_env.hook(
        "on-pane-run",
        "pane = sys.argv[1]\n"
        "directory = Path(os.environ['FAKE_DIR']) / 'panes' / pane\n"
        "directory.mkdir(parents=True, exist_ok=True)\n"
        "(directory / 'fail-ready').touch()\n",
    )
    failed = hd_env.hd("spawn", "w1", "worker")
    assert failed.returncode == 1
    assert "did not become ready" in failed.output
    assert "SCREEN TAIL" in failed.output
    assert "spawned w1" not in failed.output


def test_zcode_preflight(hd_env: HdEnv) -> None:
    """run_case zcode_preflight (test_zcode.sh)."""
    zcode_setup(hd_env)
    hd_env.env["PATH"] = hd_env.path_without("zcode")
    missing = hd_env.hd("spawn", "w1", "worker")
    assert missing.returncode == 1
    assert "zcode is not on PATH" in missing.output
    assert hd_env.pane_calls() == 0

    zcode_setup(hd_env)
    provider = Path(hd_env.env["ZCODE_PERSONAL_PROVIDER_CONFIG_FILE"])
    provider.unlink()
    absent = hd_env.hd("spawn", "w1", "worker")
    assert absent.returncode == 1
    assert "personal provider config" in absent.output
    assert hd_env.pane_calls() == 0

    zcode_setup(hd_env)
    bad_model = hd_env.hd("spawn", "w1", "worker", "--model", "noslash")
    assert bad_model.returncode == 1
    assert "providerId/modelId" in bad_model.output
    assert hd_env.pane_calls() == 0

    zcode_setup(hd_env)
    hd_env.write_config(
        {
            "default": {"harness": "zcode", "model": "local/base"},
            "slots": {"ghost": {"role": "no-such-role"}},
        }
    )
    bad_role = hd_env.hd("spawn", "w1", "ghost")
    assert bad_role.returncode == 1
    assert "no role file" in bad_role.output
    assert hd_env.pane_calls() == 0

    zcode_setup(hd_env)
    escape = hd_env.hd("spawn", "w1", "../SKILL")
    assert escape.returncode == 1
    assert hd_env.pane_calls() == 0

    zcode_setup(hd_env)
    provider.write_text('{"schemaVersion":1,"apiKey":"' + PROVIDER_SECRET + '"\n', encoding="utf-8")
    malformed = hd_env.hd("spawn", "w1", "worker")
    assert malformed.returncode == 1
    assert PROVIDER_SECRET not in malformed.output
    assert hd_env.pane_calls() == 0

    mutations: list[Callable[[dict[str, Any]], None]] = [
        lambda data: data["config"]["providerConfigRules"].update({"providerRules": []}),
        lambda data: data["config"]["providerConfigRules"]["providerRules"][0].update(
            {"providerId": "elsewhere"}
        ),
        lambda data: data["config"]["providerConfigRules"]["providerRules"][0]["config"].update(
            {"access": {"type": "oauth"}}
        ),
        lambda data: data["config"]["providerConfigRules"]["providerRules"][0]["config"][
            "access"
        ].update({"apiKey": "   "}),
    ]
    for mutate in mutations:
        zcode_setup(hd_env)
        data = read_json(provider)
        mutate(data)
        provider.write_text(json.dumps(data), encoding="utf-8")
        refused = hd_env.hd("spawn", "w1", "worker")
        assert refused.returncode == 1
        assert "API-key" in refused.output
        assert hd_env.pane_calls() == 0

    zcode_setup(hd_env)
    foreign = hd_env.hd("spawn", "w1", "worker", "--session", str(hd_env.root / "rollout.jsonl"))
    assert foreign.returncode == 1
    assert "hd resume" in foreign.output
    assert hd_env.pane_calls() == 0


def test_zcode_ask_request(hd_env: HdEnv) -> None:
    """run_case zcode_ask_request (test_zcode.sh)."""
    zcode_setup(hd_env)
    spawn(hd_env, "w1")
    state = zstate(hd_env)
    on_enter(
        hd_env,
        "pane = sys.argv[1]\n"
        "state = zstate('w1')\n"
        "Path('src').mkdir(exist_ok=True)\n"
        "Path('src/b.txt').write_text('b\\n', encoding='utf-8')\n"
        "request = (state / 'request').read_text(encoding='utf-8').strip()\n"
        "values = [\n"
        "    line[len('OUTPUT_FILE: '):]\n"
        "    for line in Path(request).read_text(encoding='utf-8').splitlines()\n"
        "    if line.startswith('OUTPUT_FILE: ')\n"
        "]\n"
        "Path(values[-1]).parent.mkdir(parents=True, exist_ok=True)\n"
        "Path(values[-1]).write_text('payload\\n', encoding='utf-8')\n"
        "line = (state / 'line').read_text(encoding='utf-8').strip()\n"
        "event(state, {'hookEventName': 'UserPromptSubmit', 'sessionId': 'sess-ask',\n"
        "              'turnId': 'turn-ask', 'prompt': line})\n"
        "event(state, {'hookEventName': 'Stop', 'sessionId': 'sess-ask',\n"
        "              'turnId': 'turn-ask', 'responseText': 'did it\\nSTATUS: done',\n"
        "              'responsePreview': 'did it'})\n"
        "log(state, {'level': 'info', 'event': 'turn.completed',\n"
        "            'module': 'core.runtime', 'status': 'completed',\n"
        "            'sessionId': 'sess-ask', 'turnId': 'turn-ask'})\n"
        "report(pane, 'idle')\n",
    )
    answered = ask(hd_env, "w1", "Do the work.\n\nCheck: `test -f src/b.txt`\nScope: `src/b.txt`")
    assert "did it" in answered.output
    assert "ctx=" in answered.output
    assert "ctx=0" not in answered.output
    assert "--- check: test -f src/b.txt" in answered.output
    assert "exit=0" in answered.output
    assert "--- scope: 1 changed, 0 outside Scope" in answered.output

    request = (state / "request").read_text(encoding="utf-8").strip()
    assert Path(request).is_file()
    assert mode_of(Path(request)) == 0o600
    body = Path(request).read_text(encoding="utf-8")
    assert "Do the work." in body
    assert "Check: `test -f src/b.txt`" in body
    assert "OUTPUT_FILE: " in body
    assert "Write the payload" in body
    assert mode_of(state) == 0o700

    pane = zc_pane(hd_env)
    line = (hd_env.fake / "panes" / pane / "send-text").read_text(encoding="utf-8")
    assert "\n" not in line
    assert json.dumps(request) in line
    assert "execute" in line
    assert "Do the work." not in line
    keys = (hd_env.fake / "panes" / pane / "send-keys").read_text(encoding="utf-8")
    assert "enter" in keys
    assert send_count(hd_env, pane) == 1
    assert "agent\tprompt" not in (hd_env.fake / "calls.log").read_text(encoding="utf-8")

    entry = journal_entry(hd_env)
    assert entry["agent"] == "zcode"
    assert entry["status"] == "STATUS: done"
    assert entry["check_exit"] == "0"
    payload = [
        value
        for value in [
            line[len("OUTPUT_FILE: ") :]
            for line in body.splitlines()
            if line.startswith("OUTPUT_FILE: ")
        ]
    ][-1]
    assert entry["payload"] == payload
    assert "sess-ask" in (state / "session-id").read_text(encoding="utf-8")

    result = hd_env.hd("result", "w1")
    assert result.returncode == 0, result.output
    assert "did it" in result.output
    assert "STATUS: done" in result.output
    diffed = hd_env.hd("diff", "w1")
    assert diffed.returncode == 0, diffed.output
    assert "src/b.txt" in diffed.output


def test_zcode_followup(hd_env: HdEnv) -> None:
    """run_case zcode_followup (test_zcode.sh)."""
    zcode_setup(hd_env)
    spawn(hd_env, "w1")
    state = zstate(hd_env)
    on_enter(
        hd_env,
        "pane = sys.argv[1]\n"
        "state = zstate('w1')\n"
        "count = bump('on-enter-count')\n"
        "session = 'sess-first' if count == 1 else 'sess-second'\n"
        "turn = 'turn-first' if count == 1 else 'turn-second'\n"
        "text = 'FIRST REPLY\\nSTATUS: done' if count == 1 else 'SECOND REPLY\\nSTATUS: done'\n"
        "line = (state / 'line').read_text(encoding='utf-8').strip()\n"
        "event(state, {'hookEventName': 'UserPromptSubmit', 'sessionId': session,\n"
        "              'turnId': turn, 'prompt': line})\n"
        "event(state, {'hookEventName': 'Stop', 'sessionId': session, 'turnId': turn,\n"
        "              'responseText': text, 'responsePreview': 'preview'})\n"
        "log(state, {'level': 'info', 'event': 'turn.completed', 'module': 'core.runtime',\n"
        "            'status': 'completed', 'sessionId': session, 'turnId': turn})\n"
        "report(pane, 'idle')\n",
    )
    first = ask(hd_env, "w1", "First task.")
    assert "FIRST REPLY" in first.output
    first_request = (state / "request").read_text(encoding="utf-8")
    second = ask(hd_env, "w1", "Second task.")
    assert "SECOND REPLY" in second.output
    assert "FIRST REPLY" not in second.output
    assert len((hd_env.run_root / "journal.jsonl").read_text(encoding="utf-8").splitlines()) == 2
    assert (state / "request").read_text(encoding="utf-8") != first_request
    result = hd_env.hd("result", "w1")
    assert "SECOND REPLY" in result.output
    assert "FIRST REPLY" not in result.output


def test_zcode_wait_timeout_then_wait(hd_env: HdEnv) -> None:
    """run_case zcode_wait_timeout_then_wait (test_zcode.sh)."""
    zcode_setup(hd_env)
    spawn(hd_env, "w1")
    state = zstate(hd_env)
    on_enter(
        hd_env,
        "pane = sys.argv[1]\n"
        "state = zstate('w1')\n"
        "line = (state / 'line').read_text(encoding='utf-8').strip()\n"
        "event(state, {'hookEventName': 'UserPromptSubmit', 'sessionId': 'sess-wait',\n"
        "              'turnId': 'turn-wait', 'prompt': line})\n"
        "report(pane, 'working')\n",
    )
    timed_out = ask(hd_env, "w1", "Wait on me.", "--timeout", "300")
    assert "STATUS: still_working" in timed_out.output
    assert send_count(hd_env, zc_pane(hd_env)) == 1
    zc_stop_event(state, "sess-wait", "turn-wait", "late reply\nSTATUS: done")
    zc_completed_log(state, "sess-wait", "turn-wait")
    waited = hd_env.hd("wait", "w1", "--timeout", "3000")
    assert waited.returncode == 0, waited.output
    assert "late reply" in waited.output
    assert send_count(hd_env, zc_pane(hd_env)) == 1


def test_zcode_wait_blocked(hd_env: HdEnv) -> None:
    """run_case zcode_wait_blocked (test_zcode.sh)."""
    zcode_setup(hd_env)
    spawn(hd_env, "w1")
    pane = zc_pane(hd_env)
    (hd_env.fake / "panes" / pane / "screen").write_text("PERMISSION DIALOG\n", encoding="utf-8")
    on_enter(
        hd_env,
        "pane = sys.argv[1]\n"
        "state = zstate('w1')\n"
        "line = (state / 'line').read_text(encoding='utf-8').strip()\n"
        "event(state, {'hookEventName': 'UserPromptSubmit', 'sessionId': 'sess-block',\n"
        "              'turnId': 'turn-block', 'prompt': line})\n"
        "report(pane, 'blocked')\n",
    )
    blocked = ask(hd_env, "w1", "Blocked task.", "--timeout", "300")
    assert "STATUS: blocked_ui" in blocked.output
    assert "PERMISSION DIALOG" in blocked.output
    assert send_count(hd_env, pane) == 1


def test_zcode_wait_stale_turns(hd_env: HdEnv) -> None:
    """run_case zcode_wait_stale_turns (test_zcode.sh)."""
    zcode_setup(hd_env)
    spawn(hd_env, "w1")
    state = zstate(hd_env)
    zc_prompt_event(state, "sess-old", "turn-old", "OLD REQUEST")
    zc_stop_event(state, "sess-old", "turn-old", "OLD REPLY\nSTATUS: done")
    zc_completed_log(state, "sess-old", "turn-old")
    zc_failed_log(state, "sess-old", "turn-old", "failed", PROVIDER_SECRET)
    on_enter(
        hd_env,
        "pane = sys.argv[1]\n"
        "state = zstate('w1')\n"
        "line = (state / 'line').read_text(encoding='utf-8').strip()\n"
        "event(state, {'hookEventName': 'UserPromptSubmit', 'sessionId': 'sess-now',\n"
        "              'turnId': 'turn-now', 'prompt': line})\n"
        "event(state, {'hookEventName': 'UserPromptSubmit', 'sessionId': 'sess-now',\n"
        "              'turnId': 'turn-manual', 'prompt': 'MANUAL REQUEST'})\n"
        "event(state, {'hookEventName': 'Stop', 'sessionId': 'sess-now',\n"
        "              'turnId': 'turn-manual', 'responseText': 'MANUAL REPLY\\nSTATUS: done'})\n"
        "event(state, {'hookEventName': 'Stop', 'sessionId': 'sess-other',\n"
        "              'turnId': 'turn-now', 'responseText': 'OTHER SESSION\\nSTATUS: done'})\n"
        "report(pane, 'working')\n",
    )
    stale = ask(hd_env, "w1", "Current task.", "--timeout", "300")
    assert "STATUS: still_working" in stale.output
    assert "OLD REPLY" not in stale.output
    assert "MANUAL REPLY" not in stale.output
    assert "OTHER SESSION" not in stale.output
    assert send_count(hd_env, zc_pane(hd_env)) == 1
    zc_stop_event(state, "sess-now", "turn-now", "CURRENT REPLY\nSTATUS: done")
    zc_completed_log(state, "sess-now", "turn-now")
    waited = hd_env.hd("wait", "w1", "--timeout", "3000")
    assert "CURRENT REPLY" in waited.output
    assert "OLD REPLY" not in waited.output


def test_zcode_wait_no_reply(hd_env: HdEnv) -> None:
    """run_case zcode_wait_no_reply (test_zcode.sh)."""
    zcode_setup(hd_env)
    spawn(hd_env, "w1")
    on_enter(
        hd_env,
        "pane = sys.argv[1]\n"
        "state = zstate('w1')\n"
        "line = (state / 'line').read_text(encoding='utf-8').strip()\n"
        "event(state, {'hookEventName': 'UserPromptSubmit', 'sessionId': 'sess-none',\n"
        "              'turnId': 'turn-none', 'prompt': line})\n"
        "event(state, {'hookEventName': 'Stop', 'sessionId': 'sess-none',\n"
        "              'turnId': 'turn-none', 'responsePreview': 'PREVIEW_TEXT',\n"
        "              'stopHookActive': False})\n"
        "log(state, {'level': 'info', 'event': 'turn.completed', 'module': 'core.runtime',\n"
        "            'status': 'completed', 'sessionId': 'sess-none', 'turnId': 'turn-none'})\n"
        "report(pane, 'idle')\n",
    )
    answered = ask(hd_env, "w1", "No response text.", "--timeout", "3000")
    assert "STATUS: no_reply" in answered.output
    assert "PREVIEW_TEXT" not in answered.output


def test_zcode_provider_retry(hd_env: HdEnv) -> None:
    """run_case zcode_provider_retry (test_zcode.sh)."""
    zcode_setup(hd_env)
    spawn(hd_env, "w1")
    state = zstate(hd_env)
    on_enter(
        hd_env,
        "pane = sys.argv[1]\n"
        "state = zstate('w1')\n"
        "count = bump('on-enter-count')\n"
        "line = (state / 'line').read_text(encoding='utf-8').strip()\n"
        "session = f'sess-p{count}'\n"
        "turn = f'turn-p{count}'\n"
        "event(state, {'hookEventName': 'UserPromptSubmit', 'sessionId': session,\n"
        "              'turnId': turn, 'prompt': line})\n"
        "if count == 1:\n"
        "    log(state, {'level': 'error', 'event': 'turn.failed', 'status': 'failed',\n"
        "                'sessionId': session, 'turnId': turn, 'message': 'Turn failed',\n"
        "                'error': {'name': 'Error', 'message': 'TOP_SECRET_API_RESPONSE'}})\n"
        "    report(pane, 'working')\n"
        "else:\n"
        "    event(state, {'hookEventName': 'Stop', 'sessionId': session, 'turnId': turn,\n"
        "                  'responseText': 'recovered\\nSTATUS: done'})\n"
        "    log(state, {'level': 'info', 'event': 'turn.completed', 'status': 'completed',\n"
        "                'sessionId': session, 'turnId': turn})\n"
        "    report(pane, 'idle')\n",
    )
    answered = ask(hd_env, "w1", "Retry me.", "--timeout", "3000")
    assert "recovered" in answered.output
    assert send_count(hd_env, zc_pane(hd_env)) == 2
    assert "TOP_SECRET_API_RESPONSE" not in answered.output
    idle_after_first_send(hd_env)
    requests = sorted((state / "requests").iterdir())
    retry = requests[-1]
    assert "retry" in retry.name
    retry_body = retry.read_text(encoding="utf-8")
    assert "diagnostics:" in retry_body
    assert "TOP_SECRET_API_RESPONSE" not in retry_body
    assert mode_of(retry) == 0o600
    second = (hd_env.fake / "panes" / zc_pane(hd_env) / "send-text-2").read_text(encoding="utf-8")
    assert "\n" not in second


def test_zcode_provider_failure_twice(hd_env: HdEnv) -> None:
    """run_case zcode_provider_failure_twice (test_zcode.sh)."""
    zcode_setup(hd_env)
    spawn(hd_env, "w1")
    state = zstate(hd_env)
    on_enter(
        hd_env,
        "pane = sys.argv[1]\n"
        "state = zstate('w1')\n"
        "count = bump('on-enter-count')\n"
        "line = (state / 'line').read_text(encoding='utf-8').strip()\n"
        "event(state, {'hookEventName': 'UserPromptSubmit', 'sessionId': f'sess-f{count}',\n"
        "              'turnId': f'turn-f{count}', 'prompt': line})\n"
        "log(state, {'level': 'error', 'event': 'turn.failed', 'status': 'failed',\n"
        "            'sessionId': f'sess-f{count}', 'turnId': f'turn-f{count}',\n"
        "            'message': 'Turn failed',\n"
        "            'error': {'name': 'Error', 'message': 'TOP_SECRET_API_RESPONSE'}})\n"
        "report(pane, 'working')\n",
    )
    answered = ask(hd_env, "w1", "Fail twice.", "--timeout", "3000")
    assert "STATUS: provider_error" in answered.output
    assert f"diagnostics: {state / 'log'}" in answered.output
    assert "TOP_SECRET_API_RESPONSE" not in answered.output
    assert send_count(hd_env, zc_pane(hd_env)) == 2
    idle_after_first_send(hd_env)


def test_zcode_fallback_to_pi(hd_env: HdEnv) -> None:
    """run_case zcode_fallback_to_pi (test_zcode.sh)."""
    zcode_setup(hd_env)
    (hd_env.fake / "pi-models").write_text("prov m1\n", encoding="utf-8")
    hd_env.write_config(
        {
            "default": {"harness": "zcode", "model": "local/base"},
            "slots": {"worker": {"fallback": [{"harness": "pi", "model": "prov/m1"}]}},
        }
    )
    spawn(hd_env, "w1")
    on_enter(
        hd_env,
        "pane = sys.argv[1]\n"
        "state = zstate('w1')\n"
        "count = bump('on-enter-count')\n"
        "line = (state / 'line').read_text(encoding='utf-8').strip()\n"
        "event(state, {'hookEventName': 'UserPromptSubmit', 'sessionId': f'sess-f{count}',\n"
        "              'turnId': f'turn-f{count}', 'prompt': line})\n"
        "log(state, {'level': 'error', 'event': 'turn.failed', 'status': 'failed',\n"
        "            'sessionId': f'sess-f{count}', 'turnId': f'turn-f{count}',\n"
        "            'message': 'Turn failed',\n"
        "            'error': {'name': 'Error', 'message': 'TOP_SECRET_API_RESPONSE'}})\n"
        "report(pane, 'working')\n",
    )
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "turn(session, 'moved off zcode\\nSTATUS: done')\n",
    )
    answered = ask(hd_env, "w1", "Fail twice, then switch.", "--timeout", "3000")
    assert "--- fallback: local/base → prov/m1" in answered.output
    assert "STATUS: done" in answered.output
    assert "moved off zcode" in answered.output
    agent = hd_env.state_file("w1.agent").read_text(encoding="utf-8").strip()
    assert agent == "pi"


def test_zcode_fallback_zcode_log(hd_env: HdEnv) -> None:
    """run_case zcode_fallback_zcode_log (test_zcode.sh)."""
    zcode_setup(hd_env)
    hd_env.write_config(
        {
            "default": {"harness": "zcode", "model": "local/base"},
            "slots": {"worker": {"fallback": [{"model": "local/vendor/model"}]}},
        }
    )
    spawn(hd_env, "w1")
    on_enter(
        hd_env,
        "pane = sys.argv[1]\n"
        "state = zstate('w1')\n"
        "count = bump('on-enter-count')\n"
        "line = (state / 'line').read_text(encoding='utf-8').strip()\n"
        "session = f'sess-l{count}'\n"
        "turn = f'turn-l{count}'\n"
        "event(state, {'hookEventName': 'UserPromptSubmit', 'sessionId': session,\n"
        "              'turnId': turn, 'prompt': line})\n"
        "if count < 3:\n"
        "    log(state, {'level': 'error', 'event': 'turn.failed', 'status': 'failed',\n"
        "                'sessionId': session, 'turnId': turn, 'message': 'Turn failed',\n"
        "                'error': {'name': 'Error', 'message': 'first model down'}})\n"
        "else:\n"
        "    event(state, {'hookEventName': 'Stop', 'sessionId': session, 'turnId': turn,\n"
        "                  'responseText': 'switched\\nSTATUS: done'})\n"
        "    log(state, {'level': 'info', 'event': 'turn.completed', 'status': 'completed',\n"
        "                'sessionId': session, 'turnId': turn})\n"
        "report(pane, 'working')\n",
    )
    answered = ask(hd_env, "w1", "Fail twice, then switch.", "--timeout", "3000")
    run_dir = zstate(hd_env).parent
    moved = run_dir / "w1.zcode-log-1"
    assert "--- fallback: local/base → local/vendor/model:" in answered.output
    assert str(moved) in answered.output
    assert moved.is_dir()
    assert "sess-l1" in (moved / "zcode-test.jsonl").read_text(encoding="utf-8")
    assert "STATUS: done" in answered.output


# --- test_zcode.sh (continued) ---------------------------------------------


def test_zcode_cancelled(hd_env: HdEnv) -> None:
    """run_case zcode_cancelled (test_zcode.sh)."""
    zcode_setup(hd_env)
    spawn(hd_env, "w1")
    on_enter(
        hd_env,
        "pane = sys.argv[1]\n"
        "state = zstate('w1')\n"
        "line = (state / 'line').read_text(encoding='utf-8').strip()\n"
        "event(state, {'hookEventName': 'UserPromptSubmit', 'sessionId': 'sess-cancel',\n"
        "              'turnId': 'turn-cancel', 'prompt': line})\n"
        "log(state, {'level': 'error', 'event': 'turn.failed', 'status': 'cancelled',\n"
        "            'sessionId': 'sess-cancel', 'turnId': 'turn-cancel',\n"
        "            'message': 'Turn failed'})\n"
        "report(pane, 'working')\n",
    )
    answered = ask(hd_env, "w1", "Cancel me.", "--timeout", "3000")
    assert "STATUS: cancelled" in answered.output
    assert "STATUS: provider_error" not in answered.output
    assert send_count(hd_env, zc_pane(hd_env)) == 1
    idle_after_first_send(hd_env)


def test_zcode_stop_resume(hd_env: HdEnv) -> None:
    """run_case zcode_stop_resume (test_zcode.sh)."""
    zcode_setup(hd_env)
    hd_env.write_config(
        {"default": {"harness": "zcode", "model": "local/vendor/model", "thinking": "high"}}
    )
    spawn(hd_env, "w1")
    state = zstate(hd_env)
    (state / "db" / "db.sqlite").write_text("resume db sentinel\n", encoding="utf-8")
    on_enter(
        hd_env,
        "pane = sys.argv[1]\n"
        "state = zstate('w1')\n"
        "line = (state / 'line').read_text(encoding='utf-8').strip()\n"
        "event(state, {'hookEventName': 'UserPromptSubmit', 'sessionId': 'sess-resume',\n"
        "              'turnId': 'turn-resume', 'prompt': line})\n"
        "event(state, {'hookEventName': 'Stop', 'sessionId': 'sess-resume',\n"
        "              'turnId': 'turn-resume', 'responseText': 'before stop\\nSTATUS: done',\n"
        "              'responsePreview': 'before stop'})\n"
        "log(state, {'level': 'info', 'event': 'turn.completed', 'status': 'completed',\n"
        "            'sessionId': 'sess-resume', 'turnId': 'turn-resume'})\n"
        "report(pane, 'idle')\n",
    )
    assert ask(hd_env, "w1", "Before stop.").returncode == 0
    assert "sess-resume" in (state / "session-id").read_text(encoding="utf-8")
    private = state / "home" / ".zcode" / "v2" / "provider_config.json"
    provider_before = private.read_text(encoding="utf-8")
    assert hd_env.hd("stop", "w1").returncode == 0
    resumed = hd_env.hd("resume", "w1")
    assert resumed.returncode == 0, resumed.output
    assert "spawned w1 role=worker agent=zcode" in resumed.output
    assert zstate(hd_env) == state
    assert private.read_text(encoding="utf-8") == provider_before
    assert "resume db sentinel" in (state / "db" / "db.sqlite").read_text(encoding="utf-8")
    selection = read_json(private)["config"]["defaultModelSelection"]
    assert selection["options"]["reasoningLevel"] == "high"

    assert hd_env.hd("stop", "w1").returncode == 0
    runs = len(hd_env.calls_matching("pane", "run"))
    rejected = hd_env.hd("resume", "w1", "--thinking", "low")
    assert rejected.returncode == 1
    assert "persisted" in rejected.output
    assert len(hd_env.calls_matching("pane", "run")) == runs
    rejected = hd_env.hd("resume", "w1", "--model", "other/model")
    assert rejected.returncode == 1
    assert "persisted" in rejected.output
    assert len(hd_env.calls_matching("pane", "run")) == runs
    restored = hd_env.hd("resume", "w1", "--model", "local/vendor/model", "--thinking", "high")
    assert restored.returncode == 0, restored.output

    pane = zc_pane(hd_env)
    assert run_launcher(hd_env, pane) == 0
    args = json.loads((hd_env.fake / "zcode.args").read_text(encoding="utf-8").splitlines()[-1])
    assert args[args.index("--resume") + 1] == "sess-resume"
    assert args[args.index("--locale") + 1] == "en-US"
    assert args[args.index("--mode") + 1] == "yolo"
    assert args[args.index("--workflow-mode") + 1] == "disabled"
    assert args[args.index("--cwd") + 1] == str(hd_env.repo)
    environment = (hd_env.fake / "zcode.env").read_text(encoding="utf-8")
    resolved = state.resolve()
    assert f"HOME={resolved / 'home'}" in environment
    assert f"ZCODE_SESSION_DB_PATH={resolved / 'db' / 'db.sqlite'}" in environment
    assert f"ZCODE_LOG_DIR={resolved / 'log'}" in environment
    assert f"ZCODE_STORAGE_DIR={resolved / 'storage'}" in environment
    assert "pane\trelease-agent" in (hd_env.fake / "calls.log").read_text(encoding="utf-8")


def test_zcode_resume_pre_upgrade_profile(hd_env: HdEnv) -> None:
    """run_case zcode_resume_pre_upgrade_profile (test_zcode.sh)."""
    zcode_setup(hd_env)
    spawn(hd_env, "w1")
    state = zstate(hd_env)
    config_path = state / "home" / ".zcode" / "cli" / "config.json"
    assert hd_env.hd("stop", "w1").returncode == 0
    config = read_json(config_path)
    hooks = config["hooks"]
    assert isinstance(hooks, dict)
    events = hooks["events"]
    assert isinstance(events, dict)
    for event in events:
        events[event] = [
            {
                "hooks": [
                    {
                        "type": "process",
                        "command": "bash",
                        "args": [str(SKILL / "zcode-hook"), str(state)],
                        "timeoutMs": 5000,
                    }
                ]
            }
        ]
    config_path.write_text(json.dumps(config), encoding="utf-8")
    config_path.chmod(0o600)
    seeded = read_json(config_path)["hooks"]["events"]
    bash_entries = [
        hook for value in seeded.values() for hook in value[0]["hooks"] if hook["command"] == "bash"
    ]
    assert len(bash_entries) == 7

    resumed = hd_env.hd("resume", "w1")
    assert resumed.returncode == 0, resumed.output
    assert "spawned w1 role=worker agent=zcode" in resumed.output
    upgraded = read_json(config_path)["hooks"]["events"]
    entries = [value[0]["hooks"][0] for value in upgraded.values()]
    assert len(entries) == 7
    for entry in entries:
        assert entry["command"] == "python3"
        assert entry["args"] == [str(HOOK_MODULE), str(state)]
    assert upgraded["SessionStart"][0]["hooks"][0]["command"] == "python3"
    assert upgraded["SessionStart"][0]["hooks"][0]["args"][0] == str(HOOK_MODULE)

    hook = subprocess.run(
        ["python3", str(HOOK_MODULE), str(state)],
        input='{"hookEventName":"SessionStart","sessionId":"sess-upgrade"}',
        cwd=str(hd_env.root),
        env=hd_env.child_env(),
        capture_output=True,
        text=True,
    )
    assert hook.returncode == 0, hook.stderr
    assert '"additionalContext"' in hook.stdout
    assert "sess-upgrade" in (state / "events.jsonl").read_text(encoding="utf-8")
    assert "# Role: worker" in (state / "context.md").read_text(encoding="utf-8")


def test_zcode_resume_after_tui_exit(hd_env: HdEnv) -> None:
    """run_case zcode_resume_after_tui_exit (test_zcode.sh)."""
    zcode_setup(hd_env)
    spawn(hd_env, "w1")
    state = zstate(hd_env)
    on_enter(
        hd_env,
        "pane = sys.argv[1]\n"
        "state = zstate('w1')\n"
        "line = (state / 'line').read_text(encoding='utf-8').strip()\n"
        "event(state, {'hookEventName': 'UserPromptSubmit', 'sessionId': 'sess-exit',\n"
        "              'turnId': 'turn-exit', 'prompt': line})\n"
        "event(state, {'hookEventName': 'Stop', 'sessionId': 'sess-exit',\n"
        "              'turnId': 'turn-exit', 'responseText': 'done before exit\\nSTATUS: done'})\n"
        "log(state, {'level': 'info', 'event': 'turn.completed', 'status': 'completed',\n"
        "            'sessionId': 'sess-exit', 'turnId': 'turn-exit'})\n"
        "report(pane, 'idle')\n",
    )
    assert ask(hd_env, "w1", "Finish before exit.").returncode == 0
    pane = zc_pane(hd_env)
    assert run_launcher(hd_env, pane) == 0
    pid = (state / "launcher-pid").read_text(encoding="utf-8").strip()
    assert (state / f"launcher-exit.{pid}").exists()
    resumed = hd_env.hd("resume", "w1")
    assert resumed.returncode == 0, resumed.output
    assert "spawned w1" in resumed.output
    assert zc_pane(hd_env) != pane


def test_zcode_resume_manual_session(hd_env: HdEnv) -> None:
    """run_case zcode_resume_manual_session (test_zcode.sh)."""
    zcode_setup(hd_env)
    spawn(hd_env, "w1")
    state = zstate(hd_env)
    pane = zc_pane(hd_env)
    zc_event(
        state,
        {"hookEventName": "SessionStart", "sessionId": "sess-manual", "source": "startup"},
    )
    zc_stop_event(state, "sess-manual", "turn-manual", "Manual answer")
    assert not (state / "session-id").exists()
    assert run_launcher(hd_env, pane) == 0
    resumed = hd_env.hd("resume", "w1")
    assert resumed.returncode == 0, resumed.output
    pane = zc_pane(hd_env)
    assert run_launcher(hd_env, pane, HERDR_ENV="0") == 0
    args = json.loads((hd_env.fake / "zcode.args").read_text(encoding="utf-8").splitlines()[-1])
    assert args.index("--resume") + 1 == args.index("sess-manual")
    assert args[args.index("--resume") + 1] == "sess-manual"


def test_zcode_resume_empty(hd_env: HdEnv) -> None:
    """run_case zcode_resume_empty (test_zcode.sh)."""
    zcode_setup(hd_env)
    spawn(hd_env, "w1")
    state = zstate(hd_env)
    assert hd_env.hd("stop", "w1").returncode == 0
    assert not (state / "session-id").exists()
    resumed = hd_env.hd("resume", "w1")
    assert resumed.returncode == 0, resumed.output
    pane = zc_pane(hd_env)
    assert run_launcher(hd_env, pane) == 0
    args = json.loads((hd_env.fake / "zcode.args").read_text(encoding="utf-8").splitlines()[-1])
    assert "--resume" not in args


def test_zcode_paths_quotes(hd_env: HdEnv) -> None:
    """run_case zcode_paths_quotes (test_zcode.sh)."""
    cache = hd_env.root / "cache dir's"
    work = hd_env.root / "work dir's"
    provider = hd_env.root / "provider's.json"
    cache.mkdir()
    (work / "src").mkdir(parents=True)
    assert hd_env.git("init", "-q", cwd=work).returncode == 0
    (work / "src" / "a.txt").write_text("base\n", encoding="utf-8")
    assert hd_env.git("add", "src/a.txt", cwd=work).returncode == 0
    committed = hd_env.git(
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "-qm",
        "init",
        cwd=work,
    )
    assert committed.returncode == 0, committed.stderr
    hd_env.env["XDG_CACHE_HOME"] = str(cache)
    hd_env.cache = cache
    zcode_setup(hd_env, provider)
    spawned = hd_env.hd("spawn", "w1", "worker", cwd=work)
    assert spawned.returncode == 0, spawned.output
    state = zstate(hd_env)
    pane = zc_pane(hd_env)
    on_enter(
        hd_env,
        "pane = sys.argv[1]\n"
        "state = zstate('w1')\n"
        "request = (state / 'request').read_text(encoding='utf-8').strip()\n"
        "values = [\n"
        "    line[len('OUTPUT_FILE: '):]\n"
        "    for line in Path(request).read_text(encoding='utf-8').splitlines()\n"
        "    if line.startswith('OUTPUT_FILE: ')\n"
        "]\n"
        "Path(values[-1]).parent.mkdir(parents=True, exist_ok=True)\n"
        "Path(values[-1]).write_text('payload\\n', encoding='utf-8')\n"
        "count = bump('on-enter-count')\n"
        "line = (state / 'line').read_text(encoding='utf-8').strip()\n"
        "event(state, {'hookEventName': 'UserPromptSubmit',\n"
        "              'sessionId': f'sess-quote{count}', 'turnId': f'turn-quote{count}',\n"
        "              'prompt': line})\n"
        "event(state, {'hookEventName': 'Stop', 'sessionId': f'sess-quote{count}',\n"
        "              'turnId': f'turn-quote{count}',\n"
        "              'responseText': f'quoted reply {count}\\nSTATUS: done',\n"
        "              'responsePreview': 'quoted'})\n"
        "log(state, {'level': 'info', 'event': 'turn.completed', 'status': 'completed',\n"
        "            'sessionId': f'sess-quote{count}', 'turnId': f'turn-quote{count}'})\n"
        "report(pane, 'idle')\n",
    )
    first = hd_env.hd("ask", "w1", "Quoted path task.", cwd=work)
    assert first.returncode == 0, first.output
    assert "quoted reply 1" in first.output
    request = (state / "request").read_text(encoding="utf-8").strip()
    line = (hd_env.fake / "panes" / pane / "send-text").read_text(encoding="utf-8")
    assert json.dumps(request) in line
    second = hd_env.hd("ask", "w1", "Second quoted task.", cwd=work)
    assert second.returncode == 0, second.output
    assert "quoted reply 2" in second.output
    assert "quoted reply 1" not in second.output
    mark = (state.parent / "w1.mark").read_text(encoding="utf-8").splitlines()
    assert mark[0] == str(state / "events.jsonl")
    assert mark[1] == "2"
    assert run_launcher(hd_env, pane, cwd=work) == 0


def test_zcode_spawn_fresh(hd_env: HdEnv) -> None:
    """run_case zcode_spawn_fresh (test_zcode.sh)."""
    zcode_setup(hd_env)
    spawn(hd_env, "w1")
    state = zstate(hd_env)
    on_enter(
        hd_env,
        "pane = sys.argv[1]\n"
        "state = zstate('w1')\n"
        "line = (state / 'line').read_text(encoding='utf-8').strip()\n"
        "event(state, {'hookEventName': 'UserPromptSubmit', 'sessionId': 'sess-old',\n"
        "              'turnId': 'turn-old', 'prompt': line})\n"
        "event(state, {'hookEventName': 'Stop', 'sessionId': 'sess-old',\n"
        "              'turnId': 'turn-old', 'responseText': 'old reply\\nSTATUS: done'})\n"
        "log(state, {'level': 'info', 'event': 'turn.completed', 'status': 'completed',\n"
        "            'sessionId': 'sess-old', 'turnId': 'turn-old'})\n"
        "report(pane, 'idle')\n",
    )
    assert ask(hd_env, "w1", "Old task.").returncode == 0
    assert "sess-old" in (state / "events.jsonl").read_text(encoding="utf-8")
    assert hd_env.hd("stop", "w1").returncode == 0
    spawn(hd_env, "w1")
    assert not (state / "events.jsonl").exists()
    assert not (state / "session-id").exists()
    pane = zc_pane(hd_env)
    assert run_launcher(hd_env, pane) == 0
    args = json.loads((hd_env.fake / "zcode.args").read_text(encoding="utf-8").splitlines()[-1])
    assert "--resume" not in args


def test_zcode_wait_stop_before_log(hd_env: HdEnv) -> None:
    """run_case zcode_wait_stop_before_log (test_zcode.sh)."""
    zcode_setup(hd_env)
    spawn(hd_env, "w1")
    state = zstate(hd_env)
    on_enter(
        hd_env,
        "pane = sys.argv[1]\n"
        "state = zstate('w1')\n"
        "line = (state / 'line').read_text(encoding='utf-8').strip()\n"
        "event(state, {'hookEventName': 'UserPromptSubmit', 'sessionId': 'sess-stop',\n"
        "              'turnId': 'turn-stop', 'prompt': line})\n"
        "event(state, {'hookEventName': 'Stop', 'sessionId': 'sess-stop',\n"
        "              'turnId': 'turn-stop',\n"
        "              'responseText': 'PROVISIONAL STOP\\nSTATUS: done',\n"
        "              'responsePreview': 'provisional'})\n"
        "report(pane, 'working')\n",
    )
    provisional = ask(hd_env, "w1", "Provisional stop.", "--timeout", "300")
    assert "STATUS: still_working" in provisional.output
    result = hd_env.hd("result", "w1")
    assert result.returncode == 0, result.output
    assert "STATUS: no_reply" in result.output
    assert "PROVISIONAL STOP" not in result.output
    zc_completed_log(state, "sess-stop", "turn-stop")
    waited = hd_env.hd("wait", "w1", "--timeout", "3000")
    assert waited.returncode == 0, waited.output
    assert "PROVISIONAL STOP" in waited.output
    assert send_count(hd_env, zc_pane(hd_env)) == 1


def test_zcode_wait_deadline(hd_env: HdEnv) -> None:
    """run_case zcode_wait_deadline (test_zcode.sh)."""
    zcode_setup(hd_env)
    spawn(hd_env, "w1")
    hd_env.hook("on-agent-get", "time.sleep(0.6)\n")
    on_enter(
        hd_env,
        "pane = sys.argv[1]\n"
        "state = zstate('w1')\n"
        "line = (state / 'line').read_text(encoding='utf-8').strip()\n"
        "event(state, {'hookEventName': 'UserPromptSubmit', 'sessionId': 'sess-deadline',\n"
        "              'turnId': 'turn-deadline', 'prompt': line})\n"
        "report(pane, 'working')\n",
    )
    start = time.monotonic()
    answered = hd_env.hd("ask", "w1", "Deadline task.", "--timeout", "1000")
    elapsed = time.monotonic() - start
    assert answered.returncode == 0, answered.output
    assert "STATUS: still_working" in answered.output
    assert elapsed <= 4, f"timeout used subprocess iterations: {elapsed}s for a 1s deadline"


def test_zcode_launcher_exit(hd_env: HdEnv) -> None:
    """run_case zcode_launcher_exit (test_zcode.sh)."""
    zcode_setup(hd_env)
    spawn(hd_env, "w1")
    state = zstate(hd_env)
    pane = zc_pane(hd_env)
    assert run_launcher(hd_env, pane, HERDR_ENV=None) == 0
    pid = (state / "launcher-pid").read_text(encoding="utf-8").strip()
    marker = state / f"launcher-exit.{pid}"
    assert marker.exists()
    assert "status=0" in marker.read_text(encoding="utf-8")
    answered = hd_env.hd("ask", "w1", "Exit before the hook.", "--timeout", "3000")
    assert answered.returncode == 0, answered.output
    assert "STATUS: tui_exited" in answered.output
    assert "launcher-exit" in answered.output
    assert "STATUS: still_working" not in answered.output


def blocking_stub(env: HdEnv) -> None:
    write_stub(
        env.root / "bin" / "zcode",
        "import os\n"
        "import time\n"
        "from pathlib import Path\n"
        "fake = Path(os.environ['FAKE_DIR'])\n"
        "launch = os.environ['ZCODE_TEST_LAUNCH']\n"
        "(fake / f'{launch}.started').touch()\n"
        "while not (fake / f'{launch}.release').exists():\n"
        "    time.sleep(0.01)\n",
    )


def start_launcher(env: HdEnv, pane: str, name: str) -> subprocess.Popen[str]:
    command = (env.fake / "panes" / pane / "run").read_text(encoding="utf-8")
    return subprocess.Popen(
        ["bash", "-c", command],
        cwd=str(env.repo),
        env=env.child_env({"HERDR_ENV": "0", "ZCODE_TEST_LAUNCH": name}),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


def release_launcher(env: HdEnv, process: subprocess.Popen[str], name: str) -> None:
    (env.fake / f"{name}.release").touch()
    try:
        process.communicate(timeout=30)
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate(timeout=30)


def test_zcode_stale_launcher_exit(hd_env: HdEnv) -> None:
    """run_case zcode_stale_launcher_exit (test_zcode.sh)."""
    zcode_setup(hd_env)
    blocking_stub(hd_env)
    first = spawn(hd_env, "w1")
    assert first.returncode == 0
    pane = zc_pane(hd_env)
    old = start_launcher(hd_env, pane, "old")
    new: subprocess.Popen[str] | None = None
    try:
        wait_for(hd_env.fake / "old.started")
        stopped = hd_env.hd("stop", "w1")
        assert stopped.returncode == 0, stopped.output
        resumed = hd_env.hd("resume", "w1")
        assert resumed.returncode == 0, resumed.output
        pane = zc_pane(hd_env)
        new = start_launcher(hd_env, pane, "new")
        wait_for(hd_env.fake / "new.started")
        (hd_env.fake / "old.release").touch()
        old.communicate(timeout=30)
        assert old.returncode == 0
        answered = hd_env.hd("ask", "w1", "Wait for the new TUI.", "--timeout", "100")
        assert answered.returncode == 0, answered.output
        assert "STATUS: still_working" in answered.output
        assert "STATUS: tui_exited" not in answered.output
        release_launcher(hd_env, new, "new")
        waited = hd_env.hd("wait", "w1", "--timeout", "100")
        assert "STATUS: tui_exited" in waited.output
    finally:
        release_launcher(hd_env, old, "old")
        if new is not None:
            release_launcher(hd_env, new, "new")


def test_zcode_pi_context_newline(hd_env: HdEnv) -> None:
    """run_case zcode_pi_context_newline (test_zcode.sh)."""
    project = hd_env.root / "project\nnested"
    project.mkdir(parents=True)
    (project / "AGENTS.md").write_text("Newline project rule.\n", encoding="utf-8")
    spawned = hd_env.hd("spawn", "w1", "worker", "--cwd", str(project))
    assert spawned.returncode == 0, spawned.output
    args = (hd_env.single_agent_dir() / "start.args").read_text(encoding="utf-8")
    assert f"--append-system-prompt {project}/AGENTS.md" in args


def test_zcode_pi_old_mark(hd_env: HdEnv) -> None:
    """run_case zcode_pi_old_mark (test_zcode.sh)."""
    spawn(hd_env, "w1")
    directory = hd_env.single_agent_dir()
    session = directory / "session.jsonl"
    hd_env.turn(session, "OLD STALE REPLY")
    role = hd_env.state_file("w1.role")
    (role.parent / "w1.mark").write_text(f"{session}\n1\n", encoding="utf-8")
    old = hd_env.hd("result", "w1")
    assert old.returncode == 0, old.output
    assert "STATUS: no_reply" in old.output
    assert "OLD STALE REPLY" not in old.output
    hd_env.turn(session, "ONLY FRESH REPLY")
    fresh = hd_env.hd("result", "w1")
    assert fresh.returncode == 0, fresh.output
    assert "ONLY FRESH REPLY" in fresh.output
    assert "OLD STALE REPLY" not in fresh.output


def test_zcode_ask_in_flight(hd_env: HdEnv) -> None:
    """run_case zcode_ask_in_flight (test_zcode.sh)."""
    zcode_setup(hd_env)
    spawn(hd_env, "w1")
    state = zstate(hd_env)
    on_enter(
        hd_env,
        "pane = sys.argv[1]\n"
        "state = zstate('w1')\n"
        "line = (state / 'line').read_text(encoding='utf-8').strip()\n"
        "event(state, {'hookEventName': 'UserPromptSubmit', 'sessionId': 'sess-busy',\n"
        "              'turnId': 'turn-busy', 'prompt': line})\n",
    )
    first = ask(hd_env, "w1", "First brief.", "--timeout", "300")
    assert "STATUS: still_working" in first.output
    first_request = (state / "request").read_text(encoding="utf-8")
    refused = hd_env.hd("ask", "w1", "First brief.", "--timeout", "300")
    assert refused.returncode == 1
    assert "hd wait w1" in refused.output
    assert send_count(hd_env, zc_pane(hd_env)) == 1
    assert (state / "request").read_text(encoding="utf-8") == first_request
    zc_stop_event(state, "sess-busy", "turn-busy", "late reply\nSTATUS: done")
    zc_completed_log(state, "sess-busy", "turn-busy")
    waited = hd_env.hd("wait", "w1", "--timeout", "3000")
    assert waited.returncode == 0, waited.output
    assert "late reply" in waited.output


# --- test_zcode_hook.sh ----------------------------------------------------


def hook_setup(env: HdEnv, state: Path | None = None) -> Path:
    directory = state or env.root / "state"
    directory.mkdir(parents=True, exist_ok=True)
    shim = write_stub(env.root / "bin" / "herdr", HERDR_SHIM)
    env.env["HOOK_STATE"] = str(directory)
    env.env["HERDR_BIN_PATH"] = str(shim)
    return directory


def invoke(
    env: HdEnv,
    state: Path,
    payload: str,
    *,
    cwd: Path | None = None,
    overrides: dict[str, str | None] | None = None,
) -> subprocess.CompletedProcess[str]:
    values: dict[str, str | None] = {
        "HERDR_BIN_PATH": env.env.get("HERDR_BIN_PATH"),
        "HOOK_STATE": str(state),
    }
    values.update(overrides or {})
    return subprocess.run(
        [str(HOOK), str(state)],
        input=payload,
        cwd=str(cwd or env.repo),
        env=env.child_env(values),
        capture_output=True,
        text=True,
    )


def log_json(state: Path) -> list[dict[str, Any]]:
    events = state / "events.jsonl"
    if not events.is_file():
        return []
    return [json.loads(line) for line in events.read_text(encoding="utf-8").splitlines()]


def snapshot_json(env: HdEnv) -> list[dict[str, Any]]:
    path = env.fake / "events.at-report"
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def report_states(env: HdEnv) -> list[str]:
    states: list[str] = []
    for call in env.calls_matching("pane"):
        if call[:2] != ["pane", "report-agent"]:
            continue
        for index, value in enumerate(call):
            if value == "--state" and index + 1 < len(call):
                states.append(call[index + 1])
    return states


def report_field(env: HdEnv, field: str) -> str:
    values: list[str] = []
    for call in env.calls_matching("pane"):
        if call[:2] != ["pane", "report-agent"]:
            continue
        for index, value in enumerate(call):
            if value == field and index + 1 < len(call):
                values.append(call[index + 1])
    return values[-1] if values else ""


def test_zcode_hook_session_start(hd_env: HdEnv) -> None:
    """run_case zcode_hook_session_start (test_zcode_hook.sh)."""
    state = hook_setup(hd_env)
    context = "# Role: worker\n\nProject rule: keep it brief.\n"
    (state / "context.md").write_text(context, encoding="utf-8")
    payload = (
        '{"hookEventName":"SessionStart","sessionId":"sess-1","turnId":"turn-1",'
        '"traceId":"trace-1","timestamp":"2026-01-01T00:00:00Z","cwd":"/tmp",'
        '"source":"startup"}'
    )
    result = invoke(hd_env, state, payload)
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    output = json.loads(result.stdout)
    assert output["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert output == {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": context,
        }
    }
    events = log_json(state)
    assert len(events) == 1
    event = events[0]
    assert event["hookEventName"] == "SessionStart"
    assert event["sessionId"] == "sess-1"
    assert event["turnId"] == "turn-1"
    assert event["traceId"] == "trace-1"
    assert event["source"] == "startup"
    assert len(snapshot_json(hd_env)) == 1
    assert snapshot_json(hd_env)[0]["hookEventName"] == "SessionStart"
    assert report_states(hd_env) == ["idle"]
    assert report_field(hd_env, "--source") == "llstack:zcode"
    assert report_field(hd_env, "--agent") == "zcode"
    assert report_field(hd_env, "--agent-session-id") == "sess-1"
    assert report_field(hd_env, "--agent-session-path") == str(state.resolve() / "events.jsonl")


def test_zcode_hook_prompt_stop(hd_env: HdEnv) -> None:
    """run_case zcode_hook_prompt_stop (test_zcode_hook.sh)."""
    state = hook_setup(hd_env)
    prompt = (
        '{"hookEventName":"UserPromptSubmit","sessionId":"sess-2","turnId":"turn-2",'
        '"traceId":"trace-2","timestamp":"2026-01-01T00:00:00Z","cwd":"/tmp",'
        '"prompt":"Implement the task."}'
    )
    result = invoke(hd_env, state, prompt)
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    events = log_json(state)
    assert len(events) == 1
    assert events[0]["hookEventName"] == "UserPromptSubmit"
    assert events[0]["prompt"] == "Implement the task."
    assert len(snapshot_json(hd_env)) == 1
    assert snapshot_json(hd_env)[0]["hookEventName"] == "UserPromptSubmit"
    assert report_states(hd_env) == ["working"]

    long_response = "".join(
        f"response line {index:04d}: abcdefghijklmnopqrstuvwxyz\n" for index in range(500)
    )
    assert len(long_response) > 10240
    stop = json.dumps(
        {
            "hookEventName": "Stop",
            "sessionId": "sess-2",
            "turnId": "turn-2",
            "traceId": "trace-2",
            "timestamp": "2026-01-01T00:00:01Z",
            "cwd": "/tmp",
            "responseText": long_response,
            "responsePreview": "response line 0000",
            "stopHookActive": False,
            "toolCallCount": 3,
        }
    )
    result = invoke(hd_env, state, stop)
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    assert report_states(hd_env) == ["working", "idle"]
    events = log_json(state)
    assert len(events) == 2
    assert events[1]["hookEventName"] == "Stop"
    assert events[1]["responseText"] == long_response
    assert len(events[1]["responseText"]) > 10240
    assert events[1]["responsePreview"] == "response line 0000"
    assert "usage" not in events[1]
    assert len(snapshot_json(hd_env)) == 2
    assert snapshot_json(hd_env)[1]["hookEventName"] == "Stop"


def test_zcode_hook_tool_states(hd_env: HdEnv) -> None:
    """run_case zcode_hook_tool_states (test_zcode_hook.sh)."""
    state = hook_setup(hd_env)
    (state / "events.jsonl").write_text(
        '{"hookEventName":"SessionStart","sessionId":"base"}\n', encoding="utf-8"
    )
    before = (state / "events.jsonl").read_text(encoding="utf-8")
    permission = invoke(
        hd_env,
        state,
        '{"hookEventName":"PermissionRequest","sessionId":"sess-3","toolName":"Bash",'
        '"reason":"needs approval","requestId":"req-1"}',
    )
    assert permission.returncode == 0, permission.stderr
    assert permission.stdout == ""
    assert report_states(hd_env) == ["blocked"]
    assert log_json(state) == [{"hookEventName": "SessionStart", "sessionId": "base"}]
    assert snapshot_json(hd_env) == [{"hookEventName": "SessionStart", "sessionId": "base"}]

    pre = invoke(
        hd_env,
        state,
        '{"hookEventName":"PreToolUse","sessionId":"sess-3","toolName":"Bash",'
        '"toolCallId":"call-1"}',
    )
    assert pre.returncode == 0, pre.stderr
    post = invoke(
        hd_env,
        state,
        '{"hookEventName":"PostToolUse","sessionId":"sess-3","toolName":"Bash",'
        '"toolCallId":"call-1","toolResultPreview":"ok"}',
    )
    assert post.returncode == 0, post.stderr
    failure = invoke(
        hd_env,
        state,
        '{"hookEventName":"PostToolUseFailure","sessionId":"sess-3","toolName":"Bash",'
        '"toolCallId":"call-2","error":{"type":"denied","message":"no"}}',
    )
    assert failure.returncode == 0, failure.stderr
    assert report_states(hd_env) == ["blocked", "working", "working", "working"]
    assert (state / "events.jsonl").read_text(encoding="utf-8") == before


def test_zcode_hook_herdr_failure(hd_env: HdEnv) -> None:
    """run_case zcode_hook_herdr_failure (test_zcode_hook.sh)."""
    state = hook_setup(hd_env)
    (state / "context.md").write_text("Role context.\n", encoding="utf-8")
    expected = {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": "Role context.\n",
        }
    }
    payload = (
        '{"hookEventName":"SessionStart","sessionId":"sess-4",'
        '"timestamp":"2026-01-01T00:00:00Z","cwd":"/tmp","source":"startup"}'
    )
    outside = invoke(hd_env, state, payload, overrides={"HERDR_ENV": None})
    assert outside.returncode == 0, outside.stderr
    assert json.loads(outside.stdout) == expected
    assert len(log_json(state)) == 1
    assert not (hd_env.fake / "calls.log").exists()

    failed = invoke(hd_env, state, payload, overrides={"HERDR_ENV": "1", "FAKE_HERDR_FAIL": "1"})
    assert failed.returncode == 0, failed.stderr
    assert json.loads(failed.stdout) == expected
    assert len(log_json(state)) == 2
    assert (hd_env.fake / "calls.log").exists()

    missing = invoke(
        hd_env,
        state,
        payload,
        overrides={"HERDR_ENV": "1", "HERDR_BIN_PATH": str(hd_env.root / "missing herdr")},
    )
    assert missing.returncode == 0, missing.stderr
    assert json.loads(missing.stdout) == expected
    assert len(log_json(state)) == 3

    (state / "context.md").unlink()
    blank = invoke(hd_env, state, payload)
    assert blank.returncode == 0, blank.stderr
    assert blank.stdout == ""
    assert len(log_json(state)) == 4


def test_zcode_hook_invalid_input(hd_env: HdEnv) -> None:
    """run_case zcode_hook_invalid_input (test_zcode_hook.sh)."""
    state = hook_setup(hd_env)
    (state / "events.jsonl").write_text(
        '{"hookEventName":"SessionStart","sessionId":"keep"}\n'
        '{"hookEventName":"Stop","sessionId":"keep","responseText":"old"}\n',
        encoding="utf-8",
    )
    before = (state / "events.jsonl").read_text(encoding="utf-8")
    payloads = [
        '{"hookEventName":"SessionStart","sessionId":"s","responseText":"TOP_SECRET"',
        '{"hookEventName":"UnknownEvent","sessionId":"s","responseText":"TOP_SECRET"}',
        '{"hookEventName":"SessionStart","responseText":"TOP_SECRET"}',
        '{"hookEventName":"UserPromptSubmit","sessionId":42}',
    ]
    for payload in payloads:
        result = invoke(hd_env, state, payload)
        assert result.returncode != 0, payload
        assert result.stdout == "", payload
        assert "invalid hook input" in result.stderr, payload
        assert "TOP_SECRET" not in result.stderr, payload
        assert (state / "events.jsonl").read_text(encoding="utf-8") == before
        assert not (hd_env.fake / "calls.log").exists()


def test_zcode_hook_paths_and_aliases(hd_env: HdEnv) -> None:
    """run_case zcode_hook_paths_and_aliases (test_zcode_hook.sh)."""
    state = hook_setup(hd_env, hd_env.root / "state dir with 'quotes'")
    (state / "context.md").write_text("Role context from a quoted path.\n", encoding="utf-8")
    other = hd_env.root / "other repo"
    other.mkdir()
    assert hd_env.git("init", "-q", cwd=other).returncode == 0
    sid = "sess 6'x"
    payload = json.dumps(
        {
            "hook_event_name": "SessionStart",
            "session_id": sid,
            "turn_id": "turn-6",
            "trace_id": "trace-6",
            "cwd": str(other),
            "timestamp": "2026-01-01T00:00:00Z",
            "source": "resume",
        }
    )
    result = invoke(hd_env, state, payload, cwd=other)
    assert result.returncode == 0, result.stderr
    expected = {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": "Role context from a quoted path.\n",
        }
    }
    assert json.loads(result.stdout) == expected
    events = log_json(state)
    assert len(events) == 1
    event = events[0]
    assert event["hookEventName"] == "SessionStart"
    assert event["sessionId"] == sid
    assert event["turnId"] == "turn-6"
    assert event["traceId"] == "trace-6"
    assert event["source"] == "resume"
    for alias in ("hook_event_name", "session_id", "turn_id", "trace_id"):
        assert alias not in event
    assert report_states(hd_env) == ["idle"]
    assert report_field(hd_env, "--agent-session-id") == sid
    assert report_field(hd_env, "--agent-session-path") == str(state.resolve() / "events.jsonl")

    prompt = json.dumps(
        {"hook_event_name": "UserPromptSubmit", "session_id": sid, "prompt": "continue"}
    )
    result = invoke(hd_env, state, prompt, cwd=other)
    assert result.returncode == 0, result.stderr
    assert report_states(hd_env) == ["idle", "working"]
    events = log_json(state)
    assert len(events) == 2
    assert events[1]["hookEventName"] == "UserPromptSubmit"
    assert events[1]["sessionId"] == sid
    assert events[1]["prompt"] == "continue"
    assert "hook_event_name" not in events[1]
