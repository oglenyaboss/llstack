from __future__ import annotations

import json
import os
import subprocess
import uuid
from collections.abc import Sequence
from pathlib import Path

from . import config, herdr, isolation, state, verify, wt
from . import env as environment
from .errors import HdError
from .herdr import HerdrClient, json_field
from .zcode_iface import ZCodeAdapter

PI_FLAGS = (
    "--no-extensions",
    "-e",
    "builtin:mcp",
    "-e",
    "builtin:tool-search",
    "-e",
    "builtin:codemode",
)
PI_MODEL_FLAGS = ("--no-context-files", "--no-skills", "--no-prompt-templates")


def fallback_text(fallback: Sequence[config.FallbackEntry]) -> str:
    payload = [
        {"harness": entry.harness, "model": entry.model, "thinking": entry.thinking}
        for entry in fallback
    ]
    return json.dumps(payload, separators=(",", ":"))


def zcode_model_valid(model: str) -> bool:
    if not model:
        return True
    if "/" not in model or model.startswith("/") or model.endswith("/"):
        return False
    return not model.split("/", 1)[1].startswith("/")


def _pi_session_cwd(session: str) -> str | None:
    try:
        with Path(session).open(encoding="utf-8", errors="replace") as handle:
            for line in handle:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    record = json.loads(stripped)
                except ValueError:
                    continue
                if not isinstance(record, dict) or record.get("type") != "session":
                    continue
                cwd = record.get("cwd")
                if isinstance(cwd, str) and cwd:
                    return cwd
    except OSError:
        return None
    return None


def _directory(value: str | None) -> str:
    target = os.getcwd() if value is None else value
    if not os.path.isdir(target):
        raise HdError(f"no such directory: {target}")
    return os.path.abspath(target)


def _viewport_rows(pane: object) -> int:
    if not isinstance(pane, dict):
        return 0
    scroll = pane.get("scroll")
    if not isinstance(scroll, dict):
        return 0
    rows = scroll.get("viewport_rows")
    return rows if isinstance(rows, int) and not isinstance(rows, bool) else 0


def place_pane(cwd: str, *, client: HerdrClient) -> str:
    worktree_env = environment.worker_env(wt.worktree_env(cwd))
    if isolation.isolate_enabled():
        return isolation.place_isolated(cwd, client=client, worker_env=worktree_env)
    workspace = state.agent_workspace(cwd, client)
    tab_file = environment.run_dir() / f"tab-{workspace}"
    try:
        tab = tab_file.read_text(encoding="utf-8").strip()
    except OSError:
        tab = ""
    anchor = ""
    direction = ""
    if tab:
        panes = json_field(client.pane_list(workspace), "result", "panes")
        if isinstance(panes, list):
            listed = [pane for pane in panes if isinstance(pane, dict)]
            matching = [pane for pane in listed if pane.get("tab_id") == tab]
            if len(matching) == 1:
                anchor = str(matching[0].get("pane_id") or "")
                direction = "right"
            elif len(matching) in (2, 3):
                anchor = str(max(matching, key=_viewport_rows).get("pane_id") or "")
                direction = "down"
    if anchor and direction:
        completed = client.pane_split(
            anchor, direction=direction, cwd=cwd, env=worktree_env, no_focus=True
        )
        pane = json_field(completed, "result", "pane", "pane_id")
        if not isinstance(pane, str) or not pane:
            raise HdError(f"pane split failed in {cwd}: {completed.stderr.strip()}")
        return pane
    completed = client.tab_create(
        workspace, cwd=cwd, label=f"agents {Path.cwd().name}", env=worktree_env, no_focus=True
    )
    tab_id = json_field(completed, "result", "tab", "tab_id")
    pane = json_field(completed, "result", "root_pane", "pane_id")
    if not isinstance(tab_id, str) or not isinstance(pane, str) or not pane:
        raise HdError(f"tab create failed in {cwd}: {completed.stderr.strip()}")
    tab_file.write_text(f"{tab_id}\n", encoding="utf-8")
    return pane


def _model_normalizer(harness: str) -> config.ModelNormalizer:
    return state.normalize_model if harness == "pi" else lambda value: value.strip()


