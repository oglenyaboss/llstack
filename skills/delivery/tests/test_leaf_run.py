from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
SCRIPT = SCRIPTS_DIR / "leaf_run.py"
SKILL_DIR = Path(__file__).resolve().parent.parent

FAKE_HD = r"""
#!/usr/bin/env python3
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

BASE = Path(os.environ["FAKE_HD_DIR"])


def log(event):
    BASE.mkdir(parents=True, exist_ok=True)
    row = {"event": event, "args": sys.argv[1:]}
    with open(BASE / "calls.jsonl", "a", encoding="utf-8") as handle:
        handle.write(json.dumps(row) + "\n")


def load_config():
    path = BASE / "config.json"
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    return {}


def agent_file(name):
    return BASE / "agents" / f"{name}.json"


def load_agent(name):
    path = agent_file(name)
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    return {}


def save_agent(name, data):
    path = agent_file(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def parse_flags(args):
    flags = {}
    index = 0
    while index < len(args):
        arg = args[index]
        if arg in ("--wt", "--base", "--epic", "--issue", "--timeout", "--ask-id", "--cwd"):
            if index + 1 < len(args):
                flags[arg[2:]] = args[index + 1]
            index += 2
        else:
            index += 1
    return flags


def default_gates(role, changed):
    worker = role == "worker"
    return {
        "check": {
            "ran": worker,
            "ok": True,
            "skipped": not worker,
            "exit_code": 0 if worker else None,
            "timed_out": False,
        },
        "red": {"ran": False, "ok": True, "skipped": True, "exit_code": None},
        "scope": {
            "ran": True,
            "ok": True,
            "skipped": False,
            "changed": changed,
            "outside": [],
            "base_diverged": False,
        },
        "claims": {
            "ran": not worker,
            "ok": True,
            "skipped": worker,
            "cited": 0 if worker else 1,
            "bad": 0,
            "absent": 0,
            "found": 0,
            "autofix_skipped": False,
        },
    }


def snapshot_tree(wt_path):
    with tempfile.TemporaryDirectory(prefix="fake-snapshot-") as temporary:
        index_file = Path(temporary) / "index"
        env = {**os.environ, "GIT_INDEX_FILE": str(index_file)}
        listed = subprocess.run(
            ["git", "-C", str(wt_path), "rev-parse", "--git-path", "index"],
            capture_output=True, text=True, check=False,
        )
        if listed.returncode != 0:
            return ""
        real_index = Path(listed.stdout.strip())
        if not real_index.is_absolute():
            real_index = Path(wt_path) / real_index
        if real_index.is_file():
            index_file.write_bytes(real_index.read_bytes())
        added = subprocess.run(
            ["git", "-C", str(wt_path), "add", "-A"],
            capture_output=True, text=True, check=False, env=env,
        )
        if added.returncode != 0:
            return ""
        written = subprocess.run(
            ["git", "-C", str(wt_path), "write-tree"],
            capture_output=True, text=True, check=False, env=env,
        )
        return written.stdout.strip() if written.returncode == 0 else ""


def next_ask_id():
    path = BASE / "ask-counter"
    value = 0
    if path.is_file():
        value = int(path.read_text(encoding="utf-8").strip() or "0")
    value += 1
    BASE.mkdir(parents=True, exist_ok=True)
    path.write_text(str(value), encoding="utf-8")
    return f"{value:032x}"


def main():
    args = sys.argv[1:]
    cfg = load_config()
    agents_cfg = cfg.get("agents", {})
    if args[:2] == ["wt", "create"]:
        name = args[2]
        flags = parse_flags(args[3:])
        log("wt_start")
        time.sleep(0.05)
        wt_path = BASE / "worktrees" / name
        wt_path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "worktree", "add", str(wt_path), "-b", name, flags.get("base", "HEAD")],
            capture_output=True,
            text=True,
            check=False,
        )
        log("wt_end")
        print(wt_path)
        return 0
    if args and args[0] == "spawn":
        name, slot = args[1], args[2]
        flags = parse_flags(args[3:])
        log("spawn")
        wt_name = flags.get("wt")
        wt_path = str(BASE / "worktrees" / wt_name) if wt_name else os.getcwd()
        save_agent(
            name,
            {
                "name": name,
                "slot": slot,
                "wt": wt_name,
                "wt_path": wt_path,
                "ask_id": None,
                "asks": 0,
                "waits": 0,
                "settled": False,
                "brief_text": "",
            },
        )
        print(f"spawned {name}")
        return 0
    if args and args[0] == "ask":
        name = args[1]
        target = args[2]
        agent = load_agent(name)
        acfg = agents_cfg.get(name, {})
        if target.startswith("@"):
            brief_path = Path(target[1:])
            if not brief_path.is_absolute():
                brief_path = Path(os.getcwd()) / brief_path
            brief_text = brief_path.read_text(encoding="utf-8") if brief_path.is_file() else ""
        else:
            brief_text = target
        ask_id = next_ask_id()
        wt_path = Path(agent.get("wt_path") or os.getcwd())
        agent["ask_id"] = ask_id
        agent["asks"] = int(agent.get("asks", 0)) + 1
        agent["brief_text"] = brief_text
        agent["waits"] = 0
        agent["settled"] = False
        agent["base_tree_at_ask"] = snapshot_tree(wt_path)
        save_agent(name, agent)
        log("ask")
        edit_file = acfg.get("edit_file")
        if edit_file:
            target_path = wt_path / edit_file
            target_path.write_text(target_path.read_text(encoding="utf-8") + f"edit by {name}\n")
        mutate_file = acfg.get("mutate_file")
        if mutate_file:
            target_path = wt_path / mutate_file
            target_path.write_text(target_path.read_text(encoding="utf-8") + "mutate\n")
        if acfg.get("reset_head_parent"):
            subprocess.run(
                ["git", "-C", str(wt_path), "reset", "--hard", "HEAD~1"],
                capture_output=True, text=True, check=False,
            )
        if acfg.get("empty_commit"):
            subprocess.run(
                [
                    "git", "-C", str(wt_path), "-c", "user.email=t@example.com",
                    "-c", "user.name=t", "commit", "--allow-empty", "-q", "-m", "bump",
                ],
                capture_output=True, text=True, check=False,
            )
        if acfg.get("kill_parent_on_ask"):
            os.kill(os.getppid(), signal.SIGKILL)
        if acfg.get("hide_ask_id"):
            print(f"asked {name}")
        else:
            ask_role = acfg.get("ask_role") or (
                "worker" if agent.get("slot") == "worker" else "reviewer"
            )
            ask_model = acfg.get("ask_model") or acfg.get("model") or "fake"
            print(json.dumps({"ask_id": ask_id, "role": ask_role, "model": ask_model}))
        return 0
    if args and args[0] == "wait":
        names = []
        index = 1
        while index < len(args):
            arg = args[index]
            if arg == "--any":
                index += 1
            elif arg == "--timeout":
                index += 2
            else:
                names.append(arg)
                index += 1
        log("wait")
        settled = []
        still = []
        blocked = []
        for name in names:
            agent = load_agent(name)
            acfg = agents_cfg.get(name, {})
            agent["waits"] = int(agent.get("waits", 0)) + 1
            save_agent(name, agent)
            if acfg.get("blocked_ui"):
                blocked.append(name)
                continue
            need = int(acfg.get("settle_after_waits", 1))
            if agent["waits"] < need:
                sleep_s = os.environ.get("FAKE_HD_WAIT_SLEEP")
                if sleep_s:
                    time.sleep(float(sleep_s))
                still.append(name)
            elif agent.get("ask_id"):
                agent["settled"] = True
                save_agent(name, agent)
                settled.append(name)
            else:
                still.append(name)
        parts = []
        for name in settled:
            body = "STATUS: done"
            if agents_cfg.get(name, {}).get("quote_blocked_ui"):
                body += "\n--- summary:\nregression covered STATUS: blocked_ui"
            parts.append(f"=== {name} ===\n{body}")
        for name in blocked:
            parts.append(f"=== {name} ===\nSTATUS: blocked_ui\n--- screen tail:\nblocked dialog")
        if settled and (still or blocked):
            parts.append(f"--- still_working: {' '.join(blocked + still)}")
        elif still and not settled:
            for name in still:
                parts.append(f"=== {name} ===\nSTATUS: still_working")
        if parts:
            print("\n".join(parts))
        return 0
    if args and args[0] == "result":
        name = args[1]
        flags = parse_flags(args[2:])
        log("result")
        agent = load_agent(name)
        acfg = agents_cfg.get(name, {})
        asked_id = flags.get("ask-id")
        if not agent.get("settled") or (asked_id and asked_id != agent.get("ask_id")):
            prior_result = acfg.get("prior_result")
            if prior_result and not asked_id:
                prior = dict(prior_result)
                prior["name"] = name
                print(json.dumps(prior))
                return 0
            print(f"hd: no result for {name}", file=sys.stderr)
            return 1
        role = acfg.get("role") or ("worker" if agent.get("slot") == "worker" else "reviewer")
        gates = acfg.get("gates") or default_gates(role, acfg.get("changed", []))
        head = acfg.get("head")
        if head is None:
            proc = subprocess.run(
                ["git", "-C", str(agent.get("wt_path") or os.getcwd()), "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                check=False,
            )
            head = proc.stdout.strip() or "0" * 40
        payload_path = BASE / f"{name}.payload.md"
        if not acfg.get("payload_missing"):
            payload_path.write_text(f"payload for {name}\n", encoding="utf-8")
        base_tree = (
            acfg["base_tree"] if "base_tree" in acfg else agent.get("base_tree_at_ask", "")
        )
        result = {
            "schema_version": acfg.get("schema_version", 1),
            "ask_id": agent["ask_id"],
            "name": name,
            "role": role,
            "model": acfg.get("model", "fake"),
            "status": acfg.get("status", "STATUS: done"),
            "final_outcome": acfg.get("final_outcome", "ok"),
            "head": head,
            "base_tree": base_tree,
            "tree_snapshot": acfg["tree_snapshot"]
            if "tree_snapshot" in acfg
            else (snapshot_tree(agent.get("wt_path") or os.getcwd()) or f"tree-{name}"),
            "brief_path": "",
            "payload_path": str(payload_path),
            "gates": gates,
        }
        print(json.dumps(result))
        return 0
    print(f"hd fake: unknown args {args}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
"""

