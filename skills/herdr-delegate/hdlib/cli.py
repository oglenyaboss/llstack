from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import NoReturn

from . import brief as briefs
from . import env as hd_env
from . import inspect as inspector
from . import spawn, wt
from .errors import HdError
from .herdr import HerdrClient, SubprocessHerdr
from .zcode import ZCodeExecutor
from .zcode_iface import ZCodeAdapter

USAGE = (
    "\n".join(
        [
            "hd spawn <name> <slot> [--agent pi|codex|zcode] [--cwd DIR | --wt NAME] [--model M]"
            " [--thinking T] [--session FILE]",
            "hd ask <name> <brief | @file> [--timeout MS] [--no-wait]",
            "hd wait [--any] <name...> [--timeout MS]",
            "hd validate <brief-file>",
            "hd result <name>",
            "hd diff <name> [git diff args]",
            "hd peek <name> [lines]",
            "hd ls",
            "hd stop <name>",
            "hd resume <name> [--cwd DIR] [--model M] [--thinking T]",
            "hd note <name> <text>",
            "hd friction <text>",
            "hd notify  (JSON event on stdin)",
            "hd status [--all] [--json]",
            "hd wt create <name> [--base REF] [--branch BRANCH] [--path DIR] [--no-setup]",
            "hd wt setup <name>",
            "hd wt ls",
            "hd wt rm <name> [options]",
            "",
            "slots: config $HD_CONFIG or ~/.config/hd/config.json; built in:"
            " sidekick worker scout reviewer researcher",
        ]
    )
    + "\n"
)

CommandHandler = Callable[[Sequence[str], HerdrClient, ZCodeAdapter], str]

SPAWN_FLAGS = ("--agent", "--cwd", "--wt", "--model", "--thinking", "--session")
RESUME_FLAGS = ("--cwd", "--model", "--thinking")


def usage() -> NoReturn:
    sys.stdout.write(USAGE)
    raise SystemExit(2)


def _one(arguments: Sequence[str]) -> str:
    if not arguments or not arguments[0]:
        usage()
    return arguments[0]


def _flags(arguments: Sequence[str], allowed: Sequence[str]) -> dict[str, str]:
    values: dict[str, str] = {}
    index = 0
    while index < len(arguments):
        flag = arguments[index]
        if flag not in allowed or index + 1 >= len(arguments):
            usage()
        values[flag[2:]] = arguments[index + 1]
        index += 2
    return values


def _spawn(arguments: Sequence[str], *, client: HerdrClient, zcode: ZCodeAdapter) -> str:
    if len(arguments) < 2 or not arguments[0] or not arguments[1]:
        usage()
    options = _flags(arguments[2:], SPAWN_FLAGS)
    return spawn.cmd_spawn(
        arguments[0],
        arguments[1],
        client=client,
        zcode=zcode,
        agent=options.get("agent"),
        cwd=options.get("cwd"),
        worktree=options.get("wt"),
        model=options.get("model"),
        thinking=options.get("thinking"),
        session=options.get("session"),
    )


def _resume(arguments: Sequence[str], *, client: HerdrClient, zcode: ZCodeAdapter) -> str:
    if not arguments or not arguments[0]:
        usage()
    options = _flags(arguments[1:], RESUME_FLAGS)
    return spawn.cmd_resume(
        arguments[0],
        client=client,
        zcode=zcode,
        cwd=options.get("cwd"),
        model=options.get("model"),
        thinking=options.get("thinking"),
    )


def _peek(arguments: Sequence[str], *, client: HerdrClient) -> str:
    if not arguments or not arguments[0]:
        usage()
    lines = 40
    if len(arguments) > 1:
        if not arguments[1].isdigit():
            usage()
        lines = int(arguments[1])
    return inspector.cmd_peek(arguments[0], lines, client=client)


def _validate(arguments: Sequence[str]) -> None:
    if len(arguments) != 1 or not arguments[0]:
        usage()
    target = arguments[0]
    try:
        brief = Path(target).read_text(encoding="utf-8").rstrip("\n")
    except UnicodeDecodeError:
        raise HdError(f"cannot read brief {target}: not valid UTF-8") from None
    except OSError as error:
        raise HdError(f"cannot read brief {target}: {error.strerror or error}") from None
    briefs.validate_worker_brief(brief, briefs.extract_check(brief))


