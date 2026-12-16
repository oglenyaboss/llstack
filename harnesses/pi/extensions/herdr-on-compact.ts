import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";
import { execFileSync } from "node:child_process";
import { existsSync, readFileSync, realpathSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const CUSTOM_TYPE = "herdr-on-compact";
const ROSTER_HEADER = "herdr-delegate: you are the lead; these agents are still running (name role status ctx model):";
const IDLE_HEADER = "herdr-delegate: you are the lead (no agents currently running). Keep following the delegation protocol below:";
const SKILL_USER_BLOCK = /^<skill name="herdr-delegate"(?:\s|>)/;
const SKILL_READ_PATH = /(?:^|[/\\])herdr-delegate[/\\]SKILL\.md$/;
const SKILL_TOOL_RESULT = /^---\r?\nname:\s*herdr-delegate\r?\n/m;

export interface HerdrOnCompactDeps {
	env?: Record<string, string | undefined>;
	skillDir?: string | null;
	runHdLs?: (skillDir: string) => string;
	readSkill?: (skillDir: string) => string;
	getGitBranch?: (cwd: string) => string;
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

function isIdStart(ch: string): boolean {
	return /[A-Za-z_$]/.test(ch);
}

function isIdChar(ch: string): boolean {
	return /[A-Za-z0-9_$]/.test(ch);
}

function isQuote(ch: string | undefined): boolean {
	return ch === "'" || ch === '"' || ch === "`";
}

function skipComment(code: string, i: number): number {
	if (code[i + 1] === "/") {
		const end = code.indexOf("\n", i + 2);
		return end === -1 ? code.length : end;
	}
	const end = code.indexOf("*/", i + 2);
	return end === -1 ? code.length : end + 2;
}

function skipWsAndComments(code: string, i: number): number {
	for (;;) {
		while (i < code.length && /\s/.test(code[i])) i++;
		if (code[i] === "/" && (code[i + 1] === "/" || code[i + 1] === "*")) {
			i = skipComment(code, i);
			continue;
		}
		return i;
	}
}

function readIdentifier(code: string, i: number): { name: string; end: number } | null {
	if (i >= code.length || !isIdStart(code[i])) return null;
	let j = i + 1;
	while (j < code.length && isIdChar(code[j])) j++;
	return { name: code.slice(i, j), end: j };
}

function decodeEscape(code: string, i: number): { value: string; end: number } {
	const n = code[i + 1] ?? "";
	if (!n) return { value: "\\", end: i + 1 };
	const controls: Record<string, number> = { n: 10, r: 13, t: 9, b: 8, f: 12, v: 11, 0: 0 };
	if (n in controls) return { value: String.fromCharCode(controls[n]), end: i + 2 };
	if (n === "x") {
		const hex = code.slice(i + 2, i + 4);
		if (/^[0-9a-fA-F]{2}$/.test(hex)) return { value: String.fromCharCode(parseInt(hex, 16)), end: i + 4 };
	}
	if (n === "u") {
		if (code[i + 2] === "{") {
			const close = code.indexOf("}", i + 3);
			if (close !== -1) {
				const hex = code.slice(i + 3, close);
				if (/^[0-9a-fA-F]+$/.test(hex)) {
					try {
						return { value: String.fromCodePoint(parseInt(hex, 16)), end: close + 1 };
					} catch {
						return { value: "", end: close + 1 };
					}
				}
			}
		}
		const hex = code.slice(i + 2, i + 6);
		if (/^[0-9a-fA-F]{4}$/.test(hex)) return { value: String.fromCharCode(parseInt(hex, 16)), end: i + 6 };
	}
	return { value: n, end: i + 2 };
}

function skipInterpolation(code: string, i: number): number {
	let depth = 1;
	while (i < code.length) {
		const ch = code[i];
		if (ch === "/" && (code[i + 1] === "/" || code[i + 1] === "*")) {
			i = skipComment(code, i);
			continue;
		}
		if (isQuote(ch)) {
			const s = readString(code, i);
			i = s ? s.end : i + 1;
			continue;
		}
		if (ch === "{") depth++;
		if (ch === "}") {
			depth--;
			i++;
			if (depth === 0) return i;
			continue;
		}
		i++;
	}
	return i;
}

function readString(code: string, start: number): { value: string; end: number; interpolated: boolean } | null {
	const quote = code[start];
	let i = start + 1;
	let value = "";
	let interpolated = false;
	while (i < code.length) {
		const ch = code[i];
		if (ch === "\\") {
			const d = decodeEscape(code, i);
			value += d.value;
			i = d.end;
			continue;
		}
		if (quote === "`" && ch === "$" && code[i + 1] === "{") {
			interpolated = true;
			i = skipInterpolation(code, i + 2);
			continue;
		}
		if (ch === quote) return { value, end: i + 1, interpolated };
		if (quote !== "`" && (code.charCodeAt(i) === 10 || code.charCodeAt(i) === 13)) return null;
		value += ch;
		i++;
	}
	return null;
}

function skipValue(code: string, i: number): number {
	let depth = 0;
	while (i < code.length) {
		const ch = code[i];
		if (ch === "/" && (code[i + 1] === "/" || code[i + 1] === "*")) {
			i = skipComment(code, i);
			continue;
		}
		if (isQuote(ch)) {
			const s = readString(code, i);
			i = s ? s.end : i + 1;
			continue;
		}
		if (ch === "{" || ch === "[" || ch === "(") depth++;
		if (ch === "}" || ch === "]" || ch === ")") {
			if (depth === 0) return i;
			depth--;
		}
		if (ch === "," && depth === 0) return i;
		i++;
	}
	return i;
}

function scanReadObject(code: string, start: number): { hit: boolean; end: number } {
	let i = start + 1;
	while (i < code.length) {
		i = skipWsAndComments(code, i);
		if (i >= code.length) break;
		if (code[i] === "}") return { hit: false, end: i + 1 };
		if (code[i] === ",") {
			i++;
			continue;
		}
		let key: string | null = null;
		let keyEnd = i;
		if (isQuote(code[i])) {
			const s = readString(code, i);
			if (!s) return { hit: false, end: i + 1 };
			key = s.value;
			keyEnd = s.end;
		} else {
			const id = readIdentifier(code, i);
			if (id) {
				key = id.name;
				keyEnd = id.end;
			}
		}
		if (key === null) {
			const next = skipValue(code, i);
			i = next > i ? next : i + 1;
			continue;
		}
		let j = skipWsAndComments(code, keyEnd);
		if (code[j] !== ":") {
			const next = skipValue(code, j);
			i = next > j ? next : j;
			continue;
		}
		j = skipWsAndComments(code, j + 1);
		if ((key === "path" || key === "file_path") && isQuote(code[j])) {
			const s = readString(code, j);
			if (s && !s.interpolated) {
				const after = skipWsAndComments(code, s.end);
				if (code[after] === "," || code[after] === "}") {
					if (SKILL_READ_PATH.test(s.value)) return { hit: true, end: after };
					i = after;
					continue;
				}
			}
			i = skipValue(code, j);
			continue;
		}
		i = skipValue(code, j);
	}
	return { hit: false, end: i };
}

function isCodemodeSkillRead(value: unknown): boolean {
	if (typeof value !== "string") return false;
	const code = value;
	let i = 0;
	while (i < code.length) {
		const ch = code[i];
		if (ch === "/" && (code[i + 1] === "/" || code[i + 1] === "*")) {
			i = skipComment(code, i);
			continue;
		}
		if (isQuote(ch)) {
			const s = readString(code, i);
			i = s ? s.end : i + 1;
			continue;
		}
		if (isIdStart(ch)) {
			const id = readIdentifier(code, i);
			if (!id) {
				i++;
				continue;
			}
			if (id.name !== "tools") {
				i = id.end;
				continue;
			}
			if (i > 0 && /[A-Za-z0-9_$.]/.test(code[i - 1])) {
				i = id.end;
				continue;
			}
			let j = skipWsAndComments(code, id.end);
			if (code[j] === "?" && code[j + 1] === ".") j += 2;
			else if (code[j] === ".") j++;
			else {
				i = id.end;
				continue;
			}
			j = skipWsAndComments(code, j);
			const method = readIdentifier(code, j);
			if (!method || (method.name !== "read" && method.name !== "read_file")) {
				i = id.end;
				continue;
			}
			j = skipWsAndComments(code, method.end);
			if (code[j] !== "(") {
				i = method.end;
				continue;
			}
			j = skipWsAndComments(code, j + 1);
			if (code[j] !== "{") {
				i = j;
				continue;
			}
			const obj = scanReadObject(code, j);
			if (obj.hit) return true;
			i = obj.end > j ? obj.end : j + 1;
			continue;
		}
		i++;
	}
	return false;
}

function decodedHasSkill(value: unknown): boolean {
	const stack: Array<{ value: unknown; depth: number }> = [{ value, depth: 0 }];
	while (stack.length) {
		const top = stack.pop();
		if (!top) break;
		const { value: current, depth } = top;
		if (typeof current === "string") {
			if (SKILL_TOOL_RESULT.test(current)) return true;
			continue;
		}
		if (depth > 20 || !current || typeof current !== "object") continue;
		if (Array.isArray(current)) {
			for (const item of current) stack.push({ value: item, depth: depth + 1 });
			continue;
		}
		for (const item of Object.values(current as Record<string, unknown>)) stack.push({ value: item, depth: depth + 1 });
	}
	return false;
}

function parseHasSkill(text: string): boolean {
	try {
		return decodedHasSkill(JSON.parse(text) as unknown);
	} catch {
		return false;
	}
}

function hasCodemodeSkillResult(message: Record<string, unknown>): boolean {
	if (message.toolName !== "codemode") return false;
	for (const text of textParts(message.content)) {
		if (!text.includes("herdr-delegate")) continue;
		const lines = text.split(/\r?\n/);
		for (let li = 0; li < lines.length; li++) {
			const trimmed = lines[li].trim();
			if (trimmed.startsWith("{") || trimmed.startsWith("[") || trimmed.startsWith('"')) {
				if (parseHasSkill(trimmed)) return true;
				if (trimmed.startsWith("{") || trimmed.startsWith("[")) {
					const rest = lines.slice(li).join("\n").trim();
					if (rest !== trimmed && parseHasSkill(rest)) return true;
				}
			}
		}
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
		if (message.role === "toolResult" && (hasTextMatch(message.content, SKILL_TOOL_RESULT) || hasCodemodeSkillResult(message))) return true;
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

function defaultGetGitBranch(cwd: string): string {
	try {
		const output = execFileSync("git", ["branch", "--show-current"], {
			cwd,
			timeout: 1000,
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

function compactionCount(entries: unknown[], eventEntry?: unknown): number {
	const ids = new Set<string>();
	const seen = new Set<unknown>();
	let count = 0;
	for (const raw of entries) {
		const entry = asRecord(raw);
		if (entry?.type !== "compaction") continue;
		if (seen.has(raw)) continue;
		const id = typeof entry.id === "string" && entry.id ? entry.id : null;
		if (id && ids.has(id)) continue;
		seen.add(raw);
		if (id) ids.add(id);
		count++;
	}
	const eventRecord = asRecord(eventEntry);
	if (eventRecord && !seen.has(eventEntry)) {
		const eventId = typeof eventRecord.id === "string" && eventRecord.id ? eventRecord.id : null;
		if (!eventId || !ids.has(eventId)) count++;
	}
	return count;
}

function sessionHealthLine(count: number): string {
	if (count < 4) return "";
	return `\nSession health: compaction #${count} — finish the current PR/task cleanly, then suggest starting a fresh lead session for the next phase or batch.`;
}

function latestCompaction(entries: unknown[]): Record<string, unknown> | null {
	for (let i = entries.length - 1; i >= 0; i--) {
		const entry = asRecord(entries[i]);
		if (entry?.type === "compaction") return entry;
	}
	return null;
}

function compactionKey(entries: unknown[], eventEntryId?: unknown, summaryMessage?: Record<string, unknown>): string | null {
	if (typeof eventEntryId === "string" && eventEntryId) return `entry:${eventEntryId}`;
	const entry = latestCompaction(entries);
	if (entry && typeof entry.id === "string" && entry.id) return `entry:${entry.id}`;
	if (summaryMessage && typeof summaryMessage.summary === "string") {
		const checkpointId = asRecord(summaryMessage.details)?.checkpointId;
		if (typeof checkpointId === "string" && checkpointId) return `cp:${checkpointId}`;
		const firstKept = typeof summaryMessage.firstKeptEntryId === "string" ? summaryMessage.firstKeptEntryId : "";
		return `msg:${String(summaryMessage.timestamp ?? "")}:${firstKept}:${summaryMessage.summary.slice(0, 128)}`;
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

function isHerdrSession(env: Record<string, string | undefined>): boolean {
	return Boolean(env.HC_TERMINAL_ID) || env.HERDR_ENV === "1" || Boolean(env.HD_SESSION);
}

export function createHerdrOnCompactExtension(deps: HerdrOnCompactDeps = {}) {
	return (pi: ExtensionAPI): void => {
		const boundaryContent = new Map<string, string | null>();
		const persistedKeys = new Set<string>();

		const buildContent = (ctx: ExtensionContext, count = 0, entries?: unknown[]): string | null => {
			try {
				const env = deps.env ?? process.env;
				if (!isHerdrSession(env)) return null;
				const skillDir = deps.skillDir !== undefined ? deps.skillDir : findSkillDir();
				if (!skillDir || skillDir.trim() === "") return null;
				const roster = safely(() => (deps.runHdLs ?? defaultRunHdLs)(skillDir), "").trim();
				if (!roster && !isLeadSession(getSessionEntries(ctx)) && !(entries && isLeadSession(entries))) return null;
				const skill = safely(() => (deps.readSkill ?? defaultReadSkill)(skillDir), "");
				const branch = safely(() => (deps.getGitBranch ?? defaultGetGitBranch)(ctx.cwd ?? process.cwd()), "").trim();
				const branchLine = branch ? `\nBranch: ${branch}` : "";
				const healthLine = sessionHealthLine(count);
				if (!skill.trim()) return roster ? `${ROSTER_HEADER}\n${roster}${branchLine}${healthLine}` : null;
				return roster ? `${ROSTER_HEADER}\n${roster}${branchLine}${healthLine}\n\n${skill}` : `${IDLE_HEADER}${branchLine}${healthLine}\n\n${skill}`;
			} catch {
				return null;
			}
		};

		const contentFor = (key: string | null, ctx: ExtensionContext, count = 0, entries?: unknown[]): string | null => {
			if (!key) return buildContent(ctx, count, entries);
			if (boundaryContent.has(key)) return boundaryContent.get(key) ?? null;
			const content = buildContent(ctx, count, entries);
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
				const eventEntry = (event as { compactionEntry?: unknown }).compactionEntry;
				const eventEntryId = asRecord(eventEntry)?.id;
				const entries = getSessionEntries(ctx);
				const key = compactionKey(entries, eventEntryId);
				const count = Math.max(1, compactionCount(entries, eventEntry));
				const content = contentFor(key, ctx, count, entries);
				if (content) persistOnce(key, content);
			} catch {
				return;
			}
		});

		pi.on("context", (event, ctx) => {
			try {
				const env = deps.env ?? process.env;
				if (!isHerdrSession(env)) return;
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
				const eventEntry = (event as { compactionEntry?: unknown }).compactionEntry;
				const eventEntryId = asRecord(eventEntry)?.id;
				const entries = getSessionEntries(ctx);
				const key = compactionKey(entries, eventEntryId, summary ?? undefined);
				const count = Math.max(1, compactionCount(entries, eventEntry));
				const content = contentFor(key, ctx, count, entries);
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
				const eventEntry = (event as { compactionEntry?: unknown }).compactionEntry ?? compaction ?? undefined;
				const count = Math.max(1, compactionCount([...getSessionEntries(ctx), ...entries], eventEntry));
				const content = contentFor(key, ctx, count, entries);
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