FAKE_RP = r"""
#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
out = None
index = 0
while index < len(args):
    if args[index] == "--out" and index + 1 < len(args):
        out = Path(args[index + 1])
        index += 2
    elif args[index] in ("--base", "--spec") and index + 1 < len(args):
        index += 2
    else:
        index += 1
fake_dir = os.environ.get("FAKE_HD_DIR")
if fake_dir:
    log_path = Path(fake_dir) / "rp-calls.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({"args": sys.argv[1:], "cwd": str(Path.cwd())}) + "\n")
cfg_path = os.environ.get("FAKE_RP_CONFIG")
cfg = {}
if cfg_path and Path(cfg_path).is_file():
    cfg = json.loads(Path(cfg_path).read_text(encoding="utf-8"))
entry = cfg.get(Path.cwd().name, {"tier": "low"})
tier = entry.get("tier", "low")
pack = f"## 1. Risk & Changed Files\n\nTier: {tier}\n\n## 2. Commits\n\nnone\n"
if entry.get("truncated"):
    if out is not None:
        patch = out.with_suffix(".diff.patch") if out.suffix else Path(f"{out}.diff.patch")
        patch.write_text("full diff\n", encoding="utf-8")
        pack += f"\n## 4. Diff\n\nFull ordered diff (3 lines) written to `{patch}`.\n"
    else:
        pack += "\n## 4. Diff\n\nFull ordered diff (3 lines) written to `pack.diff.patch`.\n"
if entry.get("inline_marker"):
    pack += "\n## 4. Diff\n\n```diff\n"
    pack += "+Full ordered diff (3 lines) written to `nowhere.diff.patch`.\n```\n"
if out is not None:
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(pack, encoding="utf-8")
else:
    sys.stdout.write(pack)
"""


def run_git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=t@example.com", "-c", "user.name=t", *args],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return completed.stdout.strip()


def build_repo(tmp_path: Path) -> tuple[Path, str, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], capture_output=True, text=True, check=False)
    run_git(repo, "config", "user.email", "t@example.com")
    run_git(repo, "config", "user.name", "t")
    (repo / "a.txt").write_text("a0\n", encoding="utf-8")
    (repo / "b.txt").write_text("b0\n", encoding="utf-8")
    (repo / "c.txt").write_text("c0\n", encoding="utf-8")
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", "A")
    sha_a = run_git(repo, "rev-parse", "HEAD")
    (repo / "b.txt").write_text("b1\n", encoding="utf-8")
    run_git(repo, "commit", "-q", "-am", "B")
    sha_b = run_git(repo, "rev-parse", "HEAD")
    run_git(repo, "branch", "wavebase", "HEAD")
    return repo, sha_a, sha_b


def prepare_fakes(tmp_path: Path, agents: dict[str, Any], rp_cfg: dict[str, Any]) -> Path:
    fake_dir = tmp_path / "fake-hd"
    fake_dir.mkdir(parents=True, exist_ok=True)
    hd_path = tmp_path / "fake-hd-bin"
    hd_path.write_text(FAKE_HD.lstrip("\n"), encoding="utf-8")
    hd_path.chmod(0o755)
    rp_path = tmp_path / "fake-review-pack.py"
    rp_path.write_text(FAKE_RP, encoding="utf-8")
    (fake_dir / "config.json").write_text(json.dumps({"agents": agents}), encoding="utf-8")
    rp_cfg_path = tmp_path / "rp-config.json"
    rp_cfg_path.write_text(json.dumps(rp_cfg), encoding="utf-8")
    os.environ["FAKE_HD_DIR"] = str(fake_dir)
    os.environ["FAKE_RP_CONFIG"] = str(rp_cfg_path)
    return fake_dir


def leaf_entry(
    leaf_id: str, name: str, *, base_sha: str, scope: list[str], issue: int
) -> dict[str, Any]:
    return {
        "id": leaf_id,
        "name": name,
        "issue": issue,
        "brief": f"briefs/{leaf_id}.md",
        "base_sha": base_sha,
        "scope": scope,
        "context": [],
        "spec": f"#{issue}",
    }


def write_manifest(tmp_path: Path, leaves: list[dict[str, Any]]) -> Path:
    briefs = tmp_path / "briefs"
    briefs.mkdir(parents=True, exist_ok=True)
    for leaf in leaves:
        (tmp_path / str(leaf["brief"])).write_text(
            f"Goal: leaf {leaf['id']}\nDo the work.\n", encoding="utf-8"
        )
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"leaves": leaves}), encoding="utf-8")
    return manifest


def write_template(tmp_path: Path) -> Path:
    template = tmp_path / "review-brief-template.md"
    template.write_text(
        "Goal: review <BRANCH> against <BASE>\n"
        '- Review pack: <path to review-pack.md from review_pack.py, or "none">\n'
        '- Tier text: <low/medium/high with the files that set it, or "none">\n',
        encoding="utf-8",
    )
    return template


def run_leaf_run(
    tmp_path: Path, repo: Path, extra_args: list[str], *, env_extra: dict[str, str] | None = None
) -> tuple[subprocess.CompletedProcess[str], dict[str, Any] | None]:
    hd_path = tmp_path / "fake-hd-bin"
    rp_path = tmp_path / "fake-review-pack.py"
    env = {
        **os.environ,
        "XDG_CACHE_HOME": str(tmp_path / "cache"),
        "FAKE_HD_DIR": os.environ["FAKE_HD_DIR"],
        "FAKE_RP_CONFIG": os.environ["FAKE_RP_CONFIG"],
    }
    if env_extra:
        env.update(env_extra)
    args = [
        sys.executable,
        str(SCRIPT),
        "--repo",
        str(repo),
        "--hd",
        str(hd_path),
        "--review-pack",
        str(rp_path),
        *extra_args,
    ]
    completed = subprocess.run(args, cwd=str(repo), capture_output=True, text=True, env=env)
    output: dict[str, Any] | None = None
    if completed.stdout.strip():
        try:
            parsed = json.loads(completed.stdout)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            output = parsed
    return completed, output