def _canonical_pi_model(model: str, catalog: str) -> str:
    normalized = state.normalize_model(model)
    rows = [line.split() for line in catalog.splitlines()]
    if "/" in normalized:
        provider, _, identifier = normalized.partition("/")
        for fields in rows:
            if len(fields) >= 2 and fields[0] == provider and fields[1] == identifier:
                return f"{fields[0]}/{fields[1]}"
    for fields in rows:
        if len(fields) >= 2 and fields[1] == normalized:
            return f"{fields[0]}/{fields[1]}"
    return normalized


def require_exact_pi_model(model: str, catalog: str, where: str) -> str:
    normalized = state.normalize_model(model)
    rows = [line.split() for line in catalog.splitlines()]
    if "/" in normalized:
        provider, _, identifier = normalized.partition("/")
        for fields in rows:
            if len(fields) >= 2 and fields[0] == provider and fields[1] == identifier:
                return f"{fields[0]}/{fields[1]}"
    for fields in rows:
        if len(fields) >= 2 and fields[1] == normalized:
            return f"{fields[0]}/{fields[1]}"
    tail = normalized.rsplit("/", 1)[-1]
    suggestions = [
        f"  {fields[0]}/{fields[1]}"
        for fields in rows[1:]
        if len(fields) >= 2 and tail in fields[1]
    ]
    raise HdError(
        f"{where}: pi has no exact model {normalized}"
        " (pi --model falls back to a fuzzy match);"
        f" exact IDs containing {tail}:\n" + "\n".join(suggestions)
    )


def validate_slot_models(
    path: Path,
    slot: str,
    resolved: config.ResolvedSlot,
    entries: list[tuple[str, str, str]],
    extensions: list[str],
) -> None:
    for label, entry_harness, entry_model in entries:
        if entry_harness == "pi":
            continue
        configured = (
            resolved.configured_model if resolved.configured_harness == entry_harness else ""
        )
        config.check_disallowed_model(
            path,
            label,
            resolved.role,
            entry_model,
            configured,
            resolved.disallowed_models,
            normalize=_model_normalizer(entry_harness),
        )
    pi_entries = [
        (label, entry_model) for label, harness, entry_model in entries if harness == "pi"
    ]
    if pi_entries:
        catalog = pi_catalog(extensions)
        if catalog.returncode != 0:
            raise HdError(f"slot {slot}: pi --list-models failed in {path}")
        configured_pi = (
            _canonical_pi_model(resolved.configured_model, catalog.stdout)
            if resolved.configured_model and resolved.configured_harness == "pi"
            else ""
        )
        blocked_pi = tuple(
            _canonical_pi_model(item, catalog.stdout) for item in resolved.disallowed_models
        )
        for label, entry_model in pi_entries:
            canonical = require_exact_pi_model(
                entry_model, catalog.stdout, f"slot {label} ({path})"
            )
            config.check_disallowed_model(
                path,
                label,
                resolved.role,
                canonical,
                configured_pi,
                blocked_pi,
                normalize=lambda value: value.strip(),
            )


def record_spawn(
    pane: str,
    *,
    name: str,
    role: str,
    harness: str,
    model: str,
    cwd: str,
    slot: str,
    thinking: str,
    fallback: str,
    keep_ask_state: bool,
) -> None:
    state.preserve_pane(name, pane)
    state.write_cwd(name, os.path.realpath(cwd))
    state.write(name, "pane", pane)
    state.write(name, "target", environment.target(name) if harness != "zcode" else "")
    state.write(name, "herdr-endpoint", wt.endpoint())
    state.write_role(name, role)
    if not keep_ask_state:
        from . import ask as ask_module

        identity = ask_module.capture_notify_identity(name)
        state.close_ask(name)
        ask_module.publish_notify_close(name, notify_identity=identity)
        state.remove(name, "brief-validated")
        state.clear_critic_disposition(name)
        state.clear_critic_state(name)
        state.remove(name, "red-exit")
        state.remove(name, "red-out")
        state.remove(name, "check-exit")
        state.remove(name, "check-out")
        state.write_failed_streak(name, 0)
    state.write_role(name, role)
    state.write_slot(name, slot)
    state.write_kind(name, harness)
    state.write_model(name, model)
    state.write_thinking(name, thinking)
    state.write_raw(name, "fallback", fallback + "\n")


