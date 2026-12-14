from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import conftest
import hdlib.config as config
import hdlib.env as hd_env
import hdlib.gitops as gitops
import hdlib.locks as locks
import hdlib.state as state
import hdlib.verify as verify
import pytest
from conftest import FakeTransport, pid_alive
from hdlib.errors import HdError


@dataclass(frozen=True)
class HdPaths:
    run_dir: Path
    run_root: Path
    home: Path
    tmp: Path


@pytest.fixture
def hd_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> HdPaths:
    home = tmp_path / "home"
    home.mkdir()
    cache = tmp_path / "cache"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("HERDR_PANE_ID", "test:p0")
    monkeypatch.delenv("HD_SESSION", raising=False)
    monkeypatch.delenv("HC_TERMINAL_ID", raising=False)
    monkeypatch.delenv("HD_CONFIG", raising=False)
    monkeypatch.delenv("HERDR_WORKSPACE_ID", raising=False)
    for var in config.LEGACY_VARS:
        monkeypatch.delenv(var, raising=False)
    return HdPaths(
        run_dir=cache / "herdr-delegate" / "sessions" / "h1_test_p0",
        run_root=cache / "herdr-delegate",
        home=home,
        tmp=tmp_path,
    )


def git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", "-c", "user.name=test", "-c", "user.email=test@example.com", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return completed.stdout


def init_repo(path: Path) -> Path:
    repo = path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
    (repo / "tracked.txt").write_text("original\n", encoding="utf-8")
    git(repo, "add", "tracked.txt")
    git(repo, "commit", "-qm", "init")
    return repo


def write_config(directory: Path, body: object) -> Path:
    path = directory / "config.json"
    path.write_text(json.dumps(body), encoding="utf-8")
    return path


def isolate_tempdir(monkeypatch: pytest.MonkeyPatch, directory: Path) -> Path:
    directory.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(directory))
    return directory


