from __future__ import annotations

import copy
import json
import time
from pathlib import Path
from typing import Any

import hdlib.ask as ask
import hdlib.inspect as inspector
import hdlib.journal as journal_module
import hdlib.spawn as spawn_module
import hdlib.state as state
import pytest
from conftest import FakeTransport, HdEnv
from hdlib import env as environment
from hdlib.errors import HdError
from hdlib.transport import TurnResult


def _spawn(env: HdEnv, name: str, role: str, *extra: str) -> None:
    result = env.hd("spawn", name, role, *extra)
    assert result.returncode == 0, result.output


def _ask_id(env: HdEnv, name: str) -> str:
    return env.state_file(f"{name}.ask-id").read_text(encoding="utf-8").strip()


def _result_json(env: HdEnv, name: str, *extra: str) -> dict[str, Any]:
    result = env.hd("result", name, "--json", *extra)
    assert result.returncode == 0, result.output
    parsed: Any = json.loads(result.output)
    assert isinstance(parsed, dict)
    return parsed


def _done_hook(env: HdEnv) -> None:
    env.hook(
        "on-rpc-prompt",
        "write_payload(target)\nturn(session, 'did it\\nSTATUS: done')\n",
    )


def _activate_hd_env(hd_env: HdEnv, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(hd_env.home))
    monkeypatch.setenv("XDG_CACHE_HOME", str(hd_env.cache))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(hd_env.root / "config-home"))
    monkeypatch.setenv("HD_CONFIG", str(hd_env.config_path))
    monkeypatch.delenv("HD_SESSION", raising=False)
    monkeypatch.delenv("HC_TERMINAL_ID", raising=False)
    monkeypatch.setenv("HERDR_PANE_ID", "test:p0")
    monkeypatch.setenv("HERDR_WORKSPACE_ID", "w1")
    monkeypatch.delenv("PI_CODING_AGENT_DIR", raising=False)
    for var in ("HD_HARNESS", "HD_MODEL", "HD_THINKING", "HD_PI_EXTENSIONS"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.chdir(hd_env.repo)
    run_dir = environment.run_dir()
    assert run_dir == hd_env.run_dir
    return run_dir


def _in_memory_worker(
    hd_env: HdEnv,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    *,
    role: str = "worker",
    slot: str | None = None,
    model: str = "prov/m1",
) -> tuple[FakeTransport, Path]:
    run_dir = _activate_hd_env(hd_env, monkeypatch)
    fake = FakeTransport(run_dir)
    fake.add_worker(name, state="idle")
    state.write_role(name, role)
    state.write_slot(name, slot or role)
    state.write_kind(name, "pi")
    state.write_model(name, model)
    state.write_cwd(name, str(hd_env.repo))
    state.write_raw(name, "fallback", "[]\n")
    return fake, run_dir


def _seed_payload(name: str, ask_id: str, *, role: str) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "ask_id": ask_id,
        "name": name,
        "role": role,
        "model": "prov/m1",
        "status": "STATUS: done",
        "final_outcome": "ok",
        "head": "",
        "base_tree": "",
        "tree_snapshot": "",
        "brief_path": "",
        "payload_path": "",
        "gates": ask._recorded_gates(name),
    }


def _retry_turn(fake: FakeTransport, name: str, turn_id: int | None) -> TurnResult:
    worker = fake.workers[name]
    return TurnResult(
        turn_id=turn_id or 0,
        generation=worker.generation,
        status="done",
        text="done\nSTATUS: done",
        error=None,
        ctx="",
        blocked_ui=None,
        session_file=worker.session_file,
    )


