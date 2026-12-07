from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import cast

import pytest
from hdlib import ask, config, reply, spawn, state
from hdlib.errors import HdError
from hdlib.herdr import HerdrClient
from hdlib.zcode_iface import NullZCodeAdapter


def _git(cwd: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return completed.stdout.strip()


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "a.txt").write_text("one\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-m", "init")
    return repo


class _StubClient:
    def __init__(self, session: Path) -> None:
        self._session = str(session)

    def agent_get(
        self, target: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            ["herdr"],
            0,
            stdout=json.dumps(
                {
                    "result": {
                        "agent": {
                            "agent_status": "idle",
                            "agent_session": {"value": self._session},
                        }
                    }
                }
            ),
            stderr="",
        )


def _write_pi_session(path: Path, reply_body: str) -> None:
    record = {
        "type": "message",
        "timestamp": "2026-12-07T03:00:00Z",
        "message": {
            "role": "assistant",
            "content": [{"type": "text", "text": reply_body}],
        },
    }
    path.write_text(json.dumps(record) + "\n", encoding="utf-8")


def _setup_run_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    run_root = tmp_path / "cache"
    run_dir = run_root / "w1_p1"
    run_dir.mkdir(parents=True)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    monkeypatch.setenv("HD_RUN_DIR", str(run_dir))
    monkeypatch.setattr("hdlib.env.run_dir", lambda: run_dir)
    monkeypatch.setattr("hdlib.env.run_root", lambda: run_root)
    return run_dir


def test_check_disallowed_model_blocks_override_and_allows_explicit_slot() -> None:
    cfg = {
        "default": {
            "harness": "pi",
            "model": "opencode-go/hy4-flash",
            "thinking": "max",
            "disallowed_models": ["openai-codex/gpt-6.2-astra"],
        },
        "slots": {
            "reviewer": {
                "harness": "pi",
                "model": "openai-codex/gpt-6.2-astra",
                "thinking": "high",
            }
        },
    }

    worker_override = config.resolve_slot(cfg, "worker", model="openai-codex/gpt-6.2-astra")
    with pytest.raises(HdError, match="disallowed"):
        config.check_disallowed_model(
            "config.json",
            "worker",
            worker_override.role,
            worker_override.model,
            worker_override.configured_model,
            worker_override.disallowed_models,
            normalize=state.normalize_model,
        )

    reviewer_slot = config.resolve_slot(cfg, "reviewer")
    config.check_disallowed_model(
        "config.json",
        "reviewer",
        reviewer_slot.role,
        reviewer_slot.model,
        reviewer_slot.configured_model,
        reviewer_slot.disallowed_models,
        normalize=state.normalize_model,
    )