def read_calls(fake_dir: Path) -> list[dict[str, Any]]:
    path = fake_dir / "calls.jsonl"
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def leaves_by_id(output: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {str(leaf["id"]): leaf for leaf in output["leaves"]}


def common_args(tmp_path: Path, manifest: Path, base: str, wave: str) -> list[str]:
    return [
        "--manifest",
        str(manifest),
        "--base",
        base,
        "--wave-id",
        wave,
        "--state-dir",
        str(tmp_path / "state"),
        "--review-brief-template",
        str(write_template(tmp_path)),
    ]


def worker_gates(*, check_exit: int = 0, changed: list[str] | None = None) -> dict[str, Any]:
    return {
        "check": {
            "ran": True,
            "ok": check_exit == 0,
            "skipped": False,
            "exit_code": check_exit,
            "timed_out": False,
        },
        "red": {"ran": False, "ok": True, "skipped": True, "exit_code": None},
        "scope": {
            "ran": True,
            "ok": True,
            "skipped": False,
            "changed": changed or [],
            "outside": [],
            "base_diverged": False,
        },
        "claims": {
            "ran": False,
            "ok": True,
            "skipped": True,
            "cited": 0,
            "bad": 0,
            "absent": 0,
            "found": 0,
            "autofix_skipped": False,
        },
    }


def test_r1_stale_base_skips_spawn_clean_sibling_ready(tmp_path: Path) -> None:
    repo, sha_a, sha_b = build_repo(tmp_path)
    leaves = [
        leaf_entry("stale", "w-stale", base_sha=sha_a, scope=["b.txt"], issue=201),
        leaf_entry("clean", "w-clean", base_sha=sha_b, scope=["a.txt"], issue=202),
    ]
    manifest = write_manifest(tmp_path, leaves)
    fake_dir = prepare_fakes(
        tmp_path,
        {"w-clean": {"gates": worker_gates(changed=["a.txt"])}},
        {"w-clean": {"tier": "low"}},
    )
    completed, output = run_leaf_run(tmp_path, repo, common_args(tmp_path, manifest, sha_b, "w-r1"))
    assert completed.returncode == 0, completed.stderr
    assert output is not None
    by_id = leaves_by_id(output)
    assert by_id["stale"]["state"] == "stale_base"
    assert by_id["stale"]["touched_paths"] == ["b.txt"]
    assert by_id["clean"]["state"] == "ready_for_lead"
    calls = read_calls(fake_dir)
    spawned = [call["args"][1] for call in calls if call["args"][:1] == ["spawn"]]
    asked = [call["args"][1] for call in calls if call["args"][:1] == ["ask"]]
    assert "w-stale" not in spawned
    assert "w-stale" not in asked


def test_r2_all_workers_submitted_before_wait_and_wt_create_serialized(tmp_path: Path) -> None:
    repo, _sha_a, sha_b = build_repo(tmp_path)
    leaves = [
        leaf_entry(f"l{i}", f"w-l{i}", base_sha=sha_b, scope=["a.txt"], issue=210 + i)
        for i in range(3)
    ]
    manifest = write_manifest(tmp_path, leaves)
    agents = {f"w-l{i}": {"gates": worker_gates(changed=["a.txt"])} for i in range(3)}
    rp_cfg = {f"w-l{i}": {"tier": "low"} for i in range(3)}
    fake_dir = prepare_fakes(tmp_path, agents, rp_cfg)
    completed, output = run_leaf_run(tmp_path, repo, common_args(tmp_path, manifest, sha_b, "w-r2"))
    assert completed.returncode == 0, completed.stderr
    assert output is not None
    assert all(leaf["state"] == "ready_for_lead" for leaf in output["leaves"])
    calls = read_calls(fake_dir)
    ask_indexes = [i for i, call in enumerate(calls) if call["args"][:1] == ["ask"]]
    wait_indexes = [i for i, call in enumerate(calls) if call["args"][:1] == ["wait"]]
    assert len(ask_indexes) == 3
    assert wait_indexes and max(ask_indexes) < min(wait_indexes)
    wt_events = [call["event"] for call in calls if call["event"] in ("wt_start", "wt_end")]
    assert wt_events == ["wt_start", "wt_end"] * 3


def test_r3_check_failure_and_blocked_ui_halt_without_reviewer(tmp_path: Path) -> None:
    repo, _sha_a, sha_b = build_repo(tmp_path)
    leaves = [
        leaf_entry("badcheck", "w-badcheck", base_sha=sha_b, scope=["a.txt"], issue=221),
        leaf_entry("blocked", "w-blocked", base_sha=sha_b, scope=["a.txt"], issue=222),
        leaf_entry("good", "w-good", base_sha=sha_b, scope=["a.txt"], issue=223),
    ]
    manifest = write_manifest(tmp_path, leaves)
    agents = {
        "w-badcheck": {"gates": worker_gates(check_exit=1)},
        "w-blocked": {"status": "STATUS: blocked_ui", "gates": worker_gates()},
        "w-good": {"gates": worker_gates(changed=["a.txt"])},
    }
    fake_dir = prepare_fakes(tmp_path, agents, {"w-good": {"tier": "low"}})
    completed, output = run_leaf_run(tmp_path, repo, common_args(tmp_path, manifest, sha_b, "w-r3"))
    assert completed.returncode == 0, completed.stderr
    assert output is not None
    by_id = leaves_by_id(output)
    assert by_id["badcheck"]["state"] == "worker_failed"
    assert by_id["blocked"]["state"] == "worker_failed"
    assert by_id["good"]["state"] == "ready_for_lead"
    calls = read_calls(fake_dir)
    spawned = [call["args"][1] for call in calls if call["args"][:1] == ["spawn"]]
    assert not any(name.endswith("-rev") for name in spawned)


def test_r4_low_stops_without_reviewer_medium_high_review_with_evidence(tmp_path: Path) -> None:
    repo, _sha_a, sha_b = build_repo(tmp_path)
    leaves = [
        leaf_entry("low", "w-low", base_sha=sha_b, scope=["a.txt"], issue=231),
        leaf_entry("med", "w-med", base_sha=sha_b, scope=["a.txt"], issue=232),
        leaf_entry("high", "w-high", base_sha=sha_b, scope=["a.txt"], issue=233),
    ]
    manifest = write_manifest(tmp_path, leaves)
    agents: dict[str, Any] = {
        "w-low": {"gates": worker_gates(changed=["a.txt"])},
        "w-med": {"gates": worker_gates(changed=["a.txt"]), "edit_file": "a.txt"},
        "w-high": {"gates": worker_gates(changed=["a.txt"]), "edit_file": "a.txt"},
        "w-med-rev": {},
        "w-high-rev": {},
    }
    rp_cfg = {
        "w-low": {"tier": "low"},
        "w-med": {"tier": "medium", "truncated": True},
        "w-high": {"tier": "high"},
    }
    fake_dir = prepare_fakes(tmp_path, agents, rp_cfg)
    completed, output = run_leaf_run(tmp_path, repo, common_args(tmp_path, manifest, sha_b, "w-r4"))
    assert completed.returncode == 0, completed.stderr
    assert output is not None
    by_id = leaves_by_id(output)
    assert by_id["low"]["state"] == "ready_for_lead"
    assert by_id["low"]["reviewer"] is None
    for leaf_id, tier, expected_spec in (("med", "medium", "#232"), ("high", "high", "#233")):
        leaf = by_id[leaf_id]
        assert leaf["state"] == "ready_for_lead", leaf
        assert leaf["tier"] == tier
        assert leaf["base"] == sha_b
        assert leaf["head"]
        assert leaf["tree_snapshot"]
        assert leaf["spec"] == expected_spec
        assert leaf["review_pack"] and Path(str(leaf["review_pack"])).is_file()
        assert leaf["reviewer"] is not None
        assert str(leaf["reviewer"]["payload_path"]).endswith(".payload.md")
        assert leaf["reviewer_payload_path"] == leaf["reviewer"]["payload_path"]
        assert leaf["gates"]["check"]["ok"] is True
        assert leaf["reviewer_gates"]["claims"]["ran"] is True
        assert leaf["reviewer_gates"]["claims"]["ok"] is True
    assert by_id["med"]["pack_truncated"] is True
    assert by_id["high"]["pack_truncated"] is False
    med_rev_agent = json.loads((fake_dir / "agents" / "w-med-rev.json").read_text(encoding="utf-8"))
    assert "medium" in str(med_rev_agent.get("brief_text", ""))
    assert "<BRANCH>" not in str(med_rev_agent.get("brief_text", ""))


def test_r4_tree_mutated_during_review_invalidates(tmp_path: Path) -> None:
    repo, _sha_a, sha_b = build_repo(tmp_path)
    leaves = [leaf_entry("med", "w-med", base_sha=sha_b, scope=["a.txt"], issue=241)]
    manifest = write_manifest(tmp_path, leaves)
    agents: dict[str, Any] = {
        "w-med": {"gates": worker_gates(changed=["a.txt"]), "edit_file": "a.txt"},
        "w-med-rev": {"mutate_file": "a.txt"},
    }
    prepare_fakes(tmp_path, agents, {"w-med": {"tier": "medium"}})
    completed, output = run_leaf_run(
        tmp_path, repo, common_args(tmp_path, manifest, sha_b, "w-r4m")
    )
    assert completed.returncode == 0, completed.stderr
    assert output is not None
    by_id = leaves_by_id(output)
    assert by_id["med"]["state"] == "review_invalidated"


def test_r5_resume_after_interrupt_no_duplicate_ask(tmp_path: Path) -> None:
    repo, _sha_a, sha_b = build_repo(tmp_path)
    leaves = [
        leaf_entry("a", "w-a", base_sha=sha_b, scope=["a.txt"], issue=251),
        leaf_entry("b", "w-b", base_sha=sha_b, scope=["a.txt"], issue=252),
    ]
    manifest = write_manifest(tmp_path, leaves)
    agents = {
        "w-a": {"gates": worker_gates(changed=["a.txt"]), "settle_after_waits": 2},
        "w-b": {"gates": worker_gates(changed=["a.txt"]), "settle_after_waits": 2},
    }
    fake_dir = prepare_fakes(tmp_path, agents, {"w-a": {"tier": "low"}, "w-b": {"tier": "low"}})
    hd_path = tmp_path / "fake-hd-bin"
    rp_path = tmp_path / "fake-review-pack.py"
    env = {
        **os.environ,
        "XDG_CACHE_HOME": str(tmp_path / "cache"),
        "FAKE_HD_DIR": str(fake_dir),
        "FAKE_RP_CONFIG": os.environ["FAKE_RP_CONFIG"],
        "FAKE_HD_WAIT_SLEEP": "10",
    }
    first_args = [
        sys.executable,
        str(SCRIPT),
        "--repo",
        str(repo),
        "--hd",
        str(hd_path),
        "--review-pack",
        str(rp_path),
        *[
            arg
            for arg in common_args(tmp_path, manifest, sha_b, "w-r5")
            if arg not in ("--state-dir", str(tmp_path / "state"))
        ],
    ]
    process = subprocess.Popen(
        first_args,
        cwd=str(repo),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        start_new_session=True,
    )
    try:
        deadline = time.time() + 15
        submitted = 0
        while time.time() < deadline:
            calls = read_calls(fake_dir)
            submitted = len([c for c in calls if c["args"][:1] == ["ask"]])
            if submitted >= 2:
                break
            time.sleep(0.1)
        assert submitted >= 2, read_calls(fake_dir)
        os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=10)
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=10)
    assert (tmp_path / "cache" / "llstack" / "leaf-run" / "w-r5.json").is_file()
    wave_state_before = json.loads(
        (tmp_path / "cache" / "llstack" / "leaf-run" / "w-r5.json").read_text(encoding="utf-8")
    )
    assert wave_state_before["repo"] == str(repo)
    resume_env = {key: value for key, value in env.items() if key != "FAKE_HD_WAIT_SLEEP"}
    resume_args = [
        sys.executable,
        str(SCRIPT),
        "--hd",
        str(hd_path),
        "--review-pack",
        str(rp_path),
        "--resume",
        "w-r5",
    ]
    completed = subprocess.run(
        resume_args, cwd=str(tmp_path), capture_output=True, text=True, env=resume_env
    )
    assert completed.returncode == 0, completed.stderr
    output = json.loads(completed.stdout)
    by_id = leaves_by_id(output)
    assert by_id["a"]["state"] == "ready_for_lead"
    wave_state_after = json.loads(
        (tmp_path / "cache" / "llstack" / "leaf-run" / "w-r5.json").read_text(encoding="utf-8")
    )
    assert wave_state_after["repo"] == str(repo)
    assert by_id["b"]["state"] == "ready_for_lead"
    calls = read_calls(fake_dir)
    asked = [call["args"][1] for call in calls if call["args"][:1] == ["ask"]]
    assert asked.count("w-a") == 1
    assert asked.count("w-b") == 1


def test_r6_docs_mention_leaf_run() -> None:
    skill_text = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
    waves_text = (SKILL_DIR / "references" / "parallel-waves.md").read_text(encoding="utf-8")
    assert "scripts/leaf_run.py" in skill_text
    assert "scripts/leaf_run.py" in waves_text
    assert "land" in skill_text.lower()
    assert "land" in waves_text.lower()