def wait_for_second_start(timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.time() % 1.0 > 0.15:
        if time.monotonic() >= deadline:
            pytest.fail("wall clock did not reach the start of a second")
        time.sleep(0.01)


def wait_past_second(second: int, timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.time() < second + 1.05:
        if time.monotonic() >= deadline:
            pytest.fail("wall clock did not advance past the snapshot timestamp")
        time.sleep(0.01)


def snapshot_race_repo(path: Path, attempts: int = 8) -> Path:
    for attempt in range(attempts):
        repo = path / f"race-{attempt}"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
        wait_for_second_start()
        tracked = repo / "tracked.txt"
        tracked.write_text("original\n", encoding="utf-8")
        git(repo, "add", "tracked.txt")
        git(repo, "commit", "-qm", "init")
        tracked.write_text("modified\n", encoding="utf-8")
        index = repo / ".git" / "index"
        debug = git(repo, "ls-files", "--debug", "tracked.txt")
        cached: dict[str, str] = {}
        for line in debug.splitlines():
            key, separator, value = line.strip().partition(": ")
            if separator and key in {"mtime", "ctime", "size"}:
                cached[key] = value.split()[0]
        if set(cached) != {"mtime", "ctime", "size"}:
            pytest.fail(f"unexpected git ls-files --debug output: {debug}")
        stat = tracked.stat()
        if (
            int(cached["mtime"].split(":")[0]) == int(stat.st_mtime)
            and int(cached["ctime"].split(":")[0]) == int(stat.st_ctime)
            and int(cached["size"]) == stat.st_size
            and int(index.stat().st_mtime) == int(stat.st_mtime)
        ):
            return repo
    pytest.fail(f"could not create a same-second snapshot race in {attempts} attempts")


def test_env_session_dir_prefixes(tmp_path: Path) -> None:
    base = {"XDG_CACHE_HOME": str(tmp_path)}
    assert hd_env.session_dir_name({**base, "HD_SESSION": "hc_t2"}) == "s_hc_t2"
    assert hd_env.session_dir_name({**base, "HC_TERMINAL_ID": "t2"}) == "hc_t2"
    assert hd_env.session_dir_name({**base, "HERDR_PANE_ID": "wD:p1"}) == "h1_wD_p1"
    source = {**base, "HD_SESSION": "t2", "HC_TERMINAL_ID": "t2", "HERDR_PANE_ID": "t2"}
    assert hd_env.session_dir_name(source) == "s_t2"
    assert hd_env.run_dir(source) == tmp_path / "herdr-delegate" / "sessions" / "s_t2"
    journal_source = {**base, "HD_SESSION": "journal.jsonl"}
    assert hd_env.run_dir(journal_source, create=False) == (
        tmp_path / "herdr-delegate" / "sessions" / "s_journal.jsonl"
    )


@pytest.mark.parametrize("value", ["a..b", "../bad", ".hidden", "a/b", "-x", "x" * 65])
def test_env_rejects_unsafe_hd_session(tmp_path: Path, value: str) -> None:
    source = {"XDG_CACHE_HOME": str(tmp_path), "HD_SESSION": value, "HC_TERMINAL_ID": "t2"}
    with pytest.raises(HdError, match="invalid HD_SESSION"):
        hd_env.run_dir(source)
    assert not (tmp_path / "herdr-delegate" / "sessions" / "s_a..b").exists()


def test_env_empty_hd_session_falls_back_to_terminal(tmp_path: Path) -> None:
    source = {"XDG_CACHE_HOME": str(tmp_path), "HD_SESSION": "", "HC_TERMINAL_ID": "t2"}
    assert hd_env.run_dir(source, create=False).name == "hc_t2"


def test_env_unconfigured_stateful_scope_names_hd_session(tmp_path: Path) -> None:
    with pytest.raises(HdError, match="HD_SESSION=<id>"):
        hd_env.run_dir({"XDG_CACHE_HOME": str(tmp_path)})
    assert not (tmp_path / "herdr-delegate").exists()


def test_env_run_root_uses_xdg_cache_home(tmp_path: Path) -> None:
    assert hd_env.run_root({"XDG_CACHE_HOME": str(tmp_path)}) == tmp_path / "herdr-delegate"
    assert hd_env.run_root({"HOME": str(tmp_path)}) == tmp_path / ".cache" / "herdr-delegate"
    assert (
        hd_env.run_root({"HOME": str(tmp_path), "XDG_CACHE_HOME": ""})
        == tmp_path / ".cache" / "herdr-delegate"
    )


def test_env_run_dir_sanitizes_pane_id(tmp_path: Path) -> None:
    source = {"XDG_CACHE_HOME": str(tmp_path), "HERDR_PANE_ID": "test:p0/x y"}
    path = hd_env.run_dir(source)
    assert path == tmp_path / "herdr-delegate" / "sessions" / "h1_test_p0_x_y"
    assert path.is_dir()
    other = hd_env.run_dir(
        {"XDG_CACHE_HOME": str(tmp_path), "HERDR_PANE_ID": "other:id"}, create=False
    )
    assert other == tmp_path / "herdr-delegate" / "sessions" / "h1_other_id"
    assert not other.is_dir()


def test_env_skill_dir_resolves_next_to_skill() -> None:
    root = hd_env.skill_dir()
    assert (root / "hd").is_file()
    assert (root / "roles" / "_envelope.md").is_file()


@pytest.mark.parametrize("var", config.LEGACY_VARS)
@pytest.mark.parametrize("value", ["", "x"])
def test_config_load_config_rejects_legacy_env(tmp_path: Path, var: str, value: str) -> None:
    path = write_config(tmp_path, {"default": {"harness": "pi"}})
    with pytest.raises(HdError, match=f"{var} is set"):
        config.load_config(path, env={var: value})


def test_config_load_config_reads_single_object(tmp_path: Path) -> None:
    path = write_config(tmp_path, {"default": {"harness": "pi"}, "slots": {"w": {}}})
    assert config.load_config(path) == {"default": {"harness": "pi"}, "slots": {"w": {}}}


@pytest.mark.parametrize(
    "body",
    ["{", "[]", "[]\n{}", '"text"', "", '{"a": 1}\n{"b": 2}'],
)
def test_config_load_config_rejects_unusable_json(tmp_path: Path, body: str) -> None:
    path = tmp_path / "config.json"
    path.write_text(body, encoding="utf-8")
    with pytest.raises(HdError, match="is not valid JSON"):
        config.load_config(path)


def test_config_load_config_requires_file(tmp_path: Path) -> None:
    with pytest.raises(HdError, match="no config file"):
        config.load_config(tmp_path / "missing.json")


def test_config_config_path(tmp_path: Path) -> None:
    home = str(tmp_path / "home")
    assert config.config_path({"HD_CONFIG": "/x/y.json"}) == Path("/x/y.json")
    assert (
        config.config_path({"HOME": home}) == tmp_path / "home" / ".config" / "hd" / "config.json"
    )
    assert config.config_path({"HOME": home, "XDG_CONFIG_HOME": str(tmp_path / "conf")}) == (
        tmp_path / "conf" / "hd" / "config.json"
    )


def test_config_slot_known() -> None:
    cfg: dict[str, object] = {"slots": {"custom": {}, "nulled": None}}
    assert config.slot_known(cfg, "custom")
    assert config.slot_known(cfg, "nulled")
    assert config.slot_known({"slots": []}, "worker")
    assert not config.slot_known(cfg, "workerless")
    assert not config.slot_known({"slots": "custom"}, "custom")


def test_config_advisor_slot_is_not_builtin(tmp_path: Path) -> None:
    assert config.BUILTIN_SLOTS == ("sidekick", "worker", "scout", "reviewer", "researcher")
    assert config.HARNESSES == ("pi",)
    assert not config.slot_known({"slots": {}}, "advisor")
    configured = {"slots": {"advisor": {"role": "advisor"}}}
    assert config.slot_known(configured, "advisor")
    resolved = config.resolve_slot(configured, "advisor", env={"HOME": str(tmp_path)})
    assert resolved.role == "advisor"


def test_config_resolve_slot_inherits_defaults_and_builtin_role(tmp_path: Path) -> None:
    cfg = {
        "default": {"harness": "pi", "model": "p/m1", "thinking": "low"},
        "slots": {"reviewer": {"model": "p/m2", "fallback": [{"model": "q/m3"}]}},
    }
    resolved = config.resolve_slot(cfg, "reviewer", env={"HOME": str(tmp_path)})
    assert resolved.role == "reviewer"
    assert resolved.harness == "pi"
    assert resolved.model == "p/m2"
    assert resolved.thinking == "low"
    assert resolved.fallback == [config.FallbackEntry(harness="pi", model="q/m3", thinking="low")]
    assert resolved.pi_extensions == []
    assert resolved.extensions == []


def test_config_resolve_slot_sorts_providers_before_extension_expansion(tmp_path: Path) -> None:
    cfg = {
        "default": {"harness": "pi", "model": "z/m1"},
        "slots": {"worker": {"fallback": [{"model": "a/m2"}]}},
        "providers": {"z": {"pi_extension": "~/z.ts"}, "a": {"pi_extension": "~/a.ts"}},
    }
    resolved = config.resolve_slot(cfg, "worker", env={"HOME": str(tmp_path)})
    assert resolved.pi_extensions == []
    assert resolved.extensions == [f"{tmp_path}/a.ts", f"{tmp_path}/z.ts"]


def test_config_resolve_slot_keeps_first_duplicate_extension(tmp_path: Path) -> None:
    cfg = {
        "default": {"harness": "pi", "model": "p/m"},
        "slots": {"worker": {"pi_extensions": ["~/dup.ts", "/abs/other.ts", "~/dup.ts"]}},
        "providers": {"p": {"pi_extension": "~/dup.ts"}},
    }
    resolved = config.resolve_slot(cfg, "worker", env={"HOME": str(tmp_path)})
    assert resolved.pi_extensions == ["~/dup.ts", "/abs/other.ts", "~/dup.ts"]
    assert resolved.extensions == [f"{tmp_path}/dup.ts", "/abs/other.ts"]


def test_config_resolve_slot_applies_cli_overrides(tmp_path: Path) -> None:
    cfg = {
        "default": {"harness": "pi", "model": "p/m1", "thinking": "low"},
        "slots": {"worker": {"fallback": [{"model": "q/m2"}]}},
    }
    resolved = config.resolve_slot(
        cfg, "worker", harness="pi", model="p/m9", thinking="max", env={"HOME": str(tmp_path)}
    )
    assert resolved.harness == "pi"
    assert resolved.model == "p/m9"
    assert resolved.thinking == "max"
    assert resolved.fallback == [config.FallbackEntry(harness="pi", model="q/m2", thinking="low")]
    assert resolved.extensions == []


def test_config_resolve_slot_custom_slot_role(tmp_path: Path) -> None:
    cfg = {"default": {"role": "researcher", "harness": "pi", "model": "p/m"}}
    assert config.resolve_slot(cfg, "res", env={"HOME": str(tmp_path)}).role == "researcher"
    assert config.resolve_slot({"slots": {}}, "res", env={"HOME": str(tmp_path)}).role == "res"


def test_config_chain_entries(tmp_path: Path) -> None:
    cfg = {
        "default": {"harness": "pi", "model": "p/m1"},
        "slots": {"worker": {"fallback": [{"model": "q/m2"}, {"harness": "pi", "model": "x/y"}]}},
    }
    resolved = config.resolve_slot(cfg, "worker", env={"HOME": str(tmp_path)})
    assert config.chain_entries(resolved, "worker") == [
        "worker|pi|p/m1",
        "worker fallback[0]|pi|q/m2",
        "worker fallback[1]|pi|x/y",
    ]


def test_config_check_harness() -> None:
    config.check_harness("cfg.json", "w", "pi")
    for retired in ("codex", "zcode"):
        with pytest.raises(HdError, match="pi-only") as raised:
            config.check_harness("cfg.json", "w", retired)
        assert '"pi"' in str(raised.value)
        assert "config" in str(raised.value)
    with pytest.raises(HdError, match="slot w has no harness in cfg.json"):
        config.check_harness("cfg.json", "w", "")
    with pytest.raises(HdError, match="slot w has an unknown harness 'go' in cfg.json"):
        config.check_harness("cfg.json", "w", "go")


@pytest.mark.parametrize(
    ("role", "tools"),
    [
        ("sidekick", "read,grep,find,ls,bash,edit,write,tool_search,codemode"),
        ("worker", "read,grep,find,ls,bash,edit,write,tool_search,codemode"),
        ("scout", "read,grep,find,ls,bash,write,tool_search,codemode"),
        ("reviewer", "read,grep,find,ls,bash,write,tool_search,codemode"),
        ("advisor", "read,grep,find,ls,bash,write,tool_search,codemode"),
        ("designer", "read,grep,find,ls,bash,edit,write,tool_search,codemode"),
        ("ui-critic", "read,grep,find,ls,bash,write,tool_search,codemode"),
        (
            "researcher",
            "read,write,web_search,fetch_content,get_search_content,tool_search",
        ),
    ],
)
def test_config_role_tools(role: str, tools: str) -> None:
    assert config.role_tools(role) == tools


def test_verify_claims_rejects_colon_but_keeps_dash_citations(tmp_path: Path) -> None:
    source = tmp_path / "src" / "a.txt"
    source.parent.mkdir()
    source.write_text("".join(f"l{index}\n" for index in range(1, 11)), encoding="utf-8")
    colon = verify.run_claims("- `.github/risk-tiers.yml:1-20`: `just check`", cwd=tmp_path)
    assert colon == verify.Claims(cited=0, bad=0, absent=0, found=0)
    dash = verify.run_claims("- `src/a.txt:5` — `l5`", cwd=tmp_path)
    assert dash == verify.Claims(cited=1, bad=0, absent=0, found=0)


def test_config_role_tools_rejects_unknown() -> None:
    with pytest.raises(HdError, match="unknown role: architect"):
        config.role_tools("architect")


def test_state_defaults(hd_paths: HdPaths) -> None:
    assert state.read_kind("w1") == "pi"
    assert state.read_model("w1") == "pi default"
    assert state.read_cwd("w1") == os.getcwd()


def test_state_model_removal_restores_default(hd_paths: HdPaths) -> None:
    state.write_kind("w1", "pi")
    state.write_model("w1", "p/m")
    assert state.read_model("w1") == "p/m"
    state.write_model("w1", None)
    assert state.read_model("w1") == "pi default"
    state.write_model("w1", "")
    assert state.read_model("w1") == "pi default"


def test_state_files_round_trip(hd_paths: HdPaths) -> None:
    state.write_role("w1", "worker")
    state.write_slot("w1", "review")
    state.write_kind("w1", "pi")
    state.write_thinking("w1", "high")
    state.write_fallback("w1", [config.FallbackEntry(harness="pi", model="q/m", thinking="")])
    state.write_cwd("w1", "/work")
    state.write_out("w1", "/out/w1-01.md")
    state.write_scope("w1", ["src/a.py", "src/b.py"])
    state.write_base("w1", "0" * 40)
    state.write_head("w1", "abc123")
    state.write_autofix("w1", 2)
    state.write_review_id("w1", "r7")
    state.write_session("w1", "/sessions/s.jsonl")
    state.write_claims("w1", "1 0 0 0\nsrc/a.py:3 cited\n")
    state.write_concurrent("w1", ["w2", "w3"])
    assert state.read_role("w1") == "worker"
    assert state.read_slot("w1") == "review"
    assert state.read_kind("w1") == "pi"
    assert state.read_thinking("w1") == "high"
    assert state.read_fallback("w1") == '[{"harness":"pi","model":"q/m","thinking":""}]'
    assert state.read_cwd("w1") == "/work"
    assert state.read_out("w1") == "/out/w1-01.md"
    assert state.read_scope("w1") == ["src/a.py", "src/b.py"]
    assert state.read_base("w1") == "0" * 40
    assert state.read_head("w1") == "abc123"
    assert state.read_autofix("w1") == 2
    assert state.read_review_id("w1") == "r7"
    assert state.read_session("w1") == "/sessions/s.jsonl"
    assert state.read_claims("w1") == "1 0 0 0\nsrc/a.py:3 cited"
    assert state.read_concurrent("w1") == ["w2", "w3"]


def test_state_bytes_match_bash_formats(hd_paths: HdPaths) -> None:
    state.write_check("w1", "just check")
    state.write_thinking("w1", "low")
    state.write_slot("w1", "worker")
    state.write_mark("w1", "/sessions/s.jsonl", 12)
    state.write_ask_start("w1", 1700000000)
    state.write_ask_end("w1", 1700000100)
    assert state.path("w1", "check").read_bytes() == b"just check"
    assert state.path("w1", "thinking").read_bytes() == b"low\n"
    assert state.path("w1", "slot").read_bytes() == b"worker\n"
    assert state.path("w1", "mark").read_bytes() == b"/sessions/s.jsonl\n12\n"
    assert state.path("w1", "ask-start").read_bytes() == b"1700000000\n"
    assert state.path("w1", "ask-end").read_bytes() == b"1700000100\n"


def test_state_removals_clear_stale_state(hd_paths: HdPaths) -> None:
    state.write_base("w1", "0" * 40)
    state.write_head("w1", "abc")
    state.write_concurrent("w1", ["w2"])
    state.write_base("w1", "")
    state.write_head("w1", None)
    state.write_concurrent("w1", [])
    assert state.read_base("w1") == ""
    assert state.read_head("w1") == ""
    assert state.read_concurrent("w1") == []
    assert not state.path("w1", "base").exists()
    assert not state.path("w1", "head").exists()
    assert not state.path("w1", "concurrent").exists()


def test_state_reply_timing_and_provider_errors_round_trip(hd_paths: HdPaths) -> None:
    assert state.read_reply_ts("w1") is None
    assert state.read_provider_errors("w1") == []
    state.write_reply_ts("w1", 1000)
    assert state.read_reply_ts("w1") == 1000
    errors = ["429 Too Many Requests\nRetry-After: 30", "401: x-api-key: fake-review-key"]
    assert state.write_provider_errors("w1", errors) == [
        "429 Too Many Requests\nRetry-After: 30",
        "401: x-api-key: [REDACTED]",
    ]
    assert state.read_provider_errors("w1") == [
        "429 Too Many Requests\nRetry-After: 30",
        "401: x-api-key: [REDACTED]",
    ]
    assert state.path("w1", "provider-errors").read_text(encoding="utf-8") == (
        json.dumps(
            ["429 Too Many Requests\nRetry-After: 30", "401: x-api-key: [REDACTED]"],
            separators=(",", ":"),
            ensure_ascii=False,
        )
        + "\n"
    )
    state.write_raw("w1", "provider-errors", "legacy\ntwo\n")
    assert state.read_provider_errors("w1") == ["legacy", "two"]
    assert state.write_provider_errors("w1", []) == []
    assert state.read_provider_errors("w1") == []
    assert not state.path("w1", "provider-errors").exists()


def test_state_phase_timing_and_archived_errors(hd_paths: HdPaths) -> None:
    assert state.read_submit_ts("w1") is None
    assert state.read_turn_start("w1") is None
    assert state.read_model_s("w1") == 0
    assert state.read_gates_s("w1") == 0
    assert state.read_archived_provider_errors("w1") == []
    state.write_submit_ts("w1", 100)
    state.write_turn_start("w1", 105)
    state.write_model_s("w1", 5)
    state.write_gates_s("w1", 30)
    assert state.read_submit_ts("w1") == 100
    assert state.read_turn_start("w1") == 105
    assert state.read_model_s("w1") == 5
    assert state.read_gates_s("w1") == 30
    assert state.append_archived_provider_errors("w1", ["Bearer tok123"]) == ["Bearer [REDACTED]"]
    assert state.append_archived_provider_errors("w1", ["overloaded"]) == [
        "Bearer [REDACTED]",
        "overloaded",
    ]
    assert state.read_archived_provider_errors("w1") == ["Bearer [REDACTED]", "overloaded"]


def test_state_mark_round_trip(hd_paths: HdPaths) -> None:
    state.write_mark("w1", "/sessions/s.jsonl", 7)
    assert state.read_mark("w1") == ("/sessions/s.jsonl", 7)
    state.write_mark("w1", "", 0)
    assert state.read_mark("w1") == ("", 0)
    state.write_raw("w1", "mark", "broken\n")
    assert state.read_mark("w1") is None


def test_state_ask_timestamps_and_close_ask(hd_paths: HdPaths) -> None:
    assert state.read_ask_start("w1") is None
    assert state.read_ask_end("w1") is None
    state.close_ask("w1")
    assert state.read_ask_end("w1") is None
    state.write_ask_start("w1", 1700000000)
    state.close_ask("w1")
    ended = state.read_ask_end("w1")
    assert ended is not None
    assert ended > 1700000000
    state.write_ask_end("w1", 1700000200)
    state.close_ask("w1")
    assert state.read_ask_end("w1") == 1700000200


def test_state_touch_flags(hd_paths: HdPaths) -> None:
    assert not state.brief_validated("w1")
    assert not state.retried("w1")
    assert not state.red_skip("w1")
    state.touch_brief_validated("w1")
    state.touch_retried("w1")
    state.set_red_skip("w1", True)
    assert state.brief_validated("w1")
    assert state.retried("w1")
    assert state.red_skip("w1")
    assert state.path("w1", "red-skip").read_bytes() == b""
    state.set_red_skip("w1", False)
    assert not state.red_skip("w1")


def test_state_red_cmd_round_trip(hd_paths: HdPaths) -> None:
    assert state.read_red_cmd("w1") == ""
    state.write_red_cmd("w1", "bash tests/fast.sh")
    assert state.read_red_cmd("w1") == "bash tests/fast.sh"
    state.write_red_cmd("w1", "")
    assert state.read_red_cmd("w1") == ""
    assert not state.path("w1", "red-cmd").exists()


def test_state_tried_models_and_text(hd_paths: HdPaths) -> None:
    state.write_model("w1", "p/m3")
    assert state.tried_models("w1") == ["p/m3"]
    state.append_tried("w1", "p/m1")
    state.append_tried("w1", "p/m2")
    state.write_tried_errors("w1", ["boom", "bang"])
    assert state.read_tried("w1") == ["p/m1", "p/m2"]
    assert state.read_tried_errors("w1") == ["boom", "bang"]
    assert state.tried_models("w1") == ["p/m1", "p/m2", "p/m3"]
    assert state.tried_text("w1") == "p/m1 → p/m2 → p/m3"
    assert state.read_autofix("w1") == 0


def test_state_project_context_files_nearest_first(tmp_path: Path) -> None:
    parent = tmp_path / "proj"
    child = parent / "sub"
    child.mkdir(parents=True)
    (parent / "AGENTS.md").write_text("parent\n", encoding="utf-8")
    (child / "CLAUDE.md").write_text("child\n", encoding="utf-8")
    assert state.project_context_files(child) == [parent / "AGENTS.md", child / "CLAUDE.md"]


def test_state_project_context_files_one_per_directory(tmp_path: Path) -> None:
    directory = tmp_path / "proj"
    directory.mkdir()
    (directory / "CLAUDE.md").write_text("claude\n", encoding="utf-8")
    (directory / "AGENTS.md").write_text("agents\n", encoding="utf-8")
    assert state.project_context_files(directory) == [directory / "AGENTS.md"]
    (directory / "AGENTS.override.md").write_text("override\n", encoding="utf-8")
    assert state.project_context_files(directory) == [directory / "AGENTS.override.md"]
    empty = tmp_path / "empty"
    empty.mkdir()
    assert state.project_context_files(empty) == []


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("p/m", "p/m"),
        ("p/m:high", "p/m"),
        ("p/m:off", "p/m"),
        ("p/m:xhigh", "p/m"),
        ("p/m:max", "p/m"),
        ("a:b:minimal", "a:b"),
        ("p/m:weird", "p/m:weird"),
        ("", ""),
    ],
)
def test_state_normalize_model(raw: str, expected: str) -> None:
    assert state.normalize_model(raw) == expected