def _interrupted_reviewer(
    hd_env: HdEnv, monkeypatch: pytest.MonkeyPatch
) -> tuple[FakeTransport, Path, str, str, str, int | None, dict[str, bool]]:
    fake, run_dir = _in_memory_worker(hd_env, monkeypatch, "rva", role="reviewer")
    historical_id = "a" * 32
    state.write_result("rva", historical_id, _seed_payload("rva", historical_id, role="reviewer"))

    def hook(name: str, text: str, turn_id: int) -> None:
        for line in text.splitlines():
            if line.startswith("OUTPUT_FILE: "):
                Path(line[len("OUTPUT_FILE: ") :]).write_text("No findings.\n", encoding="utf-8")
        return None

    fake.prompt_hook = hook
    asked = ask.cmd_ask(["rva", "Review HEAD.", "--no-wait"], fake)
    assert asked == "asked rva"
    current_id = state.read_ask_id("rva")
    review_id = state.read_review_id("rva")
    turn_id = state.read_turn_id("rva")
    flag = {"raise": True}
    original_journal = journal_module.journal_ask

    def flaky_journal(*args: Any, **kwargs: Any) -> Any:
        if flag["raise"]:
            raise RuntimeError("interrupted")
        return original_journal(*args, **kwargs)

    monkeypatch.setattr(journal_module, "journal_ask", flaky_journal)
    with pytest.raises(RuntimeError, match="interrupted"):
        ask.finish("rva", 600000, transport=fake)
    return fake, run_dir, historical_id, current_id, review_id, turn_id, flag


def test_ask_json_no_wait_returns_only_submission_identity(hd_env: HdEnv) -> None:
    _spawn(hd_env, "w1", "worker")
    _done_hook(hd_env)
    submitted = hd_env.hd(
        "ask",
        "w1",
        "Do the work.\n\nCheck: `true`\nScope: `src/impl.txt`",
        "--no-wait",
        "--timeout",
        "540000",
        "--json",
    )
    assert submitted.returncode == 0, submitted.output
    parsed: Any = json.loads(submitted.output)
    assert isinstance(parsed, dict)
    assert parsed["role"] == "worker"
    assert parsed["model"] == "prov/m1"
    assert isinstance(parsed["ask_id"], str) and parsed["ask_id"]
    assert submitted.output.strip().startswith("{")
    assert "asked w1" not in submitted.output

    ask_id = _ask_id(hd_env, "w1")
    assert parsed["ask_id"] == ask_id
    waited = hd_env.hd("wait", "w1")
    assert waited.returncode == 0, waited.output
    durable = _result_json(hd_env, "w1", "--ask-id", ask_id)
    assert durable["ask_id"] == ask_id
    assert durable["role"] == "worker"
    assert durable["model"] == "prov/m1"
    assert durable["final_outcome"] == "ok"


def test_ask_json_requires_no_wait(hd_env: HdEnv) -> None:
    _spawn(hd_env, "w1", "worker")
    _done_hook(hd_env)
    rejected = hd_env.hd("ask", "w1", "Do the work.", "--json")
    assert rejected.returncode != 0
    assert hd_env.prompt_calls("w1") == 0
    assert not (hd_env.run_dir / "w1.ask-start").exists()


def test_ask_plain_no_wait_output_unchanged_and_option_like_brief_text(hd_env: HdEnv) -> None:
    _spawn(hd_env, "w1", "worker")
    _done_hook(hd_env)
    brief = "Mention --json and --pinned-reviewer as plain text, then do the work."
    asked = hd_env.hd("ask", "w1", brief, "--no-wait")
    assert asked.returncode == 0, asked.output
    assert asked.output.strip() == "asked w1"
    assert hd_env.prompt_calls("w1") == 1
    waited = hd_env.hd("wait", "w1")
    assert waited.returncode == 0, waited.output


def _review_config(env: HdEnv, body: dict[str, Any]) -> None:
    (env.fake / "pi-models").write_text("prov m1\nprov m2\nprov strong\n", encoding="utf-8")
    env.write_config(body)


def test_pinned_reviewer_valid_returns_configured_model(hd_env: HdEnv) -> None:
    _review_config(
        hd_env,
        {
            "default": {"harness": "pi", "model": "prov/m1"},
            "slots": {
                "review-a": {
                    "role": "reviewer",
                    "harness": "pi",
                    "model": "prov/strong",
                    "fallback": [],
                }
            },
        },
    )
    _spawn(hd_env, "rva", "review-a")
    _done_hook(hd_env)
    submitted = hd_env.hd("ask", "rva", "Review HEAD.", "--no-wait", "--json", "--pinned-reviewer")
    assert submitted.returncode == 0, submitted.output
    parsed: Any = json.loads(submitted.output)
    assert isinstance(parsed, dict)
    assert parsed["role"] == "reviewer"
    assert parsed["model"] == "prov/strong"
    assert isinstance(parsed["ask_id"], str) and parsed["ask_id"]
    ask_id = _ask_id(hd_env, "rva")
    assert parsed["ask_id"] == ask_id
    waited = hd_env.hd("wait", "rva")
    assert waited.returncode == 0, waited.output
    durable = _result_json(hd_env, "rva", "--ask-id", ask_id)
    assert durable["role"] == "reviewer"
    assert durable["model"] == "prov/strong"


