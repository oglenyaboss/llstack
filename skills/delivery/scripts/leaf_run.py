#!/usr/bin/env python3
from __future__ import annotations

import argparse
import fcntl
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any, cast

STATE_SCHEMA_VERSION = 1
RESULT_SCHEMA_VERSION = 1
DEFAULT_TIMEOUT_MS = 540000
TERMINAL_STATES = frozenset(
    {"stale_base", "worker_failed", "needs_lead", "review_invalidated", "ready_for_lead"}
)
BAD_STATUS_TOKENS = frozenset({"blocked_ui", "failed", "needs_decision"})
TIERS = frozenset({"low", "medium", "high"})
TIER_ORDER = {"low": 0, "medium": 1, "high": 2}
EXPECTED_RISK_RE = re.compile(r"(?im)^[ \t]*Expected risk:[ \t]*(low|medium|high)\b")
SPILL_MARKER_RE = re.compile(r"Full ordered diff \([^)]*\) written to")
RESULT_STRING_FIELDS = (
    "ask_id",
    "name",
    "role",
    "model",
    "status",
    "final_outcome",
    "head",
    "base_tree",
    "tree_snapshot",
    "brief_path",
    "payload_path",
)
GATE_NAMES = ("check", "red", "scope", "claims")
WAVE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
LEAF_ID_RE = WAVE_ID_RE
ASK_ID_RE = re.compile(r"ask[_-]?id\s*[=:]\s*([0-9A-Za-z_-]+)", re.IGNORECASE)
TIER_RE = re.compile(r"(?m)^Tier:\s*(\S+)\s*$")
TEST_DIRS = ("test", "tests", "__tests__", "spec", "testdata", "e2e")
TEST_PATTERNS = (
    "*_test.*",
    "*.test.*",
    "*.spec.*",
    "*-spec.*",
    "test_*",
    "*Test.*",
    "*Tests.*",
)
SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9_-]+")


class LeafRunError(Exception):
    pass


def default_state_dir() -> Path:
    cache = os.environ.get("XDG_CACHE_HOME")
    if cache:
        base = Path(cache)
    else:
        home = os.environ.get("HOME") or os.path.expanduser("~")
        base = Path(home) / ".cache"
    return base / "llstack" / "leaf-run"


def atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp_name, path)
    except BaseException:
        with suppress(OSError):
            os.unlink(tmp_name)
        raise


def load_json_object(path: Path, label: str) -> dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as error:
        raise LeafRunError(f"cannot read {label} {path}: {error}") from error
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as error:
        raise LeafRunError(f"invalid {label} {path}: {error}") from error
    if not isinstance(parsed, dict):
        raise LeafRunError(f"invalid {label} {path}: expected a JSON object")
    return cast(dict[str, Any], parsed)


def sanitize_name(value: str) -> str:
    cleaned = SAFE_NAME_RE.sub("-", value).strip("-")
    return cleaned or "leaf"


def is_test_path(path: str) -> bool:
    parts = path.split("/")
    if "/" in path and any(part in TEST_DIRS for part in parts[:-1]):
        return True
    basename = parts[-1]
    return any(fnmatch.fnmatchcase(basename, pattern) for pattern in TEST_PATTERNS)


def parse_ask_submission(stdout: str) -> dict[str, str]:
    text = stdout.strip()
    submission: dict[str, str] = {}
    if text.startswith("{"):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            data = cast(dict[str, Any], parsed)
            for field in ("ask_id", "role", "model"):
                value = data.get(field)
                if isinstance(value, str) and value:
                    submission[field] = value
            if submission:
                return submission
    match = ASK_ID_RE.search(stdout)
    if match:
        submission["ask_id"] = match.group(1)
    return submission


def status_token(status: str) -> str:
    text = status.strip()
    if ":" in text:
        text = text.rsplit(":", 1)[1].strip()
    parts = text.split()
    return parts[0].lower() if parts else ""


def _is_bool(value: Any) -> bool:
    return isinstance(value, bool)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_optional_int(value: Any) -> bool:
    return value is None or _is_int(value)


def _is_string_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def validate_result(payload: Any, *, name: str, ask_id: str | None) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise LeafRunError(f"corrupt result for {name}: expected a JSON object")
    data = cast(dict[str, Any], payload)
    schema = data.get("schema_version")
    if not _is_int(schema) or schema != RESULT_SCHEMA_VERSION:
        raise LeafRunError(f"corrupt result for {name}: unsupported schema_version {schema!r}")
    if ask_id is not None and data.get("ask_id") != ask_id:
        raise LeafRunError(f"corrupt result for {name}: ask_id mismatch")
    if data.get("name") != name:
        raise LeafRunError(f"corrupt result for {name}: name mismatch")
    for field in RESULT_STRING_FIELDS:
        if not isinstance(data.get(field), str):
            raise LeafRunError(f"corrupt result for {name}: missing or invalid {field}")
    gates = data.get("gates")
    if not isinstance(gates, dict):
        raise LeafRunError(f"corrupt result for {name}: missing or invalid gates")
    gate_map = cast(dict[str, Any], gates)
    for gate_name in GATE_NAMES:
        gate = gate_map.get(gate_name)
        if not isinstance(gate, dict):
            raise LeafRunError(f"corrupt result for {name}: missing or invalid gates.{gate_name}")
        gate_data = cast(dict[str, Any], gate)
        for flag in ("ran", "ok", "skipped"):
            if not _is_bool(gate_data.get(flag)):
                raise LeafRunError(
                    f"corrupt result for {name}: missing or invalid gates.{gate_name}.{flag}"
                )
        if gate_name == "check":
            if not _is_optional_int(gate_data.get("exit_code")) or "exit_code" not in gate_data:
                raise LeafRunError(
                    f"corrupt result for {name}: missing or invalid gates.check.exit_code"
                )
            if not _is_bool(gate_data.get("timed_out")):
                raise LeafRunError(
                    f"corrupt result for {name}: missing or invalid gates.check.timed_out"
                )
        elif gate_name == "red":
            if not _is_optional_int(gate_data.get("exit_code")) or "exit_code" not in gate_data:
                raise LeafRunError(
                    f"corrupt result for {name}: missing or invalid gates.red.exit_code"
                )
        elif gate_name == "scope":
            if not _is_string_list(gate_data.get("changed")):
                raise LeafRunError(
                    f"corrupt result for {name}: missing or invalid gates.scope.changed"
                )
            if not _is_string_list(gate_data.get("outside")):
                raise LeafRunError(
                    f"corrupt result for {name}: missing or invalid gates.scope.outside"
                )
            if not _is_bool(gate_data.get("base_diverged")):
                raise LeafRunError(
                    f"corrupt result for {name}: missing or invalid gates.scope.base_diverged"
                )
        elif gate_name == "claims":
            for field in ("cited", "bad", "absent", "found"):
                if not _is_int(gate_data.get(field)):
                    raise LeafRunError(
                        f"corrupt result for {name}: missing or invalid gates.claims.{field}"
                    )
            if not _is_bool(gate_data.get("autofix_skipped")):
                raise LeafRunError(
                    f"corrupt result for {name}: missing or invalid gates.claims.autofix_skipped"
                )
    return data


def gate_summary(result: Mapping[str, Any] | None) -> dict[str, Any]:
    if result is None:
        return {}
    gates = result.get("gates")
    if not isinstance(gates, dict):
        return {}
    gate_map = cast(dict[str, Any], gates)
    summary: dict[str, Any] = {}
    for gate_name in GATE_NAMES:
        gate = gate_map.get(gate_name)
        if not isinstance(gate, dict):
            continue
        gate_data = cast(dict[str, Any], gate)
        entry: dict[str, Any] = {
            "ran": gate_data.get("ran"),
            "ok": gate_data.get("ok"),
            "skipped": gate_data.get("skipped"),
        }
        if gate_name == "check":
            entry["exit_code"] = gate_data.get("exit_code")
            entry["timed_out"] = gate_data.get("timed_out")
        elif gate_name == "red":
            entry["exit_code"] = gate_data.get("exit_code")
        elif gate_name == "scope":
            entry["changed"] = gate_data.get("changed")
            entry["outside"] = gate_data.get("outside")
        elif gate_name == "claims":
            entry["autofix_skipped"] = gate_data.get("autofix_skipped")
            entry["bad"] = gate_data.get("bad")
        summary[gate_name] = entry
    return summary


