from __future__ import annotations

import hashlib
import importlib
import json
import os
import re
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any, cast

from . import env as environment
from .errors import HdError
from .herdr import HerdrClient
from .locks import FileLock

SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]*\Z")
PHASES = frozenset(
    {
        "working",
        "waiting",
        "verifying",
        "reworking",
        "reviewing",
        "done",
        "needs_decision",
        "blocked",
        "idle",
    }
)
LEAD_KINDS = frozenset(
    {
        "start",
        "progress",
        "done",
        "needs_decision",
        "blocked",
        "idle",
        "close",
        "visit",
        "wake",
        "reply",
    }
)
DELEGATE_KINDS = frozenset({"progress", "close", "needs_decision", "blocked", "done"})
ATTENTION_KINDS = frozenset({"needs_decision", "blocked"})
LOCK_TIMEOUT_S = 30.0

DeliveryCallable = Callable[[dict[str, Any]], Any]
FocusProbe = Callable[[dict[str, Any]], bool]


def _valid_id(value: Any, field: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 128
        or ".." in value
        or SAFE_ID.fullmatch(value) is None
    ):
        raise HdError(f"invalid {field} in notify event")
    return value


def _opt_id(raw: Mapping[str, Any], field: str) -> str:
    value = raw.get(field)
    return "" if value is None or value == "" else _valid_id(value, field)


def _positive_int(raw: Mapping[str, Any], field: str) -> int | None:
    value = raw.get(field)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise HdError(f"invalid {field} in notify event")
    return int(value)


def _parse(raw: Mapping[str, Any], env: Mapping[str, str] | None) -> dict[str, Any]:
    version = raw.get("v")
    if isinstance(version, bool) or not isinstance(version, int) or version != 1:
        raise HdError("notify event v must be 1")
    source_env = environment.environment(env)
    session = _valid_id(raw.get("session"), "session")
    event_id = _valid_id(raw.get("id"), "id")
    source = raw.get("source")
    if not isinstance(source, str) or source not in ("lead", "delegate"):
        raise HdError("notify event source must be lead or delegate")
    kind = raw.get("kind")
    if not isinstance(kind, str) or not kind:
        raise HdError("missing kind in notify event")
    if source == "delegate" and kind not in DELEGATE_KINDS:
        raise HdError(f"delegate kind not allowed: {kind}")
    if source == "lead" and kind not in LEAD_KINDS:
        raise HdError(f"invalid kind in notify event: {kind}")
    raw_phase = raw.get("phase")
    if raw_phase is None:
        phase = ""
    elif not isinstance(raw_phase, str) or (raw_phase and raw_phase not in PHASES):
        raise HdError("invalid phase in notify event")
    else:
        phase = raw_phase
    if kind == "progress" and not phase:
        phase = "working"
    generation_value = raw.get("generation")
    if kind == "start":
        generation: int | None = None
        if generation_value is not None and generation_value != "":
            if (
                isinstance(generation_value, bool)
                or not isinstance(generation_value, int)
                or generation_value < 0
            ):
                raise HdError("invalid generation in notify event")
            generation = generation_value
    elif (
        generation_value is None
        or isinstance(generation_value, bool)
        or not isinstance(generation_value, int)
        or generation_value < 1
    ):
        raise HdError("notify event generation is required")
    else:
        generation = generation_value
    ask_id = _opt_id(raw, "ask_id")
    if source == "delegate" and not ask_id:
        raise HdError("delegate notify event requires ask_id")
    rework_round = _positive_int(raw, "rework_round")
    rework_limit = _positive_int(raw, "rework_limit")
    if rework_round is not None and rework_limit is not None and rework_round > rework_limit:
        raise HdError("invalid rework_round in notify event")
    inside = source_env.get("HERDR_ENV") == "1"
    origin = environment.pane_id(source_env) if inside else ""
    if inside and not origin:
        raise HdError("inside Herdr without HERDR_PANE_ID")
    if source == "lead":
        if source_env.get("HD_WORKER") == "1":
            raise HdError("HD_WORKER pane cannot emit lead notify events")
        if inside and session != origin:
            raise HdError("lead notify session does not bind to HERDR_PANE_ID")
    return {
        "session": session,
        "id": event_id,
        "source": source,
        "kind": kind,
        "phase": phase,
        "generation": generation,
        "attention_id": _opt_id(raw, "attention_id"),
        "ask_id": ask_id,
        "pr": _positive_int(raw, "pr"),
        "reviewers": _positive_int(raw, "reviewers")
        if raw.get("reviewers") is not None
        else _positive_int(raw, "reviewer_count"),
        "rework_round": rework_round,
        "rework_limit": rework_limit,
        "pane": _opt_id(raw, "pane"),
        "target": _opt_id(raw, "target"),
        "origin_pane": origin,
    }