def test_pinned_reviewer_rejects_wrong_role_before_prompt(hd_env: HdEnv) -> None:
    _spawn(hd_env, "w1", "worker")
    _done_hook(hd_env)
    rejected = hd_env.hd("ask", "w1", "Do the work.", "--no-wait", "--json", "--pinned-reviewer")
    assert rejected.returncode != 0
    assert "pinned reviewer" in rejected.output
    assert hd_env.prompt_calls("w1") == 0
    assert not (hd_env.run_dir / "w1.ask-start").exists()

    _spawn(hd_env, "rv2", "reviewer")
    rejected_slot = hd_env.hd(
        "ask", "rv2", "Review HEAD.", "--no-wait", "--json", "--pinned-reviewer"
    )
    assert rejected_slot.returncode != 0
    assert "pinned reviewer" in rejected_slot.output
    assert hd_env.prompt_calls("rv2") == 0


def test_pinned_reviewer_requires_json(hd_env: HdEnv) -> None:
    _review_config(
        hd_env,
        {
            "default": {"harness": "pi", "model": "prov/m1"},
            "slots": {
                "review-a": {
                    "role": "reviewer",
                    "harness": "pi",
                    "model": "prov/m1",
                    "fallback": [],
                }
            },
        },
    )
    _spawn(hd_env, "rva", "review-a")
    _done_hook(hd_env)
    rejected = hd_env.hd("ask", "rva", "Review HEAD.", "--no-wait", "--pinned-reviewer")
    assert rejected.returncode != 0
    assert hd_env.prompt_calls("rva") == 0


def test_pinned_reviewer_rejects_inherited_fallback(hd_env: HdEnv) -> None:
    _review_config(
        hd_env,
        {
            "default": {
                "harness": "pi",
                "model": "prov/m1",
                "fallback": [{"model": "prov/m2"}],
            },
            "slots": {"review-a": {"role": "reviewer", "harness": "pi", "model": "prov/m1"}},
        },
    )
    _spawn(hd_env, "rva", "review-a")
    _done_hook(hd_env)
    rejected = hd_env.hd("ask", "rva", "Review HEAD.", "--no-wait", "--json", "--pinned-reviewer")
    assert rejected.returncode != 0
    assert "pinned reviewer" in rejected.output
    assert "fallback" in rejected.output
    assert hd_env.prompt_calls("rva") == 0
    assert not (hd_env.run_dir / "w1.ask-start").exists()
    assert not (hd_env.run_dir / "rva.ask-start").exists()


def test_pinned_reviewer_rejects_actual_model_not_slot_model(hd_env: HdEnv) -> None:
    _review_config(
        hd_env,
        {
            "default": {"harness": "pi", "model": "prov/m1"},
            "slots": {
                "review-a": {
                    "role": "reviewer",
                    "harness": "pi",
                    "model": "prov/strong",
                    "fallback": [],
                }
            },
        },
    )
    _spawn(hd_env, "rva", "review-a", "--model", "prov/m1")
    _done_hook(hd_env)
    rejected = hd_env.hd("ask", "rva", "Review HEAD.", "--no-wait", "--json", "--pinned-reviewer")
    assert rejected.returncode != 0
    assert "pinned reviewer" in rejected.output
    assert hd_env.prompt_calls("rva") == 0
    assert not (hd_env.run_dir / "rva.ask-start").exists()