def worker_gate_problem(result: Mapping[str, Any], *, require_red: bool) -> str | None:
    if result.get("final_outcome") != "ok":
        return f"final_outcome={result.get('final_outcome')!r}, expected 'ok'"
    token = status_token(str(result.get("status") or ""))
    if token in BAD_STATUS_TOKENS:
        return f"status={result.get('status')!r} is not a green worker status"
    gates = cast(dict[str, Any], result.get("gates") or {})
    check = cast(dict[str, Any], gates.get("check") or {})
    if check.get("ran") is not True or check.get("skipped") is True:
        return "mandatory gate check is missing (did not run)"
    if check.get("ok") is not True or check.get("exit_code") != 0:
        return f"gate check failed: exit_code={check.get('exit_code')!r}"
    if check.get("timed_out") is True:
        return "gate check timed out"
    scope = cast(dict[str, Any], gates.get("scope") or {})
    if scope.get("ran") is not True or scope.get("skipped") is True:
        return "mandatory gate scope is missing (did not run)"
    if scope.get("base_diverged") is True:
        return "gate scope base_diverged=true: worker base diverged from pinned base"
    outside = scope.get("outside")
    if scope.get("ok") is not True or (isinstance(outside, list) and outside):
        return f"gate scope failed: outside={outside!r}"
    claims = cast(dict[str, Any], gates.get("claims") or {})
    if claims.get("ran") is True and claims.get("skipped") is not True:
        bad = claims.get("bad")
        found = claims.get("found")
        if _is_int(found) and found != 0:
            return f"gate claims contradictory: found={found} with ok={claims.get('ok')!r}"
        if _is_int(bad) and bad != 0:
            return f"gate claims contradictory: bad={bad} with ok={claims.get('ok')!r}"
    red = cast(dict[str, Any], gates.get("red") or {})
    if require_red and (red.get("ran") is not True or red.get("skipped") is True):
        return "mandatory gate red is missing (did not run)"
    if red.get("ran") is True:
        if red.get("ok") is not True:
            return "gate red failed"
        if red.get("skipped") is True:
            return "gate red contradictory: ran=true with skipped=true"
        if red.get("exit_code") is None or red.get("exit_code") == 0:
            return "gate red contradictory: exit_code=0 means tests pass without the implementation"
    return None


def parse_expected_risk_from_brief(text: str) -> str | None:
    match = EXPECTED_RISK_RE.search(text)
    return match.group(1).lower() if match else None


