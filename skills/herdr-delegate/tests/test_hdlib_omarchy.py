from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from hdlib import omarchy

OWN_PID = 100
LEAD_PID = 101
SHELL_PID = 102
FOOT_PID = 103
LEAD_START = 1001
FOOT_START = 1003
ADDRESS = "0xabc123"
COMPLETE = "/usr/share/sounds/freedesktop/stereo/complete.oga"
MESSAGE = "/usr/share/sounds/freedesktop/stereo/message.oga"
DONE_ARGS = ["notify-send", "-a", "hd", "-u", "normal", "Done", "proj · Done"]
NEED_ARGS = ["notify-send", "-a", "hd", "-u", "critical", "Needs decision", "proj · Needs decision"]
BLOCKED_ARGS = ["notify-send", "-a", "hd", "-u", "critical", "Blocked", "proj · Blocked"]
FOCUS_ARGS = ["focus", str(LEAD_PID), str(LEAD_START), str(FOOT_PID), str(FOOT_START), ADDRESS]


def stat_text(pid: int, comm: str, ppid: int, start: int) -> str:
    rest = ["S", str(ppid), *["0"] * 17, str(start)]
    return f"{pid} ({comm}) " + " ".join(rest) + " 0 0"


class Proc:
    def __init__(self) -> None:
        self.stats: dict[int, str] = {}
        self.exes: dict[int, str] = {}

    def add(self, pid: int, comm: str, ppid: int, start: int, exe: str) -> None:
        self.stats[pid] = stat_text(pid, comm, ppid, start)
        self.exes[pid] = exe

    def remove(self, pid: int) -> None:
        self.stats.pop(pid, None)
        self.exes.pop(pid, None)

    def stat(self, pid: int) -> tuple[int, int] | None:
        text = self.stats.get(pid)
        return None if text is None else omarchy._parse_stat(text, pid)

    def exe(self, pid: int) -> str | None:
        return self.exes.get(pid)


def default_proc() -> Proc:
    proc = Proc()
    proc.add(OWN_PID, "python", LEAD_PID, 900, "python3")
    proc.add(LEAD_PID, "node", SHELL_PID, LEAD_START, "node")
    proc.add(SHELL_PID, "-bash", FOOT_PID, 1002, "bash")
    proc.add(FOOT_PID, "foot", 1, FOOT_START, "foot")
    proc.add(1, "init", 0, 1, "systemd")
    return proc


def client(pid: int = FOOT_PID, address: str = ADDRESS, mapped: bool = True) -> dict[str, Any]:
    return {"pid": pid, "mapped": mapped, "address": address, "class": "foot"}