def test_check_final_timed_out_false_after_successful_retry_journal_keeps_history(
    hd_env: HdEnv,
) -> None:
    _spawn(hd_env, "w1", "worker")
    _done_hook(hd_env)
    asked = hd_env.hd(
        "ask", "w1", "Do the work.\n\nCheck: `true`\nScope: `src/impl.txt`", "--no-wait"
    )
    assert asked.returncode == 0, asked.output
    assert asked.output.strip() == "asked w1"
    (hd_env.run_dir / "w1.check-timed-out").touch()
    (hd_env.run_dir / "w1.check-timeout-pending").touch()

    waited = hd_env.hd("wait", "w1", "--timeout", "15000")
    assert waited.returncode == 0, waited.output
    assert "STATUS: done" in waited.output
    result = _result_json(hd_env, "w1")
    gates = result["gates"]
    assert isinstance(gates, dict)
    check = gates["check"]
    assert isinstance(check, dict)
    assert check["timed_out"] is False
    assert check["ok"] is True
    assert check["exit_code"] == 0

    events = [entry for entry in hd_env.journal_entries("ask") if entry.get("name") == "w1"]
    assert events
    assert events[-1]["check_timed_out"] is True
    assert events[-1]["final_outcome"] == "ok"


def test_stop_open_ask_publishes_stopped_result_and_retains_history(hd_env: HdEnv) -> None:
    _spawn(hd_env, "w1", "worker")
    _done_hook(hd_env)
    first_ask = hd_env.hd("ask", "w1", "Do the work.\n\nCheck: `true`\nScope: `src/impl.txt`")
    assert first_ask.returncode == 0, first_ask.output
    first_id = _ask_id(hd_env, "w1")
    first_raw = (hd_env.run_dir / "results" / f"{first_id}.json").read_text(encoding="utf-8")

    hd_env.hook("on-rpc-prompt", "hold_until_release()\nturn(session, 'STATUS: done')\n")
    asked = hd_env.hd("ask", "w1", "Do more work.", "--no-wait")
    assert asked.returncode == 0, asked.output
    assert asked.output.strip() == "asked w1"
    second_id = _ask_id(hd_env, "w1")
    assert second_id != first_id

    stopped = hd_env.hd("stop", "w1")
    assert stopped.returncode == 0, stopped.output
    result = _result_json(hd_env, "w1", "--ask-id", second_id)
    assert result["final_outcome"] == "stopped"
    assert result["status"] == "STATUS: stopped"
    latest = _result_json(hd_env, "w1")
    assert latest["ask_id"] == second_id
    historical = _result_json(hd_env, "w1", "--ask-id", first_id)
    assert historical["final_outcome"] == "ok"
    assert (hd_env.run_dir / "results" / f"{first_id}.json").read_text(
        encoding="utf-8"
    ) == first_raw

    stopped_raw = (hd_env.run_dir / "results" / f"{second_id}.json").read_text(encoding="utf-8")
    again = hd_env.hd("stop", "w1")
    assert again.returncode == 0, again.output
    assert (hd_env.run_dir / "results" / f"{second_id}.json").read_text(
        encoding="utf-8"
    ) == stopped_raw
    assert _result_json(hd_env, "w1")["ask_id"] == second_id


