from __future__ import annotations

import json
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import env as environment
from .errors import HdError

LEGACY_VARS = ("HD_HARNESS", "HD_MODEL", "HD_THINKING", "HD_PI_EXTENSIONS")
BUILTIN_SLOTS = ("sidekick", "worker", "scout", "reviewer", "researcher")
HARNESSES = ("pi",)
RETIRED_HARNESSES = ("codex", "zcode")
PI_ONLY_ROLES = ("designer", "ui-critic")
STRICT_PIN_ROLES = ("designer", "ui-critic")
EXCLUSIVE_TREE_ROLES = ("worker", "designer")
BRIEF_NO_CHECK_ROLES = ("scout", "reviewer", "advisor", "researcher", "ui-critic")
TREE_READONLY_ROLES = ("reviewer", "scout", "advisor", "ui-critic")
CODE_CLAIMS_ROLES = ("reviewer", "scout", "advisor")
TOOLS = {
    "sidekick": "read,grep,find,ls,bash,edit,write,tool_search,codemode",
    "worker": "read,grep,find,ls,bash,edit,write,tool_search,codemode",
    "scout": "read,grep,find,ls,bash,write,tool_search,codemode",
    "reviewer": "read,grep,find,ls,bash,write,tool_search,codemode",
    "advisor": "read,grep,find,ls,bash,write,tool_search,codemode",
    "researcher": "read,write,web_search,fetch_content,get_search_content,tool_search",
    "designer": "read,grep,find,ls,bash,edit,write,tool_search,codemode",
    "ui-critic": "read,grep,find,ls,bash,write,tool_search,codemode",
}


@dataclass(frozen=True)
class FallbackEntry:
    harness: str
    model: str
    thinking: str


@dataclass(frozen=True)
class ResolvedSlot:
    role: str
    harness: str
    model: str
    thinking: str
    pi_extensions: list[str]
    extensions: list[str]
    fallback: list[FallbackEntry]
    configured_model: str = ""
    configured_harness: str = ""
    disallowed_models: tuple[str, ...] = ()


def config_path(env: Mapping[str, str] | None = None) -> Path:
    source = environment.environment(env)
    configured = source.get("HD_CONFIG")
    if configured:
        return Path(configured)
    cache = source.get("XDG_CONFIG_HOME")
    base = Path(cache) if cache else environment.home(source) / ".config"
    return base / "hd" / "config.json"


def is_temp_config_path(path: Path, env: Mapping[str, str] | None = None) -> bool:
    source = environment.environment(env)
    resolved = path.resolve()
    candidates = {Path("/tmp").resolve(), Path(tempfile.gettempdir()).resolve()}
    tmpdir = source.get("TMPDIR")
    if tmpdir:
        candidates.add(Path(tmpdir).resolve())
    return any(resolved == base or base in resolved.parents for base in candidates)


def reject_legacy_env(path: str | Path, env: Mapping[str, str] | None = None) -> None:
    source = environment.environment(env)
    for var in LEGACY_VARS:
        if var in source:
            raise HdError(
                f"{var} is set; hd reads {path} now: move the value there and unset {var}"
            )


def load_config(path: str | Path, env: Mapping[str, str] | None = None) -> dict[str, Any]:
    target = Path(path)
    reject_legacy_env(target, env)
    if not target.is_file():
        raise HdError(f"no config file {target}")
    try:
        text = target.read_text(encoding="utf-8")
    except OSError:
        raise HdError(f"{target} is not valid JSON") from None
    try:
        value: Any = json.loads(text)
    except json.JSONDecodeError:
        raise HdError(f"{target} is not valid JSON") from None
    if not isinstance(value, dict):
        raise HdError(f"{target} is not valid JSON")
    return value


def slot_known(cfg: Mapping[str, Any], slot: str) -> bool:
    slots = cfg.get("slots")
    if isinstance(slots, dict) and slot in slots:
        return True
    return slot in BUILTIN_SLOTS


def _object(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return {str(key): item for key, item in value.items()}
    return {}


def _first(*values: Any) -> Any:
    for value in values:
        if value is not None and value is not False:
            return value
    return None


def _tostring(value: Any) -> str:
    if isinstance(value, str):
        return value
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list)):
        return json.dumps(value, separators=(",", ":"))
    return str(value)


def _string(value: Any) -> str:
    return "" if value is None else _tostring(value)


def _strings(value: Any) -> list[str]:
    return [_tostring(item) for item in value] if isinstance(value, list) else []


def _expand(extension: str, home: str) -> str:
    return home + extension[1:] if extension.startswith("~/") else extension


