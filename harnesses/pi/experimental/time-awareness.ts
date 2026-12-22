import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";
import { appendFileSync, mkdirSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";

export interface TimeAwarenessDeps {
	logDir?: string;
	now?: () => Date;
}

interface ContentBlock {
	type?: string;
	text?: string;
	[key: string]: unknown;
}

interface ToolResultEvent {
	toolName?: string;
	toolCallId?: string;
	parentToolCallId?: string;
	input?: Record<string, unknown>;
	content?: ContentBlock[];
	structuredContent?: unknown;
}

interface SessionEntry {
	type?: string;
	timestamp?: unknown;
	message?: { timestamp?: unknown; usage?: Record<string, unknown> };
}

const DEFAULT_LOG_DIR = join(homedir(), ".pi", "agent", "time-awareness-logs");
const MIN_CMD_MS = 10_000;
const NUDGE_CMD_MS = 60_000;
const NUDGE_THROTTLE_MS = 5 * 60_000;
const GAP_THRESHOLD_MS = 30 * 60_000;
const HD_WAIT_OR_ASK = /^(?:[A-Za-z_][A-Za-z0-9_]*=(?:"[^"]*"|'[^']*'|\S*)\s+)*["']?(?:\S*\/)?(?:hd|\$HD|\$\{HD\})["']?\s+(?:wait|ask)\b/;

function asRecord(value: unknown): Record<string, unknown> | null {
	return value && typeof value === "object" ? (value as Record<string, unknown>) : null;
}

function formatDuration(ms: number): string {
	const totalSec = Math.max(0, Math.round(ms / 1000));
	if (totalSec < 60) return `${totalSec}s`;
	if (totalSec < 3600) {
		const minutes = Math.floor(totalSec / 60);
		const seconds = totalSec % 60;
		return `${minutes}m${String(seconds).padStart(2, "0")}s`;
	}
	const hours = Math.floor(totalSec / 3600);
	const minutes = Math.floor((totalSec % 3600) / 60);
	return `${hours}h${String(minutes).padStart(2, "0")}m`;
}

function formatUtc(date: Date): string {
	const year = String(date.getUTCFullYear()).padStart(4, "0");
	const month = String(date.getUTCMonth() + 1).padStart(2, "0");
	const day = String(date.getUTCDate()).padStart(2, "0");
	const hours = String(date.getUTCHours()).padStart(2, "0");
	const minutes = String(date.getUTCMinutes()).padStart(2, "0");
	return `${year}-${month}-${day} ${hours}:${minutes} UTC`;
}

function shellSegments(command: string): string[] {
	const segments: string[] = [];
	let current = "";
	let quote: string | null = null;
	for (let i = 0; i < command.length; i++) {
		const ch = command[i];
		if (quote !== null) {
			current += ch;
			if (ch === "\\" && quote === '"' && i + 1 < command.length) {
				current += command[++i];
			} else if (ch === quote) {
				quote = null;
			}
			continue;
		}
		if (ch === "'" || ch === '"') {
			quote = ch;
			current += ch;
			continue;
		}
		if (ch === "\\" && i + 1 < command.length) {
			current += ch + command[++i];
			continue;
		}
		if (ch === "#" && (i === 0 || /[\s;&|(]/.test(command[i - 1]))) {
			while (i < command.length && command[i] !== "\n") i++;
			segments.push(current);
			current = "";
			continue;
		}
		if (ch === "\n" || ch === ";" || ch === "|" || ch === "&" || ch === "(") {
			segments.push(current);
			current = "";
			continue;
		}
		current += ch;
	}
	segments.push(current);
	return segments;
}

function isHdWaitOrAsk(command: string): boolean {
	for (const segment of shellSegments(command)) {
		if (HD_WAIT_OR_ASK.test(segment.trim())) return true;
	}
	return false;
}

function parseTimestamp(value: unknown): number | null {
	if (typeof value === "number") return Number.isFinite(value) ? value : null;
	if (typeof value === "string") {
		const parsed = Date.parse(value);
		return Number.isFinite(parsed) ? parsed : null;
	}
	return null;
}

function latestEntryTimestampMs(entries: unknown[]): number | null {
	let latest: number | null = null;
	for (const entry of entries) {
		const record = asRecord(entry) as SessionEntry | null;
		if (!record || record.type !== "message") continue;
		const candidates = [parseTimestamp(record.timestamp), parseTimestamp(record.message?.timestamp)];
		for (const ts of candidates) {
			if (ts !== null && (latest === null || ts > latest)) latest = ts;
		}
	}
	return latest;
}

function cacheHitPctFromUsage(usage: unknown): number | null {
	const u = asRecord(usage);
	if (!u) return null;
	const input = Number(u.input ?? 0) || 0;
	const cacheRead = Number(u.cacheRead ?? 0) || 0;
	const cacheWrite = Number(u.cacheWrite ?? 0) || 0;
	const total = input + cacheRead + cacheWrite;
	if (total <= 0) return null;
	return Math.round((cacheRead / total) * 100);
}

function modelLabel(ctx: ExtensionContext): string | null {
	const model = ctx.model as { id?: string; provider?: string } | undefined;
	if (!model) return null;
	if (model.provider && model.id) return `${model.provider}/${model.id}`;
	return model.id ?? null;
}

export function createTimeAwarenessExtension(deps: TimeAwarenessDeps = {}) {
	return (pi: ExtensionAPI): void => {
		const logDir = deps.logDir ?? DEFAULT_LOG_DIR;
		const now = deps.now ?? (() => new Date());
		let sessionId = "unknown";
		let sessionFile = "";
		let runStartMs: number | null = null;
		let lastNudgeMs: number | null = null;
		let pendingGapMs: number | null = null;
		let lastActivityMs: number | null = null;
		let lastCacheHitPct: number | null = null;
		let logDirReady = false;
		const toolStarts = new Map<string, number>();

		function writeInjection(record: Record<string, unknown>, targetSessionId: string): void {
			try {
				if (!logDirReady) {
					mkdirSync(logDir, { recursive: true });
					logDirReady = true;
				}
				const safeId = targetSessionId.replace(/[^a-zA-Z0-9._-]/g, "_") || "unknown";
				appendFileSync(join(logDir, `${safeId}.jsonl`), `${JSON.stringify(record)}\n`, "utf8");
			} catch {
				return;
			}
		}

		function sessionEntries(ctx: ExtensionContext): unknown[] {
			const manager = ctx.sessionManager as unknown as {
				getBranch?: () => unknown[];
				getEntries?: () => unknown[];
			};
			try {
				if (typeof manager.getBranch === "function") {
					const branch = manager.getBranch();
					return Array.isArray(branch) ? branch : [];
				}
				if (typeof manager.getEntries === "function") {
					const entries = manager.getEntries();
					if (Array.isArray(entries)) return entries;
				}
			} catch {
				return [];
			}
			return [];
		}

		function resetSession(ctx: ExtensionContext): void {
			sessionId = ctx.sessionManager.getSessionId?.() || "unknown";
			sessionFile = ctx.sessionManager.getSessionFile?.() ?? "";
			lastActivityMs = latestEntryTimestampMs(sessionEntries(ctx));
			runStartMs = null;
			lastNudgeMs = null;
			pendingGapMs = null;
			toolStarts.clear();
		}

		pi.on("session_start", (_event, ctx) => {
			resetSession(ctx);
		});

		pi.on("session_tree", (_event, ctx) => {
			resetSession(ctx);
		});

		pi.on("agent_start", () => {
			const nowMs = now().getTime();
			runStartMs = nowMs;
			lastNudgeMs = null;
			pendingGapMs =
				lastActivityMs !== null && nowMs - lastActivityMs >= GAP_THRESHOLD_MS
					? nowMs - lastActivityMs
					: null;
		});

		pi.on("turn_end", (event) => {
			lastActivityMs = now().getTime();
			const message = asRecord((event as { message?: unknown }).message);
			const pct = cacheHitPctFromUsage(message?.usage);
			if (pct !== null) lastCacheHitPct = pct;
		});

		pi.on("agent_end", () => {
			lastActivityMs = now().getTime();
		});

		pi.on("agent_settled", () => {
			lastActivityMs = now().getTime();
		});

		pi.on("message_end", (event) => {
			const message = asRecord((event as { message?: unknown }).message);
			const pct = cacheHitPctFromUsage(message?.usage);
			if (pct !== null) lastCacheHitPct = pct;
		});

		pi.on("tool_execution_start", (event) => {
			const e = event as unknown as { toolCallId?: string };
			if (e.toolCallId) toolStarts.set(e.toolCallId, now().getTime());
		});

		pi.on("tool_execution_end", (event) => {
			const e = event as unknown as { toolCallId?: string };
			if (e.toolCallId) toolStarts.delete(e.toolCallId);
		});

		pi.on("tool_result", (event, ctx) => {
			const e = event as unknown as ToolResultEvent;
			if (e.parentToolCallId) return;
			const nowDate = now();
			const nowMs = nowDate.getTime();
			const toolName = e.toolName ?? "";
			const isBash = toolName === "bash";
			const toolCallId = e.toolCallId ?? "";
			const input = asRecord(e.input) ?? {};
			const command = typeof input.command === "string" ? input.command : "";
			const startMs = toolCallId ? toolStarts.get(toolCallId) : undefined;
			if (toolCallId) toolStarts.delete(toolCallId);

			let cmdMs: number | null = null;
			if (isBash) {
				const structured = asRecord(e.structuredContent);
				const wall = structured?.wall_time_seconds;
				if (typeof wall === "number" && Number.isFinite(wall) && wall >= 0) {
					cmdMs = Math.round(wall * 1000);
				} else if (startMs !== undefined) {
					cmdMs = Math.max(0, nowMs - startMs);
				}
			}

			const slowBash = isBash && cmdMs !== null && cmdMs >= MIN_CMD_MS;
			const gapMs = pendingGapMs;
			if (!slowBash && gapMs === null) return;

			const elapsedMs =
				runStartMs !== null
					? Math.max(0, nowMs - runStartMs)
					: startMs !== undefined
						? Math.max(0, nowMs - startMs)
						: cmdMs !== null
							? Math.max(0, cmdMs)
							: 0;
			const runElapsedMs = isBash && cmdMs !== null ? Math.max(cmdMs, elapsedMs) : elapsedMs;

			let suffix = "";
			if (slowBash && gapMs !== null) {
				suffix = `\n[time: cmd ${formatDuration(cmdMs ?? 0)} | run ${formatDuration(runElapsedMs)} | gap ${formatDuration(gapMs)} | ${formatUtc(nowDate)}]`;
			} else if (slowBash) {
				suffix = `\n[time: cmd ${formatDuration(cmdMs ?? 0)} | run ${formatDuration(runElapsedMs)}]`;
			} else if (gapMs !== null) {
				suffix = `\n[time: gap ${formatDuration(gapMs)} | ${formatUtc(nowDate)}]`;
			}

			const isHdWait = isBash && isHdWaitOrAsk(command);
			let nudgeSent = false;
			if (
				isBash &&
				cmdMs !== null &&
				cmdMs >= NUDGE_CMD_MS &&
				!isHdWait &&
				(lastNudgeMs === null || nowMs - lastNudgeMs >= NUDGE_THROTTLE_MS)
			) {
				suffix += `\nNote: this command took ${formatDuration(cmdMs)}. Keep all required checks, but consider whether the next step can run a narrower target, parallelize, diagnose why it is slow, or use background/explicit timeout.`;
				lastNudgeMs = nowMs;
				nudgeSent = true;
			}

			pendingGapMs = null;

			const nextContent = Array.isArray(e.content) ? [...e.content] : [];
			let appended = false;
			for (let i = nextContent.length - 1; i >= 0; i--) {
				const block = nextContent[i];
				if (block && typeof block === "object" && block.type === "text") {
					nextContent[i] = { ...block, text: `${typeof block.text === "string" ? block.text : ""}${suffix}` };
					appended = true;
					break;
				}
			}
			if (!appended) nextContent.push({ type: "text", text: suffix.trimStart() });

			const currentSessionId = ctx.sessionManager?.getSessionId?.() || sessionId;
			const currentSessionFile = ctx.sessionManager?.getSessionFile?.() || sessionFile;
			writeInjection(
				{
					ts: nowDate.toISOString(),
					sessionId: currentSessionId,
					event: "injected",
					isWorker: Boolean(process.env.HD_AGENT || process.env.HD_WORKTREE_NAME || (ctx as { mode?: string }).mode === "rpc" || currentSessionFile.includes("/pi-sessions/")),
					model: modelLabel(ctx),
					toolName,
					toolCallId,
					cmdMs,
					runElapsedMs,
					gapMs,
					hadExplicitTimeout: typeof input.timeout === "number" && Number.isFinite(input.timeout),
					isHdWait,
					nudgeSent,
					cacheHitPct: lastCacheHitPct,
				},
				currentSessionId,
			);

			const patch: Record<string, unknown> = { content: nextContent };
			if (e.structuredContent !== undefined) patch.structuredContent = e.structuredContent;
			return patch;
		});
	};
}

export default createTimeAwarenessExtension();