def test_initial_prompt_failure_publishes_failed_result_and_later_stop_keeps_it(
    hd_env: HdEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, run_dir = _in_memory_worker(hd_env, monkeypatch, "w1")

    fake.prompt_error = HdError("boom prompt")
    with pytest.raises(HdError, match="boom prompt"):
        ask.cmd_ask(["w1", "Do the work.", "--no-wait"], fake)

    ask_id = state.read_ask_id("w1")
    assert ask_id
    assert state.exists("w1", "ask-end")
    parsed: Any = json.loads(inspector.cmd_result_json("w1", ask_id=ask_id))
    assert parsed["final_outcome"] == "fail"
    assert parsed["ask_id"] == ask_id
    raw_before = (run_dir / "results" / f"{ask_id}.json").read_text(encoding="utf-8")

    fake.prompt_error = None
    stopped = spawn_module.cmd_stop("w1", transport=fake)
    assert "stopped w1" in stopped
    assert (run_dir / "results" / f"{ask_id}.json").read_text(encoding="utf-8") == raw_before
    assert state.read_last_result("w1") == ask_id


def test_settlement_visibility_interruption_before_review_ledger(
    hd_env: HdEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, _run_dir, historical_id, current_id, review_id, turn_id, flag = _interrupted_reviewer(
        hd_env, monkeypatch
    )
    staged: Any = json.loads(state.result_path(current_id).read_text(encoding="utf-8"))
    assert staged["final_outcome"] == "ok"
    assert not state.exists("rva", "ask-end")
    assert review_id
    assert not (hd_env.run_root / "review-done" / review_id).is_file()
    with pytest.raises(HdError, match="no result for ask_id"):
        inspector.cmd_result_json("rva", ask_id=current_id)
    with pytest.raises(HdError, match="no result for rva"):
        inspector.cmd_result_json("rva")
    historical: Any = json.loads(inspector.cmd_result_json("rva", ask_id=historical_id))
    assert historical["final_outcome"] == "ok"

    flag["raise"] = False
    settled = ask.finish("rva", 600000, transport=fake, turn=_retry_turn(fake, "rva", turn_id))
    assert "STATUS: done" in settled
    assert state.exists("rva", "ask-end")
    assert (hd_env.run_root / "review-done" / review_id).is_file()
    completed: Any = json.loads(inspector.cmd_result_json("rva", ask_id=current_id))
    assert completed["final_outcome"] == "ok"
    latest: Any = json.loads(inspector.cmd_result_json("rva"))
    assert latest["ask_id"] == current_id


def test_settlement_visibility_stop_replaces_staged_ok_with_stopped(
    hd_env: HdEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, _run_dir, _historical_id, current_id, review_id, _turn_id, flag = _interrupted_reviewer(
        hd_env, monkeypatch
    )
    staged: Any = json.loads(state.result_path(current_id).read_text(encoding="utf-8"))
    assert staged["final_outcome"] == "ok"
    with pytest.raises(HdError, match="no result for ask_id"):
        inspector.cmd_result_json("rva", ask_id=current_id)

    flag["raise"] = False
    stopped = spawn_module.cmd_stop("rva", transport=fake)
    assert "stopped rva" in stopped
    assert state.exists("rva", "ask-end")
    assert review_id
    assert not (hd_env.run_root / "review-done" / review_id).is_file()
    parsed: Any = json.loads(inspector.cmd_result_json("rva", ask_id=current_id))
    assert parsed["final_outcome"] == "stopped"
    assert parsed["status"] == "STATUS: stopped"
    latest: Any = json.loads(inspector.cmd_result_json("rva"))
    assert latest["ask_id"] == current_id
    raw_before = state.result_path(current_id).read_text(encoding="utf-8")

    again = spawn_module.cmd_stop("rva", transport=fake)
    assert "stopped rva" in again
    assert state.result_path(current_id).read_text(encoding="utf-8") == raw_before


def test_settlement_visibility_pointer_repair_after_interrupted_write(
    hd_env: HdEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake, _run_dir = _in_memory_worker(hd_env, monkeypatch, "w1")
    prior_id = "a" * 32
    current_id = "d" * 32
    state.write_result("w1", prior_id, _seed_payload("w1", prior_id, role="worker"))
    state.write_ask_id("w1", current_id)
    state.write_ask_start("w1", int(time.time()))
    state.remove("w1", "ask-end")
    original_atomic = state._atomic_write
    flag = {"fail_pointer": True}

    def flaky_atomic(target: Path, value: str) -> None:
        if flag["fail_pointer"] and target.name.endswith(".last-result"):
            flag["fail_pointer"] = False
            raise RuntimeError("interrupted pointer")
        original_atomic(target, value)

    monkeypatch.setattr(state, "_atomic_write", flaky_atomic)
    gates = ask._recorded_gates("w1")
    with pytest.raises(RuntimeError, match="interrupted pointer"):
        ask._persist_result(
            "w1", ask_id=current_id, status="STATUS: done", final_outcome="ok", gates=gates
        )
    assert state.result_path(current_id).is_file()
    assert state.read_last_result("w1") == prior_id
    raw_before = state.result_path(current_id).read_text(encoding="utf-8")

    ask._persist_result(
        "w1", ask_id=current_id, status="STATUS: done", final_outcome="ok", gates=gates
    )
    assert state.read_last_result("w1") == current_id
    assert state.result_path(current_id).read_text(encoding="utf-8") == raw_before

    ask._persist_result(
        "w1", ask_id=current_id, status="STATUS: failed", final_outcome="fail", gates=gates
    )
    assert state.result_path(current_id).read_text(encoding="utf-8") == raw_before
    assert state.read_last_result("w1") == current_id

    state.write_ask_end("w1", int(time.time()))
    latest: Any = json.loads(inspector.cmd_result_json("w1"))
    assert latest["ask_id"] == current_id
    assert latest["final_outcome"] == "ok"
    historical: Any = json.loads(inspector.cmd_result_json("w1", ask_id=prior_id))
    assert historical["ask_id"] == prior_id


def test_result_json_rejects_contradictory_successful_gates(hd_env: HdEnv) -> None:
    _spawn(hd_env, "w1", "worker")
    _done_hook(hd_env)
    asked = hd_env.hd("ask", "w1", "Do the work.\n\nCheck: `true`\nScope: `src/impl.txt`")
    assert asked.returncode == 0, asked.output
    ask_id = _ask_id(hd_env, "w1")
    stored = hd_env.run_dir / "results" / f"{ask_id}.json"
    original: Any = json.loads(stored.read_text(encoding="utf-8"))
    assert isinstance(original, dict)

    def rejected(mutated: dict[str, Any]) -> None:
        stored.write_text(json.dumps(mutated), encoding="utf-8")
        bad = hd_env.hd("result", "w1", "--json", "--ask-id", ask_id)
        assert bad.returncode == 1, bad.output
        assert "corrupt result" in bad.output

    claims_bad = copy.deepcopy(original)
    claims_bad["gates"]["claims"].update({"ok": True, "ran": True, "bad": 1})
    rejected(claims_bad)

    claims_found = copy.deepcopy(original)
    claims_found["gates"]["claims"].update({"ok": True, "ran": True, "found": 1})
    rejected(claims_found)

    red_bad = copy.deepcopy(original)
    red_bad["gates"]["red"].update({"ran": True, "ok": True, "skipped": False, "exit_code": 0})
    rejected(red_bad)

    check_bad = copy.deepcopy(original)
    check_bad["gates"]["check"].update({"ran": True, "ok": True, "skipped": False, "exit_code": 1})
    rejected(check_bad)

    stored.write_text(json.dumps(original), encoding="utf-8")
    assert _result_json(hd_env, "w1", "--ask-id", ask_id)["ask_id"] == ask_id


def test_result_json_keeps_honest_non_ok_gates(hd_env: HdEnv) -> None:
    _spawn(hd_env, "w1", "worker")
    _done_hook(hd_env)
    asked = hd_env.hd("ask", "w1", "Do the work.\n\nCheck: `true`\nScope: `src/impl.txt`")
    assert asked.returncode == 0, asked.output
    ask_id = _ask_id(hd_env, "w1")
    stored = hd_env.run_dir / "results" / f"{ask_id}.json"
    original: Any = json.loads(stored.read_text(encoding="utf-8"))

    honest_claims = copy.deepcopy(original)
    honest_claims["gates"]["claims"].update(
        {"ran": True, "ok": False, "bad": 1, "found": 0, "autofix_skipped": False}
    )
    stored.write_text(json.dumps(honest_claims), encoding="utf-8")
    accepted = _result_json(hd_env, "w1", "--ask-id", ask_id)
    accepted_gates = accepted["gates"]
    assert isinstance(accepted_gates, dict)
    assert accepted_gates["claims"]["ok"] is False
    assert accepted_gates["claims"]["bad"] == 1

    honest_check = copy.deepcopy(original)
    honest_check["gates"]["check"].update({"ran": True, "ok": False, "exit_code": 1})
    stored.write_text(json.dumps(honest_check), encoding="utf-8")
    assert _result_json(hd_env, "w1", "--ask-id", ask_id)["gates"]["check"]["exit_code"] == 1

    honest_red = copy.deepcopy(original)
    honest_red["gates"]["red"].update({"ran": True, "ok": False, "exit_code": 0})
    stored.write_text(json.dumps(honest_red), encoding="utf-8")
    assert _result_json(hd_env, "w1", "--ask-id", ask_id)["gates"]["red"]["ok"] is False

    honest_red_ok = copy.deepcopy(original)
    honest_red_ok["gates"]["red"].update({"ran": True, "ok": True, "exit_code": 1})
    stored.write_text(json.dumps(honest_red_ok), encoding="utf-8")
    assert _result_json(hd_env, "w1", "--ask-id", ask_id)["gates"]["red"]["exit_code"] == 1