def start_agent(
    name: str, harness: str, pane: str, command: Sequence[str], *, client: HerdrClient
) -> None:
    completed = client.agent_start(
        environment.target(name), kind=harness, pane=pane, command=command
    )
    if completed.returncode != 0:
        screen = client.pane_read(pane, source="visible")
        raise HdError(f"spawn: agent not ready; screen:\n{screen.stdout}")


def project_context_args(cwd: str) -> list[str]:
    arguments: list[str] = []
    for file in state.project_context_files(cwd):
        arguments += ["--append-system-prompt", str(file)]
    return arguments


def pi_extension_args(resolved: config.ResolvedSlot) -> list[str]:
    source = environment.environment()
    agent_dir = Path(source.get("PI_CODING_AGENT_DIR") or str(environment.home() / ".pi" / "agent"))
    arguments = list(PI_FLAGS)
    state_file = agent_dir / "extensions" / "herdr-agent-state.ts"
    if state_file.is_file():
        arguments += ["-e", str(state_file)]
    for extension in resolved.extensions:
        arguments += ["-e", extension]
    return arguments


def pi_catalog(extensions: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["pi", *extensions, "--list-models"], capture_output=True, text=True)


def _chain(resolved: config.ResolvedSlot, slot: str) -> list[tuple[str, str, str]]:
    entries: list[tuple[str, str, str]] = []
    for line in config.chain_entries(resolved, slot):
        label, _, rest = line.partition("|")
        harness, _, model = rest.partition("|")
        entries.append((label, harness, model))
    return entries


def session_meta_id(session: str) -> str:
    try:
        text = Path(session).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    for line in text.splitlines():
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(record, dict) or record.get("type") != "session_meta":
            continue
        payload = record.get("payload")
        identifier = payload.get("id") if isinstance(payload, dict) else None
        return identifier if isinstance(identifier, str) else ""
    return ""


def role_context(role: str) -> str:
    roles = environment.skill_dir() / "roles"
    return (roles / f"{role}.md").read_text(encoding="utf-8") + (roles / "_envelope.md").read_text(
        encoding="utf-8"
    )


def spawn_codex(
    name: str,
    role: str,
    cwd: str,
    model: str,
    thinking: str,
    session: str,
    slot: str,
    fallback: str,
    *,
    keep_ask_state: bool,
    client: HerdrClient,
) -> str:
    sandbox = ["-s", "danger-full-access"]
    if role != "worker":
        sandbox = ["-s", "workspace-write", "--add-dir", str(environment.run_dir())]
    effort_value = "xhigh" if thinking == "max" else thinking
    effort = ["-c", f'model_reasoning_effort="{effort_value}"'] if effort_value else []
    arguments: list[str] = ["resume", session_meta_id(session)] if session else []
    instructions = json.dumps(role_context(role), ensure_ascii=False)
    arguments += [
        "-C",
        cwd,
        *sandbox,
        "-a",
        "never",
        *effort,
        "-c",
        'project_doc_fallback_filenames=["CLAUDE.md"]',
        "-c",
        f"developer_instructions={instructions}",
    ]
    if model:
        arguments += ["-m", model]
    pane = place_pane(cwd, client=client)
    record_spawn(
        pane,
        name=name,
        role=role,
        harness="codex",
        model=model,
        cwd=cwd,
        slot=slot,
        thinking=thinking,
        fallback=fallback,
        keep_ask_state=keep_ask_state,
    )
    if session:
        state.write_rollout(name, session)
    else:
        state.remove(name, "rollout")
        state.remove(name, "out")
    start_agent(name, "codex", pane, arguments, client=client)
    return (
        f"spawned {name} role={role}{state.spawn_slot_suffix(slot, role)} agent=codex"
        f" pane={pane} model={state.read_model(name)} thinking={thinking} cwd={cwd}"
    )