def reviewer_gates_with_claims_skipped() -> dict[str, Any]:
    return {
        "check": {
            "ran": False,
            "ok": True,
            "skipped": True,
            "exit_code": None,
            "timed_out": False,
        },
        "red": {"ran": False, "ok": True, "skipped": True, "exit_code": None},
        "scope": {
            "ran": True,
            "ok": True,
            "skipped": False,
            "changed": [],
            "outside": [],
            "base_diverged": False,
        },
        "claims": {
            "ran": False,
            "ok": True,
            "skipped": True,
            "cited": 0,
            "bad": 0,
            "absent": 0,
            "found": 0,
            "autofix_skipped": False,
        },
    }


def read_rp_calls(fake_dir: Path) -> list[dict[str, Any]]:
    path = fake_dir / "rp-calls.jsonl"
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def prior_result_dict() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "ask_id": "f" * 32,
        "name": "w-x",
        "role": "worker",
        "model": "fake",
        "status": "STATUS: done",
        "final_outcome": "ok",
        "head": "0" * 40,
        "base_tree": "",
        "tree_snapshot": "tree-old",
        "brief_path": "",
        "payload_path": "/nonexistent/prior.payload.md",
        "gates": worker_gates(check_exit=1),
    }


def test_f1_unknown_tier_fails_closed(tmp_path: Path) -> None:
    repo, _sha_a, sha_b = build_repo(tmp_path)
    leaves = [leaf_entry("x", "w-x", base_sha=sha_b, scope=["a.txt"], issue=301)]
    manifest = write_manifest(tmp_path, leaves)
    fake_dir = prepare_fakes(
        tmp_path,
        {"w-x": {"gates": worker_gates(changed=["a.txt"])}},
        {"w-x": {"tier": "critical"}},
    )
    completed, output = run_leaf_run(tmp_path, repo, common_args(tmp_path, manifest, sha_b, "w-f1"))
    assert completed.returncode == 0, completed.stderr
    assert output is not None
    by_id = leaves_by_id(output)
    assert by_id["x"]["state"] == "needs_lead"
    calls = read_calls(fake_dir)
    spawned = [call["args"][1] for call in calls if call["args"][:1] == ["spawn"]]
    assert "w-x-rev" not in spawned


def test_f2_stale_prior_result_rejected_until_wait_settles(tmp_path: Path) -> None:
    repo, _sha_a, sha_b = build_repo(tmp_path)
    leaves = [leaf_entry("x", "w-x", base_sha=sha_b, scope=["a.txt"], issue=302)]
    manifest = write_manifest(tmp_path, leaves)
    agents = {
        "w-x": {
            "gates": worker_gates(changed=["a.txt"]),
            "hide_ask_id": True,
            "settle_after_waits": 2,
            "prior_result": prior_result_dict(),
        }
    }
    fake_dir = prepare_fakes(tmp_path, agents, {"w-x": {"tier": "low"}})
    completed, output = run_leaf_run(tmp_path, repo, common_args(tmp_path, manifest, sha_b, "w-f2"))
    assert completed.returncode == 0, completed.stderr
    assert output is not None
    by_id = leaves_by_id(output)
    assert by_id["x"]["state"] == "ready_for_lead"
    assert by_id["x"]["worker"]["ask_id"] == f"{1:032x}"
    calls = read_calls(fake_dir)
    ask_index = next(i for i, c in enumerate(calls) if c["args"][:1] == ["ask"])
    wait_indexes = [i for i, c in enumerate(calls) if c["args"][:1] == ["wait"]]
    result_between = [
        c for c in calls[ask_index + 1 : wait_indexes[0]] if c["args"][:1] == ["result"]
    ]
    assert result_between == []


def test_f3_interrupted_submission_not_resent_on_resume(tmp_path: Path) -> None:
    repo, _sha_a, sha_b = build_repo(tmp_path)
    leaves = [leaf_entry("x", "w-x", base_sha=sha_b, scope=["a.txt"], issue=303)]
    manifest = write_manifest(tmp_path, leaves)
    agents = {
        "w-x": {
            "gates": worker_gates(changed=["a.txt"]),
            "kill_parent_on_ask": True,
        }
    }
    fake_dir = prepare_fakes(tmp_path, agents, {"w-x": {"tier": "low"}})
    completed, _output = run_leaf_run(
        tmp_path, repo, common_args(tmp_path, manifest, sha_b, "w-f3")
    )
    assert completed.returncode == -signal.SIGKILL, completed.stderr
    state_path = tmp_path / "state" / "w-f3.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    leaf_state = state["leaves"][0]
    assert leaf_state["worker"]["dispatching"] is True
    assert leaf_state["worker"]["submitted"] is False
    cfg_path = fake_dir / "config.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    del cfg["agents"]["w-x"]["kill_parent_on_ask"]
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    template = write_template(tmp_path)
    completed2, output2 = run_leaf_run(
        tmp_path,
        repo,
        [
            "--resume",
            "w-f3",
            "--state-dir",
            str(tmp_path / "state"),
            "--review-brief-template",
            str(template),
        ],
    )
    assert completed2.returncode == 0, completed2.stderr
    assert output2 is not None
    by_id = leaves_by_id(output2)
    assert by_id["x"]["state"] == "ready_for_lead"
    calls = read_calls(fake_dir)
    asked = [c["args"][1] for c in calls if c["args"][:1] == ["ask"]]
    assert asked.count("w-x") == 1


def test_f4_reviewer_payload_missing_and_claims_skipped_rejected(tmp_path: Path) -> None:
    repo, _sha_a, sha_b = build_repo(tmp_path)
    leaves = [
        leaf_entry("nopayload", "w-nopayload", base_sha=sha_b, scope=["a.txt"], issue=311),
        leaf_entry("skipped", "w-skipped", base_sha=sha_b, scope=["a.txt"], issue=312),
    ]
    manifest = write_manifest(tmp_path, leaves)
    agents: dict[str, Any] = {
        "w-nopayload": {"gates": worker_gates(changed=["a.txt"])},
        "w-nopayload-rev": {"payload_missing": True},
        "w-skipped": {"gates": worker_gates(changed=["a.txt"])},
        "w-skipped-rev": {"gates": reviewer_gates_with_claims_skipped()},
    }
    prepare_fakes(
        tmp_path,
        agents,
        {"w-nopayload": {"tier": "medium"}, "w-skipped": {"tier": "medium"}},
    )
    completed, output = run_leaf_run(tmp_path, repo, common_args(tmp_path, manifest, sha_b, "w-f4"))
    assert completed.returncode == 0, completed.stderr
    assert output is not None
    by_id = leaves_by_id(output)
    assert by_id["nopayload"]["state"] == "needs_lead"
    assert any("payload" in d for d in by_id["nopayload"]["diagnostics"])
    assert by_id["skipped"]["state"] == "needs_lead"
    assert any("claims" in d for d in by_id["skipped"]["diagnostics"])


def test_f5_post_worker_tree_drift_and_empty_snapshot_rejected(tmp_path: Path) -> None:
    repo, _sha_a, sha_b = build_repo(tmp_path)
    leaves = [
        leaf_entry("drift", "w-drift", base_sha=sha_b, scope=["a.txt"], issue=321),
        leaf_entry("empty", "w-empty", base_sha=sha_b, scope=["a.txt"], issue=322),
        leaf_entry("clean", "w-clean", base_sha=sha_b, scope=["a.txt"], issue=323),
    ]
    manifest = write_manifest(tmp_path, leaves)
    agents: dict[str, Any] = {
        "w-drift": {
            "gates": worker_gates(changed=["a.txt"]),
            "tree_snapshot": "0" * 40,
        },
        "w-empty": {"gates": worker_gates(changed=["a.txt"]), "tree_snapshot": ""},
        "w-clean": {"gates": worker_gates(changed=["a.txt"])},
    }
    fake_dir = prepare_fakes(
        tmp_path,
        agents,
        {
            "w-drift": {"tier": "medium"},
            "w-empty": {"tier": "medium"},
            "w-clean": {"tier": "low"},
        },
    )
    completed, output = run_leaf_run(tmp_path, repo, common_args(tmp_path, manifest, sha_b, "w-f5"))
    assert completed.returncode == 0, completed.stderr
    assert output is not None
    by_id = leaves_by_id(output)
    for leaf_id in ("drift", "empty"):
        assert by_id[leaf_id]["state"] == "needs_lead"
        assert any("tree drifted" in d for d in by_id[leaf_id]["diagnostics"])
    assert by_id["clean"]["state"] == "ready_for_lead"
    calls = read_calls(fake_dir)
    spawned = [c["args"][1] for c in calls if c["args"][:1] == ["spawn"]]
    assert "w-drift-rev" not in spawned
    assert "w-empty-rev" not in spawned


def test_f6_duplicate_leaf_id_rejected_before_spawn(tmp_path: Path) -> None:
    repo, _sha_a, sha_b = build_repo(tmp_path)
    leaves = [
        leaf_entry("dup", "w-one", base_sha=sha_b, scope=["a.txt"], issue=331),
        leaf_entry("dup", "w-two", base_sha=sha_b, scope=["a.txt"], issue=332),
    ]
    manifest = write_manifest(tmp_path, leaves)
    fake_dir = prepare_fakes(tmp_path, {}, {})
    completed, _output = run_leaf_run(
        tmp_path, repo, common_args(tmp_path, manifest, sha_b, "w-f6")
    )
    assert completed.returncode != 0
    assert "duplicate" in completed.stderr
    calls = read_calls(fake_dir)
    assert [c for c in calls if c["args"][:1] == ["spawn"]] == []
    assert not (tmp_path / "state" / "w-f6.json").exists()
    assert not (tmp_path / "state" / "w-f6.artifacts").exists()


def test_f6_duplicate_agent_name_rejected_before_spawn(tmp_path: Path) -> None:
    repo, _sha_a, sha_b = build_repo(tmp_path)
    leaves = [
        leaf_entry("one", "w-same", base_sha=sha_b, scope=["a.txt"], issue=333),
        leaf_entry("two", "w-same", base_sha=sha_b, scope=["a.txt"], issue=334),
    ]
    manifest = write_manifest(tmp_path, leaves)
    fake_dir = prepare_fakes(tmp_path, {}, {})
    completed, _output = run_leaf_run(
        tmp_path, repo, common_args(tmp_path, manifest, sha_b, "w-f6b")
    )
    assert completed.returncode != 0
    assert "duplicate" in completed.stderr
    calls = read_calls(fake_dir)
    assert [c for c in calls if c["args"][:1] == ["spawn"]] == []


