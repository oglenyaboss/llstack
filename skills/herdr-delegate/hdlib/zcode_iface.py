from __future__ import annotations

from typing import Protocol

from .errors import HdError

NOT_CONFIGURED = "zcode adapter not configured"


class PlacePane(Protocol):
    def __call__(self, cwd: str, /) -> str: ...


class RecordSpawn(Protocol):
    def __call__(
        self,
        pane: str,
        /,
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
    ) -> None: ...


class ZCodeAdapter(Protocol):
    def validate_model(self, model: str) -> bool: ...

    def spawn(
        self,
        *,
        name: str,
        role: str,
        cwd: str,
        model: str,
        thinking: str,
        session: str,
        slot: str,
        fallback: str,
        keep_ask_state: bool,
        place: PlacePane,
        record: RecordSpawn,
    ) -> str: ...

    def resume(
        self,
        name: str,
        *,
        cwd: str | None,
        model: str | None,
        thinking: str | None,
        place: PlacePane,
        record: RecordSpawn,
    ) -> str: ...

    def pane(self, name: str) -> str: ...

    def has_pending_request(self, name: str) -> bool: ...

    def in_flight(self, name: str) -> bool: ...

    def settled_state(self, name: str) -> str: ...

    def exit_marker(self, name: str) -> str: ...

    def print_exit(self, name: str) -> str: ...

    def dispatch_prompt(
        self, name: str, message: str, *, timeout_ms: int, tag: str, no_wait: bool
    ) -> str: ...

    def wait_turn(self, name: str, timeout_ms: int) -> str: ...

    def reply_text(self, name: str) -> str: ...

    def provider_error(self, name: str) -> str: ...

    def ctx(self, name: str) -> str: ...

    def save_session(self, name: str) -> None: ...

    def log_dir(self, name: str) -> str: ...


class NullZCodeAdapter:
    def validate_model(self, model: str) -> bool:
        return True

    def spawn(
        self,
        *,
        name: str,
        role: str,
        cwd: str,
        model: str,
        thinking: str,
        session: str,
        slot: str,
        fallback: str,
        keep_ask_state: bool,
        place: PlacePane,
        record: RecordSpawn,
    ) -> str:
        raise HdError(NOT_CONFIGURED)

    def resume(
        self,
        name: str,
        *,
        cwd: str | None,
        model: str | None,
        thinking: str | None,
        place: PlacePane,
        record: RecordSpawn,
    ) -> str:
        raise HdError(NOT_CONFIGURED)

    def pane(self, name: str) -> str:
        return ""

    def has_pending_request(self, name: str) -> bool:
        return False

    def in_flight(self, name: str) -> bool:
        return False

    def settled_state(self, name: str) -> str:
        return ""

    def exit_marker(self, name: str) -> str:
        return ""

    def print_exit(self, name: str) -> str:
        raise HdError(NOT_CONFIGURED)

    def dispatch_prompt(
        self, name: str, message: str, *, timeout_ms: int, tag: str, no_wait: bool
    ) -> str:
        raise HdError(NOT_CONFIGURED)

    def wait_turn(self, name: str, timeout_ms: int) -> str:
        raise HdError(NOT_CONFIGURED)

    def reply_text(self, name: str) -> str:
        return ""

    def reply_ts(self, name: str) -> int | None:
        return None

    def provider_error(self, name: str) -> str:
        return ""

    def ctx(self, name: str) -> str:
        return ""

    def save_session(self, name: str) -> None:
        raise HdError(NOT_CONFIGURED)

    def log_dir(self, name: str) -> str:
        return ""