def _digest(session: str) -> str:
    return hashlib.sha256(session.encode("utf-8")).hexdigest()


def _new(session: str) -> dict[str, Any]:
    return {
        "v": 1,
        "session": session,
        "generation": 0,
        "revision": 0,
        "phase": "",
        "active_asks": [],
        "closed_asks": [],
        "seen_events": [],
        "attention_id": "",
        "attention_seq": 0,
        "unread": False,
        "visited": False,
        "pr": None,
        "reviewers": None,
        "lead_return": None,
        "lead_pane": "",
        "delivery": {"receipts": [], "attempts": [], "claim": None},
    }


def _snapshot_path(session: str, env: Mapping[str, str] | None) -> Path:
    return environment.notify_dir(env) / f"{_digest(session)}.json"


def _load(session: str, env: Mapping[str, str] | None) -> dict[str, Any] | None:
    try:
        text = _snapshot_path(session, env).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as error:
        raise HdError(f"cannot read notify snapshot: {error.strerror or error}") from None
    try:
        value: Any = json.loads(text)
    except json.JSONDecodeError:
        raise HdError("corrupt notify snapshot") from None
    if not isinstance(value, dict) or value.get("v") != 1 or value.get("session") != session:
        raise HdError("corrupt notify snapshot")
    snapshot = _new(session)
    snapshot.update(value)
    return snapshot


def _save(session: str, snapshot: dict[str, Any], env: Mapping[str, str] | None) -> None:
    directory = environment.notify_dir(env)
    temporary = directory / f".{uuid.uuid4().hex}.tmp"
    try:
        with temporary.open("w", encoding="utf-8") as handle:
            handle.write(json.dumps(snapshot, sort_keys=True, separators=(",", ":")) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, _snapshot_path(session, env))
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def _locked(session: str, env: Mapping[str, str] | None) -> Iterator[None]:
    lock = FileLock(
        environment.notify_dir(env) / f"{_digest(session)}.flock",
        "notify snapshot is busy",
        LOCK_TIMEOUT_S,
    )
    lock.acquire()
    try:
        yield
    finally:
        lock.release()