def test_f7_unsafe_leaf_id_rejected_before_artifacts(tmp_path: Path) -> None:
    repo, _sha_a, sha_b = build_repo(tmp_path)
    leaves = [leaf_entry("../escaped", "w-x", base_sha=sha_b, scope=["a.txt"], issue=341)]
    manifest = write_manifest(tmp_path, leaves)
    fake_dir = prepare_fakes(tmp_path, {}, {})
    completed, _output = run_leaf_run(
        tmp_path, repo, common_args(tmp_path, manifest, sha_b, "w-f7")
    )
    assert completed.returncode != 0
    assert "unsafe leaf id" in completed.stderr
    assert not (tmp_path / "state" / "w-f7.json").exists()
    assert not (tmp_path / "state" / "w-f7.artifacts").exists()
    calls = read_calls(fake_dir)
    assert calls == []


def test_f8_mixed_wait_reviewer_launched_before_slow_worker_settles(tmp_path: Path) -> None:
    repo, _sha_a, sha_b = build_repo(tmp_path)
    leaves = [
        leaf_entry("fast", "w-fast", base_sha=sha_b, scope=["a.txt"], issue=351),
        leaf_entry("slow", "w-slow", base_sha=sha_b, scope=["a.txt"], issue=352),
    ]
    manifest = write_manifest(tmp_path, leaves)
    agents: dict[str, Any] = {
        "w-fast": {"gates": worker_gates(changed=["a.txt"]), "edit_file": "a.txt"},
        "w-fast-rev": {},
        "w-slow": {
            "gates": worker_gates(changed=["a.txt"]),
            "settle_after_waits": 3,
        },
    }
    fake_dir = prepare_fakes(
        tmp_path, agents, {"w-fast": {"tier": "medium"}, "w-slow": {"tier": "low"}}
    )
    completed, output = run_leaf_run(tmp_path, repo, common_args(tmp_path, manifest, sha_b, "w-f8"))
    assert completed.returncode == 0, completed.stderr
    assert output is not None
    by_id = leaves_by_id(output)
    assert by_id["fast"]["state"] == "ready_for_lead"
    assert by_id["slow"]["state"] == "ready_for_lead"
    calls = read_calls(fake_dir)
    reviewer_ask_index = next(
        i for i, c in enumerate(calls) if c["args"][:2] == ["ask", "w-fast-rev"]
    )
    slow_wait_indexes = [
        i for i, c in enumerate(calls) if c["args"][:1] == ["wait"] and "w-slow" in c["args"]
    ]
    assert len(slow_wait_indexes) >= 3
    assert reviewer_ask_index < slow_wait_indexes[2]


def test_f9_string_scope_and_context_rejected_before_spawn(tmp_path: Path) -> None:
    repo, _sha_a, sha_b = build_repo(tmp_path)
    leaf = leaf_entry("x", "w-x", base_sha=sha_b, scope=["a.txt"], issue=361)
    leaf["scope"] = "a.txt"
    manifest = write_manifest(tmp_path, [leaf])
    fake_dir = prepare_fakes(tmp_path, {}, {})
    completed, _output = run_leaf_run(
        tmp_path, repo, common_args(tmp_path, manifest, sha_b, "w-f9")
    )
    assert completed.returncode != 0
    assert "scope" in completed.stderr
    calls = read_calls(fake_dir)
    assert [c for c in calls if c["args"][:1] == ["spawn"]] == []

    leaf2 = leaf_entry("y", "w-y", base_sha=sha_b, scope=["a.txt"], issue=362)
    leaf2["context"] = "a.txt"
    manifest2 = tmp_path / "manifest2.json"
    manifest2.write_text(json.dumps({"leaves": [leaf2]}), encoding="utf-8")
    completed2, _output2 = run_leaf_run(
        tmp_path, repo, common_args(tmp_path, manifest2, sha_b, "w-f9b")
    )
    assert completed2.returncode != 0
    assert "context" in completed2.stderr


def test_f10_pinned_base_sha_used_everywhere(tmp_path: Path) -> None:
    repo, _sha_a, sha_b = build_repo(tmp_path)
    leaves = [leaf_entry("x", "w-x", base_sha=sha_b, scope=["a.txt"], issue=371)]
    manifest = write_manifest(tmp_path, leaves)
    fake_dir = prepare_fakes(
        tmp_path,
        {"w-x": {"gates": worker_gates(changed=["a.txt"])}},
        {"w-x": {"tier": "low"}},
    )
    completed, output = run_leaf_run(
        tmp_path, repo, common_args(tmp_path, manifest, "wavebase", "w-f10")
    )
    assert completed.returncode == 0, completed.stderr
    assert output is not None
    assert output["base"] == sha_b
    state = json.loads((tmp_path / "state" / "w-f10.json").read_text(encoding="utf-8"))
    assert state["base"] == sha_b
    calls = read_calls(fake_dir)
    wt_calls = [c for c in calls if c["args"][:1] == ["wt"]]
    assert wt_calls and sha_b in wt_calls[0]["args"]
    assert "wavebase" not in wt_calls[0]["args"]
    rp_calls = read_rp_calls(fake_dir)
    assert rp_calls and sha_b in rp_calls[0]["args"]


def test_f11_resume_uses_persisted_repo(tmp_path: Path) -> None:
    repo, _sha_a, sha_b = build_repo(tmp_path)
    leaves = [leaf_entry("a", "w-a", base_sha=sha_b, scope=["a.txt"], issue=381)]
    manifest = write_manifest(tmp_path, leaves)
    prepare_fakes(
        tmp_path,
        {"w-a": {"gates": worker_gates(changed=["a.txt"])}},
        {"w-a": {"tier": "low"}},
    )
    completed, _output = run_leaf_run(
        tmp_path, repo, common_args(tmp_path, manifest, sha_b, "w-f11")
    )
    assert completed.returncode == 0, completed.stderr
    hd_path = tmp_path / "fake-hd-bin"
    rp_path = tmp_path / "fake-review-pack.py"
    env = {
        **os.environ,
        "XDG_CACHE_HOME": str(tmp_path / "cache"),
        "FAKE_HD_DIR": os.environ["FAKE_HD_DIR"],
        "FAKE_RP_CONFIG": os.environ["FAKE_RP_CONFIG"],
    }
    resume_args = [
        sys.executable,
        str(SCRIPT),
        "--hd",
        str(hd_path),
        "--review-pack",
        str(rp_path),
        "--review-brief-template",
        str(write_template(tmp_path)),
        "--resume",
        "w-f11",
        "--state-dir",
        str(tmp_path / "state"),
    ]
    resumed = subprocess.run(
        resume_args, cwd=str(tmp_path), capture_output=True, text=True, env=env
    )
    assert resumed.returncode == 0, resumed.stderr
    output = json.loads(resumed.stdout)
    assert leaves_by_id(output)["a"]["state"] == "ready_for_lead"
    state = json.loads((tmp_path / "state" / "w-f11.json").read_text(encoding="utf-8"))
    assert state["repo"] == str(repo)


def test_f12_existing_wave_id_rejected_without_resume(tmp_path: Path) -> None:
    repo, _sha_a, sha_b = build_repo(tmp_path)
    leaves = [leaf_entry("a", "w-a", base_sha=sha_b, scope=["a.txt"], issue=391)]
    manifest = write_manifest(tmp_path, leaves)
    fake_dir = prepare_fakes(
        tmp_path,
        {"w-a": {"gates": worker_gates(changed=["a.txt"])}},
        {"w-a": {"tier": "low"}},
    )
    completed, _output = run_leaf_run(
        tmp_path, repo, common_args(tmp_path, manifest, sha_b, "w-f12")
    )
    assert completed.returncode == 0, completed.stderr
    calls_before = read_calls(fake_dir)
    asks_before = len([c for c in calls_before if c["args"][:1] == ["ask"]])

    leaves2 = [leaf_entry("b", "w-b", base_sha=sha_b, scope=["a.txt"], issue=392)]
    manifest2 = tmp_path / "manifest2.json"
    manifest2.write_text(json.dumps({"leaves": leaves2}), encoding="utf-8")
    (tmp_path / "briefs" / "b.md").write_text("Goal: b\n", encoding="utf-8")
    completed2, _output2 = run_leaf_run(
        tmp_path, repo, common_args(tmp_path, manifest2, sha_b, "w-f12")
    )
    assert completed2.returncode != 0
    assert "--resume" in completed2.stderr
    state = json.loads((tmp_path / "state" / "w-f12.json").read_text(encoding="utf-8"))
    assert [leaf["id"] for leaf in state["leaves"]] == ["a"]
    calls_after = read_calls(fake_dir)
    asks_after = len([c for c in calls_after if c["args"][:1] == ["ask"]])
    assert asks_after == asks_before


def test_f14_absolute_spec_path_passed_to_review_pack(tmp_path: Path) -> None:
    repo, _sha_a, sha_b = build_repo(tmp_path)
    plan = repo / "plan.md"
    plan.write_text("# Plan\n", encoding="utf-8")
    leaf = leaf_entry("x", "w-x", base_sha=sha_b, scope=["a.txt"], issue=401)
    leaf["spec"] = "plan.md"
    manifest = write_manifest(tmp_path, [leaf])
    agents: dict[str, Any] = {
        "w-x": {"gates": worker_gates(changed=["a.txt"])},
        "w-x-rev": {},
    }
    fake_dir = prepare_fakes(tmp_path, agents, {"w-x": {"tier": "medium"}})
    completed, output = run_leaf_run(
        tmp_path, repo, common_args(tmp_path, manifest, sha_b, "w-f14")
    )
    assert completed.returncode == 0, completed.stderr
    assert output is not None
    by_id = leaves_by_id(output)
    assert by_id["x"]["state"] == "ready_for_lead"
    assert by_id["x"]["spec"] == "plan.md"
    rp_calls = read_rp_calls(fake_dir)
    assert rp_calls
    spec_args = [c["args"] for c in rp_calls]
    assert any("--spec" in args for args in spec_args)
    spec_value = next(args[args.index("--spec") + 1] for args in spec_args if "--spec" in args)
    assert spec_value == str(plan.resolve())
    rev_agent = json.loads((fake_dir / "agents" / "w-x-rev.json").read_text(encoding="utf-8"))
    assert str(plan.resolve()) in str(rev_agent.get("brief_text", ""))