def normalize_expected_risk(value: Any, leaf_id: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or value.strip().lower() not in TIERS:
        raise LeafRunError(
            f"leaf {leaf_id}: expected_risk must be low, medium or high, got {value!r}"
        )
    return value.strip().lower()


def parse_tier(pack_text: str) -> str | None:
    section = pack_text
    start = pack_text.find("## 1.")
    if start >= 0:
        end = pack_text.find("\n## 2.", start)
        section = pack_text[start:] if end < 0 else pack_text[start:end]
    match = TIER_RE.search(section)
    if not match:
        return None
    value = match.group(1).strip()
    lowered = value.lower()
    return lowered if lowered in TIERS else value


def section4_spilled(pack_text: str) -> bool:
    start = pack_text.find("\n## 4.")
    if start < 0:
        if not pack_text.startswith("## 4."):
            return False
        start = -1
    section = pack_text[start:]
    fence = section.find("```diff")
    head = section if fence < 0 else section[:fence]
    return SPILL_MARKER_RE.search(head) is not None


def patch_path_for(pack_path: Path) -> Path:
    if pack_path.suffix:
        return pack_path.with_suffix(".diff.patch")
    return Path(f"{pack_path}.diff.patch")


def validate_leaf_id(value: str) -> None:
    if (
        not value
        or not LEAF_ID_RE.fullmatch(value)
        or ".." in value
        or "/" in value
        or "\\" in value
    ):
        raise LeafRunError(
            f"unsafe leaf id {value!r}: must match ^[A-Za-z0-9][A-Za-z0-9._-]*$ "
            "with no path separators or '..'"
        )


def validate_path_list(value: Any, *, label: str, leaf_id: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or any(
        not isinstance(item, str) or not item.strip() for item in value
    ):
        raise LeafRunError(f"leaf {leaf_id}: {label} must be a list of non-empty strings")
    return [str(item) for item in value]


def pick_path_list(raw: Mapping[str, Any], key: str, leaf_id: str) -> list[str]:
    value = raw[key] if key in raw else raw.get(key.capitalize())
    return validate_path_list(value, label=key, leaf_id=leaf_id)


def derived_worker_name(raw: Mapping[str, Any], leaf_id: str) -> str:
    return sanitize_name(str(raw.get("agent") or raw.get("name") or f"w-{sanitize_name(leaf_id)}"))


def validate_manifest_leaves(leaves_raw: Sequence[Any]) -> None:
    seen_ids: set[str] = set()
    seen_agents: set[str] = set()
    for item in leaves_raw:
        if not isinstance(item, dict):
            raise LeafRunError("every manifest leaf must be a JSON object")
        raw = cast(dict[str, Any], item)
        leaf_id = str(raw.get("id") or raw.get("name") or raw.get("issue") or "")
        validate_leaf_id(leaf_id)
        if leaf_id in seen_ids:
            raise LeafRunError(f"duplicate leaf id {leaf_id!r} in manifest")
        seen_ids.add(leaf_id)
        worker_name = derived_worker_name(raw, leaf_id)
        for agent_name in (worker_name, f"{worker_name}-rev"):
            if agent_name in seen_agents:
                raise LeafRunError(f"duplicate agent/worktree name {agent_name!r} in manifest")
            seen_agents.add(agent_name)
        pick_path_list(raw, "scope", leaf_id)
        pick_path_list(raw, "context", leaf_id)
        if "expected_risk" in raw:
            normalize_expected_risk(raw.get("expected_risk"), leaf_id)


def tree_snapshot(worktree: Path) -> str:
    with tempfile.TemporaryDirectory(prefix="leaf-run-snapshot-") as temporary:
        index_file = Path(temporary) / "index"
        env = {**os.environ, "GIT_INDEX_FILE": str(index_file)}
        listed = subprocess.run(
            ["git", "-C", str(worktree), "rev-parse", "--git-path", "index"],
            capture_output=True,
            text=True,
            check=False,
        )
        if listed.returncode != 0:
            raise LeafRunError(f"cannot snapshot tree in {worktree}: {listed.stderr.strip()}")
        real_index_text = listed.stdout.strip()
        real_index = Path(real_index_text)
        if not real_index.is_absolute():
            real_index = worktree / real_index
        if real_index.is_file():
            index_file.write_bytes(real_index.read_bytes())
        added = subprocess.run(
            ["git", "-C", str(worktree), "add", "-A"],
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )
        if added.returncode != 0:
            raise LeafRunError(f"cannot snapshot tree in {worktree}: {added.stderr.strip()}")
        written = subprocess.run(
            ["git", "-C", str(worktree), "write-tree"],
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )
        if written.returncode != 0:
            raise LeafRunError(f"cannot snapshot tree in {worktree}: {written.stderr.strip()}")
        return written.stdout.strip()


class WaveRunner:
    def __init__(self, cfg: dict[str, Any], state: dict[str, Any]) -> None:
        self.cfg = cfg
        self.state = state
        self.state_dir = cast(Path, cfg["state_dir"])
        self.state_path = self.state_dir / f"{cfg['wave_id']}.json"
        self.artifacts_dir = self.state_dir / f"{cfg['wave_id']}.artifacts"
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)

    @property
    def leaves(self) -> list[dict[str, Any]]:
        return cast(list[dict[str, Any]], self.state["leaves"])

    @property
    def repo(self) -> Path:
        return cast(Path, self.cfg["repo"])

    @property
    def base(self) -> str:
        return cast(str, self.cfg["base"])

    def persist(self) -> None:
        atomic_write_json(self.state_path, self.state)

    def run_cmd(
        self, args: Sequence[str], *, cwd: Path | None = None
    ) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                list(args),
                cwd=str(cwd or self.repo),
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError as error:
            return subprocess.CompletedProcess(
                args=list(args), returncode=127, stdout="", stderr=str(error)
            )

    def run_hd(self, args: Sequence[str]) -> subprocess.CompletedProcess[str]:
        return self.run_cmd([cast(str, self.cfg["hd"]), *args])

    @contextmanager
    def wt_create_lock(self) -> Iterator[None]:
        lock_path = self.state_dir / "wt-create.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def base_check(self, record: dict[str, Any]) -> tuple[list[str], str | None]:
        base_sha = str(record.get("base_sha") or "")
        paths = [str(p) for p in cast(list[Any], record.get("scope") or [])]
        paths += [str(p) for p in cast(list[Any], record.get("context") or [])]
        if not base_sha:
            return [], "leaf has no recorded BASE_SHA"
        resolved = self.run_cmd(["git", "rev-parse", "--verify", f"{base_sha}^{{commit}}"])
        if resolved.returncode != 0 or not resolved.stdout.strip():
            detail = resolved.stderr.strip() or f"unresolvable BASE_SHA {base_sha}"
            return [], detail
        if not paths:
            return [], "leaf has no Scope or Context paths to compare"
        diff = self.run_cmd(
            ["git", "diff", "--name-only", f"{base_sha}..{self.base}", "--", *paths]
        )
        if diff.returncode != 0:
            detail = diff.stderr.strip() or f"cannot diff {base_sha}..{self.base}"
            return [], detail
        touched = [line.strip() for line in diff.stdout.splitlines() if line.strip()]
        return touched, None

    def fetch_result(
        self, name: str, ask_id: str | None
    ) -> tuple[dict[str, Any] | None, str | None]:
        args = ["result", name, "--json"]
        if ask_id:
            args += ["--ask-id", ask_id]
        completed = self.run_hd(args)
        if completed.returncode != 0:
            detail = completed.stderr.strip() or completed.stdout.strip() or "no result"
            return None, f"missing: {detail}"
        try:
            payload = json.loads(completed.stdout)
        except json.JSONDecodeError as error:
            return None, f"corrupt: invalid JSON from hd result for {name}: {error}"
        try:
            validated = validate_result(payload, name=name, ask_id=ask_id)
        except LeafRunError as error:
            return None, f"corrupt: {error}"
        return validated, None

    def agent_subdict(self, record: dict[str, Any], kind: str) -> dict[str, Any]:
        return cast(dict[str, Any], record[kind])

    def agent_name(self, record: dict[str, Any], kind: str) -> str:
        if kind == "worker":
            return str(record["name"])
        return str(cast(dict[str, Any], record["reviewer"])["name"])

    def prior_ask_id_for(self, name: str) -> str | None:
        completed = self.run_hd(["result", name, "--json"])
        if completed.returncode != 0:
            return None
        try:
            payload = json.loads(completed.stdout)
        except json.JSONDecodeError:
            return None
        if isinstance(payload, dict):
            value = cast(dict[str, Any], payload).get("ask_id")
            if isinstance(value, str) and value:
                return value
        return None

    def adopt_result(self, record: dict[str, Any], kind: str, result: Mapping[str, Any]) -> None:
        agent = self.agent_subdict(record, kind)
        agent["ask_id"] = result.get("ask_id")
        agent["submitted"] = True
        agent["dispatching"] = False
        agent["stale_rounds"] = 0
        if kind == "worker" and not agent.get("role"):
            role = result.get("role")
            if isinstance(role, str) and role:
                agent["role"] = role
        if kind == "worker" and not agent.get("model"):
            model = result.get("model")
            if isinstance(model, str) and model:
                agent["model"] = model
        self.persist()

    def reconcile_dispatching(self, record: dict[str, Any], kind: str) -> bool:
        agent = self.agent_subdict(record, kind)
        name = self.agent_name(record, kind)
        prior = agent.get("prior_ask_id")
        result, error = self.fetch_result(name, None)
        if result is not None and (prior is None or result.get("ask_id") != prior):
            self.adopt_result(record, kind, result)
            return True
        wait_timeout = max(1000, min(int(cast(int, self.cfg["timeout_ms"])), 30000))
        completed = self.run_hd(["wait", name, "--timeout", str(wait_timeout)])
        combined = completed.stdout + "\n" + completed.stderr
        blocked = self.parse_blocked_ui(combined, [name])
        still = self.parse_still_working(combined, [name]) - blocked
        result2, error2 = self.fetch_result(name, None)
        if result2 is not None and (prior is None or result2.get("ask_id") != prior):
            self.adopt_result(record, kind, result2)
            return True
        if name in blocked:
            self.finish(
                record,
                "needs_lead",
                [
                    f"{kind} blocked_ui: hd wait reported blocked_ui for {name}; "
                    "stopped waiting without cancelling"
                ],
            )
            return False
        if name in still:
            agent["submitted"] = True
            agent["dispatching"] = False
            self.persist()
            return True
        detail = error2 or error or completed.stderr.strip() or completed.stdout.strip()
        self.finish(
            record,
            "needs_lead",
            [f"interrupted during submission: no active ask or new result for {name}: {detail}"],
        )
        return False

    def dispatch_ask(self, record: dict[str, Any], kind: str, brief_path: str) -> bool:
        agent = self.agent_subdict(record, kind)
        name = self.agent_name(record, kind)
        if agent.get("submitted"):
            return True
        if agent.get("dispatching"):
            return self.reconcile_dispatching(record, kind)
        prior = self.prior_ask_id_for(name)
        agent["prior_ask_id"] = prior
        agent["ask_id"] = None
        agent["role"] = None
        agent["model"] = None
        agent["dispatching"] = True
        agent["submitted"] = False
        self.persist()
        ask_args = [
            "ask",
            name,
            f"@{brief_path}",
            "--no-wait",
            "--timeout",
            str(self.cfg["timeout_ms"]),
            "--json",
        ]
        if kind == "reviewer":
            ask_args.append("--pinned-reviewer")
        completed = self.run_hd(ask_args)
        if completed.returncode != 0:
            agent["dispatching"] = False
            self.persist()
            detail = completed.stderr.strip() or completed.stdout.strip()
            state = "worker_failed" if kind == "worker" else "needs_lead"
            self.finish(record, state, [f"hd ask failed: {detail}"])
            return False
        submission = parse_ask_submission(completed.stdout)
        agent["ask_id"] = submission.get("ask_id")
        agent["role"] = submission.get("role")
        agent["model"] = submission.get("model")
        agent["submitted"] = True
        agent["dispatching"] = False
        if kind == "reviewer":
            agent["brief_path"] = brief_path
        self.persist()
        return True

    def parse_blocked_ui(self, stdout: str, names: Sequence[str]) -> set[str]:
        def is_header(text: str) -> bool:
            for line in text.splitlines():
                if line.strip():
                    return re.fullmatch(r"STATUS:\s*blocked_ui", line.strip()) is not None
            return False

        blocked: set[str] = set()
        sections = re.findall(r"=== (.+?) ===\n(.*?)(?=\n=== |\Z)", stdout, re.DOTALL)
        for section_name, body in sections:
            if is_header(body):
                blocked.add(section_name.strip())
        if not sections and is_header(stdout):
            blocked.update(names)
        return blocked

    def parse_still_working(self, stdout: str, names: Sequence[str]) -> set[str]:
        still: set[str] = set()
        sections = re.findall(r"=== (.+?) ===\n(.*?)(?=\n=== |\Z)", stdout, re.DOTALL)
        for section_name, body in sections:
            if "STATUS: still_working" in body:
                still.add(section_name.strip())
        tail = re.search(r"(?m)^--- still_working:\s*(.+)$", stdout)
        if tail:
            still.update(tail.group(1).split())
        if not sections and "STATUS: still_working" in stdout:
            still.update(names)
        return still

    def try_fetch_entry(
        self, record: dict[str, Any], kind: str, *, allow_without_id: bool
    ) -> tuple[str, dict[str, Any] | None, str | None]:
        agent = self.agent_subdict(record, kind)
        name = self.agent_name(record, kind)
        ask_id = agent.get("ask_id")
        if ask_id:
            result, error = self.fetch_result(name, str(ask_id))
            if result is not None:
                return "settled", result, None
            if error is not None and error.startswith("corrupt:"):
                return "corrupt", None, error
            return "missing", None, error
        if not allow_without_id:
            return "missing", None, "ask_id unknown; wait before result lookup"
        prior = agent.get("prior_ask_id")
        result, error = self.fetch_result(name, None)
        if result is not None:
            if prior is not None and result.get("ask_id") == prior:
                return "stale", None, f"stale prior result {prior} for {name}"
            self.adopt_result(record, kind, result)
            return "settled", result, None
        if error is not None and error.startswith("corrupt:"):
            return "corrupt", None, error
        return "missing", None, error

    def process_outcome(
        self,
        record: dict[str, Any],
        kind: str,
        outcome: tuple[str, dict[str, Any] | None, str | None],
    ) -> bool:
        status, result, error = outcome
        if status == "settled" and result is not None:
            if kind == "worker":
                self.process_worker(record, (result, None))
            else:
                self.process_reviewer(record, (result, None))
            return True
        if status == "corrupt":
            if kind == "worker":
                self.process_worker(record, (None, error))
            else:
                self.process_reviewer(record, (None, error))
            return True
        if status == "stale":
            agent = self.agent_subdict(record, kind)
            rounds = int(cast(int, agent.get("stale_rounds") or 0)) + 1
            agent["stale_rounds"] = rounds
            self.persist()
            if rounds >= 3:
                if kind == "worker":
                    self.process_worker(record, (None, error))
                else:
                    self.process_reviewer(record, (None, error))
                return True
            return False
        return False

    def make_packet(self, record: dict[str, Any]) -> dict[str, Any]:
        worker_result = record.get("worker_result")
        result_map = cast(dict[str, Any], worker_result) if isinstance(worker_result, dict) else {}
        gates = cast(dict[str, Any], result_map.get("gates") or {})
        scope_gate = cast(dict[str, Any], gates.get("scope") or {})
        changed_raw = scope_gate.get("changed")
        changed = [str(p) for p in changed_raw] if isinstance(changed_raw, list) else []
        pack_path = record.get("review_pack")
        diff_paths: list[str] = []
        if pack_path:
            diff_paths.append(str(pack_path))
        patch_path = record.get("patch_path")
        if patch_path:
            diff_paths.append(str(patch_path))
        reviewer = cast(dict[str, Any], record.get("reviewer") or {})
        reviewer_result = record.get("reviewer_result")
        reviewer_gates = (
            gate_summary(cast(dict[str, Any], reviewer_result))
            if isinstance(reviewer_result, dict)
            else {}
        )
        reviewer_packet: dict[str, Any] | None = None
        reviewer_result_map = (
            cast(dict[str, Any], reviewer_result) if isinstance(reviewer_result, dict) else {}
        )
        if record.get("tier") in ("medium", "high") and reviewer.get("submitted"):
            reviewer_packet = {
                "name": reviewer.get("name"),
                "ask_id": reviewer.get("ask_id"),
                "model": reviewer_result_map.get("model") or reviewer.get("model"),
                "payload_path": reviewer.get("payload_path"),
                "role": reviewer_result_map.get("role") or reviewer.get("role"),
            }
        return {
            "base": self.base,
            "changed": changed,
            "diagnostics": list(cast(list[Any], record.get("diagnostics") or [])),
            "diff_paths": diff_paths,
            "expected_risk": record.get("expected_risk"),
            "gates": gate_summary(result_map or None),
            "head": result_map.get("head") or None,
            "id": record.get("id"),
            "issue": record.get("issue"),
            "name": record.get("name"),
            "pack_truncated": bool(record.get("pack_truncated")),
            "review_pack": pack_path,
            "reviewer": reviewer_packet,
            "reviewer_gates": reviewer_gates,
            "reviewer_model": reviewer_packet.get("model") if reviewer_packet else None,
            "reviewer_payload_path": reviewer.get("payload_path")
            if reviewer_packet is not None
            else None,
            "spec": record.get("spec"),
            "state": record.get("state"),
            "test_paths": [p for p in changed if is_test_path(p)],
            "tier": record.get("tier"),
            "touched_paths": list(cast(list[Any], record.get("touched_paths") or [])),
            "tree_snapshot": result_map.get("tree_snapshot") or None,
            "worker_tree_snapshot": record.get("worker_tree_snapshot") or None,
            "worker": {
                "ask_id": cast(dict[str, Any], record.get("worker") or {}).get("ask_id"),
                "name": record.get("name"),
                "payload_path": result_map.get("payload_path"),
            },
            "worktree": cast(dict[str, Any], record.get("worker") or {}).get("wt_path"),
        }

    def finish(self, record: dict[str, Any], state: str, diagnostics: Sequence[str]) -> None:
        record["state"] = state
        existing = [str(d) for d in cast(list[Any], record.get("diagnostics") or [])]
        for item in diagnostics:
            if item not in existing:
                existing.append(item)
        record["diagnostics"] = existing
        record["packet"] = self.make_packet(record)
        self.persist()

    def submit_worker(self, record: dict[str, Any]) -> None:
        worker = cast(dict[str, Any], record["worker"])
        if worker.get("submitted"):
            record["state"] = "worker_running"
            return
        wt_name = str(record["wt_name"])
        if not worker.get("wt_path"):
            with self.wt_create_lock():
                completed = self.run_hd(["wt", "create", wt_name, "--base", self.base])
            if completed.returncode != 0:
                detail = completed.stderr.strip() or completed.stdout.strip()
                self.finish(record, "worker_failed", [f"hd wt create failed: {detail}"])
                return
            wt_path = (
                completed.stdout.strip().splitlines()[0].strip() if completed.stdout.strip() else ""
            )
            worker["wt_path"] = wt_path or None
            self.persist()
        if not worker.get("spawned"):
            spawn_args = ["spawn", str(record["name"]), "worker", "--wt", wt_name]
            epic = record.get("epic") or self.cfg.get("epic")
            if epic:
                spawn_args += ["--epic", str(epic)]
            if record.get("issue"):
                spawn_args += ["--issue", str(record["issue"])]
            completed = self.run_hd(spawn_args)
            if completed.returncode != 0:
                detail = completed.stderr.strip() or completed.stdout.strip()
                self.finish(record, "worker_failed", [f"hd spawn failed: {detail}"])
                return
            worker["spawned"] = True
            self.persist()
        brief_path = str(record["brief_path"])
        if self.dispatch_ask(record, "worker", brief_path):
            record["state"] = "worker_running"
            self.persist()

    def worktree_head_problem(self, record: dict[str, Any]) -> str | None:
        worker = cast(dict[str, Any], record.get("worker") or {})
        wt_raw = str(worker.get("wt_path") or "")
        if not wt_raw:
            return "worktree HEAD unknown: worker worktree path missing"
        completed = self.run_cmd(["git", "-C", wt_raw, "rev-parse", "HEAD"])
        head = completed.stdout.strip()
        if completed.returncode != 0 or not head:
            detail = completed.stderr.strip() or "empty rev-parse output"
            return f"worktree HEAD unresolved in {wt_raw}: {detail}"
        if head != self.base:
            return f"worktree HEAD {head} != pinned base {self.base}"
        return None

    def process_worker(
        self, record: dict[str, Any], outcome: tuple[dict[str, Any] | None, str | None]
    ) -> None:
        result, error = outcome
        if result is None:
            self.finish(record, "worker_failed", [f"worker result unavailable: {error}"])
            return
        record["worker_result"] = result
        worker = cast(dict[str, Any], record["worker"])
        worker["ask_id"] = result.get("ask_id") or worker.get("ask_id")
        problem = worker_gate_problem(result, require_red=bool(record.get("require_red")))
        if problem is not None:
            self.finish(record, "worker_failed", [problem])
            return
        submitted_role = worker.get("role")
        result_role = result.get("role")
        if (
            isinstance(submitted_role, str)
            and submitted_role
            and isinstance(result_role, str)
            and result_role
            and submitted_role != result_role
        ):
            self.finish(
                record,
                "worker_failed",
                [
                    "worker identity mismatch: "
                    f"submitted role={submitted_role!r} result role={result_role!r}"
                ],
            )
            return
        head_problem = self.worktree_head_problem(record)
        if head_problem is not None:
            self.finish(record, "worker_failed", [head_problem])
            return
        snapshot = result.get("tree_snapshot")
        record["worker_tree_snapshot"] = snapshot if isinstance(snapshot, str) else ""
        record["state"] = "worker_done"
        self.persist()

    def verify_worker_snapshot(self, record: dict[str, Any]) -> bool:
        worker_snapshot = str(record.get("worker_tree_snapshot") or "")
        if not worker_snapshot:
            self.finish(
                record,
                "needs_lead",
                ["tree drifted from worker snapshot: worker result has empty tree_snapshot"],
            )
            return False
        worker = cast(dict[str, Any], record["worker"])
        wt_path = Path(str(worker.get("wt_path") or ""))
        try:
            current = tree_snapshot(wt_path)
        except LeafRunError as error:
            self.finish(
                record,
                "needs_lead",
                [f"tree drifted from worker snapshot: cannot snapshot worktree: {error}"],
            )
            return False
        if current != worker_snapshot:
            self.finish(
                record,
                "needs_lead",
                [f"tree drifted from worker snapshot: worker={worker_snapshot} current={current}"],
            )
            return False
        return True

    def run_review_pack(self, record: dict[str, Any]) -> bool:
        worker = cast(dict[str, Any], record["worker"])
        wt_path = Path(str(worker.get("wt_path") or ""))
        pack_path = self.artifacts_dir / f"{record['id']}-review-pack.md"
        args = [
            sys.executable,
            str(self.cfg["review_pack"]),
            "--worktree",
            "--base",
            self.base,
            "--out",
            str(pack_path),
        ]
        spec = record.get("spec")
        record["spec_path"] = None
        if spec:
            spec_path = Path(str(spec))
            if not spec_path.is_absolute():
                spec_path = self.repo / spec_path
            if spec_path.is_file():
                resolved_spec = str(spec_path.resolve())
                record["spec_path"] = resolved_spec
                args += ["--spec", resolved_spec]
        completed = self.run_cmd(args, cwd=wt_path if str(wt_path) else self.repo)
        if completed.returncode != 0:
            detail = completed.stderr.strip() or completed.stdout.strip()
            self.finish(record, "needs_lead", [f"review_pack.py failed: {detail}"])
            return False
        if not pack_path.is_file():
            if completed.stdout.strip():
                pack_path.parent.mkdir(parents=True, exist_ok=True)
                pack_path.write_text(completed.stdout, encoding="utf-8")
            else:
                self.finish(
                    record, "needs_lead", [f"review_pack.py produced no pack at {pack_path}"]
                )
                return False
        pack_text = pack_path.read_text(encoding="utf-8", errors="replace")
        tier = parse_tier(pack_text)
        patch_path = patch_path_for(pack_path)
        record["review_pack"] = str(pack_path)
        record["patch_path"] = str(patch_path) if patch_path.is_file() else None
        record["pack_truncated"] = bool(patch_path.is_file() or section4_spilled(pack_text))
        record["tier"] = tier
        self.persist()
        if tier is None:
            self.finish(record, "needs_lead", ["review pack has no Section 1 Tier line"])
            return False
        if tier not in TIERS:
            self.finish(record, "needs_lead", [f"review pack tier {tier!r} is not trusted"])
            return False
        return True

    def build_review_brief(self, record: dict[str, Any]) -> Path:
        worker = cast(dict[str, Any], record["worker"])
        result = cast(dict[str, Any], record.get("worker_result") or {})
        spec_text = str(record.get("spec") or "")
        issue_text = f"#{record['issue']}" if record.get("issue") else "none"
        spec_path_display = str(record.get("spec_path") or "")
        spec_display = spec_path_display or spec_text or issue_text
        changed_raw = cast(dict[str, Any], result.get("gates") or {}).get("scope", {})
        changed_list: list[str] = []
        if isinstance(changed_raw, dict):
            raw_changed = cast(dict[str, Any], changed_raw).get("changed")
            if isinstance(raw_changed, list):
                changed_list = [str(p) for p in raw_changed]
        pack_path = str(record.get("review_pack") or "none")
        template_path = self.cfg.get("review_brief_template")
        text: str | None = None
        if template_path and Path(str(template_path)).is_file():
            text = Path(str(template_path)).read_text(encoding="utf-8")
            replacements = {
                "<BRANCH>": str(record["wt_name"]),
                "<BASE>": self.base,
                '<path to review-pack.md from review_pack.py, or "none">': pack_path,
                '<low/medium/high with the files that set it, or "none">': str(record.get("tier")),
                '<paths or issue numbers, or "none">': spec_display,
                '<path to verified `sk` test/build output, or "none">': "none",
                '<the project\'s list, e.g. docs/agents/recurring-findings.md, or "none">': (
                    "docs/agents/recurring-findings.md"
                ),
                "<dirs or risky paths that carry the change>": ", ".join(
                    [str(p) for p in cast(list[Any], record.get("scope") or [])]
                )
                or "none",
                "<Generated files, fixtures, disposable sketches: name them here as "
                '"skim, do not review line by line">': "none",
            }
            for placeholder, value in replacements.items():
                text = text.replace(placeholder, value)
        if text is None:
            text = "\n".join(
                [
                    f"Goal: an independent code review of leaf {record['id']} against {self.base}.",
                    "",
                    "Context (read first):",
                    f"- Review pack: {pack_path} (read first; use tools only for targeted checks).",
                    f"- Risk tier: {record.get('tier')}",
                    f"- Spec / plan / issue: {spec_display}",
                    f"- Worktree: {worker.get('wt_path')}",
                    f"- Head: {result.get('head')}",
                    f"- Worker tree snapshot: {record.get('worker_tree_snapshot')}",
                    f"- Changed files: {', '.join(changed_list) or 'none'}",
                    "",
                    "Done when: OUTPUT_FILE ranks verified findings high to low "
                    "(or `No findings.`).",
                ]
            )
        footer = "\n".join(
            [
                "",
                "Leaf packet context:",
                f"- leaf: {record['id']}",
                f"- spec: {spec_display}",
                f"- worktree: {worker.get('wt_path')}",
                f"- head: {result.get('head')}",
                f"- worker_tree_snapshot: {record.get('worker_tree_snapshot')}",
                f"- changed: {', '.join(changed_list) or 'none'}",
                "",
            ]
        )
        brief_path = self.artifacts_dir / "reviewer" / f"{record['id']}-review-brief.md"
        brief_path.parent.mkdir(parents=True, exist_ok=True)
        brief_path.write_text(text.rstrip("\n") + "\n" + footer, encoding="utf-8")
        return brief_path

    def submit_reviewer(self, record: dict[str, Any]) -> None:
        reviewer = cast(dict[str, Any], record["reviewer"])
        if reviewer.get("submitted"):
            record["state"] = "reviewer_running"
            return
        if reviewer.get("dispatching"):
            if self.reconcile_dispatching(record, "reviewer"):
                record["state"] = "reviewer_running"
                self.persist()
            return
        if not self.verify_worker_snapshot(record):
            return
        record["tree_before_review"] = record.get("worker_tree_snapshot")
        self.persist()
        if not reviewer.get("spawned"):
            spawn_args = [
                "spawn",
                str(reviewer["name"]),
                "review-a",
                "--wt",
                str(record["wt_name"]),
            ]
            epic = record.get("epic") or self.cfg.get("epic")
            if epic:
                spawn_args += ["--epic", str(epic)]
            if record.get("issue"):
                spawn_args += ["--issue", str(record["issue"])]
            completed = self.run_hd(spawn_args)
            if completed.returncode != 0:
                detail = completed.stderr.strip() or completed.stdout.strip()
                self.finish(record, "needs_lead", [f"hd spawn reviewer failed: {detail}"])
                return
            reviewer["spawned"] = True
            self.persist()
        brief_path = self.build_review_brief(record)
        if self.dispatch_ask(record, "reviewer", str(brief_path)):
            record["state"] = "reviewer_running"
            self.persist()

    def pack_evidence_problem(self, record: dict[str, Any]) -> str | None:
        pack_raw = str(record.get("review_pack") or "")
        if not pack_raw:
            return "review pack evidence missing: no review_pack recorded"
        pack_path = Path(pack_raw)
        if not pack_path.is_absolute():
            pack_path = self.repo / pack_path
        try:
            pack_bytes = pack_path.read_bytes()
        except OSError as error:
            return f"review pack evidence missing or unreadable at {pack_path}: {error}"
        if not pack_bytes.strip():
            return f"review pack evidence empty at {pack_path}"
        pack_text = pack_bytes.decode("utf-8", errors="replace")
        if record.get("pack_truncated") or section4_spilled(pack_text):
            patch_path = patch_path_for(pack_path)
            try:
                patch_bytes = patch_path.read_bytes()
            except OSError as error:
                return f"review pack spill patch missing or unreadable at {patch_path}: {error}"
            if not patch_bytes.strip():
                return f"review pack spill patch empty at {patch_path}"
        return None

    def process_reviewer(
        self, record: dict[str, Any], outcome: tuple[dict[str, Any] | None, str | None]
    ) -> None:
        result, error = outcome
        reviewer = cast(dict[str, Any], record["reviewer"])
        worker = cast(dict[str, Any], record["worker"])
        if result is None:
            self.finish(record, "needs_lead", [f"reviewer result unavailable: {error}"])
            return
        reviewer["ask_id"] = result.get("ask_id") or reviewer.get("ask_id")
        reviewer["submitted"] = True
        reviewer["dispatching"] = False
        reviewer["payload_path"] = result.get("payload_path")
        record["reviewer_result"] = result
        wt_path = Path(str(worker.get("wt_path") or ""))
        try:
            tree_after = tree_snapshot(wt_path)
        except LeafRunError as snapshot_error:
            self.finish(
                record,
                "needs_lead",
                [
                    "tree drifted from worker snapshot: "
                    f"cannot snapshot tree after review: {snapshot_error}"
                ],
            )
            return
        before_review = str(record.get("tree_before_review") or "")
        worker_snapshot = str(record.get("worker_tree_snapshot") or "")
        if before_review and tree_after != before_review:
            self.finish(
                record,
                "review_invalidated",
                [f"tree mutated during review: before={before_review} after={tree_after}"],
            )
            return
        if not worker_snapshot or tree_after != worker_snapshot:
            self.finish(
                record,
                "needs_lead",
                [
                    "tree drifted from worker snapshot: "
                    f"worker={worker_snapshot} current={tree_after}"
                ],
            )
            return
        pack_problem = self.pack_evidence_problem(record)
        if pack_problem is not None:
            self.finish(record, "needs_lead", [pack_problem])
            return
        head_problem = self.worktree_head_problem(record)
        if head_problem is not None:
            self.finish(record, "needs_lead", [head_problem])
            return
        submitted_role = reviewer.get("role")
        submitted_model = reviewer.get("model")
        result_role = result.get("role")
        result_model = result.get("model")
        if (
            submitted_role != "reviewer"
            or result_role != "reviewer"
            or not submitted_model
            or submitted_model != result_model
        ):
            self.finish(
                record,
                "needs_lead",
                [
                    "reviewer identity mismatch or missing: "
                    f"submitted role={submitted_role!r} model={submitted_model!r} "
                    f"result role={result_role!r} model={result_model!r}; "
                    "expected pinned reviewer identity"
                ],
            )
            return
        if (
            result.get("base_tree") != worker_snapshot
            or result.get("tree_snapshot") != worker_snapshot
        ):
            self.finish(
                record,
                "needs_lead",
                [
                    "reviewer tree mismatch: "
                    f"base_tree={result.get('base_tree')!r} "
                    f"tree_snapshot={result.get('tree_snapshot')!r} "
                    f"worker={worker_snapshot!r}"
                ],
            )
            return
        gates_pre = cast(dict[str, Any], result.get("gates") or {})
        scope_gate = cast(dict[str, Any], gates_pre.get("scope") or {})
        if (
            scope_gate.get("ran") is not True
            or scope_gate.get("skipped") is not False
            or scope_gate.get("ok") is not True
            or scope_gate.get("changed") != []
            or scope_gate.get("outside") != []
            or scope_gate.get("base_diverged") is not False
        ):
            self.finish(
                record,
                "needs_lead",
                [
                    "reviewer scope not trusted: "
                    f"ran={scope_gate.get('ran')!r} skipped={scope_gate.get('skipped')!r} "
                    f"ok={scope_gate.get('ok')!r} changed={scope_gate.get('changed')!r} "
                    f"outside={scope_gate.get('outside')!r} "
                    f"base_diverged={scope_gate.get('base_diverged')!r}"
                ],
            )
            return
        if result.get("final_outcome") not in ("ok", "done"):
            self.finish(
                record,
                "needs_lead",
                [
                    "reviewer final_outcome="
                    f"{result.get('final_outcome')!r}, expected 'ok' or 'done'"
                ],
            )
            return
        token = status_token(str(result.get("status") or ""))
        if token in BAD_STATUS_TOKENS:
            self.finish(record, "needs_lead", [f"reviewer status={result.get('status')!r}"])
            return
        payload_raw = str(result.get("payload_path") or "")
        if not payload_raw:
            self.finish(record, "needs_lead", ["reviewer payload_path is empty"])
            return
        payload_path = Path(payload_raw)
        if not payload_path.is_absolute():
            payload_path = self.repo / payload_path
        try:
            payload_bytes = payload_path.read_bytes()
        except OSError as payload_error:
            self.finish(
                record,
                "needs_lead",
                [f"reviewer payload missing or unreadable at {payload_path}: {payload_error}"],
            )
            return
        if not payload_bytes:
            self.finish(record, "needs_lead", [f"reviewer payload is empty at {payload_path}"])
            return
        gates = cast(dict[str, Any], result.get("gates") or {})
        claims = cast(dict[str, Any], gates.get("claims") or {})
        if (
            claims.get("ran") is not True
            or claims.get("skipped") is not False
            or claims.get("ok") is not True
            or claims.get("autofix_skipped") is not False
            or (_is_int(claims.get("bad")) and claims.get("bad") != 0)
            or (_is_int(claims.get("found")) and claims.get("found") != 0)
        ):
            self.finish(
                record,
                "needs_lead",
                [
                    "reviewer claims not trusted: "
                    f"ran={claims.get('ran')!r} skipped={claims.get('skipped')!r} "
                    f"ok={claims.get('ok')!r} autofix_skipped={claims.get('autofix_skipped')!r} "
                    f"bad={claims.get('bad')!r} found={claims.get('found')!r}"
                ],
            )
            return
        red_gate = cast(dict[str, Any], gates.get("red") or {})
        if red_gate.get("ran") is True and (
            red_gate.get("skipped") is not False
            or red_gate.get("ok") is not True
            or red_gate.get("exit_code") is None
            or red_gate.get("exit_code") == 0
        ):
            self.finish(
                record,
                "needs_lead",
                [
                    "reviewer red gate contradictory: "
                    f"ran={red_gate.get('ran')!r} skipped={red_gate.get('skipped')!r} "
                    f"ok={red_gate.get('ok')!r} exit_code={red_gate.get('exit_code')!r}"
                ],
            )
            return
        self.finish(record, "ready_for_lead", [])

    def advance_review(self, record: dict[str, Any]) -> None:
        if record.get("state") in TERMINAL_STATES:
            return
        if record.get("tier") is None:
            if not self.verify_worker_snapshot(record):
                return
            if not self.run_review_pack(record):
                return
        tier = record.get("tier")
        expected_risk = record.get("expected_risk")
        if (
            isinstance(tier, str)
            and tier in TIER_ORDER
            and isinstance(expected_risk, str)
            and expected_risk in TIER_ORDER
            and TIER_ORDER[tier] > TIER_ORDER[expected_risk]
        ):
            self.finish(
                record,
                "needs_lead",
                [
                    f"expected risk {expected_risk} exceeded by actual tier {tier}; "
                    "halted before review"
                ],
            )
            return
        head_problem = self.worktree_head_problem(record)
        if head_problem is not None:
            self.finish(record, "worker_failed", [head_problem])
            return
        pack_problem = self.pack_evidence_problem(record)
        if pack_problem is not None:
            self.finish(record, "needs_lead", [pack_problem])
            return
        if tier == "low":
            if not self.verify_worker_snapshot(record):
                return
            self.finish(record, "ready_for_lead", [])
            return
        if tier not in ("medium", "high"):
            self.finish(record, "needs_lead", [f"untrusted tier {tier!r} before review"])
            return
        self.submit_reviewer(record)

    def collect_entries(self, batch: list[dict[str, Any]]) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        for record in batch:
            if str(record.get("state")) in TERMINAL_STATES:
                continue
            if record.get("state") == "worker_running":
                worker = cast(dict[str, Any], record["worker"])
                if worker.get("submitted"):
                    entries.append({"record": record, "kind": "worker"})
            elif record.get("state") == "reviewer_running":
                reviewer = cast(dict[str, Any], record["reviewer"])
                if reviewer.get("submitted"):
                    entries.append({"record": record, "kind": "reviewer"})
        return entries

    def run_batch(self, batch: list[dict[str, Any]]) -> None:
        stalls = 0
        while True:
            for record in batch:
                if str(record.get("state")) in TERMINAL_STATES:
                    continue
                state = str(record.get("state"))
                if state == "pending":
                    record["state"] = "worker_pending"
                    self.persist()
                    state = "worker_pending"
                if state in ("worker_pending", "worker_running"):
                    self.submit_worker(record)
                elif state == "worker_done":
                    self.advance_review(record)
                elif state == "reviewer_running":
                    reviewer = cast(dict[str, Any], record["reviewer"])
                    if not reviewer.get("submitted"):
                        self.submit_reviewer(record)
            entries = self.collect_entries(batch)
            if not entries:
                break
            progressed = False
            for entry in entries:
                record = cast(dict[str, Any], entry["record"])
                kind = str(entry["kind"])
                if str(record.get("state")) in TERMINAL_STATES:
                    continue
                outcome = self.try_fetch_entry(record, kind, allow_without_id=False)
                if outcome[0] in ("settled", "corrupt"):
                    self.process_outcome(record, kind, outcome)
                    progressed = True
            if progressed:
                stalls = 0
                if all(str(r.get("state")) in TERMINAL_STATES for r in batch):
                    break
                continue
            entries = self.collect_entries(batch)
            if not entries:
                break
            names = [
                self.agent_name(cast(dict[str, Any], e["record"]), str(e["kind"])) for e in entries
            ]
            completed = self.run_hd(
                ["wait", "--any", *names, "--timeout", str(self.cfg["timeout_ms"])]
            )
            combined = completed.stdout + "\n" + completed.stderr
            blocked = self.parse_blocked_ui(combined, names)
            still = self.parse_still_working(combined, names) - blocked
            wake_progress = False
            for entry in list(entries):
                record = cast(dict[str, Any], entry["record"])
                kind = str(entry["kind"])
                if str(record.get("state")) in TERMINAL_STATES:
                    continue
                name = self.agent_name(record, kind)
                outcome = self.try_fetch_entry(record, kind, allow_without_id=True)
                if outcome[0] in ("settled", "corrupt"):
                    self.process_outcome(record, kind, outcome)
                    wake_progress = True
                    continue
                if name in blocked:
                    self.finish(
                        record,
                        "needs_lead",
                        [
                            f"{kind} blocked_ui: hd wait reported blocked_ui for {name}; "
                            "stopped waiting without cancelling"
                        ],
                    )
                    wake_progress = True
                    continue
                if outcome[0] == "stale" and name in still:
                    continue
                if outcome[0] == "stale":
                    self.process_outcome(record, kind, outcome)
                    wake_progress = True
                    continue
                if name not in still and completed.stdout.strip():
                    if kind == "worker":
                        self.process_worker(
                            record,
                            (
                                None,
                                f"missing or corrupt result after wait for {name}: {outcome[2]}",
                            ),
                        )
                    else:
                        self.process_reviewer(
                            record,
                            (
                                None,
                                f"missing or corrupt result after wait for {name}: {outcome[2]}",
                            ),
                        )
                    wake_progress = True
            if wake_progress:
                stalls = 0
                continue
            if not completed.stdout.strip() and completed.returncode != 0:
                stalls += 1
                if stalls >= 3:
                    for entry in self.collect_entries(batch):
                        record = cast(dict[str, Any], entry["record"])
                        kind = str(entry["kind"])
                        detail = f"hd wait failed repeatedly: {completed.stderr.strip()}"
                        if kind == "worker":
                            self.process_worker(record, (None, detail))
                        else:
                            self.process_reviewer(record, (None, detail))
                    break
                continue
            if all(
                self.agent_name(cast(dict[str, Any], e["record"]), str(e["kind"])) in still
                for e in self.collect_entries(batch)
            ):
                continue
            if not completed.stdout.strip():
                continue

    def run(self) -> dict[str, Any]:
        for record in self.leaves:
            if record.get("state") == "pending" and not record.get("base_checked"):
                record["base_checked"] = True
                touched, error = self.base_check(record)
                record["touched_paths"] = touched
                if error is not None:
                    self.finish(record, "stale_base", [error])
                elif touched:
                    self.finish(
                        record,
                        "stale_base",
                        [f"BASE_SHA {record.get('base_sha')} is stale against {self.base}"],
                    )
                else:
                    self.persist()
        for record in self.leaves:
            if record.get("state") == "ready_for_lead":
                problem = self.pack_evidence_problem(record)
                if problem is not None:
                    self.finish(record, "needs_lead", [problem])
        active = [
            record for record in self.leaves if str(record.get("state")) not in TERMINAL_STATES
        ]
        concurrency = self.cfg.get("concurrency")
        batches: list[list[dict[str, Any]]] = []
        if concurrency:
            size = int(cast(int, concurrency))
            batches = [active[i : i + size] for i in range(0, len(active), size)]
        else:
            batches = [active] if active else []
        for batch in batches:
            self.run_batch(batch)
        for record in self.leaves:
            if record.get("packet") is None:
                self.finish(
                    record,
                    "needs_lead",
                    [f"dispatcher stopped with leaf in state {record.get('state')!r}"],
                )
        packets = [cast(dict[str, Any], record.get("packet")) for record in self.leaves]
        return {"base": self.base, "leaves": packets, "wave_id": self.cfg["wave_id"]}


def normalize_leaf(
    raw: Mapping[str, Any],
    *,
    manifest_dir: Path,
    repo: Path,
    artifacts_dir: Path,
    default_epic: str | None,
) -> dict[str, Any]:
    leaf_id = str(raw.get("id") or raw.get("name") or raw.get("issue") or "")
    validate_leaf_id(leaf_id)
    worker_name = derived_worker_name(raw, leaf_id)
    brief_value = raw.get("brief") or raw.get("brief_path") or raw.get("path")
    brief_text = raw.get("brief_text")
    if brief_text:
        brief_path = artifacts_dir / "worker" / f"{leaf_id}-brief.md"
        brief_path.parent.mkdir(parents=True, exist_ok=True)
        brief_path.write_text(str(brief_text), encoding="utf-8")
    elif brief_value:
        candidate = Path(str(brief_value))
        if not candidate.is_absolute():
            from_manifest = manifest_dir / candidate
            candidate = from_manifest if from_manifest.exists() else repo / candidate
        brief_path = candidate
    else:
        raise LeafRunError(f"leaf {leaf_id} has no brief or brief_text")
    scope = pick_path_list(raw, "scope", leaf_id)
    context = pick_path_list(raw, "context", leaf_id)
    manifest_expected = (
        normalize_expected_risk(raw.get("expected_risk"), leaf_id)
        if "expected_risk" in raw
        else None
    )
    if brief_text:
        brief_file_text = str(brief_text)
    else:
        try:
            brief_file_text = brief_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            brief_file_text = ""
    brief_expected = parse_expected_risk_from_brief(brief_file_text)
    diagnostics: list[str] = []
    expected_risk: str | None
    if manifest_expected and brief_expected and manifest_expected != brief_expected:
        expected_risk = (
            manifest_expected
            if TIER_ORDER[manifest_expected] < TIER_ORDER[brief_expected]
            else brief_expected
        )
        diagnostics.append(
            f"expected risk conflict: manifest={manifest_expected} brief={brief_expected}; "
            f"using lower ceiling {expected_risk}"
        )
    else:
        expected_risk = manifest_expected or brief_expected
    issue = raw.get("issue")
    return {
        "base_checked": False,
        "base_sha": str(raw.get("base_sha") or raw.get("BASE_SHA") or raw.get("baseSha") or ""),
        "brief_path": str(brief_path),
        "context": context,
        "diagnostics": diagnostics,
        "expected_risk": expected_risk,
        "epic": str(raw.get("epic")) if raw.get("epic") else default_epic,
        "id": leaf_id,
        "issue": int(issue) if isinstance(issue, int) else (str(issue) if issue else None),
        "name": worker_name,
        "packet": None,
        "require_red": bool(raw.get("require_red") or raw.get("red_required")),
        "review_pack": None,
        "reviewer": {
            "ask_id": None,
            "dispatching": False,
            "model": None,
            "name": f"{worker_name}-rev",
            "payload_path": None,
            "prior_ask_id": None,
            "role": None,
            "spawned": False,
            "stale_rounds": 0,
            "submitted": False,
        },
        "scope": scope,
        "spec": str(raw["spec"]) if raw.get("spec") else None,
        "spec_path": None,
        "state": "pending",
        "tier": None,
        "touched_paths": [],
        "tree_before_review": None,
        "worker": {
            "ask_id": None,
            "dispatching": False,
            "model": None,
            "prior_ask_id": None,
            "role": None,
            "spawned": False,
            "stale_rounds": 0,
            "submitted": False,
            "wt_path": None,
        },
        "worker_result": None,
        "worker_tree_snapshot": "",
        "wt_name": worker_name,
    }


def parse_concurrency(value: str) -> int:
    try:
        number = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("concurrency must be a positive integer") from error
    if number < 1:
        raise argparse.ArgumentTypeError("concurrency must be a positive integer")
    return number


def parse_timeout_ms(value: str) -> int:
    try:
        number = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("timeout-ms must be a positive integer") from error
    if number < 1:
        raise argparse.ArgumentTypeError("timeout-ms must be a positive integer")
    return number


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="leaf_run.py")
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--base")
    parser.add_argument("--wave-id")
    parser.add_argument("--resume")
    parser.add_argument("--repo", type=Path, default=None)
    parser.add_argument("--hd", default=None)
    parser.add_argument("--review-pack", dest="review_pack")
    parser.add_argument("--review-brief-template", dest="review_brief_template")
    parser.add_argument("--epic")
    parser.add_argument("--concurrency", type=parse_concurrency)
    parser.add_argument(
        "--timeout-ms", dest="timeout_ms", type=parse_timeout_ms, default=DEFAULT_TIMEOUT_MS
    )
    parser.add_argument("--state-dir", dest="state_dir", type=Path)
    parser.add_argument("--out", type=Path)
    return parser