def test_head_diverged_detects_rebase_and_merge_not_linear_commit(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    start = _git(repo, "rev-parse", "HEAD")

    (repo / "a.txt").write_text("two\n", encoding="utf-8")
    _git(repo, "commit", "-am", "linear")
    linear = _git(repo, "rev-parse", "HEAD")
    assert not ask._head_diverged(str(repo), start, linear)

    _git(repo, "checkout", "-b", "side", start)
    (repo / "b.txt").write_text("side\n", encoding="utf-8")
    _git(repo, "add", "b.txt")
    _git(repo, "commit", "-m", "side")
    side = _git(repo, "rev-parse", "HEAD")
    assert ask._head_diverged(str(repo), linear, side)

    _git(repo, "checkout", "main")
    _git(repo, "merge", "--no-ff", "side", "-m", "merge side")
    merged = _git(repo, "rev-parse", "HEAD")
    assert ask._head_diverged(str(repo), start, merged)


def test_reply_failed_and_failed_streak_stop_banner(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert reply.reply_failed("SUMMARY: oops\nSTATUS: failed\n")
    assert not reply.reply_failed("SUMMARY: ok\nSTATUS: done\n")
    assert not reply.reply_failed("STATUS: done (failed case fixed)\n")
    assert not reply.reply_failed("No STATUS was returned by the failed check.\n")
    assert not reply.reply_failed("STATUS: done (previous STATUS: failed fixed)\n")
    assert not reply.reply_failed("The previous STATUS: failed has been corrected.\n")

    run_dir = _setup_run_dir(monkeypatch, tmp_path)
    repo = _init_repo(tmp_path)
    session = tmp_path / "sess.jsonl"
    _write_pi_session(session, "SUMMARY: broke\nSTATUS: failed")

    state.write("w1", "role", "worker")
    state.write("w1", "kind", "pi")
    state.write("w1", "cwd", str(repo))
    state.write("w1", "session", str(session))
    state.write("w1", "pane", "p1")
    state.write("w1", "mark", f"{session}\n0")
    state.write_out("w1", str(run_dir / "w1-01.md"))
    state.write_head("w1", _git(repo, "rev-parse", "HEAD"))

    client = cast(HerdrClient, _StubClient(session))
    zcode = NullZCodeAdapter()
    first = ask.settle_ask("w1", 1000, client=client, zcode=zcode)
    assert "--- stop:" not in first.output
    assert state.read_failed_streak("w1") == 1

    # Re-settling the identical reply is idempotent (F6)
    repeat_same = ask.settle_ask("w1", 1000, client=client, zcode=zcode)
    assert "--- stop:" not in repeat_same.output
    assert state.read_failed_streak("w1") == 1

    # Distinct second failed ask triggers stop banner
    state.write_out("w1", str(run_dir / "w1-02.md"))
    second = ask.settle_ask("w1", 1000, client=client, zcode=zcode)
    assert "--- stop: 2 consecutive STATUS: failed" in second.output
    assert state.read_failed_streak("w1") == 2

    _write_pi_session(session, "SUMMARY: fixed\nSTATUS: done")
    state.write_out("w1", str(run_dir / "w1-03.md"))
    third = ask.settle_ask("w1", 1000, client=client, zcode=zcode)
    assert "--- stop:" not in third.output
    assert state.read_failed_streak("w1") == 0


def test_bare_pi_model_and_zcode_suffix_and_untracked_tree_clean(tmp_path: Path) -> None:
    catalog = "provider model\nprov expensive\n"
    canonical = spawn.require_exact_pi_model("expensive", catalog, "test")
    assert canonical == "prov/expensive"
    with pytest.raises(HdError, match="disallowed"):
        config.check_disallowed_model(
            "config.json",
            "worker",
            "worker",
            canonical,
            "",
            ("prov/expensive",),
            normalize=lambda v: spawn._canonical_pi_model(v, catalog),
        )

    # ZCode literal model suffix is not stripped as thinking (F5)
    with pytest.raises(HdError, match="disallowed"):
        config.check_disallowed_model(
            "config.json",
            "worker",
            "worker",
            "local/llm:high",
            "local/llm:low",
            ("local/llm:high",),
            normalize=spawn._model_normalizer("zcode"),
        )

    # Catalog row collision does not mis-canonicalize an exact provider/model (R2-1)
    collision_catalog = "provider model\na-provider z-provider/r2-test\nz-provider r2-test\n"
    assert (
        spawn._canonical_pi_model("z-provider/r2-test", collision_catalog) == "z-provider/r2-test"
    )
    assert spawn._canonical_pi_model("r2-test", collision_catalog) == "z-provider/r2-test"

    # _tree_clean detects untracked files even with status.showUntrackedFiles=no (F3)
    repo = _init_repo(tmp_path)
    _git(repo, "config", "status.showUntrackedFiles", "no")
    (repo / "accidental.txt").write_text("oops\n", encoding="utf-8")
    assert not ask._tree_clean(str(repo))


def test_settle_ask_skips_readonly_scope_when_head_moved_externally(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    run_dir = _setup_run_dir(monkeypatch, tmp_path)
    repo = _init_repo(tmp_path)
    start_head = _git(repo, "rev-parse", "HEAD")
    start_tree = _git(repo, "rev-parse", "HEAD^{tree}")

    (repo / "external.txt").write_text("ext\n", encoding="utf-8")
    _git(repo, "add", "external.txt")
    _git(repo, "commit", "-m", "external commit")

    session = tmp_path / "rev.jsonl"
    _write_pi_session(session, "SUMMARY: clean review\nSTATUS: done")
    out_file = run_dir / "rv-01.md"
    out_file.write_text("No findings.\n", encoding="utf-8")

    state.write("rv", "role", "reviewer")
    state.write("rv", "kind", "pi")
    state.write("rv", "cwd", str(repo))
    state.write("rv", "session", str(session))
    state.write("rv", "pane", "p2")
    state.write("rv", "mark", f"{session}\n0")
    state.write_out("rv", str(out_file))
    state.write_head("rv", start_head)
    state.write_base("rv", start_tree)

    settled = ask.settle_ask(
        "rv", 1000, client=cast(HerdrClient, _StubClient(session)), zcode=NullZCodeAdapter()
    )
    assert "HEAD moved externally" in settled.output
    assert "outside Scope" not in settled.output
    assert state.read_lines("rv", "outside") == []


def test_settle_ask_skips_worker_outside_autofix_when_head_diverged(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    run_dir = _setup_run_dir(monkeypatch, tmp_path)
    repo = _init_repo(tmp_path)
    (repo / "in_scope.txt").write_text("v1\n", encoding="utf-8")
    _git(repo, "add", "in_scope.txt")
    _git(repo, "commit", "-m", "add in_scope")
    start_head = _git(repo, "rev-parse", "HEAD")
    start_tree = _git(repo, "rev-parse", "HEAD^{tree}")

    _git(repo, "checkout", "-b", "rebased", "HEAD~1")
    (repo / "other.txt").write_text("from main\n", encoding="utf-8")
    _git(repo, "add", "other.txt")
    _git(repo, "commit", "-m", "diverged history")

    session = tmp_path / "w.jsonl"
    _write_pi_session(session, "SUMMARY: done\nSTATUS: done")
    out_file = run_dir / "w-01.md"
    out_file.write_text("done\n", encoding="utf-8")

    state.write("w", "role", "worker")
    state.write("w", "kind", "pi")
    state.write("w", "cwd", str(repo))
    state.write("w", "session", str(session))
    state.write("w", "pane", "p3")
    state.write("w", "mark", f"{session}\n0")
    state.write_out("w", str(out_file))
    state.write_head("w", start_head)
    state.write_base("w", start_tree)
    state.write_scope("w", ["in_scope.txt"])

    settled = ask.settle_ask(
        "w", 1000, client=cast(HerdrClient, _StubClient(session)), zcode=NullZCodeAdapter()
    )
    assert "HEAD diverged from ask start" in settled.output
    assert (
        "autofix" not in settled.output.lower()
        or "skipping outside-Scope autofix" in settled.output
    )
    assert state.read_autofix("w") == 0


def test_settle_ask_hints_elided_git_ref_on_claims_autofix_skip(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    run_dir = _setup_run_dir(monkeypatch, tmp_path)
    repo = _init_repo(tmp_path)
    session = tmp_path / "sc.jsonl"
    _write_pi_session(session, "SUMMARY: recon\nSTATUS: done")
    out_file = run_dir / "sc-01.md"
    lines = ["- `71ee753...:a.txt:1` — `one`" for _ in range(22)]
    out_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    state.write("sc", "role", "scout")
    state.write("sc", "kind", "pi")
    state.write("sc", "cwd", str(repo))
    state.write("sc", "session", str(session))
    state.write("sc", "pane", "p4")
    state.write("sc", "mark", f"{session}\n0")
    state.write_out("sc", str(out_file))
    state.write_head("sc", _git(repo, "rev-parse", "HEAD"))

    settled = ask.settle_ask(
        "sc", 1000, client=cast(HerdrClient, _StubClient(session)), zcode=NullZCodeAdapter()
    )
    assert "--- autofix skipped:" in settled.output
    assert "found '...' in git ref" in settled.output