def _asks(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    value = snapshot.get("active_asks")
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _closed(snapshot: dict[str, Any]) -> list[str]:
    value = snapshot.get("closed_asks")
    return [str(item) for item in value if isinstance(item, str)] if isinstance(value, list) else []


def _find_ask(snapshot: dict[str, Any], ask_id: str) -> dict[str, Any] | None:
    for ask in _asks(snapshot):
        if str(ask.get("ask_id") or "") == ask_id:
            return ask
    return None


def _close_ask(snapshot: dict[str, Any], ask_id: str) -> None:
    snapshot["active_asks"] = [
        ask for ask in _asks(snapshot) if str(ask.get("ask_id") or "") != ask_id
    ]
    closed = _closed(snapshot)
    if ask_id and ask_id not in closed:
        closed.append(ask_id)
    snapshot["closed_asks"] = closed


def _entries(snapshot: dict[str, Any], field: str) -> list[dict[str, Any]]:
    delivery = snapshot.get("delivery")
    if isinstance(delivery, dict) and isinstance(delivery.get(field), list):
        return [item for item in delivery[field] if isinstance(item, dict)]
    return []


def _seen(snapshot: dict[str, Any], generation: int, event_id: str) -> bool:
    seen = snapshot.get("seen_events")
    return isinstance(seen, list) and any(
        isinstance(item, dict)
        and item.get("generation") == generation
        and item.get("id") == event_id
        for item in seen
    )


def _seen_any(snapshot: dict[str, Any], event_id: str) -> bool:
    seen = snapshot.get("seen_events")
    return isinstance(seen, list) and any(
        isinstance(item, dict) and item.get("id") == event_id for item in seen
    )


def _dedup_key(snapshot: dict[str, Any]) -> str:
    lead_return = snapshot.get("lead_return")
    generation = int(snapshot.get("generation") or 0)
    if isinstance(lead_return, dict):
        if lead_return.get("kind") in ATTENTION_KINDS or snapshot.get("attention_id"):
            return (
                f"attention:{int(snapshot.get('attention_seq') or 0)}:"
                f"{snapshot.get('attention_id') or ''}"
            )
        return f"{generation}:event:{lead_return.get('event_id') or ''}"
    return ""


def _eligible(snapshot: dict[str, Any]) -> bool:
    lead_return = snapshot.get("lead_return")
    if not isinstance(lead_return, dict):
        return False
    if lead_return.get("kind") in ATTENTION_KINDS:
        return bool(snapshot.get("attention_id")) and not _receipted(snapshot)
    if _asks(snapshot):
        return False
    if snapshot.get("attention_id"):
        return False
    return not _receipted(snapshot)


def _receipted(snapshot: dict[str, Any]) -> bool:
    key = _dedup_key(snapshot)
    return any(item.get("key") == key for item in _entries(snapshot, "receipts"))


def _attempted(snapshot: dict[str, Any], key: str) -> bool:
    return any(item.get("key") == key for item in _entries(snapshot, "attempts"))


def _public(snapshot: dict[str, Any]) -> dict[str, Any]:
    asks = [
        {
            "ask_id": str(ask.get("ask_id") or ""),
            "phase": str(ask.get("phase") or ""),
            "generation": ask.get("generation"),
            "origin_generation": ask.get("origin_generation"),
            "rework_round": ask.get("rework_round"),
            "rework_limit": ask.get("rework_limit"),
        }
        for ask in _asks(snapshot)
    ]
    return {
        "v": 1,
        "session": str(snapshot.get("session") or ""),
        "generation": snapshot.get("generation"),
        "revision": snapshot.get("revision"),
        "phase": str(snapshot.get("phase") or ""),
        "active_asks": [ask["ask_id"] for ask in asks],
        "asks": asks,
        "attention_id": str(snapshot.get("attention_id") or "") or None,
        "attention_unresolved": bool(snapshot.get("attention_id")),
        "unread": bool(snapshot.get("unread")),
        "visited": bool(snapshot.get("visited")),
        "delivery_eligible": _eligible(snapshot),
        "delivery_attempts": len(_entries(snapshot, "attempts")),
        "pr": snapshot.get("pr"),
        "reviewers": snapshot.get("reviewers"),
    }


def _probe_alive(client: HerdrClient | None, ask: dict[str, Any]) -> str:
    if client is None:
        return "unknown"
    pane = str(ask.get("pane") or "")
    target = str(ask.get("target") or "")
    if not pane and not target:
        return "unknown"
    try:
        completed = (
            client.pane_get(pane, timeout=5) if pane else client.agent_get(target, timeout=5)
        )
    except Exception:
        return "unknown"
    if completed.returncode == 0:
        return "alive"
    code = ""
    for text in (completed.stderr or "", completed.stdout or ""):
        try:
            payload: Any = json.loads(text)
        except (TypeError, ValueError):
            continue
        if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
            code = str(payload["error"].get("code") or "")
        break
    return "dead" if code in ("pane_not_found", "agent_not_found") else "unknown"


def _reconcile_dead(snapshot: dict[str, Any], client: HerdrClient | None) -> None:
    if client is None:
        return
    remaining = []
    for ask in _asks(snapshot):
        if _probe_alive(client, ask) == "dead":
            _close_ask(snapshot, str(ask.get("ask_id") or ""))
        else:
            remaining.append(ask)
    snapshot["active_asks"] = remaining


def _apply_delegate(snapshot: dict[str, Any], parsed: dict[str, Any]) -> str | None:
    ask_id = str(parsed["ask_id"])
    kind = str(parsed["kind"])
    if ask_id in _closed(snapshot):
        if kind in ("progress", "needs_decision", "blocked"):
            return "closed_ask"
        if kind in ("close", "done"):
            return None
    ask = _find_ask(snapshot, ask_id)
    if ask is None:
        return "unregistered_ask"
    stored_pane = str(ask.get("pane") or "")
    caller_pane = str(parsed.get("origin_pane") or "")
    if not caller_pane or not stored_pane or caller_pane != stored_pane:
        return "origin_mismatch"
    if kind in ("close", "done"):
        _close_ask(snapshot, ask_id)
        return None
    phase = str(parsed.get("phase") or kind)
    ask["phase"] = phase
    ask["generation"] = parsed["generation"]
    if phase != "reworking":
        ask["rework_round"] = None
        ask["rework_limit"] = None
    return None


def _attention(snapshot: dict[str, Any], supplied: str) -> None:
    if snapshot.get("attention_id"):
        return
    sequence = int(snapshot.get("attention_seq") or 0) + 1
    snapshot["attention_seq"] = sequence
    snapshot["attention_id"] = supplied or f"att-{sequence:04d}"


def _apply_lead(
    snapshot: dict[str, Any], parsed: dict[str, Any], client: HerdrClient | None
) -> str | None:
    kind = str(parsed["kind"])
    if kind in ("progress", "idle"):
        snapshot["phase"] = str(parsed.get("phase") or kind)
        snapshot["lead_return"] = None
        ask_id = str(parsed.get("ask_id") or "")
        ask = _find_ask(snapshot, ask_id)
        if ask_id and ask_id not in _closed(snapshot):
            phase_value = str(parsed.get("phase") or kind)
            rework_round = parsed.get("rework_round") if phase_value == "reworking" else None
            rework_limit = parsed.get("rework_limit") if phase_value == "reworking" else None
            if ask is None:
                ask = {
                    "ask_id": ask_id,
                    "phase": phase_value,
                    "generation": parsed["generation"],
                    "origin_generation": parsed["generation"],
                    "pane": str(parsed.get("pane") or ""),
                    "target": str(parsed.get("target") or ""),
                    "rework_round": rework_round,
                    "rework_limit": rework_limit,
                }
                asks = _asks(snapshot)
                asks.append(ask)
                snapshot["active_asks"] = asks
            else:
                ask["phase"] = phase_value
                ask["rework_round"] = rework_round
                ask["rework_limit"] = rework_limit
                if parsed.get("pane"):
                    ask["pane"] = parsed["pane"]
                if parsed.get("target"):
                    ask["target"] = parsed["target"]
        return None
    if kind == "visit":
        snapshot["visited"] = True
        snapshot["unread"] = False
        return None
    if kind == "wake":
        snapshot["visited"] = False
        return None
    if kind == "reply":
        supplied = str(parsed.get("attention_id") or "")
        if supplied and snapshot.get("attention_id") != supplied:
            return "attention_mismatch"
        snapshot["attention_id"] = ""
        snapshot["lead_return"] = None
        snapshot["unread"] = False
        snapshot["phase"] = "idle"
        return None
    if kind == "close":
        if not parsed.get("ask_id"):
            return "missing_ask_id"
        was_active = _find_ask(snapshot, str(parsed["ask_id"])) is not None
        _close_ask(snapshot, str(parsed["ask_id"]))
        if (
            was_active
            and not snapshot.get("attention_id")
            and snapshot.get("lead_return") is None
            and str(snapshot.get("phase") or "") != "idle"
        ):
            remaining = _asks(snapshot)
            phases = [str(ask.get("phase") or "") for ask in remaining]
            if "blocked" in phases:
                snapshot["phase"] = "blocked"
            elif "reviewing" in phases:
                snapshot["phase"] = "reviewing"
            elif "verifying" in phases:
                snapshot["phase"] = "verifying"
            elif "reworking" in phases:
                snapshot["phase"] = "reworking"
            elif "needs_decision" in phases:
                snapshot["phase"] = "needs_decision"
            else:
                snapshot["phase"] = "working"
        return None
    if kind == "done":
        _reconcile_dead(snapshot, client)
        if _asks(snapshot):
            return None
        if snapshot.get("attention_id"):
            return None
        snapshot["unread"] = True
        snapshot["visited"] = False
        snapshot["phase"] = "done"
        snapshot["lead_return"] = {
            "kind": "done",
            "event_id": parsed["id"],
            "generation": parsed["generation"],
        }
        return None
    _attention(snapshot, str(parsed.get("attention_id") or ""))
    snapshot["phase"] = kind
    snapshot["unread"] = True
    snapshot["visited"] = False
    snapshot["lead_return"] = {
        "kind": kind,
        "event_id": parsed["id"],
        "generation": parsed["generation"],
    }
    return None


def _apply_start(snapshot: dict[str, Any], client: HerdrClient | None) -> int:
    _reconcile_dead(snapshot, client)
    generation = int(snapshot.get("generation") or 0) + 1
    snapshot["generation"] = generation
    for ask in _asks(snapshot):
        ask["generation"] = generation
    snapshot["phase"] = "idle"
    snapshot["visited"] = False
    snapshot["pr"] = None
    snapshot["reviewers"] = None
    snapshot["lead_return"] = None
    return generation


def _publish_fn(delivery: Any) -> DeliveryCallable | None:
    if delivery is None:
        try:
            delivery = importlib.import_module(".delivery", __package__)
        except Exception:
            return None
    if callable(delivery):
        return cast(DeliveryCallable, delivery)
    publish = getattr(delivery, "publish", None)
    return cast(DeliveryCallable, publish) if callable(publish) else None


def _clear_own_claim(snapshot: dict[str, Any], token: str) -> bool:
    delivery = snapshot.get("delivery")
    if not isinstance(delivery, dict):
        return False
    claim = delivery.get("claim")
    if isinstance(claim, dict) and claim.get("token") == token:
        delivery["claim"] = None
        return True
    return False


def _result(snapshot: dict[str, Any], accepted: bool, reason: str | None) -> dict[str, Any]:
    return {
        "accepted": accepted,
        "reason": reason,
        "generation": snapshot.get("generation"),
        "revision": snapshot.get("revision"),
        "snapshot": _public(snapshot),
        "delivery_attempted": False,
        "delivered": False,
        "superseded": False,
    }


def _suppress_attention(snapshot: dict[str, Any], lead_return: Any, fallback_key: str = "") -> None:
    if not isinstance(lead_return, dict) or lead_return.get("kind") not in ATTENTION_KINDS:
        return
    key = _dedup_key(snapshot) or fallback_key
    if not key:
        return
    delivery_state = snapshot.get("delivery")
    if not isinstance(delivery_state, dict):
        delivery_state = {"receipts": [], "attempts": [], "claim": None}
        snapshot["delivery"] = delivery_state
    receipts = delivery_state.get("receipts")
    if not isinstance(receipts, list):
        receipts = []
    if not any(isinstance(item, dict) and item.get("key") == key for item in receipts):
        receipts.append({"key": key, "event_id": lead_return.get("event_id")})
        delivery_state["receipts"] = receipts


def _dispatch(
    session: str,
    env: Mapping[str, str] | None,
    claim: dict[str, Any],
    publish: DeliveryCallable,
    focus_probe: FocusProbe | None,
) -> dict[str, Any]:
    try:
        focused = (
            bool(focus_probe(_public(_load(session, env) or _new(session))))
            if focus_probe
            else False
        )
    except Exception:
        with _locked(session, env):
            current = _load(session, env)
            if current is None:
                raise HdError("notify snapshot disappeared") from None
            if _clear_own_claim(current, str(claim["token"])):
                _save(session, current, env)
            result = _result(current, True, "focus_probe_failed")
            return result
    handle: Any = None
    with _locked(session, env):
        current = _load(session, env)
        if current is None:
            raise HdError("notify snapshot disappeared")
        delivery = current.get("delivery")
        claim_now = delivery.get("claim") if isinstance(delivery, dict) else None
        stale = (
            not isinstance(claim_now, dict)
            or claim_now.get("token") != claim["token"]
            or current.get("generation") != claim["generation"]
            or current.get("revision") != claim["revision"]
            or not _eligible(current)
            or _receipted(current)
            or _attempted(current, str(claim["key"]))
        )
        if stale:
            if _clear_own_claim(current, str(claim["token"])):
                _save(session, current, env)
            result = _result(current, True, "superseded")
            result["superseded"] = True
            return result
        if focused:
            _clear_own_claim(current, str(claim["token"]))
            _suppress_attention(current, current.get("lead_return"), str(claim["key"]))
            current["lead_return"] = None
            current["unread"] = False
            _save(session, current, env)
            result = _result(current, True, "focused")
            return result
        try:
            handle = publish(_public(current))
        except Exception:
            _clear_own_claim(current, str(claim["token"]))
            _save(session, current, env)
            return _result(current, True, "delivery_failed")
        delivery_state = cast(dict[str, Any], current["delivery"])
        attempts = delivery_state.get("attempts")
        if not isinstance(attempts, list):
            attempts = []
        attempts.append(
            {
                "key": claim["key"],
                "event_id": claim["event_id"],
                "generation": claim["generation"],
                "revision": claim["revision"],
            }
        )
        delivery_state["attempts"] = attempts
        _save(session, current, env)
    wait_error = False
    wait = getattr(handle, "wait", None)
    if callable(wait):
        try:
            waited = wait()
        except Exception:
            wait_error = True
        else:
            if isinstance(waited, bool):
                pass
            elif isinstance(waited, int):
                wait_error = waited != 0
            elif waited is None:
                code = getattr(handle, "returncode", None)
                if isinstance(code, int) and not isinstance(code, bool) and code != 0:
                    wait_error = True
    elif handle is not None:
        code = getattr(handle, "returncode", None)
        if isinstance(code, int) and not isinstance(code, bool) and code != 0:
            wait_error = True
    with _locked(session, env):
        current = _load(session, env)
        if current is None:
            raise HdError("notify snapshot disappeared")
        delivery_state = cast(dict[str, Any], current["delivery"])
        own = _clear_own_claim(current, str(claim["token"]))
        if (
            not wait_error
            and own
            and current.get("generation") == claim["generation"]
            and current.get("revision") == claim["revision"]
            and _eligible(current)
            and not _receipted(current)
        ):
            receipts = delivery_state.get("receipts")
            if not isinstance(receipts, list):
                receipts = []
            receipts.append({"key": claim["key"], "event_id": claim["event_id"]})
            delivery_state["receipts"] = receipts
            current["lead_return"] = None
            _save(session, current, env)
            result = _result(current, True, None)
            result["delivery_attempted"] = True
            result["delivered"] = True
            return result
        if own or wait_error:
            _save(session, current, env)
        result = _result(current, True, "delivery_failed" if wait_error else "superseded")
        result["delivery_attempted"] = True
        result["superseded"] = not wait_error
        return result


def _focused_read(
    session: str,
    env: Mapping[str, str] | None,
    marker: dict[str, Any],
    focus_probe: FocusProbe,
) -> dict[str, Any]:
    try:
        focused = bool(focus_probe(_public(_load(session, env) or _new(session))))
    except Exception:
        loaded = _load(session, env) or _new(session)
        return _result(loaded, True, "focus_probe_failed")
    if not focused:
        loaded = _load(session, env) or _new(session)
        result = _result(loaded, True, None)
        if (
            loaded.get("generation") != marker["generation"]
            or loaded.get("revision") != marker["revision"]
        ):
            result["reason"] = "superseded"
            result["superseded"] = True
        return result
    with _locked(session, env):
        current = _load(session, env)
        if current is None:
            raise HdError("notify snapshot disappeared")
        if (
            current.get("generation") != marker["generation"]
            or current.get("revision") != marker["revision"]
            or not _eligible(current)
            or _receipted(current)
        ):
            result = _result(current, True, "superseded")
            result["superseded"] = True
            return result
        _suppress_attention(current, current.get("lead_return"))
        current["lead_return"] = None
        current["unread"] = False
        _save(session, current, env)
        return _result(current, True, "focused")


def emit(
    raw: Mapping[str, Any],
    *,
    env: Mapping[str, str] | None = None,
    client: HerdrClient | None = None,
    delivery: Any = None,
    focus_probe: FocusProbe | None = None,
) -> dict[str, Any]:
    parsed = _parse(raw, env)
    session = str(parsed["session"])
    pending_claim: dict[str, Any] | None = None
    pending_publish: DeliveryCallable | None = None
    pending_focus: dict[str, Any] | None = None
    pending_result: dict[str, Any] | None = None
    with _locked(session, env):
        snapshot = _load(session, env)
        if snapshot is None:
            if parsed["kind"] != "start":
                raise HdError("notify session not started")
            snapshot = _new(session)
        if parsed["source"] == "lead":
            bound_pane = str(snapshot.get("lead_pane") or "")
            if bound_pane and str(parsed.get("origin_pane") or "") != bound_pane:
                return _result(snapshot, False, "origin_mismatch")
        if parsed["kind"] == "start":
            if _seen_any(snapshot, str(parsed["id"])):
                return _result(snapshot, False, "duplicate")
            if parsed["generation"] is not None and parsed["generation"] != snapshot["generation"]:
                return _result(snapshot, False, "stale_generation")
            generation = _apply_start(snapshot, client)
            if parsed.get("origin_pane"):
                snapshot["lead_pane"] = str(parsed["origin_pane"])
            snapshot["revision"] = int(snapshot.get("revision") or 0) + 1
            seen = snapshot.get("seen_events")
            if not isinstance(seen, list):
                seen = []
            seen.append({"generation": generation, "id": parsed["id"]})
            snapshot["seen_events"] = seen
            _save(session, snapshot, env)
            return _result(snapshot, True, None)
        generation = int(parsed["generation"])
        current_generation = int(snapshot.get("generation") or 0)
        if generation != current_generation:
            ask = _find_ask(snapshot, str(parsed["ask_id"])) if parsed["kind"] == "close" else None
            if (
                parsed["kind"] == "close"
                and generation < current_generation
                and ask is not None
                and int(ask.get("origin_generation") or 0) == generation
            ):
                pass
            else:
                return _result(snapshot, False, "stale_generation")
        if _seen(snapshot, generation, str(parsed["id"])):
            return _result(snapshot, False, "duplicate")
        if parsed["source"] == "delegate":
            reason = _apply_delegate(snapshot, parsed)
        else:
            reason = _apply_lead(snapshot, parsed, client)
        if reason is not None:
            return _result(snapshot, False, reason)
        snapshot["revision"] = int(snapshot.get("revision") or 0) + 1
        if parsed["source"] == "lead" and generation == current_generation:
            if parsed.get("pr") is not None:
                snapshot["pr"] = parsed["pr"]
            if parsed.get("reviewers") is not None:
                snapshot["reviewers"] = parsed["reviewers"]
        seen = snapshot.get("seen_events")
        if not isinstance(seen, list):
            seen = []
        seen.append({"generation": generation, "id": parsed["id"]})
        snapshot["seen_events"] = seen
        claim: dict[str, Any] | None = None
        publish: DeliveryCallable | None = None
        if (
            parsed["source"] == "lead"
            and parsed["kind"] in ("done", "needs_decision", "blocked")
            and not (parsed["kind"] == "done" and snapshot.get("attention_id"))
            and _eligible(snapshot)
            and not environment.notify_muted(env)
            and not _receipted(snapshot)
        ):
            key = _dedup_key(snapshot)
            if key and not _attempted(snapshot, key):
                publish = _publish_fn(delivery)
                if publish is not None:
                    claim = {
                        "token": uuid.uuid4().hex,
                        "event_id": parsed["id"],
                        "generation": generation,
                        "revision": snapshot["revision"],
                        "key": key,
                    }
                    delivery_state = snapshot.get("delivery")
                    if not isinstance(delivery_state, dict):
                        delivery_state = {"receipts": [], "attempts": [], "claim": None}
                    delivery_state["claim"] = claim
                    snapshot["delivery"] = delivery_state
        focus_check: dict[str, Any] | None = None
        if (
            claim is None
            and focus_probe is not None
            and parsed["source"] == "lead"
            and parsed["kind"] in ("done", "needs_decision", "blocked")
            and not (parsed["kind"] == "done" and snapshot.get("attention_id"))
            and _eligible(snapshot)
            and not _receipted(snapshot)
        ):
            focus_key = _dedup_key(snapshot)
            if not focus_key or not _attempted(snapshot, focus_key):
                focus_check = {
                    "generation": generation,
                    "revision": snapshot["revision"],
                }
        _save(session, snapshot, env)
        pending_result = _result(snapshot, True, None)
        pending_claim = claim
        pending_publish = publish
        pending_focus = focus_check
    if pending_claim is not None and pending_publish is not None:
        return _dispatch(session, env, pending_claim, pending_publish, focus_probe)
    if pending_focus is not None and focus_probe is not None:
        return _focused_read(session, env, pending_focus, focus_probe)
    if pending_result is not None:
        return pending_result
    raise AssertionError("delivery claim missing")


def start(
    session: str,
    *,
    env: Mapping[str, str] | None = None,
    client: HerdrClient | None = None,
    event_id: str | None = None,
    expected_generation: int | None = None,
) -> dict[str, Any]:
    raw: dict[str, Any] = {
        "v": 1,
        "session": session,
        "id": event_id or uuid.uuid4().hex,
        "source": "lead",
        "kind": "start",
    }
    if expected_generation is not None:
        raw["generation"] = expected_generation
    return emit(raw, env=env, client=client)


def snapshots(env: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
    directory = environment.notify_dir(env, create=False)
    if not directory.is_dir():
        return []
    found = []
    for path in sorted(directory.glob("*.json")):
        try:
            value: Any = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if (
            isinstance(value, dict)
            and value.get("v") == 1
            and isinstance(value.get("session"), str)
        ):
            base = _new(str(value["session"]))
            base.update(value)
            found.append(_public(base))
    found.sort(key=lambda item: str(item.get("session") or ""))
    return found


def status(
    session: str | None = None,
    *,
    all: bool = False,
    env: Mapping[str, str] | None = None,
) -> Any:
    if all:
        return snapshots(env)
    source_env = environment.environment(env)
    resolved = session or (
        environment.pane_id(source_env) if source_env.get("HERDR_ENV") == "1" else ""
    )
    resolved = resolved or source_env.get("HD_SESSION", "")
    if not resolved:
        raise HdError("hd status outside Herdr needs --all, a session, or HD_SESSION")
    _valid_id(resolved, "session")
    snapshot = _load(str(resolved), env)
    return _public(snapshot) if snapshot is not None else _public(_new(str(resolved)))


def cmd_notify(
    text: str,
    *,
    env: Mapping[str, str] | None = None,
    client: HerdrClient | None = None,
) -> dict[str, Any]:
    try:
        value: Any = json.loads(text)
    except (TypeError, ValueError):
        raise HdError("notify event is not valid JSON") from None
    if not isinstance(value, dict):
        raise HdError("notify event must be a JSON object")
    from . import delivery as delivery_module

    adapter = delivery_module.create_delivery_adapter(env=env)
    if adapter.enabled:
        return emit(
            value, env=env, client=client, delivery=adapter, focus_probe=adapter.focus_probe
        )
    return emit(value, env=env, client=client)


def format_status(records: Any) -> str:
    rows = records if isinstance(records, list) else [records]
    lines = []
    for record in rows:
        if not isinstance(record, dict):
            continue
        active = record.get("active_asks")
        active_text = (
            ",".join(str(i) for i in active) if isinstance(active, list) and active else "-"
        )
        phase_text = record.get("phase") or "-"
        lines.append(
            f"{record.get('session')} gen={record.get('generation')} phase={phase_text}"
            f" active={active_text} attention={record.get('attention_id') or '-'}"
            f" unread={'true' if record.get('unread') else 'false'}"
            f" eligible={'true' if record.get('delivery_eligible') else 'false'}"
        )
    return "\n".join(lines)
