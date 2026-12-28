from __future__ import annotations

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
from .pi_rpc import RpcTransport
from .transport import WorkerTransport

USAGE = (
    "\n".join(
        [
            "hd spawn <name> <slot> [--agent pi] [--cwd DIR | --wt NAME] [--model M]"
            " [--thinking T] [--session FILE] [--epic N] [--issue N]",
            "hd ask <name> <brief | @file> [--timeout MS] [--no-wait] [--json] [--pinned-reviewer]",
            "hd wait [--any] <name...> [--timeout MS]",
            "hd validate <brief-file>",
            "hd result <name> [--json [--ask-id ID]]",
            "hd diff <name> [git diff args]",
            "hd peek <name> [lines]",
            "hd ls",
            "hd stop <name>",
            "hd resume <name> [--cwd DIR] [--model M] [--thinking T]",
            "hd note <name> <text>",
            "hd friction <text> [--agent NAME] [--kind KIND]",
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

CommandHandler = Callable[[Sequence[str], WorkerTransport], str]

SPAWN_FLAGS = (
    "--agent",
    "--cwd",
    "--wt",
    "--model",
    "--thinking",
    "--session",
    "--epic",
    "--issue",
)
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


def _spawn(arguments: Sequence[str], *, transport: WorkerTransport) -> str:
    if len(arguments) < 2 or not arguments[0] or not arguments[1]:
        usage()
    options = _flags(arguments[2:], SPAWN_FLAGS)
    return spawn.cmd_spawn(
        arguments[0],
        arguments[1],
        transport=transport,
        agent=options.get("agent"),
        cwd=options.get("cwd"),
        worktree=options.get("wt"),
        model=options.get("model"),
        thinking=options.get("thinking"),
        session=options.get("session"),
        epic=options.get("epic"),
        issue=options.get("issue"),
    )


def _resume(arguments: Sequence[str], *, transport: WorkerTransport) -> str:
    if not arguments or not arguments[0]:
        usage()
    options = _flags(arguments[1:], RESUME_FLAGS)
    return spawn.cmd_resume(
        arguments[0],
        transport=transport,
        cwd=options.get("cwd"),
        model=options.get("model"),
        thinking=options.get("thinking"),
    )


def _peek(arguments: Sequence[str], *, transport: WorkerTransport) -> str:
    if not arguments or not arguments[0]:
        usage()
    lines = 40
    if len(arguments) > 1:
        if not arguments[1].isdigit():
            usage()
        lines = int(arguments[1])
    return inspector.cmd_peek(arguments[0], lines, transport=transport)


def _note(arguments: Sequence[str]) -> tuple[str, str]:
    if len(arguments) != 2 or not arguments[0].strip() or not arguments[1].strip():
        usage()
    return arguments[0], arguments[1]


def _friction(arguments: Sequence[str]) -> tuple[str, str | None, str | None]:
    positional: list[str] = []
    agent: str | None = None
    kind: str | None = None
    seen: set[str] = set()
    end_of_options = False
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        if not end_of_options and argument == "--":
            end_of_options = True
            index += 1
            continue
        if not end_of_options and argument in ("--agent", "--kind"):
            if argument in seen or index + 1 >= len(arguments):
                usage()
            value = arguments[index + 1]
            if not value.strip() or value.startswith("--"):
                usage()
            seen.add(argument)
            if argument == "--agent":
                agent = value
            else:
                kind = value
            index += 2
            continue
        if not end_of_options and argument.startswith("-") and argument != "-":
            usage()
        positional.append(argument)
        index += 1
    if len(positional) != 1 or not positional[0].strip():
        usage()
    return positional[0], agent, kind


def _result(arguments: Sequence[str], *, transport: WorkerTransport) -> str:
    if not arguments or not arguments[0]:
        usage()
    name = arguments[0]
    json_output = False
    ask_id: str | None = None
    index = 1
    while index < len(arguments):
        argument = arguments[index]
        if argument == "--json":
            if json_output:
                usage()
            json_output = True
            index += 1
        elif argument == "--ask-id":
            if ask_id is not None or index + 1 >= len(arguments) or not arguments[index + 1]:
                usage()
            ask_id = arguments[index + 1]
            index += 2
        else:
            usage()
    if ask_id is not None and not json_output:
        usage()
    if json_output:
        return inspector.cmd_result_json(name, ask_id=ask_id)
    return inspector.print_result(name, transport=transport)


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
    transport: WorkerTransport,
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
            return wt.cmd_ls(transport=transport)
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
                transport=transport,
            )
        usage()
    if command == "spawn":
        return _spawn(arguments, transport=transport)
    if command == "ask":
        return ask(arguments, transport)
    if command == "wait":
        return wait(arguments, transport)
    if command == "result":
        return _result(arguments, transport=transport)
    if command == "diff":
        if not arguments or not arguments[0]:
            usage()
        return inspector.cmd_diff(arguments[0], *arguments[1:])
    if command == "peek":
        return _peek(arguments, transport=transport)
    if command == "ls":
        return inspector.cmd_ls(transport=transport)
    if command == "stop":
        return spawn.cmd_stop(_one(arguments), transport=transport)
    if command == "resume":
        return _resume(arguments, transport=transport)
    if command == "note":
        name, text = _note(arguments)
        return inspector.cmd_note(name, text)
    if command == "friction":
        text, agent, kind = _friction(arguments)
        return inspector.cmd_friction(text, agent=agent, kind=kind)
    usage()


def main(
    argv: Sequence[str] | None = None,
    *,
    transport: WorkerTransport | None = None,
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
        active_transport = RpcTransport() if transport is None else transport
        if arguments[:1] == ["note"]:
            _note(arguments[1:])
        elif arguments[:1] == ["friction"]:
            _friction(arguments[1:])
        if arguments and arguments[0] == "wt":
            if len(arguments) > 1 and arguments[1] in ("create", "setup", "rm", "ls"):
                hd_env.session_dir_name()
        elif arguments:
            hd_env.run_dir()
        output = dispatch(
            arguments,
            transport=active_transport,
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
