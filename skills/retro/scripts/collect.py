#!/usr/bin/env python3
from __future__ import annotations

import argparse
import contextlib
import json
import shlex
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from retrolib import git_gh, metrics, sync  # noqa: E402
from retrolib.store import RetroStore, format_ts, parse_ts  # noqa: E402


def _parse_window(
    since_value: str | None, until_value: str | None, as_of_value: str | None
) -> tuple[datetime, datetime, datetime]:
    until_dt = parse_ts(until_value) or parse_ts(as_of_value) or datetime.now(timezone.utc)
    as_of_dt = parse_ts(as_of_value) or until_dt
    since_dt: datetime | None = None
    if since_value:
        text = since_value.strip()
        relative = text[:-1] if len(text) > 1 else text
        if text and text[-1:] in ("d", "h", "m", "s") and relative.isdigit():
            amount = int(relative)
            seconds = amount * {"d": 86400, "h": 3600, "m": 60, "s": 1}[text[-1]]
            since_dt = until_dt - timedelta(seconds=seconds)
    if since_dt is None:
        since_dt = parse_ts(since_value)
    if since_dt is None:
        since_dt = until_dt - timedelta(days=7)
    return since_dt, until_dt, as_of_dt


def _load_raw_config(config_value: str | None) -> dict[str, Any]:
    if not config_value:
        return {}
    path = Path(config_value).expanduser()
    if not path.is_file():
        return {}
    try:
        parsed: Any = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if isinstance(parsed, dict):
        return {str(k): v for k, v in parsed.items()}
    return {}


def _str_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(item) for item in value if item is not None and str(item) != ""]
    if isinstance(value, str) and value:
        return [value]
    return []


def _collector_cmd() -> str:
    return f"python3 {shlex.quote(str(Path(__file__).resolve()))}"


def _remotes_for_sync(cfg: dict[str, Any], cli_remotes: list[str]) -> list[dict[str, Any]]:
    remotes: list[dict[str, Any]] = []
    by_name: dict[str, dict[str, Any]] = {}
    for raw_remote in cfg.get("remotes") or []:
        normalized = sync._normalize_remote(raw_remote)
        remotes.append(normalized)
        name_key = str(normalized.get("name") or "")
        if name_key:
            by_name[name_key] = normalized
    for spec in cli_remotes:
        name = ""
        ssh = spec
        collector = ""
        if "=" in spec:
            name, remainder = spec.split("=", 1)
            ssh = remainder
            if ";" in remainder:
                ssh, collector = remainder.split(";", 1)
        existing = by_name.get(name) if name else None
        remote: dict[str, Any] = {
            "name": name or ssh,
            "ssh": ssh.strip(),
            "collector_cmd": collector.strip()
            or (str(existing.get("collector_cmd") or "") if existing else "")
            or _collector_cmd(),
        }
        if existing is not None:
            existing.update(remote)
        else:
            remotes.append(remote)
            if name:
                by_name[name] = remote
    for remote in remotes:
        if not str(remote.get("collector_cmd") or "").strip():
            remote["collector_cmd"] = _collector_cmd()
    return remotes


def _github_slugs(cfg: dict[str, Any], store: RetroStore) -> list[str]:
    raw = _load_raw_config(None)
    slugs: list[str] = []
    for key in ("github_repos", "repos", "repo_specs", "github", "slugs"):
        for item in _str_list(cfg.get(key) or raw.get(key)):
            if item not in slugs:
                slugs.append(item)
    try:
        rows = store.conn.execute(
            "SELECT repo_key FROM repo_checkouts ORDER BY repo_key"
        ).fetchall()
    except Exception:  # noqa: BLE001 - slugs are best-effort
        rows = []
    for row in rows:
        key = str(row[0])
        if key.count("/") == 1 and key not in slugs:
            slugs.append(key)
    return slugs