def reviewer_gates(
    *,
    scope: dict[str, Any] | None = None,
    claims: dict[str, Any] | None = None,
    red: dict[str, Any] | None = None,
) -> dict[str, Any]:
    gates: dict[str, Any] = {
        "check": {
            "ran": False,
            "ok": True,
            "skipped": True,
            "exit_code": None,
            "timed_out": False,
        },
        "red": {"ran": False, "ok": True, "skipped": True, "exit_code": None},
        "scope": {
            "ran": True,
            "ok": True,
            "skipped": False,
            "changed": [],
            "outside": [],
            "base_diverged": False,
        },
        "claims": {
            "ran": True,
            "ok": True,
            "skipped": False,
            "cited": 1,
            "bad": 0,
            "absent": 0,
            "found": 0,
            "autofix_skipped": False,
        },
    }
    if scope:
        gates["scope"].update(scope)
    if claims:
        gates["claims"].update(claims)
    if red:
        gates["red"].update(red)
    return gates


def test_final_reviewer_identity_scope_tree_and_claims_rejected(tmp_path: Path) -> None:
    repo, _sha_a, sha_b = build_repo(tmp_path)
    cases = [
        ("downgraded", "w-down", {"model": "prov/cheap", "ask_model": "prov/strong"}),
        ("wrongrole", "w-role", {"ask_role": "worker", "role": "worker"}),
        ("noident", "w-noident", {"hide_ask_id": True}),
        (
            "badscope",
            "w-badscope",
            {
                "gates": reviewer_gates(
                    scope={"ok": False, "changed": ["a.txt"], "outside": ["a.txt"]}
                )
            },
        ),
        ("snapdiff", "w-snap", {"tree_snapshot": "0" * 40}),
        ("basediff", "w-base", {"base_tree": "e" * 40}),
        ("claimbad", "w-claimbad", {"gates": reviewer_gates(claims={"bad": 1})}),
        ("claimfound", "w-claimfound", {"gates": reviewer_gates(claims={"found": 1})}),
        ("good", "w-good", {"model": "prov/strong"}),
    ]
    leaves = [
        leaf_entry(leaf_id, name, base_sha=sha_b, scope=["a.txt"], issue=610 + index)
        for index, (leaf_id, name, _cfg) in enumerate(cases)
    ]
    manifest = write_manifest(tmp_path, leaves)
    agents: dict[str, Any] = {}
    rp_cfg: dict[str, Any] = {}
    for _leaf_id, name, rev_cfg in cases:
        agents[name] = {"gates": worker_gates(changed=["a.txt"])}
        agents[f"{name}-rev"] = rev_cfg
        rp_cfg[name] = {"tier": "medium"}
    fake_dir = prepare_fakes(tmp_path, agents, rp_cfg)
    completed, output = run_leaf_run(
        tmp_path, repo, common_args(tmp_path, manifest, sha_b, "w-final1")
    )
    assert completed.returncode == 0, completed.stderr
    assert output is not None
    by_id = leaves_by_id(output)
    expected_diag = {
        "downgraded": "identity",
        "wrongrole": "identity",
        "noident": "identity",
        "badscope": "scope",
        "snapdiff": "tree",
        "basediff": "tree",
        "claimbad": "claims",
        "claimfound": "claims",
    }
    for leaf_id, needle in expected_diag.items():
        leaf = by_id[leaf_id]
        assert leaf["state"] == "needs_lead", leaf
        assert any(needle in d for d in leaf["diagnostics"]), leaf
    good = by_id["good"]
    assert good["state"] == "ready_for_lead", good
    assert good["reviewer"]["model"] == "prov/strong"
    assert good["reviewer_model"] == "prov/strong"
    calls = read_calls(fake_dir)
    reviewer_asks = [
        c["args"] for c in calls if c["args"][:1] == ["ask"] and c["args"][1].endswith("-rev")
    ]
    assert reviewer_asks and all("--pinned-reviewer" in a and "--json" in a for a in reviewer_asks)
    worker_asks = [
        c["args"] for c in calls if c["args"][:1] == ["ask"] and not c["args"][1].endswith("-rev")
    ]
    assert worker_asks and all("--json" in a and "--pinned-reviewer" not in a for a in worker_asks)


def test_final_red_exit_zero_worker_failed(tmp_path: Path) -> None:
    repo, _sha_a, sha_b = build_repo(tmp_path)
    leaves = [
        leaf_entry("red0", "w-red0", base_sha=sha_b, scope=["a.txt"], issue=621),
        leaf_entry("clean", "w-clean", base_sha=sha_b, scope=["a.txt"], issue=622),
    ]
    leaves[0]["require_red"] = True
    manifest = write_manifest(tmp_path, leaves)
    red_gates = worker_gates(changed=["a.txt"])
    red_gates["red"] = {"ran": True, "ok": True, "skipped": False, "exit_code": 0}
    fake_dir = prepare_fakes(
        tmp_path,
        {
            "w-red0": {"gates": red_gates},
            "w-clean": {"gates": worker_gates(changed=["a.txt"])},
        },
        {"w-red0": {"tier": "high"}, "w-clean": {"tier": "low"}},
    )
    completed, output = run_leaf_run(
        tmp_path, repo, common_args(tmp_path, manifest, sha_b, "w-final2")
    )
    assert completed.returncode == 0, completed.stderr
    assert output is not None
    by_id = leaves_by_id(output)
    assert by_id["red0"]["state"] == "worker_failed"
    assert any("red" in d for d in by_id["red0"]["diagnostics"])
    assert by_id["clean"]["state"] == "ready_for_lead"
    calls = read_calls(fake_dir)
    spawned = [c["args"][1] for c in calls if c["args"][:1] == ["spawn"]]
    assert "w-red0-rev" not in spawned


def test_final_divergence_head_and_risk_escalation(tmp_path: Path) -> None:
    repo, _sha_a, sha_b = build_repo(tmp_path)
    diverged_gates = worker_gates(changed=["a.txt"])
    diverged_gates["scope"]["base_diverged"] = True
    leaves = [
        leaf_entry("diverged", "w-div", base_sha=sha_b, scope=["a.txt"], issue=631),
        leaf_entry("headmoved", "w-head", base_sha=sha_b, scope=["a.txt"], issue=632),
        leaf_entry("risky", "w-risky", base_sha=sha_b, scope=["a.txt"], issue=633),
        leaf_entry("sibling", "w-sibling", base_sha=sha_b, scope=["a.txt"], issue=634),
    ]
    leaves[2]["expected_risk"] = "medium"
    manifest = write_manifest(tmp_path, leaves)
    fake_dir = prepare_fakes(
        tmp_path,
        {
            "w-div": {"gates": diverged_gates},
            "w-head": {
                "gates": worker_gates(changed=["a.txt"]),
                "edit_file": "a.txt",
                "reset_head_parent": True,
            },
            "w-risky": {"gates": worker_gates(changed=["a.txt"])},
            "w-sibling": {"gates": worker_gates(changed=["a.txt"])},
        },
        {
            "w-div": {"tier": "high"},
            "w-head": {"tier": "high"},
            "w-risky": {"tier": "high"},
            "w-sibling": {"tier": "low"},
        },
    )
    completed, output = run_leaf_run(
        tmp_path, repo, common_args(tmp_path, manifest, sha_b, "w-final3")
    )
    assert completed.returncode == 0, completed.stderr
    assert output is not None
    by_id = leaves_by_id(output)
    assert by_id["diverged"]["state"] == "worker_failed"
    assert any("base_diverged" in d for d in by_id["diverged"]["diagnostics"])
    assert by_id["headmoved"]["state"] == "worker_failed"
    assert any("HEAD" in d for d in by_id["headmoved"]["diagnostics"])
    assert by_id["risky"]["state"] == "needs_lead"
    assert any("expected risk" in d for d in by_id["risky"]["diagnostics"])
    assert by_id["sibling"]["state"] == "ready_for_lead"
    calls = read_calls(fake_dir)
    spawned = [c["args"][1] for c in calls if c["args"][:1] == ["spawn"]]
    for name in ("w-div-rev", "w-head-rev", "w-risky-rev"):
        assert name not in spawned


def test_final_expected_risk_brief_line_and_conflict_ceiling(tmp_path: Path) -> None:
    repo, _sha_a, sha_b = build_repo(tmp_path)
    leaves = [
        leaf_entry("briefexp", "w-briefexp", base_sha=sha_b, scope=["a.txt"], issue=641),
        leaf_entry("conflict", "w-conflict", base_sha=sha_b, scope=["a.txt"], issue=642),
    ]
    leaves[1]["expected_risk"] = "high"
    manifest = write_manifest(tmp_path, leaves)
    (tmp_path / "briefs" / "briefexp.md").write_text(
        "Goal: briefexp\nExpected risk: medium via review-a\nDo it.\n", encoding="utf-8"
    )
    (tmp_path / "briefs" / "conflict.md").write_text(
        "Goal: conflict\nExpected risk: low via leaf checks\nDo it.\n", encoding="utf-8"
    )
    fake_dir = prepare_fakes(
        tmp_path,
        {
            "w-briefexp": {"gates": worker_gates(changed=["a.txt"])},
            "w-conflict": {"gates": worker_gates(changed=["a.txt"])},
        },
        {"w-briefexp": {"tier": "high"}, "w-conflict": {"tier": "medium"}},
    )
    completed, output = run_leaf_run(
        tmp_path, repo, common_args(tmp_path, manifest, sha_b, "w-final3b")
    )
    assert completed.returncode == 0, completed.stderr
    assert output is not None
    by_id = leaves_by_id(output)
    assert by_id["briefexp"]["state"] == "needs_lead"
    assert by_id["briefexp"]["expected_risk"] == "medium"
    assert any("expected risk" in d for d in by_id["briefexp"]["diagnostics"])
    assert by_id["conflict"]["state"] == "needs_lead"
    assert by_id["conflict"]["expected_risk"] == "low"
    assert any("expected risk conflict" in d for d in by_id["conflict"]["diagnostics"])
    calls = read_calls(fake_dir)
    spawned = [c["args"][1] for c in calls if c["args"][:1] == ["spawn"]]
    assert "w-briefexp-rev" not in spawned
    assert "w-conflict-rev" not in spawned