def _cmd_spawn(
    name: str,
    slot: str,
    *,
    client: HerdrClient,
    zcode: ZCodeAdapter,
    agent: str | None = None,
    cwd: str | None = None,
    model: str | None = None,
    thinking: str | None = None,
    session: str | None = None,
    keep_ask_state: bool = False,
) -> str:
    directory = _directory(cwd)
    path = config.config_path()
    cfg = config.load_config(path)
    if not config.slot_known(cfg, slot):
        raise HdError(f"unknown slot {slot} in {path}")
    resolved = config.resolve_slot(cfg, slot, harness=agent, model=model, thinking=thinking)
    entries = _chain(resolved, slot)
    for label, entry_harness, entry_model in entries:
        config.check_harness(path, label, entry_harness)
        config.check_role_harness(path, label, resolved.role, entry_harness)
        config.check_codex_role(path, label, resolved.role, entry_harness)
        if not entry_model:
            raise HdError(f"slot {label} has no model in {path}")
    role_file = environment.skill_dir() / "roles" / f"{resolved.role}.md"
    if not role_file.is_file():
        raise HdError(f"no role file: {role_file}")
    tools = config.role_tools(resolved.role)
    designer_top: Path | None = None
    if resolved.role == "designer":
        designer_top = wt.require_non_primary_worktree(directory)
    if session and resolved.harness == "pi":
        session = str(Path(session).resolve())
    if resolved.role == "designer" and session and resolved.harness == "pi":
        session_cwd = _pi_session_cwd(session)
        if not session_cwd and not keep_ask_state:
            raise HdError(
                f"designer spawn --session {session}: could not read the session cwd;"
                f" --cwd {directory} requires a session pinned to the same worktree"
            )
        if session_cwd:
            try:
                wt.require_non_primary_worktree(session_cwd)
            except HdError as error:
                raise HdError(
                    f"designer spawn rejects --session pinned to {session_cwd},"
                    f" not the requested worktree {directory}: {error}"
                ) from error
            if designer_top is None or Path(os.path.realpath(session_cwd)) != Path(
                os.path.realpath(directory)
            ):
                raise HdError(
                    f"designer spawn rejects --session pinned to {session_cwd},"
                    f" not the requested worktree {directory}"
                )
    extensions = pi_extension_args(resolved)
    validate_slot_models(path, slot, resolved, entries, extensions)
    for label, entry_harness, entry_model in entries:
        if entry_harness == "zcode" and not zcode_model_valid(entry_model):
            raise HdError(f"slot {label}: zcode model must be providerId/modelId ({path})")
    pi_count = sum(1 for _, harness, _ in entries if harness == "pi")
    if resolved.role == "researcher" and pi_count and not resolved.pi_extensions:
        raise HdError(f"slot {slot} runs researcher on pi without pi_extensions in {path}")
    fallback = fallback_text(resolved.fallback)
    if not keep_ask_state:
        red = environment.run_dir() / f"{name}.red"
        if (red / "list").is_file():
            if not state.exists(name, "cwd"):
                raise HdError(
                    f"cannot spawn {name}: interrupted red run at {red} has no recorded cwd;"
                    " backup left intact"
                )
            old_cwd = state.read_cwd(name)
            if not Path(old_cwd).is_dir():
                raise HdError(
                    f"cannot spawn {name}: interrupted red run at {red} recorded cwd"
                    f" {old_cwd} is not a directory; backup left intact"
                )
            verify.restore_red(herdr.tree_root(old_cwd), red)
    if resolved.harness == "zcode":

        def place(target: str) -> str:
            return place_pane(target, client=client)

        return zcode.spawn(
            name=name,
            role=resolved.role,
            cwd=directory,
            model=resolved.model,
            thinking=resolved.thinking,
            session=session or "",
            slot=slot,
            fallback=fallback,
            keep_ask_state=keep_ask_state,
            place=place,
            record=record_spawn,
        )
    if resolved.harness == "codex":
        return spawn_codex(
            name,
            resolved.role,
            directory,
            resolved.model,
            resolved.thinking,
            session or "",
            slot,
            fallback,
            keep_ask_state=keep_ask_state,
            client=client,
        )
    session_args = ["--session", session] if session else []
    model_args = ["--model", resolved.model]
    if resolved.thinking:
        model_args += ["--thinking", resolved.thinking]
    context_args = project_context_args(directory)
    pane = place_pane(directory, client=client)
    record_spawn(
        pane,
        name=name,
        role=resolved.role,
        harness="pi",
        model=resolved.model,
        cwd=directory,
        slot=slot,
        thinking=resolved.thinking,
        fallback=fallback,
        keep_ask_state=keep_ask_state,
    )
    start_agent(
        name,
        "pi",
        pane,
        [
            *extensions,
            *session_args,
            *PI_MODEL_FLAGS,
            *context_args,
            *model_args,
            "--tools",
            tools,
            "--append-system-prompt",
            str(role_file),
            "--append-system-prompt",
            str(environment.skill_dir() / "roles" / "_envelope.md"),
        ],
        client=client,
    )
    return (
        f"spawned {name} role={resolved.role}{state.spawn_slot_suffix(slot, resolved.role)}"
        f" pane={pane} model={resolved.model} cwd={directory}"
    )


