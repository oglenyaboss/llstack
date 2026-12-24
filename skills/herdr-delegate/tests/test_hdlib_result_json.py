from __future__ import annotations

import contextlib
import copy
import errno
import json
import os
import signal
import subprocess
import time
from pathlib import Path

import pytest
from conftest import HdEnv


def _spawn(env: HdEnv, name: str, role: str) -> None:
    result = env.hd("spawn", name, role)
    assert result.returncode == 0, result.output


def _ask(env: HdEnv, name: str, brief: str, *extra: str) -> str:
    result = env.hd("ask", name, brief, *extra)
    assert result.returncode == 0, result.output
    return result.output


def _ask_id(env: HdEnv, name: str) -> str:
    return env.state_file(f"{name}.ask-id").read_text(encoding="utf-8").strip()


def _result_json(env: HdEnv, name: str, *extra: str) -> dict[str, object]:
    result = env.hd("result", name, "--json", *extra)
    assert result.returncode == 0, result.output
    parsed: object = json.loads(result.output)
    assert isinstance(parsed, dict)
    return {str(key): value for key, value in parsed.items()}


def test_result_json_persists_settled_worker_gates(hd_env: HdEnv) -> None:
    _spawn(hd_env, "w1", "worker")
    hd_env.hook(
        "on-rpc-prompt",
        ""
        "Path('src').mkdir(exist_ok=True)\n"
        "Path('src/impl.txt').write_text('hello\\n', encoding='utf-8')\n"
        "Path('tests').mkdir(exist_ok=True)\n"
        "Path('tests/check.sh').write_text("
        "'grep -q hello src/impl.txt\\n', encoding='utf-8')\n"
        "write_payload(target)\n"
        "turn(session, 'did it\\nSTATUS: done')\n",
    )
    _ask(
        hd_env,
        "w1",
        "Do the work.\n\nCheck: `bash tests/check.sh`\nScope: `src/impl.txt` `tests/check.sh`",
    )
    ask_id = _ask_id(hd_env, "w1")
    stored = hd_env.run_dir / "results" / f"{ask_id}.json"
    assert stored.is_file()
    data: object = json.loads(stored.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    assert data["schema_version"] == 1
    assert data["ask_id"] == ask_id
    assert data["name"] == "w1"
    assert data["role"] == "worker"
    assert data["model"] == "prov/m1"
    assert data["status"] == "STATUS: done"
    assert data["final_outcome"] == "ok"
    assert isinstance(data["head"], str) and data["head"]
    assert isinstance(data["base_tree"], str) and data["base_tree"]
    assert isinstance(data["tree_snapshot"], str) and data["tree_snapshot"]
    assert Path(str(data["brief_path"])).is_file()
    assert Path(str(data["payload_path"])).is_file()
    gates = data["gates"]
    assert isinstance(gates, dict)
    for gate_name in ("check", "red", "scope", "claims"):
        gate = gates[gate_name]
        assert isinstance(gate, dict)
        assert {"ran", "ok", "skipped"} <= set(gate)
    assert gates["check"]["exit_code"] == 0
    assert gates["red"]["ok"] is True
    assert gates["scope"]["outside"] == []


def test_result_json_selects_historical_ask_and_rejects_missing(hd_env: HdEnv) -> None:
    _spawn(hd_env, "w1", "worker")
    hd_env.hook(
        "on-rpc-prompt",
        "write_payload(target)\nturn(session, 'did it\\nSTATUS: done')\n",
    )
    brief = "Do the work.\n\nCheck: `true`\nScope: `src/impl.txt`"
    _ask(hd_env, "w1", brief)
    first_id = _ask_id(hd_env, "w1")
    _ask(hd_env, "w1", brief)
    second_id = _ask_id(hd_env, "w1")
    assert first_id != second_id

    latest = _result_json(hd_env, "w1")
    assert latest["ask_id"] == second_id
    historical = _result_json(hd_env, "w1", "--ask-id", first_id)
    assert historical["ask_id"] == first_id

    missing = subprocess.run(
        [str(hd_env.hd_path), "result", "w1", "--json", "--ask-id", "deadbeef"],
        cwd=str(hd_env.repo),
        env=hd_env.child_env(),
        capture_output=True,
        text=True,
    )
    assert missing.returncode == 1
    assert missing.stderr.startswith("hd:")
    assert missing.stdout == ""


def test_result_json_survives_repeated_wait_on_settled_ask(hd_env: HdEnv) -> None:
    _spawn(hd_env, "w1", "worker")
    hd_env.hook(
        "on-rpc-prompt",
        "write_payload(target)\nturn(session, 'did it\\nSTATUS: done')\n",
    )
    _ask(
        hd_env,
        "w1",
        "Do the work.\n\nCheck: `true`\nScope: `src/impl.txt`",
    )
    before = _result_json(hd_env, "w1")
    for _ in range(2):
        waited = hd_env.hd("wait", "w1")
        assert waited.returncode == 0, waited.output
    after = _result_json(hd_env, "w1")
    assert after == before
    gates = after["gates"]
    assert isinstance(gates, dict)
    check = gates["check"]
    scope = gates["scope"]
    assert isinstance(check, dict) and isinstance(scope, dict)
    assert check["exit_code"] == 0
    assert scope["outside"] == []


def test_result_json_marks_claims_autofix_skipped_as_unverified(hd_env: HdEnv) -> None:
    _spawn(hd_env, "sc1", "scout")
    citations = "\n".join(f"- `src/m{index}.txt:1` — `x`" for index in range(1, 21))
    hd_env.hook(
        "on-rpc-prompt",
        ""
        f"payload = {citations!r} + '\\n'\n"
        "Path(payload_path(target)).write_text(payload, encoding='utf-8')\n"
        "turn(session, 'STATUS: done')\n",
    )
    answered = _ask(hd_env, "sc1", "Find the modules.")
    assert "--- autofix skipped: claims:" in answered
    result = _result_json(hd_env, "sc1")
    gates = result["gates"]
    assert isinstance(gates, dict)
    claims = gates["claims"]
    assert isinstance(claims, dict)
    assert claims["autofix_skipped"] is True
    assert claims["bad"] == 20
    assert claims["ok"] is False


def test_result_json_rejects_mismatched_identity_and_missing_fields(hd_env: HdEnv) -> None:
    _spawn(hd_env, "w1", "worker")
    hd_env.hook(
        "on-rpc-prompt",
        "write_payload(target)\nturn(session, 'did it\\nSTATUS: done')\n",
    )
    _ask(
        hd_env,
        "w1",
        "Do the work.\n\nCheck: `true`\nScope: `src/impl.txt`",
    )
    ask_id = _ask_id(hd_env, "w1")
    stored = hd_env.run_dir / "results" / f"{ask_id}.json"
    original: object = json.loads(stored.read_text(encoding="utf-8"))
    assert isinstance(original, dict)

    wrong_name = hd_env.hd("result", "w2", "--json", "--ask-id", ask_id)
    assert wrong_name.returncode == 1
    assert wrong_name.output.startswith("hd:")
    assert "no result for w2" in wrong_name.output

    wrong_id = hd_env.hd("result", "w1", "--json", "--ask-id", "f" * 32)
    assert wrong_id.returncode == 1
    assert wrong_id.output.startswith("hd:") and "no result for ask_id" in wrong_id.output

    mismatched = copy.deepcopy(original)
    mismatched["ask_id"] = "f" * 32
    stored.write_text(json.dumps(mismatched), encoding="utf-8")
    bad_id = hd_env.hd("result", "w1", "--json", "--ask-id", ask_id)
    assert bad_id.returncode == 1
    assert bad_id.output.startswith("hd:") and "corrupt result" in bad_id.output

    for field in ("role", "gates", "payload_path"):
        missing = copy.deepcopy(original)
        del missing[field]
        stored.write_text(json.dumps(missing), encoding="utf-8")
        rejected = hd_env.hd("result", "w1", "--json", "--ask-id", ask_id)
        assert rejected.returncode == 1
        assert rejected.output.startswith("hd:") and "corrupt result" in rejected.output

    missing_gate = copy.deepcopy(original)
    del missing_gate["gates"]["claims"]
    stored.write_text(json.dumps(missing_gate), encoding="utf-8")
    rejected_gate = hd_env.hd("result", "w1", "--json", "--ask-id", ask_id)
    assert rejected_gate.returncode == 1
    assert rejected_gate.output.startswith("hd:") and "gates.claims" in rejected_gate.output

    bad_flag = copy.deepcopy(original)
    bad_flag["gates"]["scope"]["ran"] = "yes"
    stored.write_text(json.dumps(bad_flag), encoding="utf-8")
    rejected_flag = hd_env.hd("result", "w1", "--json", "--ask-id", ask_id)
    assert rejected_flag.returncode == 1
    assert rejected_flag.output.startswith("hd:") and "gates.scope.ran" in rejected_flag.output

    stored.write_text(json.dumps(original), encoding="utf-8")
    restored = _result_json(hd_env, "w1", "--ask-id", ask_id)
    assert restored["ask_id"] == ask_id


def test_result_json_scout_outside_scope_sets_scope_ok_false(hd_env: HdEnv) -> None:
    _spawn(hd_env, "sc1", "scout")
    hd_env.hook(
        "on-rpc-prompt",
        ""
        "Path('src/evil.txt').write_text('evil\\n', encoding='utf-8')\n"
        "write_payload(target)\n"
        "turn(session, 'STATUS: done')\n",
    )
    _ask(hd_env, "sc1", "Map the repository.")
    result = _result_json(hd_env, "sc1")
    gates = result["gates"]
    assert isinstance(gates, dict)
    scope = gates["scope"]
    assert isinstance(scope, dict)
    assert scope["ran"] is True
    assert scope["ok"] is False
    assert scope["outside"] == ["src/evil.txt"]


def test_result_json_preserves_check_gates_on_local_error(hd_env: HdEnv) -> None:
    _spawn(hd_env, "w1", "worker")
    hd_env.hook(
        "on-rpc-prompt",
        ""
        "if attempt == 1:\n"
        "    turn(session, 'did it\\nSTATUS: done')\n"
        "else:\n"
        "    prompt_failure('autofix send refused')\n",
    )
    failed = hd_env.hd(
        "ask",
        "w1",
        "Do the work.\n\nCheck: `test -f src/missing.txt`",
    )
    assert failed.returncode == 0, failed.output
    assert "STATUS: local_error" in failed.output
    result = _result_json(hd_env, "w1")
    gates = result["gates"]
    assert isinstance(gates, dict)
    check = gates["check"]
    scope = gates["scope"]
    assert isinstance(check, dict) and isinstance(scope, dict)
    assert check["ran"] is True
    assert check["skipped"] is False
    assert check["ok"] is False
    assert check["exit_code"] == 1
    assert scope["ran"] is True
    assert scope["skipped"] is False
    assert scope["base_diverged"] is False


def test_result_json_ui_critic_provider_error_preserves_scope_gates(hd_env: HdEnv) -> None:
    (hd_env.fake / "pi-models").write_text("prov m1\nprov strong\n", encoding="utf-8")
    hd_env.write_config(
        {
            "default": {"harness": "pi", "model": "prov/m1"},
            "slots": {"uc": {"role": "ui-critic", "harness": "pi", "model": "prov/strong"}},
        }
    )
    _spawn(hd_env, "uc", "uc")
    hd_env.hook(
        "on-rpc-prompt",
        ""
        "Path('src/evil.txt').write_text('evil\\n', encoding='utf-8')\n"
        "turn(session, 'partial', 'error', 'overloaded')\n",
    )
    failed = hd_env.hd("ask", "uc", "Critique the screen.")
    assert failed.returncode == 0, failed.output
    result = _result_json(hd_env, "uc")
    gates = result["gates"]
    assert isinstance(gates, dict)
    scope = gates["scope"]
    check = gates["check"]
    assert isinstance(scope, dict) and isinstance(check, dict)
    assert scope["ran"] is True
    assert scope["skipped"] is False
    assert scope["ok"] is False
    assert scope["outside"] == ["src/evil.txt"]
    assert check["ran"] is False
    assert check["skipped"] is True


def _kill_worker(hd_env: HdEnv, name: str) -> None:
    meta_path = hd_env.run_dir / f"{name}.meta.json"
    meta: object = json.loads(meta_path.read_text(encoding="utf-8"))
    assert isinstance(meta, dict)
    for key in ("holder_pid", "pi_pid"):
        pid = meta.get(key)
        if isinstance(pid, int) and pid > 1:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
    from hdlib.pi_rpc import RpcTransport

    transport = RpcTransport()
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if transport.probe(hd_env.run_dir, name) == "dead":
            return
        time.sleep(0.05)
    raise AssertionError(f"worker {name} did not die")


def test_result_json_persists_gates_when_pending_autofix_dispatch_fails(hd_env: HdEnv) -> None:
    _spawn(hd_env, "w1", "worker")
    hd_env.hook("on-rpc-prompt", "turn(session, 'did it\\nSTATUS: done')\n")
    _ask(
        hd_env,
        "w1",
        "Do the work.\n\nCheck: `test -f src/missing.txt`",
        "--no-wait",
    )
    run_dir = hd_env.run_dir
    turn_id = int((run_dir / "w1.turn-id").read_text(encoding="utf-8").strip())
    (run_dir / "w1.check-exit").write_text("1\n", encoding="utf-8")
    (run_dir / "w1.gate-timings").write_text(
        json.dumps({"check_s": 1, "scope_s": 1, "claims_s": None, "red_s": None}),
        encoding="utf-8",
    )
    (run_dir / "w1.changed").write_text("src/a.txt\n", encoding="utf-8")
    (run_dir / "w1.outside").write_text("", encoding="utf-8")
    (run_dir / "w1.pending-kind").write_text("autofix\n", encoding="utf-8")
    (run_dir / "w1.pending-prompt").write_text("Fix the check.\n", encoding="utf-8")
    (run_dir / "w1.pending-data").write_text(
        json.dumps(
            {
                "failed_at": int(time.time()),
                "old_turn_id": turn_id,
                "output": "--- check failed\n",
                "rounds": 1,
                "reasons": ["check"],
                "causes": ["check"],
            }
        ),
        encoding="utf-8",
    )
    _kill_worker(hd_env, "w1")

    waited = hd_env.hd("wait", "w1", "--timeout", "5000")
    assert waited.returncode == 1
    assert waited.output.startswith("hd:")
    result = _result_json(hd_env, "w1")
    assert result["status"] == "STATUS: worker_exited"
    assert result["final_outcome"] == "worker_exited"
    gates = result["gates"]
    assert isinstance(gates, dict)
    check = gates["check"]
    scope = gates["scope"]
    assert isinstance(check, dict) and isinstance(scope, dict)
    assert check["ran"] is True
    assert check["ok"] is False
    assert check["exit_code"] == 1
    assert scope["ran"] is True
    assert scope["changed"] == ["src/a.txt"]


def test_result_json_sanitizes_non_utf8_scope_paths(hd_env: HdEnv) -> None:
    probe = hd_env.root / os.fsdecode(b"caf\xe9.probe")
    try:
        probe.write_text("probe\n", encoding="utf-8")
    except OSError as error:
        if error.errno in (errno.EILSEQ, errno.EINVAL):
            pytest.skip("filesystem does not accept a non-UTF-8 filename")
        raise
    probe.unlink()
    _spawn(hd_env, "sc1", "scout")
    hd_env.hook(
        "on-rpc-prompt",
        ""
        "Path(os.fsdecode(b'src/caf\\xe9.md')).write_text('note\\n', encoding='utf-8')\n"
        "write_payload(target)\n"
        "turn(session, 'STATUS: done')\n",
    )
    answered = hd_env.hd("ask", "sc1", "Map the repository.")
    assert answered.returncode == 0, answered.output
    result = _result_json(hd_env, "sc1")
    gates = result["gates"]
    assert isinstance(gates, dict)
    scope = gates["scope"]
    assert isinstance(scope, dict)
    expected = "src/caf\ufffd.md"
    assert scope["changed"] == [expected]
    assert scope["outside"] == [expected]
    assert scope["ok"] is False


def _config_ui_critic(env: HdEnv) -> None:
    (env.fake / "pi-models").write_text("prov m1\nprov strong\n", encoding="utf-8")
    env.write_config(
        {
            "default": {"harness": "pi", "model": "prov/m1"},
            "slots": {"uc": {"role": "ui-critic", "harness": "pi", "model": "prov/strong"}},
        }
    )


def test_result_json_rejects_missing_or_invalid_gate_fields(hd_env: HdEnv) -> None:
    _spawn(hd_env, "w1", "worker")
    hd_env.hook(
        "on-rpc-prompt",
        "write_payload(target)\nturn(session, 'did it\\nSTATUS: done')\n",
    )
    _ask(
        hd_env,
        "w1",
        "Do the work.\n\nCheck: `true`\nScope: `src/impl.txt`",
    )
    ask_id = _ask_id(hd_env, "w1")
    stored = hd_env.run_dir / "results" / f"{ask_id}.json"
    original: object = json.loads(stored.read_text(encoding="utf-8"))
    assert isinstance(original, dict)

    missing_check_code = copy.deepcopy(original)
    del missing_check_code["gates"]["check"]["exit_code"]
    stored.write_text(json.dumps(missing_check_code), encoding="utf-8")
    rejected_check = hd_env.hd("result", "w1", "--json", "--ask-id", ask_id)
    assert rejected_check.returncode == 1
    assert rejected_check.output.startswith("hd:")
    assert "corrupt result" in rejected_check.output
    assert "gates.check.exit_code" in rejected_check.output

    bad_scope_paths = copy.deepcopy(original)
    bad_scope_paths["gates"]["scope"]["outside"] = "src/impl.txt"
    stored.write_text(json.dumps(bad_scope_paths), encoding="utf-8")
    rejected_scope = hd_env.hd("result", "w1", "--json", "--ask-id", ask_id)
    assert rejected_scope.returncode == 1
    assert rejected_scope.output.startswith("hd:")
    assert "corrupt result" in rejected_scope.output
    assert "gates.scope.outside" in rejected_scope.output

    missing_claims_bad = copy.deepcopy(original)
    del missing_claims_bad["gates"]["claims"]["bad"]
    stored.write_text(json.dumps(missing_claims_bad), encoding="utf-8")
    rejected_claims = hd_env.hd("result", "w1", "--json", "--ask-id", ask_id)
    assert rejected_claims.returncode == 1
    assert rejected_claims.output.startswith("hd:")
    assert "corrupt result" in rejected_claims.output
    assert "gates.claims.bad" in rejected_claims.output

    bad_autofix_skipped = copy.deepcopy(original)
    bad_autofix_skipped["gates"]["claims"]["autofix_skipped"] = "false"
    stored.write_text(json.dumps(bad_autofix_skipped), encoding="utf-8")
    rejected_autofix = hd_env.hd("result", "w1", "--json", "--ask-id", ask_id)
    assert rejected_autofix.returncode == 1
    assert rejected_autofix.output.startswith("hd:")
    assert "corrupt result" in rejected_autofix.output
    assert "gates.claims.autofix_skipped" in rejected_autofix.output

    bool_not_int = copy.deepcopy(original)
    bool_not_int["gates"]["claims"]["cited"] = True
    stored.write_text(json.dumps(bool_not_int), encoding="utf-8")
    rejected_int = hd_env.hd("result", "w1", "--json", "--ask-id", ask_id)
    assert rejected_int.returncode == 1
    assert rejected_int.output.startswith("hd:")
    assert "gates.claims.cited" in rejected_int.output


def test_result_json_ui_critic_unverifiable_diff_scope_ok_false(hd_env: HdEnv) -> None:
    _config_ui_critic(hd_env)
    _spawn(hd_env, "uc", "uc")
    hd_env.hook(
        "on-rpc-prompt",
        ""
        "state_file('uc.base').write_text('0' * 40 + '\\n', encoding='utf-8')\n"
        "write_payload(target)\n"
        "turn(session, 'STATUS: done')\n",
    )
    answered = hd_env.hd("ask", "uc", "Critique the screen.")
    assert answered.returncode == 0, answered.output
    result = _result_json(hd_env, "uc")
    gates = result["gates"]
    assert isinstance(gates, dict)
    scope = gates["scope"]
    assert isinstance(scope, dict)
    assert scope["ran"] is True
    assert scope["ok"] is False
    assert scope["outside"] == []


def test_result_json_ui_critic_index_only_scope_ok_false(hd_env: HdEnv) -> None:
    _config_ui_critic(hd_env)
    _spawn(hd_env, "uc", "uc")
    hd_env.hook(
        "on-rpc-prompt",
        ""
        "Path('src/a.txt').write_text('staged\\n', encoding='utf-8')\n"
        "subprocess.run(['git', 'add', 'src/a.txt'], check=True)\n"
        "Path('src/a.txt').write_text('base\\n', encoding='utf-8')\n"
        "write_payload(target)\n"
        "turn(session, 'STATUS: done')\n",
    )
    answered = hd_env.hd("ask", "uc", "Critique the screen.")
    assert answered.returncode == 0, answered.output
    result = _result_json(hd_env, "uc")
    gates = result["gates"]
    assert isinstance(gates, dict)
    scope = gates["scope"]
    assert isinstance(scope, dict)
    assert scope["ran"] is True
    assert scope["ok"] is False
    assert scope["changed"] == []
    assert scope["outside"] == []


def test_result_json_ui_critic_provider_error_unverifiable_scope_ok_false(hd_env: HdEnv) -> None:
    _config_ui_critic(hd_env)
    _spawn(hd_env, "uc", "uc")
    hd_env.hook(
        "on-rpc-prompt",
        ""
        "state_file('uc.base').write_text('0' * 40 + '\\n', encoding='utf-8')\n"
        "turn(session, 'partial', 'error', 'overloaded')\n",
    )
    answered = hd_env.hd("ask", "uc", "Critique the screen.")
    assert answered.returncode == 0, answered.output
    result = _result_json(hd_env, "uc")
    gates = result["gates"]
    assert isinstance(gates, dict)
    scope = gates["scope"]
    assert isinstance(scope, dict)
    assert scope["ran"] is True
    assert scope["ok"] is False
    assert scope["outside"] == []


def test_result_json_preserves_base_diverged_on_local_error(hd_env: HdEnv) -> None:
    _spawn(hd_env, "w1", "worker")
    hd_env.hook(
        "on-rpc-prompt",
        ""
        "if attempt == 1:\n"
        "    subprocess.run(\n"
        "        ['git', '-c', 'user.name=test', '-c', 'user.email=test@example.com',\n"
        "         'commit', '--amend', '-qm', 'new history'],\n"
        "        check=True,\n"
        "    )\n"
        "    Path('src/evil.txt').write_text('evil\\n', encoding='utf-8')\n"
        "    turn(session, 'STATUS: done')\n"
        "else:\n"
        "    prompt_failure('autofix send refused')\n",
    )
    failed = hd_env.hd(
        "ask",
        "w1",
        "Do the work.\n\nCheck: `test -f src/missing.txt`\nScope: `src/a.txt`",
    )
    assert failed.returncode == 0, failed.output
    assert "STATUS: local_error" in failed.output
    result = _result_json(hd_env, "w1")
    gates = result["gates"]
    assert isinstance(gates, dict)
    scope = gates["scope"]
    assert isinstance(scope, dict)
    assert scope["base_diverged"] is True
    assert scope["outside"] == ["src/evil.txt"]
    assert scope["ok"] is False
