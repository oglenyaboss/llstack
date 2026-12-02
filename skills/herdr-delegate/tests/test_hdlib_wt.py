from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import cast

import hdlib.wt as wt
import pytest
from hdlib.errors import HdError
from hdlib.herdr import HerdrClient


class ProbeClient:
    def __init__(
        self, pane: subprocess.CompletedProcess[str], agent: subprocess.CompletedProcess[str]
    ):
        self.pane = pane
        self.agent = agent

    def pane_get(
        self, pane: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        return self.pane

    def agent_get(
        self, target: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        return self.agent


class TimeoutClient(ProbeClient):
    def pane_get(
        self, pane: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired("herdr", timeout or 0)


def response(code: int, error: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], code, "", error)


def test_probe_requires_authoritative_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HERDR_SESSION", raising=False)
    monkeypatch.delenv("HERDR_SOCKET", raising=False)
    (tmp_path / "w1.herdr-endpoint").write_text(wt.endpoint())
    (tmp_path / "w1.pane").write_text("p2")
    (tmp_path / "w1.target").write_text("w1-target")
    dead_pane = response(1, json.dumps({"error": {"code": "pane_not_found"}}))
    dead_agent = response(1, json.dumps({"error": {"code": "agent_not_found"}}))
    client = cast(HerdrClient, ProbeClient(dead_pane, dead_agent))
    assert wt._probe(tmp_path, "w1", client) == "dead"
    client = cast(HerdrClient, ProbeClient(response(1, "not-json"), dead_agent))
    assert wt._probe(tmp_path, "w1", client) == "unknown"
    client = cast(HerdrClient, ProbeClient(response(1, "not-json"), response(0)))
    assert wt._probe(tmp_path, "w1", client) == "alive"
    client = cast(HerdrClient, TimeoutClient(dead_pane, dead_agent))
    assert wt._probe(tmp_path, "w1", client) == "unknown"
    monkeypatch.setenv("HERDR_SOCKET", "another")
    assert wt._probe(tmp_path, "w1", client) == "unknown"


def test_entry_lock_is_nonblocking(tmp_path: Path) -> None:
    first = wt.entry_lock(tmp_path, "feat-a")
    second = wt.entry_lock(tmp_path, "feat-a")
    first.acquire()
    try:
        with pytest.raises(HdError, match="busy"):
            second.acquire()
    finally:
        first.release()
    second.acquire()
    second.release()