def cmd_spawn(
    name: str,
    slot: str,
    *,
    client: HerdrClient,
    zcode: ZCodeAdapter,
    agent: str | None = None,
    cwd: str | None = None,
    model: str | None = None,
    thinking: str | None = None,
    session: str | None = None,
    keep_ask_state: bool = False,
    _admitted: bool = False,
    worktree: str | None = None,
) -> str:
    if worktree is not None:
        if cwd is not None:
            raise HdError("--wt and --cwd cannot be combined")
        with wt.named_admission(worktree) as target:
            return cmd_spawn(
                name,
                slot,
                client=client,
                zcode=zcode,
                agent=agent,
                cwd=target,
                model=model,
                thinking=thinking,
                session=session,
                keep_ask_state=keep_ask_state,
                _admitted=True,
            )
    directory = _directory(cwd)

    def run() -> str:
        return _cmd_spawn(
            name,
            slot,
            client=client,
            zcode=zcode,
            agent=agent,
            cwd=directory,
            model=model,
            thinking=thinking,
            session=session,
            keep_ask_state=keep_ask_state,
        )

    if _admitted:
        return run()
    with wt.admission(directory):
        return run()


def agent_pane(name: str, *, client: HerdrClient, zcode: ZCodeAdapter) -> str:
    if state.read_kind(name) == "zcode":
        return zcode.pane(name)
    pane = json_field(client.agent_get(environment.target(name)), "result", "agent", "pane_id")
    return pane if isinstance(pane, str) else ""


def cmd_stop(name: str, *, client: HerdrClient, zcode: ZCodeAdapter) -> str:
    pane = agent_pane(name, client=client, zcode=zcode)
    if state.read_kind(name) == "zcode":
        if not pane:
            raise HdError(f"no pane for {name}")
        zcode.save_session(name)
    if not pane:
        raise HdError(f"no pane for {name}")
    state.write_session(name, state.agent_session(name, client))
    completed = client.pane_close(pane)
    if completed.returncode != 0:
        raise HdError(f"could not close pane {pane} for {name}: {completed.stderr.strip()}")
    state.remove(name, "mark")
    from . import ask as ask_module

    identity = ask_module.capture_notify_identity(name, client=client, zcode=zcode)
    state.close_ask(name)
    ask_module.publish_notify_close(name, notify_identity=identity)
    return f"stopped {name} ({pane}); bring back with: hd resume {name}"


