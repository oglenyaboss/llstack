#!/usr/bin/env sh
[ -n "${HC_TERMINAL_ID:-}" ] || [ "${HERDR_ENV:-}" = 1 ] || [ -n "${HD_SESSION:-}" ] || exit 0
dir="$(cd "$(dirname "$0")" && pwd)"
agents="$("$dir/hd" ls 2>/dev/null)" || exit 0
[ -n "$agents" ] || exit 0
printf 'herdr-delegate: you are the lead; these agents are still running (name role status ctx model):\n%s\n\n' "$agents"
cat "$dir/SKILL.md"