def test_state_spawn_slot_suffix() -> None:
    assert state.spawn_slot_suffix("worker", "worker") == ""
    assert state.spawn_slot_suffix("", "worker") == ""
    assert state.spawn_slot_suffix("review", "researcher") == " slot=review"


def test_state_agent_session_reads_transport_session(hd_paths: HdPaths) -> None:
    transport = FakeTransport()
    transport.add_worker("w1", session_file="/sessions/pi.jsonl")
    assert state.agent_session("w1", transport) == "/sessions/pi.jsonl"
    transport2 = FakeTransport()
    assert state.agent_session("w1", transport2) == ""


def test_state_agent_ctx_pi(hd_paths: HdPaths) -> None:
    session = hd_paths.tmp / "pi.jsonl"
    session.write_text(
        json.dumps({"type": "message", "message": {"role": "assistant"}})
        + "\n"
        + json.dumps(
            {"type": "message", "message": {"role": "assistant", "usage": {"input": 1000}}}
        )
        + "\n"
        + json.dumps(
            {
                "type": "message",
                "message": {
                    "role": "assistant",
                    "usage": {"input": 1000, "cacheRead": 1500, "cacheWrite": 500},
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    transport = FakeTransport()
    transport.add_worker("w1", session_file=str(session))
    assert state.agent_ctx("w1", transport) == "3k"


def test_gitops_tree_root(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    sub = repo / "sub"
    sub.mkdir()
    assert gitops.tree_root(sub) == repo.resolve()
    plain = tmp_path / "plain"
    plain.mkdir()
    assert gitops.tree_root(plain) == plain


def test_gitops_snapshot_tree_includes_tracked_file_now_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = init_repo(tmp_path)
    scratch = isolate_tempdir(monkeypatch, tmp_path / "scratch")
    (repo / ".gitignore").write_text("tracked.txt\n", encoding="utf-8")
    (repo / "tracked.txt").write_text("modified\n", encoding="utf-8")
    index_before = (repo / ".git" / "index").read_bytes()
    tree = gitops.snapshot_tree(repo)
    assert re.fullmatch(r"[0-9a-f]{40}", tree)
    assert "tracked.txt" in git(repo, "ls-tree", "-r", "--name-only", tree).splitlines()
    assert git(repo, "show", f"{tree}:tracked.txt") == "modified\n"
    assert (repo / ".git" / "index").read_bytes() == index_before
    assert list(scratch.iterdir()) == []


def test_gitops_snapshot_tree_keeps_same_size_same_second_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = snapshot_race_repo(tmp_path)
    scratch = isolate_tempdir(monkeypatch, tmp_path / "scratch")
    (repo / ".gitignore").write_text("tracked.txt\n", encoding="utf-8")
    (repo / "added.txt").write_text("added\n", encoding="utf-8")
    index = repo / ".git" / "index"
    wait_past_second(int(index.stat().st_mtime))
    index_before = index.read_bytes()
    index_mtime_before = index.stat().st_mtime_ns
    tree = gitops.snapshot_tree(repo)
    assert re.fullmatch(r"[0-9a-f]{40}", tree)
    assert git(repo, "ls-tree", "-r", "--name-only", tree).splitlines() == [
        ".gitignore",
        "added.txt",
        "tracked.txt",
    ]
    assert git(repo, "show", f"{tree}:tracked.txt") == "modified\n"
    assert git(repo, "show", f"{tree}:added.txt") == "added\n"
    assert index.read_bytes() == index_before
    assert index.stat().st_mtime_ns == index_mtime_before
    assert list(scratch.iterdir()) == []


def test_gitops_snapshot_tree_without_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "fresh"
    repo.mkdir()
    scratch = isolate_tempdir(monkeypatch, tmp_path / "scratch")
    subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
    (repo / "only.txt").write_text("one\n", encoding="utf-8")
    tree = gitops.snapshot_tree(repo)
    assert re.fullmatch(r"[0-9a-f]{40}", tree)
    assert git(repo, "ls-tree", "-r", "--name-only", tree).splitlines() == ["only.txt"]
    assert not (repo / ".git" / "index").exists()
    assert list(scratch.iterdir()) == []


def test_gitops_snapshot_tree_skips_non_repo(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "a.txt").write_text("a\n", encoding="utf-8")
    assert gitops.snapshot_tree(plain) == ""


def test_gitops_json_field() -> None:
    ok = subprocess.CompletedProcess(args=[], returncode=0, stdout='{"a":{"b":5}}', stderr="")
    assert gitops.json_field(ok, "a", "b") == 5
    assert gitops.json_field(ok, "a", "missing") is None
    failed = subprocess.CompletedProcess(args=[], returncode=1, stdout='{"a":1}', stderr="")
    assert gitops.json_field(failed, "a") is None
    broken = subprocess.CompletedProcess(args=[], returncode=0, stdout="not json", stderr="")
    assert gitops.json_field(broken) is None


def write_stat(proc: Path, pid: int, state: str) -> Path:
    directory = proc / str(pid)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / "stat"
    target.write_text(f"{pid} (cmd) {state} 1 1 1 1 1 1 1\n", encoding="utf-8")
    return target


def test_pid_alive_detects_a_live_process() -> None:
    assert pid_alive(os.getpid()) is True


def test_pid_alive_falls_back_without_proc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(conftest, "PROC", tmp_path / "missing")
    assert pid_alive(os.getpid()) is True


def test_pid_alive_treats_esrch_from_kill_as_dead(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(pid: int, sig: int) -> None:
        raise ProcessLookupError(3, "No such process")

    monkeypatch.setattr(os, "kill", missing)
    assert pid_alive(os.getpid()) is False


def test_pid_alive_treats_eperm_as_live(monkeypatch: pytest.MonkeyPatch) -> None:
    def denied(pid: int, sig: int) -> None:
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(os, "kill", denied)
    assert pid_alive(os.getpid()) is True


def test_pid_alive_treats_enoent_as_dead(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(conftest, "PROC", tmp_path)
    assert pid_alive(os.getpid()) is False


@pytest.mark.parametrize("state", ["Z", "X", "x"])
def test_pid_alive_treats_dead_states_as_dead(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    monkeypatch.setattr(conftest, "PROC", tmp_path)
    write_stat(tmp_path, os.getpid(), state)
    assert pid_alive(os.getpid()) is False


@pytest.mark.parametrize("state", ["R", "S", "D", "T"])
def test_pid_alive_treats_live_states_as_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    monkeypatch.setattr(conftest, "PROC", tmp_path)
    write_stat(tmp_path, os.getpid(), state)
    assert pid_alive(os.getpid()) is True


def test_pid_alive_treats_a_vanished_stat_entry_as_dead(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid = os.getpid()
    monkeypatch.setattr(conftest, "PROC", tmp_path)
    target = write_stat(tmp_path, pid, "S")
    original = Path.read_text

    def vanished(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == target:
            raise ProcessLookupError(3, "No such process")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", vanished)
    assert pid_alive(pid) is False


def test_pid_alive_treats_an_unreadable_stat_as_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid = os.getpid()
    monkeypatch.setattr(conftest, "PROC", tmp_path)
    target = write_stat(tmp_path, pid, "S")
    original = Path.read_text

    def broken(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == target:
            raise OSError(5, "Input/output error")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", broken)
    assert pid_alive(pid) is True


def test_locks_admit_busy_and_flock_persists(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    with locks.admit_lock(run_dir):
        assert (run_dir / ".admit.flock").is_file()
        with pytest.raises(HdError) as raised, locks.admit_lock(run_dir, timeout_s=0.1):
            pytest.fail("second admit lock must not be acquired")
        assert str(raised.value) == "cannot ask: another ask is being admitted in this run"
        assert not (run_dir / ".admit.lock").exists()
    assert (run_dir / ".admit.flock").is_file()
    assert not (run_dir / ".admit.lock").exists()
    with locks.admit_lock(run_dir, timeout_s=0.1):
        assert (run_dir / ".admit.flock").is_file()


def test_locks_review_busy(tmp_path: Path) -> None:
    run_root = tmp_path / "root"
    with locks.review_lock(run_root):
        assert (run_root / ".review.flock").is_file()
        with pytest.raises(HdError) as raised, locks.review_lock(run_root, timeout_s=0.1):
            pytest.fail("second review lock must not be acquired")
        assert str(raised.value) == "cannot ask reviewer: review ledger is busy"
    assert (run_root / ".review.flock").is_file()
    assert not (run_root / ".review.lock").exists()


def test_locks_settle_busy(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    with locks.settle_lock(run_dir, "w1"):
        assert (run_dir / "w1.settle.flock").is_file()
        with (
            pytest.raises(HdError) as raised,
            locks.settle_lock(run_dir, "w1", timeout_s=0.1),
        ):
            pytest.fail("second settle lock must not be acquired")
        assert str(raised.value) == "another process is settling w1"
        assert not (run_dir / "w1.settle.lock").exists()
    assert (run_dir / "w1.settle.flock").is_file()
    assert not (run_dir / "w1.settle.lock").exists()


def test_locks_release_after_exception(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    with pytest.raises(RuntimeError, match="boom"), locks.admit_lock(run_dir):
        raise RuntimeError("boom")
    with locks.admit_lock(run_dir, timeout_s=0):
        assert (run_dir / ".admit.flock").is_file()


def test_locks_default_timeouts_match_bash() -> None:
    assert locks.ADMIT_TIMEOUT_S == 10.0
    assert locks.REVIEW_TIMEOUT_S == 10.0
    assert locks.SETTLE_TIMEOUT_S == 60.0