def _cmd_resume(
    name: str,
    *,
    client: HerdrClient,
    zcode: ZCodeAdapter,
    cwd: str | None = None,
    model: str | None = None,
    thinking: str | None = None,
) -> str:
    if state.read_kind(name) == "zcode":
        saved_role = state.read_role(name)
        if saved_role in config.PI_ONLY_ROLES:
            saved_slot = state.read(name, "slot", saved_role) or saved_role
            config.check_role_harness(config.config_path(), saved_slot, saved_role, "zcode")
        path = config.config_path()
        if path.is_file():
            role = state.read_role(name)
            slot = state.read(name, "slot", role)
            cfg = config.load_config(path)
            if not config.slot_known(cfg, slot):
                slot = role
            resolved = config.resolve_slot(
                cfg, slot, harness="zcode", model=model or state.read_model(name)
            )
            configured = resolved.configured_model if resolved.configured_harness == "zcode" else ""
            config.check_disallowed_model(
                path,
                slot,
                resolved.role,
                resolved.model,
                configured,
                resolved.disallowed_models,
                normalize=_model_normalizer("zcode"),
            )

        def place(target: str) -> str:
            return place_pane(target, client=client)

        return zcode.resume(
            name, cwd=cwd, model=model, thinking=thinking, place=place, record=record_spawn
        )
    session = state.read_session(name)
    if not session or not Path(session).is_file() or not state.exists(name, "role"):
        raise HdError(f"no stopped session for {name}")
    role = state.read_role(name)
    slot = state.read(name, "slot", role)
    cfg = config.load_config(config.config_path())
    if not config.slot_known(cfg, slot):
        slot = role
    saved_fallback = state.read(name, "fallback") if state.exists(name, "fallback") else ""
    saved = {
        suffix: state.read(name, suffix)
        for suffix in ("cwd", "model", "thinking", "agent")
        if state.exists(name, suffix)
    }
    if saved.get("agent", "pi") == "pi" and cwd is not None:
        pinned = _pi_session_cwd(session) or saved.get("cwd")
        if pinned:
            if Path(cwd).resolve() != Path(pinned).resolve():
                raise HdError(
                    f"cannot change --cwd on Pi resume for {name}: pi --session pins the original "
                    f"cwd ({pinned}); use hd spawn {name} {slot} --cwd {cwd} for a fresh session"
                )
            saved["cwd"] = str(Path(pinned).resolve())
        else:
            saved["cwd"] = cwd
    elif cwd is not None:
        saved["cwd"] = cwd
    if model is not None:
        saved["model"] = model
    if thinking is not None:
        saved["thinking"] = thinking
    config.check_role_harness(config.config_path(), slot, role, saved.get("agent") or "pi")
    output = cmd_spawn(
        name,
        slot,
        client=client,
        zcode=zcode,
        agent=saved.get("agent"),
        cwd=saved.get("cwd"),
        model=saved.get("model"),
        thinking=saved.get("thinking"),
        session=session,
        keep_ask_state=True,
    )
    if saved_fallback and role not in config.STRICT_PIN_ROLES:
        state.write_raw(name, "fallback", saved_fallback + "\n")
    return output


def cmd_resume(
    name: str,
    *,
    client: HerdrClient,
    zcode: ZCodeAdapter,
    cwd: str | None = None,
    model: str | None = None,
    thinking: str | None = None,
) -> str:
    directory = environment.run_dir()
    suffixes = (
        "cwd",
        "pane",
        "target",
        "herdr-endpoint",
        "role",
        "slot",
        "agent",
        "model",
        "thinking",
        "fallback",
        "rollout",
        "out",
        "mark",
        "session",
    )
    paths = [state.path(name, suffix) for suffix in suffixes]
    prior = {p.name: p.read_bytes() for p in paths if p.is_file()}
    directive = directory / f"{name}.zcode"
    directive_prior = (
        {p.name: p.read_bytes() for p in directive.iterdir() if p.is_file()}
        if directive.is_dir()
        else {}
    )
    old_pane = state.read(name, "pane")
    try:
        if state.read_kind(name) == "zcode":
            with wt.admission(cwd or state.read_cwd(name)):
                return _cmd_resume(
                    name, client=client, zcode=zcode, cwd=cwd, model=model, thinking=thinking
                )
        return _cmd_resume(
            name, client=client, zcode=zcode, cwd=cwd, model=model, thinking=thinking
        )
    except BaseException:
        pane = state.read(name, "pane")
        if pane and pane != old_pane:
            guard = f"{name}-resume-{uuid.uuid4().hex}"
            for suffix in ("cwd", "pane", "herdr-endpoint"):
                state.write(guard, suffix, state.read(name, suffix))
            state.write(guard, "ask-start", "0")
        for p in paths:
            if p.is_file() and p.name not in prior:
                p.unlink()
        for filename, content in prior.items():
            (directory / filename).write_bytes(content)
        if directive.is_dir():
            for p in directive.iterdir():
                if p.is_file() and p.name not in directive_prior:
                    p.unlink()
            for filename, content in directive_prior.items():
                (directive / filename).write_bytes(content)
        raise
