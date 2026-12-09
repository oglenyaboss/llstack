import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";
import { execFileSync } from "node:child_process";
import { existsSync, readFileSync, realpathSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const CUSTOM_TYPE = "herdr-on-compact";
const ROSTER_HEADER = "herdr-delegate: you are the lead; these agents are still running (name role status pane):";
const IDLE_HEADER = "herdr-delegate: you are the lead (no agents currently running). Keep following the delegation protocol below:";
const SKILL_USER_BLOCK = /^<skill name="herdr-delegate"(?:\s|>)/;
const SKILL_READ_PATH = /(?:^|[/\\])herdr-delegate[/\\]SKILL\.md$/;
const SKILL_TOOL_RESULT = /^---\r?\nname:\s*herdr-delegate\r?\n/m;
const SKILL_TOOL_RESULT_ESCAPED = /["']---(?:\\r)?\\nname:\s*herdr-delegate(?:\\r)?\\n/;
const SKILL_CODEMODE_READ = /\btools\s*\.\s*(?:read_file|read)\s*\(\s*\{[^}]*?\b(?:path|file_path)\s*:\s*(["'`])((?:\\.|(?!\1)[^\\])*?)\1/g;

export interface HerdrOnCompactDeps {
	env?: Record<string, string | undefined>;
	skillDir?: string | null;
	runHdLs?: (skillDir: string) => string;
	readSkill?: (skillDir: string) => string;
}

function asRecord(value: unknown): Record<string, unknown> | null {
	return value && typeof value === "object" ? (value as Record<string, unknown>) : null;
}

function textParts(value: unknown): string[] {
	if (typeof value === "string") return [value];
	if (!Array.isArray(value)) return [];
	const parts: string[] = [];
	for (const block of value) {
		const part = asRecord(block);
		if (part?.type === "text" && typeof part.text === "string") parts.push(part.text);
	}
	return parts;
}

function hasTextMatch(value: unknown, pattern: RegExp): boolean {
	return textParts(value).some((text) => pattern.test(text));
}

function isExactReadArguments(value: unknown): boolean {
	const args = asRecord(value);
	if (!args) return false;
	return [args.path, args.file_path].some(
		(candidate) => typeof candidate === "string" && SKILL_READ_PATH.test(candidate),
	);
}

function isCodemodeSkillRead(value: unknown): boolean {
	if (typeof value !== "string") return false;
	SKILL_CODEMODE_READ.lastIndex = 0;
	for (const match of value.matchAll(SKILL_CODEMODE_READ)) {
		const raw = match[2] ?? "";
		if (SKILL_READ_PATH.test(raw.replace(/\\([\\/])/g, "$1"))) return true;
	}
	return false;
}

export function isLeadSession(entries: unknown[]): boolean {
	for (const entry of entries) {
		const item = asRecord(entry);
		if (!item) continue;
		if (item.type === "custom_message" && item.customType === CUSTOM_TYPE) return true;
		const message = asRecord(item.message);
		if (!message) continue;
		if (message.role === "user" && hasTextMatch(message.content, SKILL_USER_BLOCK)) return true;
		if (message.role === "toolResult" && (hasTextMatch(message.content, SKILL_TOOL_RESULT) || hasTextMatch(message.content, SKILL_TOOL_RESULT_ESCAPED))) return true;
		if (message.role !== "assistant" || !Array.isArray(message.content)) continue;
		for (const block of message.content) {
			const part = asRecord(block);
			if (part?.type !== "toolCall") continue;
			if ((part.name === "read" || part.name === "read_file") && isExactReadArguments(part.arguments)) return true;
			if (part.name === "codemode" && isCodemodeSkillRead(asRecord(part.arguments)?.code)) return true;
		}
	}
	return false;
}

export function findSkillDir(candidates?: string[]): string | null {
	let dirs = candidates;
	if (!dirs) {
		try {
			dirs = [resolve(dirname(realpathSync(fileURLToPath(import.meta.url))), "../../../skills/herdr-delegate")];
		} catch {
			dirs = [];
		}
	}
	const fallback = join(homedir(), ".agents", "skills", "herdr-delegate");
	for (const dir of candidates ? dirs : [...dirs, fallback]) {
		try {
			if (existsSync(join(dir, "SKILL.md"))) return dir;
		} catch {
			continue;
		}
	}
	return null;
}

function defaultRunHdLs(skillDir: string): string {
	try {
		const output = execFileSync(join(skillDir, "hd"), ["ls"], {
			timeout: 3000,
			stdio: ["ignore", "pipe", "ignore"],
			encoding: "utf8",
		});
		return typeof output === "string" ? output.trim() : String(output ?? "").trim();
	} catch {
		return "";
	}
}

function defaultReadSkill(skillDir: string): string {
	try {
		return readFileSync(join(skillDir, "SKILL.md"), "utf8");
	} catch {
		return "";
	}
}

function safely<T>(action: () => T, fallback: T): T {
	try {
		return action();
	} catch {
		return fallback;
	}
}

function getSessionEntries(ctx: ExtensionContext): unknown[] {
	try {
		const manager = ctx.sessionManager as unknown as {
			getBranch?: () => unknown[];
			getEntries?: () => unknown[];
		};
		const entries = typeof manager.getBranch === "function" ? manager.getBranch() : manager.getEntries?.();
		return Array.isArray(entries) ? entries : [];
	} catch {
		return [];
	}
}

function latestCompaction(entries: unknown[]): Record<string, unknown> | null {
	for (let i = entries.length - 1; i >= 0; i--) {
		const entry = asRecord(entries[i]);
		if (entry?.type === "compaction") return entry;
	}
	return null;
}

function compactionKey(entries: unknown[], eventEntryId?: unknown, summaryMessage?: Record<string, unknown>): string | null {
	const entry = latestCompaction(entries);
	if (entry && typeof entry.id === "string" && entry.id) return `entry:${entry.id}`;
	if (typeof eventEntryId === "string" && eventEntryId) return `entry:${eventEntryId}`;
	if (summaryMessage && typeof summaryMessage.summary === "string") {
		return `msg:${String(summaryMessage.timestamp ?? "")}:${summaryMessage.summary.slice(0, 128)}`;
	}
	return null;
}

function isHerdrContextMessage(value: unknown): boolean {
	const message = asRecord(value);
	if (!message) return false;
	if (message.customType !== CUSTOM_TYPE) return false;
	return (
		message.role === "custom" ||
		message.role === "custom_message" ||
		message.type === "custom_message"
	);
}

export function createHerdrOnCompactExtension(deps: HerdrOnCompactDeps = {}) {
	return (pi: ExtensionAPI): void => {
		const boundaryContent = new Map<string, string | null>();
		const persistedKeys = new Set<string>();

		const buildContent = (ctx: ExtensionContext): string | null => {
			try {
				const env = deps.env ?? process.env;
				if (env.HERDR_ENV !== "1") return null;
				const skillDir = deps.skillDir !== undefined ? deps.skillDir : findSkillDir();
				if (!skillDir || skillDir.trim() === "") return null;
				const roster = safely(() => (deps.runHdLs ?? defaultRunHdLs)(skillDir), "").trim();
				if (!roster && !isLeadSession(getSessionEntries(ctx))) return null;
				const skill = safely(() => (deps.readSkill ?? defaultReadSkill)(skillDir), "");
				if (!skill.trim()) return roster ? `${ROSTER_HEADER}\n${roster}` : null;
				return roster ? `${ROSTER_HEADER}\n${roster}\n\n${skill}` : `${IDLE_HEADER}\n\n${skill}`;
			} catch {
				return null;
			}
		};

		const contentFor = (key: string | null, ctx: ExtensionContext): string | null => {
			if (!key) return buildContent(ctx);
			if (boundaryContent.has(key)) return boundaryContent.get(key) ?? null;
			const content = buildContent(ctx);
			boundaryContent.set(key, content);
			return content;
		};

		const persistOnce = (key: string | null, content: string): void => {
			if (key && persistedKeys.has(key)) return;
			if (key) persistedKeys.add(key);
			safely(() => pi.sendMessage?.({ customType: CUSTOM_TYPE, content, display: false }, { triggerTurn: false }), undefined);
		};

		const clearBoundaryState = (): void => {
			boundaryContent.clear();
			persistedKeys.clear();
		};

		pi.on("session_start", () => clearBoundaryState());

		pi.on("session_tree", () => clearBoundaryState());

		pi.on("session_compact", (event, ctx) => {
			try {
				const eventEntryId = (event as { compactionEntry?: { id?: unknown } }).compactionEntry?.id;
				const key = compactionKey(getSessionEntries(ctx), eventEntryId);
				const content = contentFor(key, ctx);
				if (content) persistOnce(key, content);
			} catch {
				return;
			}
		});

		pi.on("context", (event, ctx) => {
			try {
				const env = deps.env ?? process.env;
				if (env.HERDR_ENV !== "1") return;
				const messages = Array.isArray(event.messages) ? event.messages : [];
				let compIdx = -1;
				for (let i = messages.length - 1; i >= 0; i--) {
					if (asRecord(messages[i])?.role === "compactionSummary") {
						compIdx = i;
						break;
					}
				}
				if (compIdx < 0) return;
				if (messages.slice(compIdx + 1).some(isHerdrContextMessage)) return;
				const summary = asRecord(messages[compIdx]);
				const eventEntryId = (event as { compactionEntry?: { id?: unknown } }).compactionEntry?.id;
				const key = compactionKey(getSessionEntries(ctx), eventEntryId, summary ?? undefined);
				const content = contentFor(key, ctx);
				if (!content) return;
				persistOnce(key, content);
				const next = [...messages];
				next.splice(compIdx + 1, 0, {
					role: "custom",
					customType: CUSTOM_TYPE,
					content,
					display: false,
					timestamp: Date.now(),
				});
				return { messages: next };
			} catch {
				return;
			}
		});

		pi.on("turn_end", (event, ctx) => {
			try {
				const outcome = (event as { outcome?: string }).outcome ?? "completed";
				if (outcome !== "completed") return;
				const entries = Array.isArray(event.entries) ? event.entries : [];
				let compIdx = -1;
				for (let i = entries.length - 1; i >= 0; i--) {
					if (asRecord(entries[i])?.type === "compaction") {
						compIdx = i;
						break;
					}
				}
				if (compIdx < 0) return;
				if (entries.slice(compIdx + 1).some(isHerdrContextMessage)) return;
				const compaction = asRecord(entries[compIdx]);
				const key = compactionKey(entries, compaction?.id, compaction ?? undefined);
				const content = contentFor(key, ctx);
				if (!content) return;
				const next = [...entries];
				next.splice(compIdx + 1, 0, {
					type: "custom_message",
					customType: CUSTOM_TYPE,
					content,
					display: false,
				});
				return { entries: next };
			} catch {
				return;
			}
		});
	};
}

export default function (pi: ExtensionAPI) {
	createHerdrOnCompactExtension()(pi);
}