def test_final_blocked_ui_mixed_wait_handoff(tmp_path: Path) -> None:
    repo, _sha_a, sha_b = build_repo(tmp_path)
    leaves = [
        leaf_entry("blocked", "w-blocked", base_sha=sha_b, scope=["a.txt"], issue=651),
        leaf_entry("fast", "w-fast", base_sha=sha_b, scope=["a.txt"], issue=652),
        leaf_entry("slow", "w-slow", base_sha=sha_b, scope=["a.txt"], issue=653),
    ]
    manifest = write_manifest(tmp_path, leaves)
    fake_dir = prepare_fakes(
        tmp_path,
        {
            "w-blocked": {"blocked_ui": True, "gates": worker_gates(changed=["a.txt"])},
            "w-fast": {"gates": worker_gates(changed=["a.txt"])},
            "w-slow": {"gates": worker_gates(changed=["a.txt"]), "settle_after_waits": 3},
        },
        {"w-fast": {"tier": "low"}, "w-slow": {"tier": "low"}},
    )
    completed, output = run_leaf_run(
        tmp_path, repo, common_args(tmp_path, manifest, sha_b, "w-final4")
    )
    assert completed.returncode == 0, completed.stderr
    assert output is not None
    by_id = leaves_by_id(output)
    assert by_id["blocked"]["state"] == "needs_lead"
    assert any("blocked_ui" in d for d in by_id["blocked"]["diagnostics"])
    assert by_id["fast"]["state"] == "ready_for_lead"
    assert by_id["slow"]["state"] == "ready_for_lead"
    calls = read_calls(fake_dir)
    assert not any(c["args"][:1] == ["stop"] for c in calls)
    asked = [c["args"][1] for c in calls if c["args"][:1] == ["ask"]]
    assert asked.count("w-blocked") == 1


def test_final_pinned_id_three_sibling_wakes(tmp_path: Path) -> None:
    repo, _sha_a, sha_b = build_repo(tmp_path)
    leaves = [
        leaf_entry("pinned", "w-x", base_sha=sha_b, scope=["a.txt"], issue=661),
        leaf_entry("legacy", "w-y", base_sha=sha_b, scope=["a.txt"], issue=662),
        leaf_entry("s1", "w-s1", base_sha=sha_b, scope=["a.txt"], issue=663),
        leaf_entry("s2", "w-s2", base_sha=sha_b, scope=["a.txt"], issue=664),
        leaf_entry("s3", "w-s3", base_sha=sha_b, scope=["a.txt"], issue=665),
    ]
    manifest = write_manifest(tmp_path, leaves)
    agents: dict[str, Any] = {
        "w-x": {"gates": worker_gates(changed=["a.txt"]), "settle_after_waits": 4},
        "w-y": {
            "gates": worker_gates(changed=["a.txt"]),
            "hide_ask_id": True,
            "settle_after_waits": 4,
            "prior_result": prior_result_dict(),
        },
        "w-s1": {"gates": worker_gates(changed=["a.txt"])},
        "w-s2": {"gates": worker_gates(changed=["a.txt"]), "settle_after_waits": 2},
        "w-s3": {"gates": worker_gates(changed=["a.txt"]), "settle_after_waits": 3},
    }
    rp_cfg = {name: {"tier": "low"} for name in agents}
    fake_dir = prepare_fakes(tmp_path, agents, rp_cfg)
    completed, output = run_leaf_run(
        tmp_path, repo, common_args(tmp_path, manifest, sha_b, "w-final5")
    )
    assert completed.returncode == 0, completed.stderr
    assert output is not None
    by_id = leaves_by_id(output)
    assert by_id["pinned"]["state"] == "ready_for_lead", by_id["pinned"]
    assert by_id["pinned"]["worker"]["ask_id"] == f"{1:032x}"
    assert by_id["legacy"]["state"] == "ready_for_lead", by_id["legacy"]
    for leaf_id in ("s1", "s2", "s3"):
        assert by_id[leaf_id]["state"] == "ready_for_lead"
    calls = read_calls(fake_dir)
    asked = [c["args"] for c in calls if c["args"][:1] == ["ask"]]
    assert [a[1] for a in asked].count("w-x") == 1
    assert [a[1] for a in asked].count("w-y") == 1
    assert "--json" in next(a for a in asked if a[1] == "w-x")


def _kill_on_reviewer_ask_wave(
    tmp_path: Path,
    repo: Path,
    sha_b: str,
    wave: str,
    *,
    rp_entry: dict[str, Any],
) -> tuple[Path, Path]:
    leaves = [leaf_entry("med", "w-med", base_sha=sha_b, scope=["a.txt"], issue=671)]
    manifest = write_manifest(tmp_path, leaves)
    fake_dir = prepare_fakes(
        tmp_path,
        {
            "w-med": {"gates": worker_gates(changed=["a.txt"]), "edit_file": "a.txt"},
            "w-med-rev": {"kill_parent_on_ask": True},
        },
        {"w-med": rp_entry},
    )
    completed, _output = run_leaf_run(tmp_path, repo, common_args(tmp_path, manifest, sha_b, wave))
    assert completed.returncode == -signal.SIGKILL, completed.stderr
    cfg_path = fake_dir / "config.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    del cfg["agents"]["w-med-rev"]["kill_parent_on_ask"]
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    pack_path = tmp_path / "state" / f"{wave}.artifacts" / "med-review-pack.md"
    assert pack_path.is_file()
    return fake_dir, pack_path


def _resume_wave(tmp_path: Path, repo: Path, wave: str) -> dict[str, Any]:
    completed, output = run_leaf_run(
        tmp_path,
        repo,
        [
            "--resume",
            wave,
            "--state-dir",
            str(tmp_path / "state"),
            "--review-brief-template",
            str(write_template(tmp_path)),
        ],
    )
    assert completed.returncode == 0, completed.stderr
    assert output is not None
    return output


def test_final_missing_pack_on_resume_needs_lead(tmp_path: Path) -> None:
    repo, _sha_a, sha_b = build_repo(tmp_path)
    fake_dir, pack_path = _kill_on_reviewer_ask_wave(
        tmp_path, repo, sha_b, "w-final6", rp_entry={"tier": "medium"}
    )
    pack_path.unlink()
    output = _resume_wave(tmp_path, repo, "w-final6")
    leaf = leaves_by_id(output)["med"]
    assert leaf["state"] == "needs_lead"
    assert any("review pack" in d for d in leaf["diagnostics"])
    calls = read_calls(fake_dir)
    asked = [c["args"][1] for c in calls if c["args"][:1] == ["ask"]]
    assert asked.count("w-med-rev") == 1


def test_final_missing_spill_on_resume_needs_lead(tmp_path: Path) -> None:
    repo, _sha_a, sha_b = build_repo(tmp_path)
    fake_dir, pack_path = _kill_on_reviewer_ask_wave(
        tmp_path, repo, sha_b, "w-final6b", rp_entry={"tier": "medium", "truncated": True}
    )
    patch_path = pack_path.with_suffix(".diff.patch")
    assert patch_path.is_file()
    patch_path.unlink()
    output = _resume_wave(tmp_path, repo, "w-final6b")
    leaf = leaves_by_id(output)["med"]
    assert leaf["state"] == "needs_lead"
    assert any("review pack" in d and ("spill" in d or "patch" in d) for d in leaf["diagnostics"])
    calls = read_calls(fake_dir)
    asked = [c["args"][1] for c in calls if c["args"][:1] == ["ask"]]
    assert asked.count("w-med-rev") == 1


def test_lost_pin_resume(tmp_path: Path) -> None:
    repo, _sha_a, sha_b = build_repo(tmp_path)
    fake_dir, _pack_path = _kill_on_reviewer_ask_wave(
        tmp_path, repo, sha_b, "w-lostpin", rp_entry={"tier": "medium"}
    )
    cfg_path = fake_dir / "config.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg["agents"]["w-med-rev"]["model"] = "prov/cheap"
    cfg["agents"]["w-med-rev"]["ask_model"] = "prov/strong"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    output = _resume_wave(tmp_path, repo, "w-lostpin")
    leaf = leaves_by_id(output)["med"]
    assert leaf["state"] == "needs_lead", leaf
    assert any("identity" in d for d in leaf["diagnostics"]), leaf
    calls = read_calls(fake_dir)
    asked = [c["args"][1] for c in calls if c["args"][:1] == ["ask"]]
    assert asked.count("w-med-rev") == 1


def test_final_reviewer_head_still_base_at_finish(tmp_path: Path) -> None:
    repo, _sha_a, sha_b = build_repo(tmp_path)
    leaves = [leaf_entry("med", "w-med", base_sha=sha_b, scope=["a.txt"], issue=711)]
    manifest = write_manifest(tmp_path, leaves)
    prepare_fakes(
        tmp_path,
        {
            "w-med": {"gates": worker_gates(changed=["a.txt"]), "edit_file": "a.txt"},
            "w-med-rev": {"empty_commit": True},
        },
        {"w-med": {"tier": "medium"}},
    )
    completed, output = run_leaf_run(
        tmp_path, repo, common_args(tmp_path, manifest, sha_b, "w-finalhead")
    )
    assert completed.returncode == 0, completed.stderr
    assert output is not None
    leaf = leaves_by_id(output)["med"]
    assert leaf["state"] == "needs_lead", leaf
    assert any("HEAD" in d for d in leaf["diagnostics"]), leaf