def _cmd_sync(args: argparse.Namespace) -> int:
    cfg = sync.load_config(args.config) if args.config else sync.load_config(None)
    if args.db:
        cfg = dict(cfg)
        cfg["db_path"] = str(Path(args.db).expanduser())
    cfg = dict(cfg)
    since_dt, until_dt, as_of_dt = _parse_window(args.since, args.until, None)
    lookback_dt: datetime | None = None
    if args.compare_prev:
        lookback_dt = since_dt - (until_dt - since_dt)
    store = RetroStore(cfg.get("db_path"))
    try:
        local_result = sync.sync_local(
            store,
            cfg,
            since_dt,
            lookback_since=lookback_dt,
        )
        remote_results: list[dict[str, Any]] = []
        for remote in _remotes_for_sync(cfg, list(args.remote or [])):
            try:
                result = sync.sync_remote(
                    store,
                    remote,
                    since_dt,
                    lookback_since=lookback_dt,
                    config=cfg,
                )
                remote_results.append(dict(result))
            except Exception as error:  # noqa: BLE001 - remote failure stays offline
                remote_results.append(
                    {
                        "status": "offline",
                        "host": str(remote.get("name") or ""),
                        "error": str(error),
                    }
                )
        if not args.no_git:
            with contextlib.suppress(Exception):
                git_gh.collect_git(
                    store.conn,
                    list(cfg.get("repo_roots") or []),
                    format_ts(lookback_dt or since_dt),
                    format_ts(until_dt),
                    as_of=format_ts(as_of_dt),
                    include_repos=list(cfg.get("include_repos") or []),
                    exclude_repos=list(cfg.get("exclude_repos") or []),
                )
        if not args.no_gh:
            with contextlib.suppress(Exception):
                slugs = _github_slugs(cfg, store)
                if slugs:
                    git_gh.collect_github(
                        store.conn,
                        slugs,
                        format_ts(lookback_dt or since_dt),
                        format_ts(until_dt),
                        include_repos=list(cfg.get("include_repos") or []),
                        exclude_repos=list(cfg.get("exclude_repos") or []),
                    )
        summary: dict[str, Any] = {
            "status": str(local_result.get("status") or "ok"),
            "since": format_ts(lookback_dt or since_dt),
            "until": format_ts(until_dt),
            "lookback_since": format_ts(lookback_dt) if lookback_dt else "",
            "counts": dict(local_result.get("counts") or {}),
            "sources": dict(local_result.get("sources") or {}),
            "remotes": remote_results,
        }
        print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
        return 0
    finally:
        store.close()


def _cmd_report(args: argparse.Namespace) -> int:
    since_dt, until_dt, as_of_dt = _parse_window(args.since, args.until, args.as_of)
    db_path = args.db or str(RetroStore.default_path())
    store = RetroStore(db_path)
    try:
        report = metrics.compute_report(
            store,
            format_ts(since_dt),
            format_ts(until_dt),
            as_of=format_ts(as_of_dt),
            compare_prev=bool(args.compare_prev),
        )
        if args.packet_out:
            max_bytes = int(args.max_packet_bytes or 262144)
            packet = metrics.build_packet(
                store,
                report,
                format_ts(since_dt),
                format_ts(until_dt),
                max_bytes=max_bytes,
            )
            packet_path = Path(args.packet_out).expanduser()
            packet_path.parent.mkdir(parents=True, exist_ok=True)
            packet_path.write_text(
                json.dumps(packet, ensure_ascii=False, separators=(",", ":"), sort_keys=True),
                encoding="utf-8",
            )
        if args.format == "json":
            print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
        else:
            sys.stdout.write(metrics.render_markdown(report))
        return 0
    finally:
        store.close()


def _cmd_export(args: argparse.Namespace) -> int:
    cfg = sync.load_config(args.config) if args.config else sync.load_config(None)
    if args.db:
        cfg = dict(cfg)
        cfg["db_path"] = str(Path(args.db).expanduser())
    host = args.host or str(cfg.get("host") or "")
    since_dt = parse_ts(args.since) if args.since else None
    lookback_dt = parse_ts(args.lookback_since) if args.lookback_since else None
    store = RetroStore(cfg.get("db_path"))
    try:
        sync.export_bundle(
            store,
            cfg,
            since=since_dt,
            lookback_since=lookback_dt,
            host=host or None,
            stream=sys.stdout,
        )
        return 0
    finally:
        store.close()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="collect.py")
    subparsers = parser.add_subparsers(dest="command", required=True)

    sync_parser = subparsers.add_parser("sync")
    sync_parser.add_argument("--since", default=None)
    sync_parser.add_argument("--until", default=None)
    sync_parser.add_argument("--compare-prev", action="store_true")
    sync_parser.add_argument("--remote", action="append", default=[])
    sync_parser.add_argument("--config", default=None)
    sync_parser.add_argument("--db", default=None)
    sync_parser.add_argument("--no-git", action="store_true")
    sync_parser.add_argument("--no-gh", action="store_true")
    sync_parser.set_defaults(func=_cmd_sync)

    report_parser = subparsers.add_parser("report")
    report_parser.add_argument("--since", default=None)
    report_parser.add_argument("--until", default=None)
    report_parser.add_argument("--as-of", default=None)
    report_parser.add_argument("--compare-prev", action="store_true")
    report_parser.add_argument("--format", choices=("md", "json"), default="md")
    report_parser.add_argument("--packet-out", default=None)
    report_parser.add_argument("--max-packet-bytes", type=int, default=262144)
    report_parser.add_argument("--db", default=None)
    report_parser.set_defaults(func=_cmd_report)

    export_parser = subparsers.add_parser("export")
    export_parser.add_argument("--since", default=None)
    export_parser.add_argument("--lookback-since", default=None)
    export_parser.add_argument("--host", default=None)
    export_parser.add_argument("--config", default=None)
    export_parser.add_argument("--db", default=None)
    export_parser.set_defaults(func=_cmd_export)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    func = getattr(args, "func", None)
    if func is None:
        parser.print_help()
        return 2
    return int(func(args))


if __name__ == "__main__":
    raise SystemExit(main())