def resolve_slot(
    cfg: Mapping[str, Any],
    slot: str,
    *,
    harness: str | None = None,
    model: str | None = None,
    thinking: str | None = None,
    env: Mapping[str, str] | None = None,
) -> ResolvedSlot:
    slots = _object(cfg.get("slots"))
    defaults = _object(cfg.get("default"))
    configured = _object(slots.get(slot))
    role = _first(
        configured.get("role"),
        slot if slot in BUILTIN_SLOTS else _first(defaults.get("role"), slot),
    )
    resolved_role = _string(role)
    strict_pin = resolved_role in STRICT_PIN_ROLES
    strict_model: str | None = None
    if strict_pin:
        raw_model = configured.get("model")
        if not isinstance(raw_model, str) or not raw_model.strip():
            raise HdError(
                f"slot {slot}: role {resolved_role} requires an explicit model in its slot"
                " config (cannot inherit default.model)"
            )
        strict_model = raw_model.strip()
        configured_fallback = configured.get("fallback")
        if isinstance(configured_fallback, list) and configured_fallback:
            raise HdError(f"slot {slot}: role {resolved_role} does not allow a fallback chain")
    base_harness = _first(configured.get("harness"), defaults.get("harness"))
    base_model: Any = (
        strict_model
        if strict_model is not None
        else _first(configured.get("model"), defaults.get("model"))
    )
    base_thinking = _first(configured.get("thinking"), defaults.get("thinking"))
    pi_extensions = _strings(
        _first(configured.get("pi_extensions"), defaults.get("pi_extensions"), [])
    )
    raw_fallback = (
        [] if strict_pin else _first(configured.get("fallback"), defaults.get("fallback"), [])
    )
    fallback_harness = harness if harness is not None else base_harness
    fallback = [
        FallbackEntry(
            harness=_string(_first(_object(entry).get("harness"), fallback_harness)),
            model=_string(_first(_object(entry).get("model"), base_model)),
            thinking=_string(_first(_object(entry).get("thinking"), base_thinking)),
        )
        for entry in (raw_fallback if isinstance(raw_fallback, list) else [])
    ]
    resolved_harness = _string(harness if harness is not None else base_harness)
    resolved_model = _string(model if model is not None else base_model)
    resolved_thinking = _string(thinking if thinking is not None else base_thinking)
    configured_model = _string(configured.get("model"))
    configured_harness = _string(base_harness) if configured_model else ""
    disallowed_models = tuple(
        _strings(_first(configured.get("disallowed_models"), defaults.get("disallowed_models"), []))
    )
    providers = _object(cfg.get("providers"))
    pi_models = [resolved_model] if resolved_harness == "pi" else []
    pi_models += [entry.model for entry in fallback if entry.harness == "pi"]
    provider_ids = sorted({value.split("/")[0] for value in pi_models if value})
    provider_extensions: list[str] = []
    for provider in provider_ids:
        extension = _object(providers.get(provider)).get("pi_extension")
        if isinstance(extension, str) and extension:
            provider_extensions.append(extension)
    home = str(environment.home(env))
    expanded: list[str] = []
    for extension in [*pi_extensions, *provider_extensions]:
        value = _expand(extension, home)
        if value not in expanded:
            expanded.append(value)
    return ResolvedSlot(
        role=_string(role),
        harness=resolved_harness,
        model=resolved_model,
        thinking=resolved_thinking,
        pi_extensions=pi_extensions,
        extensions=expanded,
        fallback=fallback,
        configured_model=configured_model,
        configured_harness=configured_harness,
        disallowed_models=disallowed_models,
    )


def chain_entries(resolved: ResolvedSlot, slot: str) -> list[str]:
    entries = [f"{slot}|{resolved.harness}|{resolved.model}"]
    entries += [
        f"{slot} fallback[{index}]|{entry.harness}|{entry.model}"
        for index, entry in enumerate(resolved.fallback)
    ]
    return entries


def retired_harness_error(config: str | Path, slot: str, harness: str) -> HdError:
    return HdError(
        f'slot {slot} uses retired harness "{harness}" in {config}:'
        ' hd workers are pi-only now; change its "harness" to "pi" in that config'
    )


def retired_agent_error(slot: str, harness: str) -> HdError:
    return HdError(
        f"--agent {harness} is retired for slot {slot}:"
        ' hd workers are pi-only now; omit --agent or pass --agent "pi"'
    )


def check_harness(config: str | Path, slot: str, harness: str) -> None:
    if harness in HARNESSES:
        return
    if not harness:
        raise HdError(f"slot {slot} has no harness in {config}")
    if harness in RETIRED_HARNESSES:
        raise retired_harness_error(config, slot, harness)
    raise HdError(f"slot {slot} has an unknown harness '{harness}' in {config}")


def check_role_harness(config: str | Path, slot: str, role: str, kind: str) -> None:
    if role in PI_ONLY_ROLES and kind != "pi":
        raise HdError(f"slot {slot}: experimental role {role} supports harness pi only ({config})")


ModelNormalizer = Callable[[str], str]


def check_disallowed_model(
    config: str | Path,
    slot: str,
    role: str,
    model: str,
    configured_model: str,
    disallowed_models: Sequence[str],
    *,
    normalize: ModelNormalizer | None = None,
) -> None:
    if not model or not disallowed_models:
        return
    norm = normalize if normalize is not None else lambda value: value.strip()
    resolved = norm(model)
    configured = norm(configured_model) if configured_model else ""
    blocked = {norm(item) for item in disallowed_models if item}
    if resolved in blocked and resolved != configured:
        raise HdError(
            f"slot {slot} (role {role}): model {model} is disallowed in {config};"
            " ask the owner before escalating"
        )


def role_tools(role: str) -> str:
    tools = TOOLS.get(role)
    if tools is None:
        raise HdError(f"unknown role: {role}")
    return tools