class FakeRunner:
    def __init__(self) -> None:
        self.calls: list[tuple[list[str], dict[str, Any]]] = []
        self.dnd_outcomes: list[tuple[int, str]] = [(0, "off\n")]
        self.dnd_exc: str | None = None
        self.card_rc = 0
        self.card_exc: str | None = None
        self.clients_stdout = json.dumps([client()])
        self.clients_rc = 0
        self.clients_exc: str | None = None
        self.mute_stdout = "Mute: no\n"
        self.mute_rc = 0
        self.mute_exc: str | None = None
        self.play_rc = 0
        self.play_exc: str | None = None
        self.dispatch_rc = 0
        self.dispatch_exc: str | None = None

    def _raise(self, kind: str | None, argv: list[str]) -> None:
        if kind == "timeout":
            raise subprocess.TimeoutExpired(argv, 1.0)
        if kind == "oserror":
            raise OSError("fake unavailable")

    def run(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        argv = list(argv)
        self.calls.append((list(argv), dict(kwargs)))
        if argv[:3] == ["omarchy-shell", "notifications", "isDnd"]:
            self._raise(self.dnd_exc, argv)
            rc, stdout = (
                self.dnd_outcomes.pop(0) if len(self.dnd_outcomes) > 1 else self.dnd_outcomes[0]
            )
            return subprocess.CompletedProcess(argv, rc, stdout=stdout, stderr="")
        if argv[:1] == ["omarchy-notification-send"]:
            self._raise(self.card_exc, argv)
            return subprocess.CompletedProcess(argv, self.card_rc, stdout="", stderr="")
        if argv == ["hyprctl", "clients", "-j"]:
            self._raise(self.clients_exc, argv)
            return subprocess.CompletedProcess(
                argv, self.clients_rc, stdout=self.clients_stdout, stderr=""
            )
        if argv[:2] == ["hyprctl", "dispatch"]:
            self._raise(self.dispatch_exc, argv)
            return subprocess.CompletedProcess(argv, self.dispatch_rc, stdout="", stderr="")
        if argv[:1] == ["pactl"]:
            self._raise(self.mute_exc, argv)
            return subprocess.CompletedProcess(
                argv, self.mute_rc, stdout=self.mute_stdout, stderr=""
            )
        if argv[:1] == ["pw-play"]:
            self._raise(self.play_exc, argv)
            return subprocess.CompletedProcess(argv, self.play_rc, stdout="", stderr="")
        return subprocess.CompletedProcess(argv, 99, stdout="", stderr="unexpected")

    def argvs(self) -> list[list[str]]:
        return [argv for argv, _kwargs in self.calls]

    def matching(self, *prefix: str) -> list[list[str]]:
        return [argv for argv in self.argvs() if tuple(argv[: len(prefix)]) == prefix]


def install(monkeypatch: pytest.MonkeyPatch, runner: FakeRunner, proc: Proc | None = None) -> Proc:
    for name in ("HERDR_ENV", "HERDR_PANE_ID", "HD_WORKER", "HD_NOTIFY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(subprocess, "run", runner.run)
    records = proc if proc is not None else default_proc()
    monkeypatch.setattr(omarchy, "_proc_stat", records.stat)
    monkeypatch.setattr(omarchy, "_proc_exe", records.exe)
    monkeypatch.setattr(os, "getpid", lambda: OWN_PID)
    return records


def assert_clean(runner: FakeRunner) -> None:
    captured = {
        ("omarchy-shell", "notifications", "isDnd"),
        ("hyprctl", "clients", "-j"),
        ("pactl", "get-sink-mute", "@DEFAULT_SINK@"),
    }
    for argv, kwargs in runner.calls:
        assert kwargs.get("shell") in (None, False)
        assert kwargs.get("stdin") == subprocess.DEVNULL
        assert kwargs.get("stderr") == subprocess.DEVNULL
        timeout = kwargs.get("timeout")
        assert isinstance(timeout, float)
        assert 0 < timeout <= 1
        if tuple(argv) in captured:
            assert kwargs.get("stdout") == subprocess.PIPE
        else:
            assert kwargs.get("stdout") == subprocess.DEVNULL


def expected_python() -> str:
    return (
        sys.executable
        if Path(sys.executable).is_absolute()
        else str(Path(sys.executable).resolve())
    )


def expected_callback(
    lead_pid: int = LEAD_PID,
    lead_start: int = LEAD_START,
    foot_pid: int = FOOT_PID,
    foot_start: int = FOOT_START,
    address: str = ADDRESS,
) -> list[str]:
    return [
        expected_python(),
        "-I",
        str(Path(omarchy.__file__).resolve()),
        "focus",
        str(lead_pid),
        str(lead_start),
        str(foot_pid),
        str(foot_start),
        address,
    ]


def test_r1_done_card_complete_sound_and_no_focus_at_send(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = FakeRunner()
    install(monkeypatch, runner)
    assert omarchy.main(list(DONE_ARGS)) == 0
    card = [
        "omarchy-notification-send",
        "--app-name",
        "hd",
        "-u",
        "normal",
        "Done",
        "proj · Done",
        "--exec",
        *expected_callback(),
    ]
    assert runner.argvs() == [
        ["omarchy-shell", "notifications", "isDnd"],
        ["hyprctl", "clients", "-j"],
        card,
        ["omarchy-shell", "notifications", "isDnd"],
        ["pactl", "get-sink-mute", "@DEFAULT_SINK@"],
        ["pw-play", COMPLETE],
    ]
    assert runner.matching("hyprctl", "dispatch") == []
    pactl_kwargs = next(kwargs for argv, kwargs in runner.calls if argv[:1] == ["pactl"])
    assert pactl_kwargs["env"]["LC_ALL"] == "C"
    assert_clean(runner)


@pytest.mark.parametrize(
    ("args", "title"),
    [(NEED_ARGS, "Needs decision"), (BLOCKED_ARGS, "Blocked")],
)
def test_r1_attention_states_critical_card_and_message_sound(
    monkeypatch: pytest.MonkeyPatch, args: list[str], title: str
) -> None:
    runner = FakeRunner()
    install(monkeypatch, runner)
    assert omarchy.main(list(args)) == 0
    cards = runner.matching("omarchy-notification-send")
    assert len(cards) == 1
    assert cards[0][:7] == [
        "omarchy-notification-send",
        "--app-name",
        "hd",
        "-u",
        "critical",
        title,
        f"proj · {title}",
    ]
    assert runner.matching("pw-play") == [["pw-play", MESSAGE]]
    assert runner.matching("hyprctl", "dispatch") == []
    assert_clean(runner)


def test_r1_player_timeout_retains_card_success_without_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = FakeRunner()
    runner.play_exc = "timeout"
    install(monkeypatch, runner)
    assert omarchy.main(list(DONE_ARGS)) == 0
    assert len(runner.matching("omarchy-notification-send")) == 1
    assert runner.matching("pw-play") == [["pw-play", COMPLETE]]
    assert_clean(runner)


def test_r1_failed_card_nonzero_and_no_audio(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = FakeRunner()
    runner.card_rc = 1
    install(monkeypatch, runner)
    assert omarchy.main(list(DONE_ARGS)) == 1
    assert len(runner.matching("omarchy-notification-send")) == 1
    assert runner.matching("pactl") == []
    assert runner.matching("pw-play") == []
    assert runner.matching("omarchy-shell") == [["omarchy-shell", "notifications", "isDnd"]]


@pytest.mark.parametrize(
    ("outcomes", "exc"),
    [
        ([(0, "on\n")], None),
        ([(0, "unknown\n")], None),
        ([(0, "")], None),
        ([(1, "off\n")], None),
        ([(0, "off\n")], "timeout"),
        ([(0, "off\n")], "oserror"),
    ],
)
def test_r1_dnd_on_unknown_or_error_no_send_or_audio(
    monkeypatch: pytest.MonkeyPatch, outcomes: list[tuple[int, str]], exc: str | None
) -> None:
    runner = FakeRunner()
    runner.dnd_outcomes = list(outcomes)
    runner.dnd_exc = exc
    install(monkeypatch, runner)
    assert omarchy.main(list(DONE_ARGS)) == 1
    assert runner.argvs() == [["omarchy-shell", "notifications", "isDnd"]]


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("HERDR_ENV", "1"),
        ("HERDR_PANE_ID", "w1:p1"),
        ("HD_WORKER", "1"),
        ("HD_NOTIFY", "off"),
        ("HD_NOTIFY", "0"),
        ("HD_NOTIFY", " FALSE "),
    ],
)
def test_r1_env_blocks_no_send(monkeypatch: pytest.MonkeyPatch, name: str, value: str) -> None:
    runner = FakeRunner()
    install(monkeypatch, runner)
    monkeypatch.setenv(name, value)
    assert omarchy.main(list(DONE_ARGS)) == 1
    assert runner.calls == []


def test_r1_nonlinux_no_send(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = FakeRunner()
    install(monkeypatch, runner)
    monkeypatch.setattr(sys, "platform", "darwin")
    assert omarchy.main(list(DONE_ARGS)) == 1
    assert runner.calls == []


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["notify-send"],
        ["evil", "-a", "hd", "-u", "normal", "Done", "body"],
        ["notify-send", "-a", "other", "-u", "normal", "Done", "body"],
        ["notify-send", "-u", "normal", "-a", "hd", "Done", "body"],
        ["notify-send", "-a", "hd", "-u", "critical", "Done", "body"],
        ["notify-send", "-a", "hd", "-u", "normal", "Needs decision", "body"],
        ["notify-send", "-a", "hd", "-u", "normal", "Working", "body"],
        ["notify-send", "-a", "hd", "-u", "normal", "Done", "body", "extra"],
        ["notify-send", "-a", "hd", "-u", "normal", "Done", ""],
        ["notify-send", "-a", "hd", "-u", "normal", "Done", "x" * 257],
        ["notify-send", "-a", "hd", "-u", "normal", "Done", "two\nlines"],
        ["notify-send", "-a", "hd", "-u", "normal", "Done", "tab\there"],
        ["notify-send", "-a", "hd", "-u", "normal", "Done", "bad\x7fhere"],
        ["notify-send", "-a", "hd", "-u", "normal", "Done", "bad\u2028here"],
        ["notify-send", "-a", "hd", "-u", "normal", "Done", "-body"],
    ],
)
def test_r1_invalid_argv_no_send(monkeypatch: pytest.MonkeyPatch, args: list[str]) -> None:
    runner = FakeRunner()
    install(monkeypatch, runner)
    assert omarchy.main(list(args)) == 1
    assert runner.calls == []


@pytest.mark.parametrize(
    ("mute_stdout", "mute_rc", "mute_exc", "dnd"),
    [
        ("Mute: yes\n", 0, None, [(0, "off\n")]),
        ("Mute: no\n", 1, None, [(0, "off\n")]),
        ("garbage\n", 0, None, [(0, "off\n")]),
        ("Mute: no\n", 0, "timeout", [(0, "off\n")]),
        ("Mute: no\n", 0, None, [(0, "off\n"), (0, "on\n")]),
        ("Mute: no\n", 0, None, [(0, "off\n"), (1, "off\n")]),
    ],
)
def test_r1_sink_muted_unknown_or_dnd_changed_card_only(
    monkeypatch: pytest.MonkeyPatch,
    mute_stdout: str,
    mute_rc: int,
    mute_exc: str | None,
    dnd: list[tuple[int, str]],
) -> None:
    runner = FakeRunner()
    runner.mute_stdout = mute_stdout
    runner.mute_rc = mute_rc
    runner.mute_exc = mute_exc
    runner.dnd_outcomes = list(dnd)
    install(monkeypatch, runner)
    assert omarchy.main(list(DONE_ARGS)) == 0
    assert len(runner.matching("omarchy-notification-send")) == 1
    assert runner.matching("pw-play") == []
    assert_clean(runner)


def test_r2_proc_stat_parser_comm_with_spaces_and_paren() -> None:
    text = stat_text(123, "my ) weird proc", 456, 7890)
    assert omarchy._parse_stat(text, 123) == (456, 7890)
    assert omarchy._parse_stat(text, 124) is None
    assert omarchy._parse_stat("123 no paren", 123) is None
    assert omarchy._parse_stat("123 (x) S 1", 123) is None


@pytest.mark.parametrize(
    "scenario",
    [
        "missing",
        "shared",
        "unmapped",
        "wrong_pid",
        "uppercase",
        "long_address",
        "rc",
        "not_json",
        "not_list",
    ],
)
def test_r2_send_ambiguous_client_card_without_callback(
    monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    runner = FakeRunner()
    runner.mute_stdout = "Mute: yes\n"
    if scenario == "missing":
        runner.clients_stdout = "[]"
    elif scenario == "shared":
        runner.clients_stdout = json.dumps([client(address="0x1111"), client(address="0x2222")])
    elif scenario == "unmapped":
        runner.clients_stdout = json.dumps([client(mapped=False)])
    elif scenario == "wrong_pid":
        runner.clients_stdout = json.dumps([client(pid=999)])
    elif scenario == "uppercase":
        runner.clients_stdout = json.dumps([client(address="0xABC123")])
    elif scenario == "long_address":
        runner.clients_stdout = json.dumps([client(address="0x" + "a" * 17)])
    elif scenario == "rc":
        runner.clients_rc = 1
    elif scenario == "not_json":
        runner.clients_stdout = "nope"
    elif scenario == "not_list":
        runner.clients_stdout = json.dumps({"pid": FOOT_PID})
    install(monkeypatch, runner)
    assert omarchy.main(list(DONE_ARGS)) == 0
    cards = runner.matching("omarchy-notification-send")
    assert cards == [
        [
            "omarchy-notification-send",
            "--app-name",
            "hd",
            "-u",
            "normal",
            "Done",
            "proj · Done",
        ]
    ]


@pytest.mark.parametrize("scenario", ["no_lead_before_foot", "no_foot"])
def test_r2_send_without_lead_or_foot_omits_callback(
    monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    runner = FakeRunner()
    runner.mute_stdout = "Mute: yes\n"
    proc = Proc()
    if scenario == "no_lead_before_foot":
        proc.add(OWN_PID, "python", SHELL_PID, 900, "python3")
        proc.add(SHELL_PID, "-bash", FOOT_PID, 1002, "bash")
        proc.add(FOOT_PID, "foot", 104, FOOT_START, "foot")
        proc.add(104, "node", 1, 1004, "node")
        proc.add(1, "init", 0, 1, "systemd")
    else:
        proc.add(OWN_PID, "python", LEAD_PID, 900, "python3")
        proc.add(LEAD_PID, "node", SHELL_PID, LEAD_START, "node")
        proc.add(SHELL_PID, "-bash", 1, 1002, "bash")
        proc.add(1, "init", 0, 1, "systemd")
    install(monkeypatch, runner, proc)
    assert omarchy.main(list(DONE_ARGS)) == 0
    cards = runner.matching("omarchy-notification-send")
    assert len(cards) == 1
    assert "--exec" not in cards[0]


def test_r2_focus_only_callback_dispatches_exact_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = FakeRunner()
    install(monkeypatch, runner)
    assert omarchy.main(list(FOCUS_ARGS)) == 0
    assert runner.argvs() == [
        ["hyprctl", "clients", "-j"],
        ["hyprctl", "dispatch", 'hl.dsp.focus({ window = "address:0xabc123" })'],
    ]
    assert_clean(runner)


@pytest.mark.parametrize(
    "scenario",
    [
        "lead_start_changed",
        "dead_lead",
        "lead_exe_changed",
        "lost_ancestry",
        "foot_start_changed",
        "foot_exe_changed",
    ],
)
def test_r2_focus_stale_or_lost_ancestry_no_dispatch(
    monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    runner = FakeRunner()
    proc = default_proc()
    args = list(FOCUS_ARGS)
    if scenario == "lead_start_changed":
        args[2] = "9999"
    elif scenario == "dead_lead":
        proc.remove(LEAD_PID)
    elif scenario == "lead_exe_changed":
        proc.exes[LEAD_PID] = "bash"
    elif scenario == "lost_ancestry":
        proc.add(LEAD_PID, "node", 1, LEAD_START, "node")
    elif scenario == "foot_start_changed":
        args[4] = "9999"
    elif scenario == "foot_exe_changed":
        proc.exes[FOOT_PID] = "other"
    install(monkeypatch, runner, proc)
    assert omarchy.main(args) == 1
    assert runner.matching("hyprctl", "dispatch") == []


@pytest.mark.parametrize(
    "args",
    [
        ["focus"],
        ["focus", "101", "1001", "103", "1003"],
        ["focus", "101", "1001", "103", "1003", ADDRESS, "extra"],
        ["focus", "0", "1001", "103", "1003", ADDRESS],
        ["focus", "-101", "1001", "103", "1003", ADDRESS],
        ["focus", "+101", "1001", "103", "1003", ADDRESS],
        ["focus", "10x", "1001", "103", "1003", ADDRESS],
        ["focus", "", "1001", "103", "1003", ADDRESS],
        ["focus", " 101", "1001", "103", "1003", ADDRESS],
        ["focus", "101", "0", "103", "1003", ADDRESS],
        ["focus", "101", "1001", "abc", "1003", ADDRESS],
        ["focus", "101", "1001", "103", "1003", "0xABC123"],
        ["focus", "101", "1001", "103", "1003", "0Xabc123"],
        ["focus", "101", "1001", "103", "1003", "0x"],
        ["focus", "101", "1001", "103", "1003", "0x" + "a" * 17],
        ["focus", "101", "1001", "103", "1003", '0xabc") } evil'],
    ],
)
def test_r2_focus_invalid_tokens_no_dispatch(
    monkeypatch: pytest.MonkeyPatch, args: list[str]
) -> None:
    runner = FakeRunner()
    install(monkeypatch, runner)
    assert omarchy.main(list(args)) == 1
    assert runner.calls == []


@pytest.mark.parametrize("scenario", ["shared", "unmapped", "changed", "missing", "rc", "not_json"])
def test_r2_focus_ambiguous_or_changed_client_no_dispatch(
    monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    runner = FakeRunner()
    if scenario == "shared":
        runner.clients_stdout = json.dumps([client(address=ADDRESS), client(address="0x2222")])
    elif scenario == "unmapped":
        runner.clients_stdout = json.dumps([client(mapped=False)])
    elif scenario == "changed":
        runner.clients_stdout = json.dumps([client(address="0x9999")])
    elif scenario == "missing":
        runner.clients_stdout = json.dumps([client(pid=999)])
    elif scenario == "rc":
        runner.clients_rc = 1
    elif scenario == "not_json":
        runner.clients_stdout = "nope"
    install(monkeypatch, runner)
    assert omarchy.main(list(FOCUS_ARGS)) == 1
    assert runner.argvs() == [["hyprctl", "clients", "-j"]]


def test_r2_focus_dispatch_failure_and_timeout_nonzero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = FakeRunner()
    runner.dispatch_rc = 1
    install(monkeypatch, runner)
    assert omarchy.main(list(FOCUS_ARGS)) == 1
    assert len(runner.matching("hyprctl", "dispatch")) == 1

    runner2 = FakeRunner()
    runner2.dispatch_exc = "timeout"
    install(monkeypatch, runner2)
    assert omarchy.main(list(FOCUS_ARGS)) == 1
    assert len(runner2.matching("hyprctl", "dispatch")) == 1


def nested_unreadable_proc() -> Proc:
    proc = Proc()
    proc.add(OWN_PID, "python", LEAD_PID, 900, "python3")
    proc.add(LEAD_PID, "node", SHELL_PID, LEAD_START, "node")
    proc.add(SHELL_PID, "foot", FOOT_PID, 1002, "foot")
    proc.exes.pop(SHELL_PID)
    proc.add(FOOT_PID, "foot", 1, FOOT_START, "foot")
    proc.add(1, "init", 0, 1, "systemd")
    return proc


def test_r2_send_unreadable_inner_foot_no_callback(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = FakeRunner()
    runner.mute_stdout = "Mute: yes\n"
    install(monkeypatch, runner, nested_unreadable_proc())
    assert omarchy.main(list(DONE_ARGS)) == 0
    cards = runner.matching("omarchy-notification-send")
    assert len(cards) == 1
    assert "--exec" not in cards[0]
    assert runner.matching("hyprctl", "clients") == []


def test_r2_focus_unreadable_inner_foot_no_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = FakeRunner()
    install(monkeypatch, runner, nested_unreadable_proc())
    assert omarchy.main(list(FOCUS_ARGS)) == 1
    assert runner.matching("hyprctl", "dispatch") == []
    assert runner.calls == []


def test_r2_focus_lead_dies_during_client_query_no_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = FakeRunner()
    proc = install(monkeypatch, runner)

    def dying_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        result = runner.run(argv, **kwargs)
        if argv == ["hyprctl", "clients", "-j"]:
            proc.remove(LEAD_PID)
        return result

    monkeypatch.setattr(subprocess, "run", dying_run)
    assert omarchy.main(list(FOCUS_ARGS)) == 1
    assert runner.argvs() == [["hyprctl", "clients", "-j"]]
    assert runner.matching("hyprctl", "dispatch") == []