def test_final_omitted_hd_rejected_and_bare_hd_persisted_absolute(tmp_path: Path) -> None:
    repo, _sha_a, sha_b = build_repo(tmp_path)
    leaves = [leaf_entry("x", "w-x", base_sha=sha_b, scope=["a.txt"], issue=681)]
    manifest = write_manifest(tmp_path, leaves)
    fake_dir = prepare_fakes(
        tmp_path,
        {"w-x": {"gates": worker_gates(changed=["a.txt"])}},
        {"w-x": {"tier": "low"}},
    )
    hd_path = tmp_path / "fake-hd-bin"
    rp_path = tmp_path / "fake-review-pack.py"
    env = {
        **os.environ,
        "XDG_CACHE_HOME": str(tmp_path / "cache"),
        "FAKE_HD_DIR": str(fake_dir),
        "FAKE_RP_CONFIG": os.environ["FAKE_RP_CONFIG"],
    }
    base_args = [
        sys.executable,
        str(SCRIPT),
        "--repo",
        str(repo),
        "--review-pack",
        str(rp_path),
        *common_args(tmp_path, manifest, sha_b, "w-final7"),
    ]
    omitted = subprocess.run(base_args, cwd=str(repo), capture_output=True, text=True, env=env)
    assert omitted.returncode != 0
    assert "--hd" in omitted.stderr
    assert read_calls(fake_dir) == []
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "hd").symlink_to(hd_path)
    bare_env = {**env, "PATH": f"{bin_dir}:{os.environ['PATH']}"}
    bare_args = [*base_args[:4], "--hd", "hd", *base_args[4:]]
    bare = subprocess.run(bare_args, cwd=str(repo), capture_output=True, text=True, env=bare_env)
    assert bare.returncode == 0, bare.stderr
    output = json.loads(bare.stdout)
    assert leaves_by_id(output)["x"]["state"] == "ready_for_lead"
    state = json.loads((tmp_path / "state" / "w-final7.json").read_text(encoding="utf-8"))
    assert state["hd"] == str(hd_path.resolve())
    assert Path(state["hd"]).is_absolute()


def test_final_worker_brief_not_overwritten_by_reviewer_brief(tmp_path: Path) -> None:
    repo, _sha_a, sha_b = build_repo(tmp_path)
    leaves = [
        {
            "id": "a",
            "name": "w-a",
            "issue": 691,
            "brief_text": "Goal: a worker\nDo a.\n",
            "base_sha": sha_b,
            "scope": ["a.txt"],
            "context": [],
            "spec": "#691",
        },
        {
            "id": "a-review",
            "name": "w-a-review",
            "issue": 692,
            "brief_text": "Goal: a-review\nDo a-review work.\n",
            "base_sha": sha_b,
            "scope": ["a.txt"],
            "context": [],
            "spec": "#692",
        },
    ]
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"leaves": leaves}), encoding="utf-8")
    fake_dir = prepare_fakes(
        tmp_path,
        {
            "w-a": {"gates": worker_gates(changed=["a.txt"])},
            "w-a-rev": {},
            "w-a-review": {"gates": worker_gates(changed=["a.txt"])},
        },
        {"w-a": {"tier": "medium"}, "w-a-review": {"tier": "low"}},
    )
    args = [*common_args(tmp_path, manifest, sha_b, "w-final8"), "--concurrency", "1"]
    completed, output = run_leaf_run(tmp_path, repo, args)
    assert completed.returncode == 0, completed.stderr
    assert output is not None
    by_id = leaves_by_id(output)
    assert by_id["a"]["state"] == "ready_for_lead"
    assert by_id["a-review"]["state"] == "ready_for_lead"
    worker_agent = json.loads((fake_dir / "agents" / "w-a-review.json").read_text(encoding="utf-8"))
    assert "Do a-review work." in str(worker_agent.get("brief_text", ""))
    assert "independent code review" not in str(worker_agent.get("brief_text", ""))


def test_final_test_paths_match_red_candidates(tmp_path: Path) -> None:
    repo, _sha_a, sha_b = build_repo(tmp_path)
    changed = [
        "src/f.spec.ts",
        "e2e/foo.ts",
        "FooTest.java",
        "src/f.ts",
        "tests/test_x.py",
        "src/foo_test.py",
    ]
    leaves = [leaf_entry("x", "w-x", base_sha=sha_b, scope=["a.txt"], issue=701)]
    manifest = write_manifest(tmp_path, leaves)
    prepare_fakes(
        tmp_path,
        {"w-x": {"gates": worker_gates(changed=changed)}},
        {"w-x": {"tier": "low"}},
    )
    completed, output = run_leaf_run(
        tmp_path, repo, common_args(tmp_path, manifest, sha_b, "w-final9")
    )
    assert completed.returncode == 0, completed.stderr
    assert output is not None
    leaf = leaves_by_id(output)["x"]
    assert leaf["state"] == "ready_for_lead"
    assert leaf["test_paths"] == [
        "src/f.spec.ts",
        "e2e/foo.ts",
        "FooTest.java",
        "tests/test_x.py",
        "src/foo_test.py",
    ]


def test_rereview_blocked_ui_quote_prefers_pinned_result(tmp_path: Path) -> None:
    repo, _sha_a, sha_b = build_repo(tmp_path)
    leaves = [
        leaf_entry("quoted", "w-quoted", base_sha=sha_b, scope=["a.txt"], issue=721),
        leaf_entry("blocked", "w-blocked", base_sha=sha_b, scope=["a.txt"], issue=722),
    ]
    manifest = write_manifest(tmp_path, leaves)
    fake_dir = prepare_fakes(
        tmp_path,
        {
            "w-quoted": {
                "gates": worker_gates(changed=["a.txt"]),
                "quote_blocked_ui": True,
            },
            "w-blocked": {"blocked_ui": True, "gates": worker_gates(changed=["a.txt"])},
        },
        {"w-quoted": {"tier": "low"}},
    )
    completed, output = run_leaf_run(
        tmp_path, repo, common_args(tmp_path, manifest, sha_b, "w-rereview2")
    )
    assert completed.returncode == 0, completed.stderr
    assert output is not None
    by_id = leaves_by_id(output)
    assert by_id["quoted"]["state"] == "ready_for_lead", by_id["quoted"]
    assert by_id["blocked"]["state"] == "needs_lead"
    assert any("blocked_ui" in d for d in by_id["blocked"]["diagnostics"])
    calls = read_calls(fake_dir)
    asked = [c["args"][1] for c in calls if c["args"][:1] == ["ask"]]
    assert asked.count("w-blocked") == 1
    assert asked.count("w-quoted") == 1


def test_rereview_cached_ready_pack_missing_on_resume(tmp_path: Path) -> None:
    repo, _sha_a, sha_b = build_repo(tmp_path)
    leaves = [
        leaf_entry("lowleaf", "w-low", base_sha=sha_b, scope=["a.txt"], issue=731),
        leaf_entry("medleaf", "w-med", base_sha=sha_b, scope=["a.txt"], issue=732),
    ]
    manifest = write_manifest(tmp_path, leaves)
    fake_dir = prepare_fakes(
        tmp_path,
        {
            "w-low": {"gates": worker_gates(changed=["a.txt"])},
            "w-med": {"gates": worker_gates(changed=["a.txt"]), "edit_file": "a.txt"},
            "w-med-rev": {},
        },
        {"w-low": {"tier": "low"}, "w-med": {"tier": "medium"}},
    )
    completed, output = run_leaf_run(
        tmp_path, repo, common_args(tmp_path, manifest, sha_b, "w-rereview3")
    )
    assert completed.returncode == 0, completed.stderr
    assert output is not None
    by_id = leaves_by_id(output)
    assert by_id["lowleaf"]["state"] == "ready_for_lead"
    assert by_id["medleaf"]["state"] == "ready_for_lead"
    pack_path = tmp_path / "state" / "w-rereview3.artifacts" / "lowleaf-review-pack.md"
    assert pack_path.is_file()
    pack_path.unlink()
    calls_before = read_calls(fake_dir)
    asks_before = [c["args"][1] for c in calls_before if c["args"][:1] == ["ask"]]
    resumed = _resume_wave(tmp_path, repo, "w-rereview3")
    resumed_by_id = leaves_by_id(resumed)
    assert resumed_by_id["lowleaf"]["state"] == "needs_lead", resumed_by_id["lowleaf"]
    assert any("review pack" in d for d in resumed_by_id["lowleaf"]["diagnostics"])
    assert resumed_by_id["medleaf"]["state"] == "ready_for_lead"
    calls_after = read_calls(fake_dir)
    asks_after = [c["args"][1] for c in calls_after if c["args"][:1] == ["ask"]]
    assert asks_after == asks_before


def test_rereview_inline_marker_not_spill(tmp_path: Path) -> None:
    repo, _sha_a, sha_b = build_repo(tmp_path)
    leaves = [leaf_entry("x", "w-x", base_sha=sha_b, scope=["a.txt"], issue=741)]
    manifest = write_manifest(tmp_path, leaves)
    prepare_fakes(
        tmp_path,
        {"w-x": {"gates": worker_gates(changed=["a.txt"])}},
        {"w-x": {"tier": "low", "inline_marker": True}},
    )
    completed, output = run_leaf_run(
        tmp_path, repo, common_args(tmp_path, manifest, sha_b, "w-rereview5")
    )
    assert completed.returncode == 0, completed.stderr
    assert output is not None
    leaf = leaves_by_id(output)["x"]
    assert leaf["state"] == "ready_for_lead", leaf
    assert leaf["pack_truncated"] is False