def dispatch(
    argv: Sequence[str],
    *,
    client: HerdrClient,
    zcode: ZCodeAdapter,
    ask: CommandHandler,
    wait: CommandHandler,
) -> str | subprocess.CompletedProcess[bytes]:
    if not argv:
        usage()
    command = argv[0]
    arguments = argv[1:]
    if command == "wt":
        if not arguments:
            usage()
        sub, rest = arguments[0], arguments[1:]
        if sub == "ls" and not rest:
            return wt.cmd_ls(client=client)
        if sub == "create" and rest and rest[0] and not rest[0].startswith("--"):
            flags = list(rest[1:])
            no_setup = "--no-setup" in flags
            if flags.count("--no-setup") > 1:
                usage()
            if no_setup:
                flags.remove("--no-setup")
            if any(value.startswith("--") for value in flags[1::2]):
                usage()
            options = _flags(flags, ("--base", "--branch", "--path"))
            return wt.cmd_create(
                rest[0],
                base=options.get("base"),
                branch=options.get("branch"),
                path=options.get("path"),
                no_setup=no_setup,
            )
        if sub == "setup" and len(rest) == 1 and rest[0] and not rest[0].startswith("--"):
            return wt.cmd_setup(rest[0])
        if sub == "rm" and rest and rest[0] and not rest[0].startswith("--"):
            flags = list(rest[1:])
            if any(flag not in ("--force", "--delete-branch") for flag in flags) or len(
                set(flags)
            ) != len(flags):
                usage()
            return wt.cmd_rm(
                rest[0],
                force="--force" in flags,
                delete_branch="--delete-branch" in flags,
                client=client,
            )
        usage()
    if command == "spawn":
        return _spawn(arguments, client=client, zcode=zcode)
    if command == "ask":
        return ask(arguments, client, zcode)
    if command == "wait":
        return wait(arguments, client, zcode)
    if command == "result":
        return inspector.print_result(_one(arguments), client=client, zcode=zcode)
    if command == "diff":
        if not arguments or not arguments[0]:
            usage()
        return inspector.cmd_diff(arguments[0], *arguments[1:])
    if command == "peek":
        return _peek(arguments, client=client)
    if command == "ls":
        return inspector.cmd_ls(client=client)
    if command == "stop":
        return spawn.cmd_stop(_one(arguments), client=client, zcode=zcode)
    if command == "resume":
        return _resume(arguments, client=client, zcode=zcode)
    if command == "note":
        if len(arguments) < 2 or not arguments[0] or not arguments[1]:
            usage()
        return inspector.cmd_note(arguments[0], arguments[1])
    if command == "notify":
        if arguments:
            usage()
        from . import notify as notify_module

        result = notify_module.cmd_notify(sys.stdin.read(), client=client)
        return json.dumps(result, separators=(",", ":"), sort_keys=True)
    if command == "status":
        from . import notify as notify_module

        show_all = False
        as_json = False
        for flag in arguments:
            if flag == "--all" and not show_all:
                show_all = True
            elif flag == "--json" and not as_json:
                as_json = True
            else:
                usage()
        record = notify_module.status(all=show_all)
        if as_json:
            return json.dumps(record, separators=(",", ":"), sort_keys=True)
        return notify_module.format_status(record)
    if command == "friction":
        if len(arguments) != 1 or not arguments[0].strip():
            usage()
        return inspector.cmd_friction(arguments[0])
    usage()


def main(
    argv: Sequence[str] | None = None,
    *,
    client: HerdrClient | None = None,
    zcode: ZCodeAdapter | None = None,
    ask: CommandHandler | None = None,
    wait: CommandHandler | None = None,
) -> None:
    arguments = sys.argv[1:] if argv is None else list(argv)
    try:
        if arguments[:1] == ["validate"]:
            _validate(arguments[1:])
            return
        if ask is None or wait is None:
            from . import ask as ask_module
            from . import wait as wait_module

            if ask is None:
                ask = ask_module.cmd_ask
            if wait is None:
                wait = wait_module.cmd_wait
        active_client = SubprocessHerdr() if client is None else client
        active_zcode = ZCodeExecutor(client=active_client) if zcode is None else zcode
        if client is None:
            standalone_notify = (
                arguments[:1] in (["notify"], ["status"])
                and hd_env.environment().get("HERDR_ENV") != "1"
            )
            if not standalone_notify:
                hd_env.require_herdr_env()
            pane = hd_env.pane_id()
            if not standalone_notify and not hd_env.in_own_pane(pane, active_client):
                raise HdError(
                    f"HERDR_PANE_ID={pane} is not this process's pane:"
                    " run hd from the pane that owns its agents"
                )
        output = dispatch(
            arguments,
            client=active_client,
            zcode=active_zcode,
            ask=ask,
            wait=wait,
        )
    except HdError as error:
        print(f"hd: {error}", file=sys.stderr)
        raise SystemExit(1) from None
    if isinstance(output, subprocess.CompletedProcess):
        sys.stdout.buffer.write(output.stdout)
        sys.stderr.buffer.write(output.stderr)
        status = output.returncode
        if status:
            raise SystemExit(128 - status if status < 0 else status)
    elif output:
        sys.stdout.write(output if output.endswith("\n") else output + "\n")