def resolve_hd_path(hd: str) -> str:
    if "/" in hd:
        return str(Path(hd).resolve())
    found = shutil.which(hd)
    return str(Path(found).resolve()) if found else hd


def validate_tool_paths(*, hd: str, review_pack: str, review_template: str) -> None:
    if "/" in hd:
        hd_ok = Path(hd).is_file() and os.access(hd, os.X_OK)
    else:
        hd_ok = shutil.which(hd) is not None
    if not hd_ok:
        raise LeafRunError(f"hd executable not found: {hd}")
    if not Path(review_pack).is_file():
        raise LeafRunError(f"review-pack script not found: {review_pack}")
    if not Path(review_template).is_file():
        raise LeafRunError(f"review-brief template not found: {review_template}")


def main(argv: Sequence[str] | None = None) -> int:
    args_list = list(sys.argv[1:] if argv is None else argv)
    if args_list and args_list[0] == "run":
        args_list = args_list[1:]
    parser = build_parser()
    args = parser.parse_args(args_list)
    state_dir = (args.state_dir or default_state_dir()).resolve()
    if not args.resume:
        if not args.hd:
            parser.error("--hd is required for new waves and must be an explicit path")
        if not args.manifest:
            parser.error("--manifest is required unless --resume is given")
        if not args.base:
            parser.error("--base is required unless --resume is given")
        if not args.review_pack:
            parser.error("--review-pack is required and must be an explicit path")
        if not args.review_brief_template:
            parser.error("--review-brief-template is required and must be an explicit path")
    try:
        if args.resume:
            wave_id = str(args.resume)
            if not WAVE_ID_RE.fullmatch(wave_id) or ".." in wave_id:
                parser.error("--resume expects a wave id")
            state_path = state_dir / f"{wave_id}.json"
            if not state_path.is_file():
                raise LeafRunError(f"no wave state for {wave_id} at {state_path}")
            state = load_json_object(state_path, "wave state")
            if state.get("schema_version") != STATE_SCHEMA_VERSION:
                raise LeafRunError(f"unsupported wave state schema_version in {state_path}")
            stored_base = str(state.get("base") or "")
            if not stored_base:
                raise LeafRunError("wave state has no pinned base SHA")
            repo = (args.repo or Path(str(state.get("repo") or "."))).resolve()
            base = stored_base
            if args.base:
                resolved_arg = subprocess.run(
                    [
                        "git",
                        "-C",
                        str(repo),
                        "rev-parse",
                        "--verify",
                        f"{args.base}^{{commit}}",
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                pinned_arg = resolved_arg.stdout.strip()
                if resolved_arg.returncode != 0 or not pinned_arg:
                    detail = resolved_arg.stderr.strip() or f"unresolvable base {args.base}"
                    raise LeafRunError(detail)
                if pinned_arg != stored_base:
                    raise LeafRunError(
                        f"--base {args.base} resolves to {pinned_arg}, "
                        f"not the wave base {stored_base}"
                    )
            review_pack_raw = str(args.review_pack or state.get("review_pack") or "")
            review_template_raw = str(
                args.review_brief_template or state.get("review_brief_template") or ""
            )
            review_pack_resume = str(Path(review_pack_raw).resolve()) if review_pack_raw else ""
            review_template_resume = (
                str(Path(review_template_raw).resolve()) if review_template_raw else ""
            )
            if not review_pack_resume:
                raise LeafRunError(
                    "wave state has no review-pack path; pass --review-pack explicitly"
                )
            if not review_template_resume:
                raise LeafRunError(
                    "wave state has no review-brief-template path; "
                    "pass --review-brief-template explicitly"
                )
            validate_tool_paths(
                hd=str(args.hd) if args.hd else str(state.get("hd") or ""),
                review_pack=review_pack_resume,
                review_template=review_template_resume,
            )
            cfg: dict[str, Any] = {
                "base": base,
                "concurrency": args.concurrency
                if args.concurrency is not None
                else state.get("concurrency"),
                "epic": args.epic or state.get("epic"),
                "hd": resolve_hd_path(str(args.hd) if args.hd else str(state.get("hd") or "")),
                "out": args.out,
                "repo": repo,
                "review_brief_template": review_template_resume,
                "review_pack": review_pack_resume,
                "state_dir": state_dir,
                "timeout_ms": args.timeout_ms
                if args.timeout_ms != DEFAULT_TIMEOUT_MS
                else int(cast(int, state.get("timeout_ms") or DEFAULT_TIMEOUT_MS)),
                "wave_id": wave_id,
            }
            state["base"] = base
            state["repo"] = str(repo)
            state["hd"] = cfg["hd"]
            state["review_pack"] = cfg["review_pack"]
            state["review_brief_template"] = cfg["review_brief_template"]
            state["epic"] = cfg["epic"]
            state["concurrency"] = cfg["concurrency"]
            state["timeout_ms"] = cfg["timeout_ms"]
        else:
            wave_id = str(args.wave_id or f"wave-{uuid.uuid4().hex[:12]}")
            if not WAVE_ID_RE.fullmatch(wave_id) or ".." in wave_id:
                parser.error("--wave-id may only contain [A-Za-z0-9._-]")
            wave_state_path = state_dir / f"{wave_id}.json"
            if wave_state_path.exists():
                raise LeafRunError(
                    f"wave {wave_id} already exists at {wave_state_path}; "
                    f"pass --resume {wave_id} to resume it"
                )
            review_pack_path = Path(str(args.review_pack)).resolve()
            review_template_path = Path(str(args.review_brief_template)).resolve()
            validate_tool_paths(
                hd=str(args.hd),
                review_pack=str(review_pack_path),
                review_template=str(review_template_path),
            )
            repo = (args.repo or Path(".")).resolve()
            manifest_path = args.manifest
            if not manifest_path.is_file():
                raise LeafRunError(f"manifest not found: {manifest_path}")
            manifest = load_json_object(manifest_path, "manifest")
            leaves_raw = manifest.get("leaves")
            if leaves_raw is None and isinstance(manifest.get("items"), list):
                leaves_raw = manifest["items"]
            if not isinstance(leaves_raw, list) or not leaves_raw:
                raise LeafRunError("manifest must contain a non-empty leaves list")
            validate_manifest_leaves(leaves_raw)
            base_check = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "--verify", f"{args.base}^{{commit}}"],
                capture_output=True,
                text=True,
                check=False,
            )
            if base_check.returncode != 0 or not base_check.stdout.strip():
                detail = base_check.stderr.strip() or f"unresolvable base {args.base}"
                raise LeafRunError(detail)
            pinned_base = base_check.stdout.strip()
            artifacts_dir = state_dir / f"{wave_id}.artifacts"
            records = [
                normalize_leaf(
                    cast(dict[str, Any], item),
                    manifest_dir=manifest_path.resolve().parent,
                    repo=repo,
                    artifacts_dir=artifacts_dir,
                    default_epic=str(args.epic) if args.epic else None,
                )
                for item in leaves_raw
                if isinstance(item, dict)
            ]
            if len(records) != len(leaves_raw):
                raise LeafRunError("every manifest leaf must be a JSON object")
            cfg = {
                "base": pinned_base,
                "concurrency": args.concurrency,
                "epic": str(args.epic) if args.epic else None,
                "hd": resolve_hd_path(str(args.hd)),
                "out": args.out,
                "repo": repo,
                "review_brief_template": str(review_template_path),
                "review_pack": str(review_pack_path),
                "state_dir": state_dir,
                "timeout_ms": args.timeout_ms,
                "wave_id": wave_id,
            }
            state = {
                "base": pinned_base,
                "concurrency": args.concurrency,
                "epic": str(args.epic) if args.epic else None,
                "hd": resolve_hd_path(str(args.hd)),
                "leaves": records,
                "repo": str(repo),
                "review_brief_template": str(review_template_path),
                "review_pack": str(review_pack_path),
                "schema_version": STATE_SCHEMA_VERSION,
                "timeout_ms": args.timeout_ms,
                "wave_id": wave_id,
            }
    except LeafRunError as error:
        print(f"leaf_run: {error}", file=sys.stderr)
        return 1
    runner = WaveRunner(cfg, state)
    runner.persist()
    try:
        output = runner.run()
    except LeafRunError as error:
        print(f"leaf_run: {error}", file=sys.stderr)
        return 1
    if args.out:
        atomic_write_json(args.out, output)
    print(json.dumps(output, indent=2, sort_keys=True))
    return 0


def _run() -> None:
    raise SystemExit(main())


if __name__ == "__main__" and Path(sys.argv[0]).resolve() == Path(__file__).resolve():
    _run()
