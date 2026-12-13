import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";
import { execFile, execFileSync } from "node:child_process";
import { randomUUID } from "node:crypto";
import { existsSync, realpathSync } from "node:fs";
import { homedir } from "node:os";
import { basename, dirname, isAbsolute, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

export const TOOL_NAME = "lead_handback";
export const STATE_CUSTOM_TYPE = "lead-notify-state";

export type HandbackKind = "done" | "needs_decision" | "blocked";
type AttentionKind = "needs_decision" | "blocked";

export interface FootFocusStreams {
	input: Pick<NodeJS.ReadStream, "on" | "removeListener">;
	output: Pick<NodeJS.WriteStream, "write">;
}

export interface HdRunResult {
	status?: number | null;
	stdout?: string;
	stderr?: string;
	timedOut?: boolean;
	errorCode?: string;
}

export interface LeadNotifySnapshot {
	session: string;
	kind: string;
	phase: string;
	project: string;
	generation?: number;
}

export interface WorktreeStatusResult {
	status?: number;
	returncode?: number;
	stdout?: string;
	stderr?: string;
	timedOut?: boolean;
}

export interface LeadNotifyDeps {
	env?: Record<string, string | undefined>;
	mode?: string;
	argv?: string[];
	sessionId?: string;
	cwd?: string;
	project?: string;
	hdPath?: string | null;
	skillDir?: string | string[] | null;
	findHd?: () => string | null;
	runHd?: (hdPath: string, event: Record<string, unknown>) => HdRunResult | Promise<HdRunResult | void> | void;
	launch?: (argv: string[], snapshot: LeadNotifySnapshot) => unknown;
	launchNotify?: (argv: string[], snapshot: LeadNotifySnapshot) => unknown;
	omarchyHelper?: string;
	focusProbe?: (snapshot: LeadNotifySnapshot) => boolean;
	footFocus?: FootFocusStreams;
	worktreeStatus?: (argv: string[]) => WorktreeStatusResult;
	route?: "auto" | "sheprd" | "os";
	platform?: string;
	pendingWork?: () => unknown;
	bgRegistry?: () => unknown;
	loadState?: () => unknown;
	saveState?: (state: Record<string, unknown>) => void;
	stateStore?: { load: () => unknown; save: (state: Record<string, unknown>) => void };
	fileExists?: (path: string) => boolean;
}

interface AttentionState {
	kind: AttentionKind;
	id: string;
	seq: number;
	soundDone: boolean;
}

interface PersistedState {
	v: 1;
	session: string;
	counter: number;
	runSeq: number;
	lastHandledRunSeq: number;
	generation: number | null;
	attention: AttentionState | null;
	unread: boolean;
	visited: boolean;
}

const LABELS: Record<HandbackKind, string> = {
	done: "Done",
	needs_decision: "Needs decision",
	blocked: "Blocked",
};

function asRecord(value: unknown): Record<string, unknown> | null {
	return value && typeof value === "object" ? (value as Record<string, unknown>) : null;
}

function isMuted(env: Record<string, string | undefined>): boolean {
	return ["off", "0", "false"].includes((env.HD_NOTIFY ?? "").trim().toLowerCase());
}

function safeIdSegment(value: string): string {
	let out = value.replace(/[^A-Za-z0-9._:-]+/g, "-").replace(/\.\./g, "-").replace(/^[^A-Za-z0-9]+/, "");
	out = out.replace(/-+/g, "-");
	if (out.length > 128) out = out.slice(0, 128).replace(/[^A-Za-z0-9._:-]+$/, "");
	return out || "session";
}

function modeFromArgv(argv: string[]): string | undefined {
	for (let i = 0; i < argv.length; i++) {
		const arg = argv[i];
		if (arg === "-p" || arg === "--print") return "print";
		if (arg === "--mode") {
			const next = argv[i + 1];
			if (next === "rpc" || next === "json") return next;
		}
		if (arg?.startsWith("--mode=")) {
			const v = arg.slice("--mode=".length);
			if (v === "rpc" || v === "json") return v;
		}
	}
	return undefined;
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

export function classifyFinalText(text: string): HandbackKind | null {
	if (!text.trim()) return null;
	let stripped = text.replace(/```[\s\S]*?(?:```|$)/g, " ").replace(/~~~[\s\S]*?(?:~~~|$)/g, " ");
	stripped = stripped.replace(/`[^`\n]*`/g, " ");
	const paragraphs = stripped
		.split(/\n\s*\n/)
		.filter((p) => {
			const lines = p.split("\n").filter((line) => line.trim() !== "");
			return lines.length > 0 && !lines.every((line) => /^( {4}|\t)/.test(line));
		})
		.map((p) => p.trim())
		.filter(Boolean);
	if (paragraphs.length === 0) return "done";
	const last = paragraphs[paragraphs.length - 1] ?? "";
	const sentences = last.split(/(?<=[.!?…])\s+/).map((s) => s.trim()).filter(Boolean);
	const lastSentence = (sentences[sentences.length - 1] ?? last).replace(/["'»”’)]+\s*$/, "");
	if (/[?？]\s*$/.test(lastSentence)) return "needs_decision";
	if (/(выбери|выберите|укажи|укажите|сообщи|напиши)[^.!?]{0,40}(вариант|варианты)/i.test(last)) return "needs_decision";
	if (/вариант[^.!?]{0,30}(выбери|выберите|укажи|укажите)/i.test(last)) return "needs_decision";
	if (/какой\s+вариант/i.test(last) || /выбор\s+за\s+тобой/i.test(last)) return "needs_decision";
	if (/\b(please\s+)?(choose|pick|select)\s+(an?\s+|the\s+)?(option|variant|one)\b/i.test(last)) return "needs_decision";
	if (/\bwhich\s+(option|variant|one)\b/i.test(last)) return "needs_decision";
	if (/\byour\s+(choice|decision)\b/i.test(last) && !/no\s+need/i.test(last)) return "needs_decision";
	return "done";
}

export function findHdPath(deps: LeadNotifyDeps = {}): string | null {
	const env = deps.env ?? process.env;
	const exists = deps.fileExists ?? ((p: string) => { try { return existsSync(p); } catch { return false; } });
	if (deps.findHd) {
		try { return deps.findHd() || null; } catch { return null; }
	}
	if (deps.hdPath !== undefined) return deps.hdPath || null;
	const pathDirs = (env.PATH ?? "").split(":").filter(Boolean);
	for (const dir of pathDirs) {
		const candidate = join(dir, "hd");
		try { if (exists(candidate)) return candidate; } catch { continue; }
	}
	const skillCandidates: string[] = [];
	if (deps.skillDir !== undefined) {
		if (deps.skillDir) skillCandidates.push(...(Array.isArray(deps.skillDir) ? deps.skillDir : [deps.skillDir]));
	} else {
		try {
			skillCandidates.push(resolve(dirname(realpathSync(fileURLToPath(import.meta.url))), "../../../skills/herdr-delegate"));
		} catch {}
		skillCandidates.push(join(homedir(), ".agents", "skills", "herdr-delegate"));
	}
	for (const dir of skillCandidates) {
		const candidate = join(dir, "hd");
		try { if (exists(candidate)) return candidate; } catch { continue; }
	}
	return null;
}

function defaultRunHd(hdPath: string, event: Record<string, unknown>, footFocusHint?: string): HdRunResult {
	try {
		const childEnv = { ...process.env };
		delete childEnv.HD_PI_FOOT_FOCUS;
		if (footFocusHint !== undefined) childEnv.HD_PI_FOOT_FOCUS = footFocusHint;
		const stdout = execFileSync(hdPath, ["notify"], {
			input: JSON.stringify(event),
			timeout: 10000,
			encoding: "utf8",
			stdio: ["pipe", "pipe", "pipe"],
			env: childEnv,
		});
		return { status: 0, stdout: typeof stdout === "string" ? stdout : String(stdout ?? "") };
	} catch (error) {
		const rec = asRecord(error) ?? {};
		const code = typeof rec.code === "string" ? rec.code : "";
		const status = typeof rec.status === "number" ? rec.status : null;
		const stdout = typeof rec.stdout === "string" ? rec.stdout : rec.stdout ? String(rec.stdout) : "";
		const stderr = typeof rec.stderr === "string" ? rec.stderr : rec.stderr ? String(rec.stderr) : "";
		if (code === "ENOENT" || code === "ENOTDIR") return { status: null, stdout, stderr, errorCode: code };
		if (code === "ETIMEDOUT" || rec.killed === true || status === 124) return { status: null, stdout, stderr, timedOut: true };
		if (status !== null) return { status, stdout, stderr };
		return { status: null, stdout, stderr, timedOut: true, errorCode: code || undefined };
	}
}

function freshState(session: string): PersistedState {
	return {
		v: 1, session, counter: 0, runSeq: 0, lastHandledRunSeq: 0,
		generation: null, attention: null, unread: false, visited: false,
	};
}

function coerceState(value: unknown, session: string): PersistedState | null {
	const rec = asRecord(value);
	if (!rec || rec.v !== 1 || typeof rec.session !== "string" || rec.session !== session) return null;
	const state = freshState(session);
	if (typeof rec.counter === "number" && Number.isFinite(rec.counter)) state.counter = rec.counter;
	if (typeof rec.runSeq === "number" && Number.isFinite(rec.runSeq)) state.runSeq = rec.runSeq;
	if (typeof rec.lastHandledRunSeq === "number" && Number.isFinite(rec.lastHandledRunSeq)) state.lastHandledRunSeq = rec.lastHandledRunSeq;
	if (typeof rec.generation === "number" && rec.generation >= 1) state.generation = rec.generation;
	state.unread = rec.unread === true;
	state.visited = rec.visited === true;
	const att = asRecord(rec.attention);
	if (att && (att.kind === "needs_decision" || att.kind === "blocked") && typeof att.id === "string" && att.id) {
		state.attention = {
			kind: att.kind,
			id: att.id,
			seq: typeof att.seq === "number" ? att.seq : 0,
			soundDone: att.soundDone === true,
		};
	}
	return state;
}

function pendingFromRegistry(registry: unknown, rawSessionId: string): boolean {
	if (registry === undefined || registry === null) return false;
	const checkTask = (task: unknown): boolean => {
		const rec = asRecord(task);
		if (!rec) return true;
		const owner = rec.ownerSessionId;
		if (owner !== undefined && typeof owner !== "string") return true;
		if (typeof owner === "string" && owner && rawSessionId && owner !== rawSessionId) return false;
		const st = rec.state;
		if (st === "running" || st === "exit-unknown") return true;
		if (st === "exited" || st === "killed") return false;
		return true;
	};
	const rec = asRecord(registry);
	if (!rec) return true;
	const tasks = rec.tasks;
	if (tasks instanceof Map) {
		for (const task of tasks.values()) if (checkTask(task)) return true;
	} else if (Array.isArray(tasks)) {
		for (const task of tasks) if (checkTask(task)) return true;
	} else if (tasks !== undefined) {
		const trec = asRecord(tasks);
		if (!trec) return true;
		const running = trec.running ?? trec.pending ?? trec.notReady;
		if (typeof running === "number") return running > 0;
		return true;
	} else if (typeof rec.running === "number" || typeof rec.pending === "number" || typeof rec.notReady === "number") {
		return ((rec.running as number) ?? 0) > 0 || ((rec.pending as number) ?? 0) > 0 || ((rec.notReady as number) ?? 0) > 0;
	} else {
		return true;
	}
	const foreground = rec.foreground;
	if (foreground instanceof Set && foreground.size > 0) return true;
	if (foreground !== undefined && !(foreground instanceof Set)) return true;
	return false;
}

function pendingFromHolds(rawSessionId: string): boolean {
	const table: unknown = (globalThis as unknown as Record<symbol, unknown>)[Symbol.for("pi.completion-holds.v1")];
	if (table === undefined) return false;
	const rec = asRecord(table);
	if (!rec || rec.version !== 1 || !(rec.holds instanceof Map)) return true;
	if (!rawSessionId) return true;
	const holds = (rec.holds as Map<string, unknown>).get(rawSessionId);
	if (holds === undefined) return false;
	if (!(holds instanceof Map)) return true;
	for (const entry of holds.values()) {
		const erec = asRecord(entry);
		if (!erec || typeof erec.ready !== "boolean") return true;
		if (erec.ready === false) return true;
	}
	return false;
}

export function createLeadNotifyExtension(deps: LeadNotifyDeps = {}) {
	return (pi: ExtensionAPI): void => {
		const env = deps.env ?? process.env;
		const worker = env.HD_WORKER === "1";
		const initialMode = deps.mode ?? modeFromArgv(deps.argv ?? process.argv);
		let sessionGated = false;
		let rawSessionId = "";
		let session = "";
		let project = "";
		let state: PersistedState | null = null;
		let hdPath: string | null | undefined;
		let inRun = false;
		let wakeRun = false;
		let ownerInput = false;
		let replyForwarded = false;
		let wakeForwarded = false;
		let interrupted = false;
		let finalText = "";
		let explicitIntent: AttentionKind | null = null;
		type FocusState = "focused" | "away" | "unknown";
		let footFocusState: FocusState = "unknown";
		let footHandler: ((data: unknown) => void) | null = null;
		let lifecycleEpoch = 0;
		let footEligible = false;
		let publishPending = false;
		let footVisitDeferred = false;

		const platform = () => (deps.platform ?? process.platform ?? "").toLowerCase();
		const routePref = deps.route ?? "auto";

		function resolveSession(ctx?: ExtensionContext): void {
			let raw = deps.sessionId ?? "";
			if (!raw && ctx) {
				try {
					const sm = ctx.sessionManager as unknown as { getSessionId?: () => unknown };
					const v = sm?.getSessionId?.();
					if (typeof v === "string") raw = v;
				} catch {}
			}
			if (!raw) raw = env.HD_SESSION ?? "";
			rawSessionId = raw;
			if (env.HERDR_ENV === "1" && env.HERDR_PANE_ID) {
				session = safeIdSegment(env.HERDR_PANE_ID);
			} else {
				session = safeIdSegment(raw || `pi-${process.pid}-${basename(deps.cwd ?? env.PWD ?? "session")}`);
			}
			const cwd = deps.cwd ?? (ctx?.cwd as string | undefined) ?? env.PWD ?? process.cwd();
			const name = deps.project ?? basename(cwd);
			project = name.replace(/[\u0000-\u001f\u007f]/g, " ").trim().slice(0, 64) || "project";
		}

		function enabledForCtx(ctx?: ExtensionContext): boolean {
			if (worker) return false;
			if (initialMode !== undefined && initialMode !== "tui") return false;
			if (sessionGated) return false;
			const mode = (ctx as ExtensionContext | undefined)?.mode;
			if (mode !== undefined && mode !== null && mode !== "tui") return false;
			return true;
		}

		function snapshotFor(kind: string): LeadNotifySnapshot {
			const snap: LeadNotifySnapshot = { session, kind, phase: kind, project };
			if (state?.generation != null) snap.generation = state.generation;
			return snap;
		}

		function persist(): void {
			if (!state) return;
			const data = { ...state, attention: state.attention ? { ...state.attention } : null };
			try {
				if (deps.stateStore) deps.stateStore.save(data);
				else if (deps.saveState) deps.saveState(data);
				else if (typeof pi.appendEntry === "function") pi.appendEntry(STATE_CUSTOM_TYPE, data);
			} catch {}
		}

		function restore(ctx?: ExtensionContext): void {
			if (!session) resolveSession(ctx);
			let restored: PersistedState | null = null;
			try {
				const loaded = deps.stateStore ? deps.stateStore.load() : deps.loadState ? deps.loadState() : undefined;
				if (loaded !== undefined) restored = coerceState(loaded, session);
			} catch { restored = null; }
			if (!restored && ctx) {
				try {
					const sm = ctx.sessionManager as unknown as { getBranch?: () => unknown[]; getEntries?: () => unknown[] };
					const entries = (typeof sm?.getBranch === "function" ? sm.getBranch() : sm?.getEntries?.()) ?? [];
					for (let i = entries.length - 1; i >= 0; i--) {
						const entry = asRecord(entries[i]);
						if (entry?.customType === STATE_CUSTOM_TYPE) {
							restored = coerceState(entry.data, session);
							if (restored) break;
						}
					}
				} catch {}
			}
			state = restored ?? freshState(session);
			explicitIntent = null;
		}

		function ensureState(ctx?: ExtensionContext): PersistedState {
			if (!state) {
				resolveSession(ctx);
				restore(ctx);
			}
			return state as PersistedState;
		}

		function resolveHdPath(): string | null {
			if (hdPath !== undefined) return hdPath;
			hdPath = findHdPath(deps);
			return hdPath;
		}

		type HdOutcome = "ok" | "unavailable" | "rejected" | "ambiguous" | "malformed" | "stale";
		function applySnapshot(parsed: Record<string, unknown>): void {
			const st = ensureState();
			if (typeof parsed.generation === "number" && parsed.generation >= 1) st.generation = parsed.generation;
			const snap = asRecord(parsed.snapshot);
			if (!snap) return;
			if (typeof snap.generation === "number" && snap.generation >= 1) st.generation = snap.generation;
			if ("attention_id" in snap) {
				const attId = snap.attention_id;
				if (typeof attId === "string" && attId) {
					const phase = snap.phase;
					const kind: AttentionKind = phase === "blocked" ? "blocked" : phase === "needs_decision" ? "needs_decision" : st.attention?.kind ?? "needs_decision";
					st.attention = { kind, id: attId, seq: st.attention?.id === attId ? st.attention.seq : st.counter + 1, soundDone: true };
				} else {
					st.attention = null;
				}
			}
			if (typeof snap.unread === "boolean") st.unread = snap.unread;
			if (typeof snap.visited === "boolean") st.visited = snap.visited;
		}
		async function sendHd(kind: string, extra: Record<string, unknown> = {}): Promise<HdOutcome> {
			const st = ensureState();
			const epoch = lifecycleEpoch;
			const path = resolveHdPath();
			if (!path) return "unavailable";
			if (kind !== "start" && st.generation == null) return "malformed";
			st.counter += 1;
			const id = `ln-${st.counter}-${randomUUID().slice(0, 8)}`;
			const event: Record<string, unknown> = { v: 1, session, id, source: "lead", kind, ...extra };
			if (kind !== "start") event.generation = st.generation;
			const footFocusHint = footEligible && (kind === "done" || kind === "needs_decision" || kind === "blocked") ? footFocusState : undefined;
			let raw: HdRunResult | void;
			try {
				raw = deps.runHd ? await deps.runHd(path, event) : defaultRunHd(path, event, footFocusHint);
			} catch (error) {
				if (epoch !== lifecycleEpoch) return "stale";
				const rec = asRecord(error) ?? {};
				const code = typeof rec.code === "string" ? rec.code : "";
				if (code === "ENOENT" || code === "ENOTDIR") { hdPath = null; return "unavailable"; }
				return "ambiguous";
			}
			if (epoch !== lifecycleEpoch) return "stale";
			const result: HdRunResult = raw ?? {};
			if (result.timedOut || result.status === 124) return "ambiguous";
			if (result.errorCode === "ENOENT" || result.errorCode === "ENOTDIR") { hdPath = null; return "unavailable"; }
			if (result.status !== 0) return "malformed";
			const stdout = (result.stdout ?? "").trim();
			if (!stdout) return "malformed";
			let parsed: Record<string, unknown> | null;
			try { parsed = asRecord(JSON.parse(stdout)); } catch { return "malformed"; }
			if (!parsed || typeof parsed.accepted !== "boolean") return "malformed";
			if (parsed.accepted === false) return "rejected";
			if (typeof parsed.generation !== "number" || parsed.generation < 1) return "malformed";
			applySnapshot(parsed);
			return "ok";
		}

		function focusedNow(kind: string): FocusState {
			if (!deps.focusProbe) {
				if (deps.footFocus && footEligible) return footFocusState;
				return "away";
			}
			try {
				const value: unknown = deps.focusProbe(snapshotFor(kind));
				if (value === true) return "focused";
				if (value === false) return "away";
				return "unknown";
			} catch { return "unknown"; }
		}

		function classifyFootData(data: unknown): FocusState | null {
			if (typeof data === "string") {
				if (data === "\u001b[I") return "focused";
				if (data === "\u001b[O") return "away";
				return null;
			}
			if (data instanceof Uint8Array) {
				if (data.length !== 3 || data[0] !== 0x1b || data[1] !== 0x5b) return null;
				if (data[2] === 0x49) return "focused";
				if (data[2] === 0x4f) return "away";
				return null;
			}
			return null;
		}

		function detachFootFocus(): void {
			lifecycleEpoch += 1;
			const handler = footHandler;
			footHandler = null;
			footFocusState = "unknown";
			publishPending = false;
			footVisitDeferred = false;
			if (!handler || !deps.footFocus) return;
			try { deps.footFocus.input.removeListener("data", handler); } catch {}
		}

		function footFocusEligible(ctx?: ExtensionContext): boolean {
			if (!deps.footFocus || deps.focusProbe || worker) return false;
			if (initialMode !== undefined && initialMode !== "tui") return false;
			if (ctx?.mode !== "tui") return false;
			if (platform() !== "linux") return false;
			if (env.HERDR_ENV === "1" || !!env.HERDR_PANE_ID) return false;
			if (isMuted(env)) return false;
			return true;
		}

		function attachFootFocus(ctx: ExtensionContext | undefined, generation: number): void {
			if (generation !== lifecycleEpoch || !footFocusEligible(ctx)) return;
			const footFocus = deps.footFocus;
			if (!footFocus) return;
			let attaching = true;
			const handler = (data: unknown): void => {
				try {
					if (footHandler !== handler) return;
					const next = classifyFootData(data);
					if (!next) return;
					footFocusState = next;
					if (next !== "focused" || attaching) return;
					if (publishPending) { footVisitDeferred = true; return; }
					if (!state?.unread) return;
					void forwardVisit().catch(() => {});
				} catch {}
			};
			footHandler = handler;
			footFocusState = "unknown";
			try {
				footFocus.input.on("data", handler);
				footFocus.output.write("\u001b[?1004h");
			} catch {
				detachFootFocus();
			} finally {
				attaching = false;
			}
		}

		function resolveStandaloneRoute(): "os" | "sheprd" | null {
			if (env.HERDR_ENV !== "1") return routePref === "sheprd" ? "sheprd" : "os";
			const probe = deps.worktreeStatus;
			if (!probe) return null;
			let result: unknown;
			try { result = probe(["sheprd", "worktree", "status", "--json"]); } catch { return null; }
			const rec = asRecord(result);
			if (!rec || rec.timedOut === true) return null;
			const rawStatus = typeof rec.status === "number" ? rec.status : typeof rec.returncode === "number" ? rec.returncode : undefined;
			if (rawStatus === undefined || !Number.isInteger(rawStatus)) return null;
			if (rawStatus === 3 || rawStatus === 5) return routePref === "sheprd" ? null : "os";
			if (rawStatus !== 0) return null;
			if (typeof rec.stdout !== "string") return null;
			let payload: Record<string, unknown> | null;
			try { payload = asRecord(JSON.parse(rec.stdout)); } catch { return null; }
			if (!payload || Array.isArray(payload)) return null;
			if (typeof payload.muted !== "boolean" || typeof payload.host_muted !== "boolean") return null;
			if (payload.muted || payload.host_muted) return null;
			return routePref === "os" ? "os" : "sheprd";
		}

		async function forwardVisit(): Promise<void> {
			const st = ensureState();
			st.visited = true;
			st.unread = false;
			if (resolveHdPath() && st.generation != null) {
				if ((await sendHd("visit")) === "stale") return;
			}
			persist();
		}

		async function standaloneLaunch(kind: HandbackKind): Promise<void> {
			const launchFn = deps.launchNotify ?? deps.launch;
			if (platform().startsWith("darwin")) return;
			const route = resolveStandaloneRoute();
			if (!route) return;
			const label = LABELS[kind];
			const body = `${project} · ${label}`;
			const argv = route === "sheprd"
				? ["herdr", "notification", "show", label, "--body", body, "--sound", kind === "done" ? "done" : "request"]
				: ["notify-send", "-a", "hd", "-u", kind === "done" ? "normal" : "critical", label, body];
			if (launchFn) {
				try { await launchFn(argv, snapshotFor(kind)); } catch {}
				return;
			}
			const helper = deps.omarchyHelper;
			if (!footEligible || platform() !== "linux" || route !== "os" || typeof helper !== "string" || !isAbsolute(helper)) return;
			await new Promise<void>((resolvePromise) => {
				try {
					execFile("python3", ["-I", helper, ...argv], { timeout: 8000 }, () => resolvePromise());
				} catch { resolvePromise(); }
			});
		}

		async function publishStandalone(kind: HandbackKind, focusState: FocusState): Promise<void> {
			const st = ensureState();
			if (focusState !== "away" || isMuted(env)) {
				if (st.attention) st.attention.soundDone = true;
				persist();
				return;
			}
			if (st.attention && st.attention.soundDone) return;
			if (st.attention) st.attention.soundDone = true;
			persist();
			await standaloneLaunch(kind);
		}

		function beginRun(): void {
			const st = ensureState();
			if (!inRun) {
				st.runSeq += 1;
				inRun = true;
				wakeRun = false;
				ownerInput = false;
				replyForwarded = false;
				wakeForwarded = false;
				interrupted = false;
				finalText = "";
				persist();
			}
			void st;
		}

		function deactivateTool(): void {
			try {
				const api = pi as unknown as { getActiveTools?: () => string[]; setActiveTools?: (n: string[]) => void };
				if (typeof api.getActiveTools === "function" && typeof api.setActiveTools === "function") {
					const active = api.getActiveTools();
					if (Array.isArray(active) && active.includes(TOOL_NAME)) {
						api.setActiveTools(active.filter((n) => n !== TOOL_NAME));
					}
				}
			} catch {}
		}

		async function forwardReply(): Promise<void> {
			const st = ensureState();
			if (replyForwarded) return;
			replyForwarded = true;
			const hadAttention = st.attention !== null;
			const attId = st.attention?.id;
			const hadUnread = st.unread;
			if (!hadAttention && !hadUnread) return;
			st.attention = null;
			st.unread = false;
			st.visited = false;
			if (resolveHdPath() && st.generation != null) {
				if ((await sendHd("reply", attId ? { attention_id: attId } : {})) === "stale") return;
			}
			persist();
		}

		async function forwardWake(): Promise<void> {
			const st = ensureState();
			if (wakeForwarded) return;
			wakeForwarded = true;
			st.visited = false;
			if (resolveHdPath() && st.generation != null) {
				if ((await sendHd("wake")) === "stale") return;
			}
			persist();
		}

		function pendingBackground(): boolean {
			if (deps.pendingWork) {
				try {
					const v = deps.pendingWork();
					if (v === true) return true;
					if (v === false) return false;
					return true;
				} catch { return true; }
			}
			let registry: unknown;
			try { registry = deps.bgRegistry ? deps.bgRegistry() : (globalThis as unknown as Record<symbol, unknown>)[Symbol.for("pi-bg-bash.registry")]; }
			catch { return true; }
			if (pendingFromRegistry(registry, rawSessionId)) return true;
			return pendingFromHolds(rawSessionId);
		}

		async function publish(kind: HandbackKind, focusState: FocusState): Promise<void> {
			const epoch = lifecycleEpoch;
			const st = ensureState();
			const prior = { attention: st.attention ? { ...st.attention } : null, unread: st.unread, visited: st.visited };
			if (kind === "done") {
				if (st.attention) return;
				st.unread = true;
			} else {
				if (st.attention) st.attention.kind = kind;
				else st.attention = { kind, id: `att-${st.counter + 1}`, seq: st.counter + 1, soundDone: false };
				st.unread = true;
			}
			st.visited = false;
			const attId = st.attention?.id;
			let fallbackFocus = focusState;
			try {
				if (resolveHdPath()) {
					publishPending = true;
					const outcome = await sendHd(kind, kind !== "done" && attId ? { attention_id: attId } : {});
					if (epoch === lifecycleEpoch) publishPending = false;
					if (outcome === "stale" || epoch !== lifecycleEpoch) return;
					if (outcome === "ok") {
						if (focusState === "focused") await forwardVisit();
						else persist();
						if (epoch === lifecycleEpoch && footVisitDeferred && state?.unread) await forwardVisit();
						return;
					}
					if (outcome !== "unavailable") {
						st.attention = prior.attention;
						st.unread = prior.unread;
						st.visited = prior.visited;
						persist();
						if (epoch === lifecycleEpoch && footVisitDeferred && prior.unread) await forwardVisit();
						return;
					}
					if (footVisitDeferred || focusState === "focused") fallbackFocus = "focused";
					footVisitDeferred = false;
				}
				if (fallbackFocus === "focused") {
					await publishStandalone(kind, "focused");
					if (epoch !== lifecycleEpoch) return;
					st.visited = true;
					st.unread = false;
					persist();
					return;
				}
				await publishStandalone(kind, fallbackFocus);
			} finally {
				if (epoch === lifecycleEpoch) {
					publishPending = false;
					footVisitDeferred = false;
				}
			}
		}

		pi.on("session_start", async (_event, ctx) => {
			detachFootFocus();
			const generation = lifecycleEpoch;
			footEligible = footFocusEligible(ctx);
			const mode = (ctx as ExtensionContext | undefined)?.mode;
			if (worker || (initialMode !== undefined && initialMode !== "tui") || (mode !== undefined && mode !== null && mode !== "tui")) {
				sessionGated = true;
				deactivateTool();
				return;
			}
			sessionGated = false;
			resolveSession(ctx);
			restore(ctx);
			const st = state as PersistedState;
			if (resolveHdPath()) {
				if ((await sendHd("start")) === "stale") return;
				persist();
			}
			attachFootFocus(ctx, generation);
			if (focusedNow("visit") === "focused" && (st.attention || st.unread)) {
				await forwardVisit();
			}
		});

		pi.on("session_shutdown", async () => {
			detachFootFocus();
		});

		pi.on("input", async (event, ctx) => {
			if (!enabledForCtx(ctx)) return;
			const source = (event as { source?: unknown }).source;
			if (source !== "interactive") return;
			beginRun();
			ownerInput = true;
			await forwardReply();
		});

		pi.on("before_agent_start", async (event, ctx) => {
			if (!enabledForCtx(ctx)) return;
			beginRun();
			const rec = event as unknown as Record<string, unknown>;
			if (rec.messageType === "custom" || rec.customType === "pi-bg-bash") {
				wakeRun = true;
				await forwardWake();
			}
		});

		pi.on("agent_start", async (event, ctx) => {
			if (!enabledForCtx(ctx)) return;
			beginRun();
			const rec = event as unknown as Record<string, unknown>;
			if (rec.messageType === "custom" || rec.customType === "pi-bg-bash") {
				wakeRun = true;
				await forwardWake();
			}
		});

		pi.on("message_start", async (event, ctx) => {
			if (!enabledForCtx(ctx)) return;
			const message = asRecord((event as { message?: unknown }).message);
			if (!message) return;
			if (message.role === "custom" && (message.customType === "pi-bg-bash" || message.customType !== undefined)) {
				beginRun();
				if (message.customType === "pi-bg-bash") {
					wakeRun = true;
					await forwardWake();
				}
				return;
			}
			if (message.role === "user") beginRun();
		});

		pi.on("message_end", async (event, ctx) => {
			if (!enabledForCtx(ctx)) return;
			const message = asRecord((event as { message?: unknown }).message);
			if (!message || message.role !== "assistant") return;
			beginRun();
			finalText = textParts(message.content).join("\n");
			const stop = message.stopReason;
			interrupted = stop === "aborted" || stop === "error";
		});

		pi.on("turn_end", async (event, ctx) => {
			if (!enabledForCtx(ctx)) return;
			const rec = event as unknown as Record<string, unknown>;
			const outcome = rec.outcome;
			if (typeof outcome === "string" && outcome !== "completed") interrupted = true;
			if (rec.error || rec.aborted === true) interrupted = true;
		});

		pi.on("agent_end", async () => {
			return;
		});

		pi.on("agent_settled", async (event, ctx) => {
			if (!enabledForCtx(ctx)) return;
			const st = ensureState(ctx);
			if (!inRun) {
				if (st.runSeq > 0 && st.runSeq <= st.lastHandledRunSeq) return;
				beginRun();
			}
			if (st.runSeq <= st.lastHandledRunSeq && st.lastHandledRunSeq > 0) {
				inRun = false;
				return;
			}
			const runSeq = st.runSeq;
			const finish = (preserveIntent = false) => {
				st.lastHandledRunSeq = runSeq;
				inRun = false;
				if (!preserveIntent) explicitIntent = null;
				finalText = "";
				wakeRun = false;
				ownerInput = false;
				replyForwarded = false;
				wakeForwarded = false;
				interrupted = false;
				persist();
			};
			const settledAborted = (event as unknown as Record<string, unknown>)?.aborted === true;
			if (settledAborted) { finish(); return; }
			let pendingMessages = true;
			try { pendingMessages = typeof ctx?.hasPendingMessages === "function" ? ctx.hasPendingMessages() !== false : true; }
			catch { pendingMessages = true; }
			let idle = false;
			try { idle = typeof ctx?.isIdle === "function" ? ctx.isIdle() === true : false; }
			catch { idle = false; }
			const explicit = explicitIntent;
			const kind: HandbackKind | null = explicit ?? classifyFinalText(finalText);
			if (!kind || interrupted) { finish(); return; }
			if (!idle || pendingMessages) { finish(true); return; }
			if (wakeRun && !ownerInput && !explicit) { finish(); return; }
			if (!explicit && pendingBackground()) { finish(); return; }
			if (kind === "done" && st.attention) { finish(); return; }
			const focusState = focusedNow(kind);
			await publish(kind, focusState);
			finish();
		});

		if (!worker && initialMode !== "print" && initialMode !== "rpc" && initialMode !== "json" && typeof pi.registerTool === "function") {
			pi.registerTool({
				name: TOOL_NAME,
				label: "Lead Handback",
				description: "Record that the lead is handing control back: needs_decision when the owner must choose or confirm, blocked when no permitted step remains. Call once at the end of the turn, instead of relying on prose alone. Records intent only; the notification is published when the agent settles.",
				promptGuidelines: [
					"Call lead_handback with kind needs_decision or blocked when handing the turn back for an owner decision or a real blocker; do not call it for ordinary completed replies.",
				],
				parameters: {
					type: "object",
					required: ["kind"],
					properties: {
						kind: {
							type: "string",
							enum: ["needs_decision", "blocked"],
							description: "needs_decision when the owner must decide, blocked when no permitted next step remains.",
						},
					},
				},
				async execute(_toolCallId: string, params: Record<string, unknown>, _signal: unknown, _onUpdate: unknown, ctx: ExtensionContext) {
					const raw = (params?.kind ?? params?.status ?? params?.decision) as unknown;
					const normalized = typeof raw === "string" ? raw.replace(/-/g, "_") : "";
					if (!enabledForCtx(ctx)) {
						return { content: [{ type: "text", text: "Handback tool is inactive in this mode." }], details: { ok: false }, isError: true };
					}
					if (normalized !== "needs_decision" && normalized !== "blocked") {
						return { content: [{ type: "text", text: "Error: kind must be needs_decision or blocked." }], details: { ok: false }, isError: true };
					}
					beginRun();
					explicitIntent = normalized;
					ensureState(ctx);
					persist();
					return { content: [{ type: "text", text: "Handback recorded." }], details: { ok: true, kind: normalized } };
				},
			});
		}
	};
}

export default function (pi: ExtensionAPI) {
	createLeadNotifyExtension()(pi);
}
