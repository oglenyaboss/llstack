import { describe, expect, test } from "bun:test";
import { chmodSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { createLeadNotifyExtension } from "../extensions/lead-notify";

type Handler = (event: Record<string, unknown>, ctx: Record<string, unknown>) => unknown;

function createApi(entries: Array<Record<string, unknown>> = []) {
	const handlers = new Map<string, Handler[]>();
	const tools: Array<Record<string, any>> = [];
	const activeTools: string[] = [];
	const appended: Array<{ customType: string; data: any }> = [];
	const api = {
		handlers, tools, activeTools, appended, entries,
		on(name: string, handler: Handler) { handlers.set(name, [...(handlers.get(name) ?? []), handler]); },
		registerTool(tool: Record<string, any>) {
			tools.push(tool);
			if (!activeTools.includes(tool.name)) activeTools.push(tool.name);
		},
		getActiveTools() { return [...activeTools]; },
		setActiveTools(names: string[]) { activeTools.splice(0, activeTools.length, ...names); },
		appendEntry(customType: string, data: any) {
			appended.push({ customType, data });
			entries.push({ type: "custom", customType, data });
		},
		async emit(name: string, event: Record<string, unknown>, ctx: Record<string, unknown>) {
			let result: unknown;
			for (const handler of handlers.get(name) ?? []) result = await handler(event, ctx);
			return result;
		},
	};
	return api;
}

function makeCtx(entries: Array<Record<string, unknown>> = [], opts: { mode?: string; sessionId?: string } = {}) {
	return {
		mode: opts.mode ?? "tui",
		cwd: "/tmp/myproj",
		sessionManager: {
			getSessionId: () => opts.sessionId ?? "sess-1",
			getBranch: () => entries,
			getEntries: () => entries,
		},
		isIdle: () => true,
		hasPendingMessages: () => false,
	};
}

function assistantMsg(text: string) {
	return { message: { role: "assistant", content: [{ type: "text", text }], stopReason: "stop" } };
}

async function replyRun(api: ReturnType<typeof createApi>, ctx: Record<string, unknown>, text: string) {
	await api.emit("input", { text: "owner reply", source: "interactive" }, ctx);
	await api.emit("before_agent_start", { prompt: "owner reply" }, ctx);
	await api.emit("agent_start", {}, ctx);
	await api.emit("message_end", assistantMsg(text), ctx);
	await api.emit("agent_settled", {}, ctx);
}

async function continuationRun(api: ReturnType<typeof createApi>, ctx: Record<string, unknown>, text: string) {
	await api.emit("agent_start", {}, ctx);
	await api.emit("message_end", assistantMsg(text), ctx);
	await api.emit("agent_settled", {}, ctx);
}

class FakeInput {
	listeners = new Set<(data: unknown) => void>();
	onCalls = 0;
	removeCalls = 0;
	saved: ((data: unknown) => void) | null = null;
	failOn = false;
	on(_event: string, cb: (data: unknown) => void) {
		this.onCalls++;
		if (this.failOn) throw new Error("attach failed");
		this.listeners.add(cb);
		this.saved = cb;
		return this;
	}
	removeListener(_event: string, cb: (data: unknown) => void) {
		this.removeCalls++;
		this.listeners.delete(cb);
		return this;
	}
	emit(data: unknown) {
		for (const cb of [...this.listeners]) cb(data);
	}
	get count() { return this.listeners.size; }
}

class FakeOutput {
	writes: string[] = [];
	fail = false;
	onWrite: (() => void) | null = null;
	write(data: string) {
		this.writes.push(String(data));
		if (this.fail) throw new Error("write failed");
		this.onWrite?.();
		return true;
	}
}

function installFoot(deps: Record<string, unknown> = {}, entries: Array<Record<string, unknown>> = []) {
	const launches: string[][] = [];
	const input = new FakeInput();
	const output = new FakeOutput();
	const api = createApi(entries);
	createLeadNotifyExtension({
		argv: [], env: {}, hdPath: null, platform: "linux",
		launch: (argv: string[]) => { launches.push([...argv]); },
		footFocus: { input, output },
		...deps,
	} as never)(api as never);
	return { api, launches, input, output, entries };
}

function installFootHd(deps: Record<string, unknown> = {}, entries: Array<Record<string, unknown>> = [], restoredSnapshot?: Record<string, unknown>) {
	const launches: string[][] = [];
	const hdEvents: Array<{ path: string; event: Record<string, any> }> = [];
	const input = new FakeInput();
	const output = new FakeOutput();
	const api = createApi(entries);
	let attentionId: string | null = typeof restoredSnapshot?.attention_id === "string" && restoredSnapshot.attention_id ? restoredSnapshot.attention_id : null;
	let attentionKind: string | null = attentionId && typeof restoredSnapshot?.phase === "string" ? restoredSnapshot.phase : null;
	const runHd = (path: string, event: Record<string, unknown>) => {
		const ev = event as Record<string, any>;
		hdEvents.push({ path, event: ev });
		const attention = ev.kind === "needs_decision" || ev.kind === "blocked";
		if (attention) {
			if (typeof ev.attention_id === "string" && ev.attention_id) attentionId = ev.attention_id;
			attentionKind = ev.kind;
		} else if (ev.kind === "reply") {
			attentionId = null;
			attentionKind = null;
		}
		const retained = ev.kind === "visit";
		const snapshot = ev.kind === "start" && restoredSnapshot ? restoredSnapshot : {
			v: 1, session: ev.session, generation: 1, revision: 1,
			phase: retained && attentionKind ? attentionKind : ev.kind, active_asks: [], asks: [],
			attention_id: attention || retained ? attentionId : null,
			attention_unresolved: attention || (retained && attentionId !== null),
			unread: attention || ev.kind === "done",
			visited: retained,
			delivery_eligible: false, delivery_attempts: 0, pr: null, reviewers: null,
		};
		return { status: 0, stdout: JSON.stringify({ accepted: true, reason: null, generation: 1, revision: 1, snapshot, delivery_attempted: false, delivered: false, superseded: false }) };
	};
	createLeadNotifyExtension({
		argv: [], env: {}, hdPath: "/fake/hd", platform: "linux", runHd,
		launch: (argv: string[]) => { launches.push([...argv]); },
		footFocus: { input, output },
		...deps,
	} as never)(api as never);
	return { api, launches, hdEvents, input, output, entries };
}

function installFootSubprocess(deps: Record<string, unknown> = {}, entries: Array<Record<string, unknown>> = []) {
	const launches: string[][] = [];
	const dir = mkdtempSync(join(tmpdir(), "lead-foot-hd-"));
	const recordPath = join(dir, "records.txt");
	const hdPath = join(dir, "hd");
	writeFileSync(recordPath, "");
	const snapshot = { v: 1, session: "sess-1", generation: 1, revision: 1, phase: "idle", active_asks: [], asks: [], attention_id: null, attention_unresolved: false, unread: false, visited: false, delivery_eligible: false, delivery_attempts: 0, pr: null, reviewers: null };
	const stdoutJson = JSON.stringify({ accepted: true, reason: null, generation: 1, revision: 1, snapshot, delivery_attempted: false, delivered: false, superseded: false });
	const script = ["#!/bin/sh", `printf '%s\\n%s\\n' \"\${HD_PI_FOOT_FOCUS-__ABSENT__}\" \"$(cat)\" >> '${recordPath}'`, `printf '%s' '${stdoutJson}'`].join("\n") + "\n";
	writeFileSync(hdPath, script);
	chmodSync(hdPath, 0o755);
	const input = new FakeInput();
	const output = new FakeOutput();
	const api = createApi(entries);
	createLeadNotifyExtension({
		argv: [], env: {}, hdPath, platform: "linux",
		launch: (argv: string[]) => { launches.push([...argv]); },
		footFocus: { input, output },
		...deps,
	} as never)(api as never);
	return { api, launches, dir, recordPath, hdPath, input, output, entries };
}

function readSubprocessRecords(recordPath: string) {
	const lines = readFileSync(recordPath, "utf8").split("\n").filter((line) => line !== "");
	const records: Array<{ hint: string; event: Record<string, any> }> = [];
	for (let i = 0; i + 1 < lines.length; i += 2) {
		records.push({ hint: lines[i] ?? "", event: JSON.parse(lines[i + 1] ?? "{}") });
	}
	return records;
}

function lastState(entries: Array<Record<string, any>>) {
	for (let i = entries.length - 1; i >= 0; i--) if (entries[i]?.customType === "lead-notify-state") return entries[i].data;
	return null;
}

function makeOmarchyHelper(opts: { fail?: boolean } = {}) {
	const dir = mkdtempSync(join(tmpdir(), "lead-omarchy-"));
	const recordPath = join(dir, "argv.txt");
	const helperPath = join(dir, "omarchy.py");
	writeFileSync(recordPath, "");
	const lines = [
		"import sys",
		`with open(${JSON.stringify(recordPath)}, "a", encoding="utf-8") as fh: fh.write("\\n".join(sys.argv[1:]) + "\\n---\\n")`,
	];
	if (opts.fail) lines.push("raise SystemExit(3)");
	writeFileSync(helperPath, lines.join("\n") + "\n");
	return { dir, recordPath, helperPath };
}

function readOmarchyRecord(recordPath: string): string {
	return readFileSync(recordPath, "utf8");
}

describe("lead-notify foot focus", () => {
	test("R1 unknown and nonfocus data suppress launches", async () => {
		const { api, launches, input, output, entries } = installFoot({}, []);
		const ctx = makeCtx(entries);
		await api.emit("session_start", {}, ctx);
		expect(output.writes).toEqual(["\u001b[?1004h"]);
		expect(input.count).toBe(1);
		input.emit("hello");
		input.emit("\u001b[Iextra");
		input.emit("\u001b[I\n");
		input.emit(Buffer.from("\u001b[Ix"));
		input.emit(Buffer.from("abc"));
		input.emit(123 as unknown);
		await replyRun(api, ctx, "Finished.");
		expect(launches.length).toBe(0);
	});

	test("R1 exact out then ordinary settled launches once", async () => {
		const { api, launches, input, entries } = installFoot({}, []);
		const ctx = makeCtx(entries);
		await api.emit("session_start", {}, ctx);
		input.emit(Buffer.from("\u001b[O"));
		await replyRun(api, ctx, "Finished.");
		expect(launches.length).toBe(1);
		expect(launches[0]?.join(" ")).toContain("Done");
	});

	test("R1 exact in then ordinary settled launches nothing and marks visited", async () => {
		const { api, launches, input, entries } = installFoot({}, []);
		const ctx = makeCtx(entries);
		await api.emit("session_start", {}, ctx);
		input.emit("\u001b[I");
		await replyRun(api, ctx, "Finished.");
		expect(launches.length).toBe(0);
		expect(lastState(entries)?.visited).toBe(true);
		expect(lastState(entries)?.unread).toBe(false);
	});

	test("R2 away question launches once; focus in twice clears unread, preserves attention, no rearm", async () => {
		const { api, launches, input, entries } = installFoot({}, []);
		const ctx = makeCtx(entries);
		await api.emit("session_start", {}, ctx);
		input.emit("\u001b[O");
		await replyRun(api, ctx, "Which option?");
		expect(launches.length).toBe(1);
		const attId = lastState(entries)?.attention?.id;
		expect(lastState(entries)?.unread).toBe(true);
		input.emit("\u001b[I");
		input.emit(Buffer.from("\u001b[I"));
		expect(lastState(entries)?.unread).toBe(false);
		expect(lastState(entries)?.visited).toBe(true);
		expect(lastState(entries)?.attention?.id).toBe(attId);
		expect(lastState(entries)?.attention?.kind).toBe("needs_decision");
		expect(launches.length).toBe(1);
		await continuationRun(api, ctx, "Which option should I take?");
		expect(launches.length).toBe(1);
		expect(lastState(entries)?.attention?.id).toBe(attId);
	});

	test("R2 hd question plus focus in twice yields exactly one visit and zero reply", async () => {
		const { api, launches, hdEvents, input, entries } = installFootHd({}, []);
		const ctx = makeCtx(entries);
		await api.emit("session_start", {}, ctx);
		input.emit("\u001b[O");
		await replyRun(api, ctx, "Which option?");
		expect(hdEvents.filter((e: any) => e.event.kind === "needs_decision").length).toBe(1);
		expect(launches.length).toBe(0);
		input.emit("\u001b[I");
		input.emit("\u001b[I");
		await new Promise<void>((resolve) => setTimeout(resolve, 0));
		const kinds = hdEvents.map((e: any) => e.event.kind);
		expect(kinds.filter((k: string) => k === "visit").length).toBe(1);
		expect(kinds).not.toContain("reply");
		expect(lastState(entries)?.unread).toBe(false);
		expect(lastState(entries)?.attention?.kind).toBe("needs_decision");
	});

	test("R2 hd done plus focus in twice yields exactly one visit and zero reply", async () => {
		const { api, launches, hdEvents, input, entries } = installFootHd({}, []);
		const ctx = makeCtx(entries);
		await api.emit("session_start", {}, ctx);
		input.emit("\u001b[O");
		await replyRun(api, ctx, "Finished.");
		expect(hdEvents.filter((e: any) => e.event.kind === "done").length).toBe(1);
		expect(launches.length).toBe(0);
		input.emit("\u001b[I");
		input.emit("\u001b[I");
		await new Promise<void>((resolve) => setTimeout(resolve, 0));
		const kinds = hdEvents.map((e: any) => e.event.kind);
		expect(kinds.filter((k: string) => k === "done").length).toBe(1);
		expect(kinds.filter((k: string) => k === "visit").length).toBe(1);
		expect(kinds).not.toContain("reply");
		expect(lastState(entries)?.unread).toBe(false);
	});

	test("R2 sync initial in on write with restored unread yields one visit", async () => {
		const snapshot = { v: 1, session: "sess-1", generation: 1, revision: 7, phase: "needs_decision", active_asks: [], asks: [], attention_id: "att-old", attention_unresolved: true, unread: true, visited: false, delivery_eligible: false, delivery_attempts: 1, pr: null, reviewers: null };
		const { api, hdEvents, input, output, entries } = installFootHd({}, [], snapshot);
		output.onWrite = () => input.emit("\u001b[I");
		const ctx = makeCtx(entries);
		await api.emit("session_start", {}, ctx);
		expect(output.writes).toEqual(["\u001b[?1004h"]);
		const kinds = hdEvents.map((e: any) => e.event.kind);
		expect(kinds.filter((k: string) => k === "visit").length).toBe(1);
		expect(kinds).not.toContain("reply");
		expect(lastState(entries)?.unread).toBe(false);
		input.emit("\u001b[I");
		expect(hdEvents.map((e: any) => e.event.kind).filter((k: string) => k === "visit").length).toBe(1);
	});

	test("R2 failed write leaks no listener and launches nothing", async () => {
		const { api, launches, input, output, entries } = installFoot({}, []);
		output.fail = true;
		const ctx = makeCtx(entries);
		await api.emit("session_start", {}, ctx);
		expect(input.count).toBe(0);
		await replyRun(api, ctx, "Finished.");
		expect(launches.length).toBe(0);
	});

	test("R2 failed attach writes nothing, leaks nothing, fails closed", async () => {
		const { api, launches, input, output, entries } = installFoot({}, []);
		input.failOn = true;
		const ctx = makeCtx(entries);
		await api.emit("session_start", {}, ctx);
		expect(input.count).toBe(0);
		expect(output.writes.length).toBe(0);
		await replyRun(api, ctx, "Finished.");
		expect(launches.length).toBe(0);
	});

	test("R3 delayed hd start pending at shutdown never attaches", async () => {
		let resolveStart: (value: { status: number; stdout: string }) => void = () => {};
		const startPromise = new Promise<{ status: number; stdout: string }>((resolve) => { resolveStart = resolve; });
		const { api, input, output, entries } = installFoot({
			hdPath: "/fake/hd",
			runHd: (_path: string, event: Record<string, unknown>) => {
				if (event.kind !== "start") return { status: 0, stdout: JSON.stringify({ accepted: true, generation: 1, snapshot: { generation: 1, attention_id: null, unread: false, visited: true } }) };
				return startPromise;
			},
		}, []);
		const ctx = makeCtx(entries);
		const starting = api.emit("session_start", {}, ctx);
		await api.emit("session_shutdown", {}, ctx);
		expect(input.count).toBe(0);
		expect(output.writes).toEqual([]);
		resolveStart({ status: 0, stdout: JSON.stringify({ accepted: true, generation: 1, snapshot: { generation: 1, attention_id: null, unread: true, visited: false } }) });
		await starting;
		expect(input.count).toBe(0);
		expect(output.writes).toEqual([]);
	});

	test("R3 restart keeps one listener, gated restart and shutdown remove it, stale callback is inert", async () => {
		const { api, launches, input, output, entries } = installFoot({}, []);
		const ctx = makeCtx(entries);
		await api.emit("session_start", {}, ctx);
		expect(input.count).toBe(1);
		expect(output.writes.length).toBe(1);
		await api.emit("session_start", {}, ctx);
		expect(input.count).toBe(1);
		expect(output.writes.length).toBe(2);
		input.emit("\u001b[O");
		await replyRun(api, ctx, "Which option?");
		expect(launches.length).toBe(1);
		expect(lastState(entries)?.unread).toBe(true);
		const stale = input.saved;
		expect(stale).not.toBeNull();
		await api.emit("session_shutdown", {}, ctx);
		expect(input.count).toBe(0);
		stale?.("\u001b[I");
		expect(lastState(entries)?.unread).toBe(true);
		expect(launches.length).toBe(1);
		await api.emit("session_start", {}, ctx);
		expect(input.count).toBe(1);
		await api.emit("session_start", {}, makeCtx(entries, { mode: "rpc" }));
		expect(input.count).toBe(0);
		const writesAfterGated = output.writes.length;
		await api.emit("session_start", {}, makeCtx(entries, { mode: "rpc" }));
		expect(output.writes.length).toBe(writesAfterGated);
	});

	test("R3 ineligible sessions touch no streams", async () => {
		const cases: Array<{ name: string; deps: Record<string, unknown>; ctxOpts?: { mode?: string } }> = [
			{ name: "worker", deps: { env: { HD_WORKER: "1" } } },
			{ name: "non-tui", deps: {}, ctxOpts: { mode: "rpc" } },
			{ name: "muted", deps: { env: { HD_NOTIFY: "off" } } },
			{ name: "herdr", deps: { env: { HERDR_ENV: "1", HERDR_PANE_ID: "w1:p1" } } },
			{ name: "darwin", deps: { platform: "darwin" } },
			{ name: "focusProbe", deps: { focusProbe: () => false } },
		];
		for (const c of cases) {
			const entries: Array<Record<string, unknown>> = [];
			const { api, launches, input, output } = installFoot(c.deps, entries);
			const ctx = makeCtx(entries, c.ctxOpts);
			await api.emit("session_start", {}, ctx);
			expect([c.name, input.onCalls, input.removeCalls, output.writes.length]).toEqual([c.name, 0, 0, 0]);
			if (c.name === "focusProbe") {
				await replyRun(api, ctx, "Finished.");
				expect(launches.length).toBe(1);
			}
		}
	});

	test("F1 pending A visit cannot overwrite B after restart", async () => {
		const hdResult = (generation: number, snapshot: Record<string, unknown>) => ({ status: 0, stdout: JSON.stringify({ accepted: true, generation, snapshot }) });
		let starts = 0;
		let resolveVisit: (value: ReturnType<typeof hdResult>) => void = () => {};
		const visitPromise = new Promise<ReturnType<typeof hdResult>>((resolve) => { resolveVisit = resolve; });
		const kinds: string[] = [];
		const { api, input, entries } = installFoot({
			hdPath: "/fake/hd",
			runHd: (_path: string, event: Record<string, unknown>) => {
				const ev = event as Record<string, any>;
				kinds.push(String(ev.kind));
				if (ev.kind === "start") {
					starts++;
					return starts === 1
						? hdResult(1, { generation: 1, attention_id: "att-a", phase: "needs_decision", unread: true, visited: false })
						: hdResult(2, { generation: 2, attention_id: "att-b", phase: "needs_decision", unread: true, visited: false });
				}
				if (ev.kind === "visit") return visitPromise;
				return hdResult(1, { generation: 1, attention_id: null, phase: "idle", unread: false, visited: false });
			},
		}, []);
		const ctxA = makeCtx(entries, { sessionId: "sess-a" });
		const ctxB = makeCtx(entries, { sessionId: "sess-b" });
		await api.emit("session_start", {}, ctxA);
		input.emit("\u001b[I");
		expect(kinds.filter((k) => k === "visit").length).toBe(1);
		await api.emit("session_shutdown", {}, ctxA);
		await api.emit("session_start", {}, ctxB);
		expect(input.count).toBe(1);
		expect(lastState(entries)?.session).toBe("sess-b");
		expect(lastState(entries)?.generation).toBe(2);
		expect(lastState(entries)?.unread).toBe(true);
		resolveVisit(hdResult(1, { generation: 1, attention_id: "att-a", phase: "needs_decision", unread: false, visited: true }));
		await new Promise<void>((resolve) => setTimeout(resolve, 0));
		expect(lastState(entries)?.session).toBe("sess-b");
		expect(lastState(entries)?.generation).toBe(2);
		expect(lastState(entries)?.unread).toBe(true);
		expect(kinds.filter((k) => k === "visit").length).toBe(1);
	});

	test("F2 focus in during pending hd done reconciles once after done", async () => {
		const hdResult = (generation: number, snapshot: Record<string, unknown>) => ({ status: 0, stdout: JSON.stringify({ accepted: true, generation, snapshot }) });
		let resolveDone: (value: ReturnType<typeof hdResult>) => void = () => {};
		const donePromise = new Promise<ReturnType<typeof hdResult>>((resolve) => { resolveDone = resolve; });
		const kinds: string[] = [];
		const { api, input, entries } = installFoot({
			hdPath: "/fake/hd",
			runHd: (_path: string, event: Record<string, unknown>) => {
				const ev = event as Record<string, any>;
				kinds.push(String(ev.kind));
				if (ev.kind === "done") return donePromise;
				if (ev.kind === "visit") return hdResult(1, { generation: 1, attention_id: null, phase: "visit", unread: false, visited: true });
				return hdResult(1, { generation: 1, attention_id: null, phase: "idle", unread: false, visited: false });
			},
		}, []);
		const ctx = makeCtx(entries);
		await api.emit("session_start", {}, ctx);
		input.emit("\u001b[O");
		await api.emit("input", { text: "owner reply", source: "interactive" }, ctx);
		await api.emit("before_agent_start", { prompt: "owner reply" }, ctx);
		await api.emit("agent_start", {}, ctx);
		await api.emit("message_end", assistantMsg("Finished."), ctx);
		const settling = api.emit("agent_settled", {}, ctx);
		expect(kinds).toEqual(["start", "done"]);
		input.emit("\u001b[I");
		input.emit("\u001b[O");
		await new Promise<void>((resolve) => setTimeout(resolve, 0));
		expect(kinds.filter((k) => k === "visit").length).toBe(0);
		resolveDone(hdResult(1, { generation: 1, attention_id: null, phase: "done", unread: true, visited: false }));
		await settling;
		await new Promise<void>((resolve) => setTimeout(resolve, 0));
		expect(kinds).toEqual(["start", "done", "visit"]);
		expect(lastState(entries)?.unread).toBe(false);
		input.emit("\u001b[I");
		await new Promise<void>((resolve) => setTimeout(resolve, 0));
		expect(kinds.filter((k) => k === "visit").length).toBe(1);
		expect(lastState(entries)?.unread).toBe(false);
	});

	test("F3 freebsd foot dependency ignored uses away fallback", async () => {
		const { api, launches, input, output, entries } = installFoot({ platform: "freebsd" }, []);
		const ctx = makeCtx(entries);
		await api.emit("session_start", {}, ctx);
		expect(input.onCalls).toBe(0);
		expect(output.writes).toEqual([]);
		await replyRun(api, ctx, "Finished.");
		expect(launches.length).toBe(1);
	});

	test("F4 focus in during pending standalone launcher visits immediately", async () => {
		let resolveLaunch: () => void = () => {};
		const launchPromise = new Promise<void>((resolve) => { resolveLaunch = resolve; });
		const launched: string[][] = [];
		const { api, input, entries } = installFoot({
			launch: (argv: string[]) => { launched.push([...argv]); return launchPromise; },
		}, []);
		const ctx = makeCtx(entries);
		await api.emit("session_start", {}, ctx);
		input.emit("\u001b[O");
		await api.emit("input", { text: "owner reply", source: "interactive" }, ctx);
		await api.emit("before_agent_start", { prompt: "owner reply" }, ctx);
		await api.emit("agent_start", {}, ctx);
		await api.emit("message_end", assistantMsg("Which option?"), ctx);
		const settling = api.emit("agent_settled", {}, ctx);
		expect(launched.length).toBe(1);
		expect(lastState(entries)?.unread).toBe(true);
		expect(lastState(entries)?.visited).toBe(false);
		input.emit("\u001b[I");
		await new Promise<void>((resolve) => setTimeout(resolve, 0));
		expect(lastState(entries)?.unread).toBe(false);
		expect(lastState(entries)?.visited).toBe(true);
		expect(lastState(entries)?.attention?.kind).toBe("needs_decision");
		resolveLaunch();
		await settling;
		await new Promise<void>((resolve) => setTimeout(resolve, 0));
		expect(launched.length).toBe(1);
		expect(lastState(entries)?.unread).toBe(false);
		expect(lastState(entries)?.visited).toBe(true);
	});

	test("F5 rejected hd done after focus in reconciles prior unread once", async () => {
		const hdResult = (generation: number, snapshot: Record<string, unknown>) => ({ status: 0, stdout: JSON.stringify({ accepted: true, generation, snapshot }) });
		let resolveDone: (value: { status: number; stdout: string }) => void = () => {};
		const donePromise = new Promise<{ status: number; stdout: string }>((resolve) => { resolveDone = resolve; });
		const kinds: string[] = [];
		const { api, launches, input, entries } = installFoot({
			hdPath: "/fake/hd",
			runHd: (_path: string, event: Record<string, unknown>) => {
				const ev = event as Record<string, any>;
				kinds.push(String(ev.kind));
				if (ev.kind === "start") return hdResult(1, { generation: 1, attention_id: null, phase: "done", unread: true, visited: false });
				if (ev.kind === "done") return donePromise;
				if (ev.kind === "visit") return hdResult(1, { generation: 1, attention_id: null, phase: "visit", unread: false, visited: true });
				return hdResult(1, { generation: 1, attention_id: null, phase: "idle", unread: false, visited: false });
			},
		}, []);
		const ctx = makeCtx(entries);
		await api.emit("session_start", {}, ctx);
		expect(lastState(entries)?.unread).toBe(true);
		input.emit("\u001b[O");
		await api.emit("agent_start", {}, ctx);
		await api.emit("message_end", assistantMsg("Finished."), ctx);
		const settling = api.emit("agent_settled", {}, ctx);
		expect(kinds).toEqual(["start", "done"]);
		input.emit("\u001b[I");
		resolveDone({ status: 0, stdout: JSON.stringify({ accepted: false, reason: "stale_generation", generation: 1, snapshot: {} }) });
		await settling;
		await new Promise<void>((resolve) => setTimeout(resolve, 0));
		expect(kinds).toEqual(["start", "done", "visit"]);
		expect(kinds).not.toContain("reply");
		expect(launches.length).toBe(0);
		expect(lastState(entries)?.unread).toBe(false);
	});

	test("R1 defaultRunHd child sees absent then unknown/focused/away hints, no focus wire fields", async () => {
		const parentEnv: Record<string, string> = { HD_PI_FOOT_FOCUS: "away" };
		const { api, launches, dir, recordPath, input, entries } = installFootSubprocess({ env: parentEnv }, []);
		const previousFootFocus = process.env.HD_PI_FOOT_FOCUS;
		process.env.HD_PI_FOOT_FOCUS = "away";
		let records: Array<{ hint: string; event: Record<string, any> }> = [];
		let parentAfter: string | undefined;
		try {
			const ctx = makeCtx(entries);
			await api.emit("session_start", {}, ctx);
			await replyRun(api, ctx, "Finished.");
			input.emit("\u001b[I");
			await replyRun(api, ctx, "Finished.");
			input.emit("\u001b[O");
			await replyRun(api, ctx, "Which option?");
			records = readSubprocessRecords(recordPath);
			parentAfter = process.env.HD_PI_FOOT_FOCUS;
		} finally {
			if (previousFootFocus === undefined) delete process.env.HD_PI_FOOT_FOCUS;
			else process.env.HD_PI_FOOT_FOCUS = previousFootFocus;
			rmSync(dir, { recursive: true, force: true });
		}
		expect(parentEnv).toEqual({ HD_PI_FOOT_FOCUS: "away" });
		expect(parentAfter).toBe("away");
		expect(records.map((r) => r.event.kind)).toEqual(["start", "done", "done", "visit", "needs_decision"]);
		expect(records.map((r) => r.hint)).toEqual(["__ABSENT__", "unknown", "focused", "__ABSENT__", "away"]);
		for (const record of records) {
			for (const key of Object.keys(record.event)) expect(key.toLowerCase()).not.toContain("focus");
		}
		expect(launches.length).toBe(0);
	});

	test("R1 inherited away stripped on noneligible handback and parent unchanged", async () => {
		const parentEnv: Record<string, string> = { HD_PI_FOOT_FOCUS: "away" };
		const { api, dir, recordPath, input, entries } = installFootSubprocess({ env: parentEnv, focusProbe: () => false }, []);
		const previousFootFocus = process.env.HD_PI_FOOT_FOCUS;
		process.env.HD_PI_FOOT_FOCUS = "away";
		let records: Array<{ hint: string; event: Record<string, any> }> = [];
		let parentAfter: string | undefined;
		try {
			const ctx = makeCtx(entries);
			await api.emit("session_start", {}, ctx);
			await replyRun(api, ctx, "Finished.");
			records = readSubprocessRecords(recordPath);
			parentAfter = process.env.HD_PI_FOOT_FOCUS;
		} finally {
			if (previousFootFocus === undefined) delete process.env.HD_PI_FOOT_FOCUS;
			else process.env.HD_PI_FOOT_FOCUS = previousFootFocus;
			rmSync(dir, { recursive: true, force: true });
		}
		expect(input.onCalls).toBe(0);
		expect(parentEnv).toEqual({ HD_PI_FOOT_FOCUS: "away" });
		expect(parentAfter).toBe("away");
		expect(records.map((r) => r.event.kind)).toEqual(["start", "done"]);
		expect(records.map((r) => r.hint)).toEqual(["__ABSENT__", "__ABSENT__"]);
	});

	test("R2 plain omarchy unknown/focused then away done calls helper once with safe normal argv", async () => {
		const { dir, recordPath, helperPath } = makeOmarchyHelper();
		try {
			const { api, launches, input, entries } = installFoot(
				{ launch: undefined, launchNotify: undefined, omarchyHelper: helperPath },
				[],
			);
			const ctx = makeCtx(entries);
			await api.emit("session_start", {}, ctx);
			await replyRun(api, ctx, "Finished. RAW-REPLY-SENTINEL");
			expect(readOmarchyRecord(recordPath)).toBe("");
			input.emit("\u001b[I");
			await replyRun(api, ctx, "Finished. RAW-REPLY-SENTINEL");
			expect(readOmarchyRecord(recordPath)).toBe("");
			input.emit("\u001b[O");
			await replyRun(api, ctx, "Finished. RAW-REPLY-SENTINEL");
			const record = readOmarchyRecord(recordPath);
			expect(record.split("\n---\n").filter(Boolean)).toEqual([
				["notify-send", "-a", "hd", "-u", "normal", "Done", "myproj · Done"].join("\n"),
			]);
			expect(record).not.toContain("RAW-REPLY-SENTINEL");
			expect(record).not.toContain("owner reply");
			expect(launches).toEqual([]);
		} finally {
			rmSync(dir, { recursive: true, force: true });
		}
	});

	test("R2 plain omarchy relative helper path never calls helper", async () => {
		const { dir, recordPath } = makeOmarchyHelper();
		const previousCwd = process.cwd();
		try {
			process.chdir(dir);
			const { api, launches, input, entries } = installFoot(
				{ launch: undefined, launchNotify: undefined, omarchyHelper: "omarchy.py" },
				[],
			);
			const ctx = makeCtx(entries);
			await api.emit("session_start", {}, ctx);
			input.emit("\u001b[O");
			await replyRun(api, ctx, "Finished.");
			expect(readOmarchyRecord(recordPath)).toBe("");
			expect(launches).toEqual([]);
		} finally {
			process.chdir(previousCwd);
			rmSync(dir, { recursive: true, force: true });
		}
	});

	test("R2 plain omarchy injected launcher wins and helper not called", async () => {
		const { dir, recordPath, helperPath } = makeOmarchyHelper();
		try {
			const { api, launches, input, entries } = installFoot({ omarchyHelper: helperPath }, []);
			const ctx = makeCtx(entries);
			await api.emit("session_start", {}, ctx);
			input.emit("\u001b[O");
			await replyRun(api, ctx, "Finished.");
			expect(launches).toEqual([
				["notify-send", "-a", "hd", "-u", "normal", "Done", "myproj · Done"],
			]);
			expect(readOmarchyRecord(recordPath)).toBe("");
		} finally {
			rmSync(dir, { recursive: true, force: true });
		}
	});

	test("R2 plain omarchy injected launchNotify wins and helper not called", async () => {
		const { dir, recordPath, helperPath } = makeOmarchyHelper();
		const notifyLaunches: string[][] = [];
		try {
			const { api, launches, input, entries } = installFoot(
				{
					launch: undefined,
					launchNotify: (argv: string[]) => { notifyLaunches.push([...argv]); },
					omarchyHelper: helperPath,
				},
				[],
			);
			const ctx = makeCtx(entries);
			await api.emit("session_start", {}, ctx);
			input.emit("\u001b[O");
			await replyRun(api, ctx, "Finished.");
			expect(notifyLaunches).toEqual([
				["notify-send", "-a", "hd", "-u", "normal", "Done", "myproj · Done"],
			]);
			expect(launches).toEqual([]);
			expect(readOmarchyRecord(recordPath)).toBe("");
		} finally {
			rmSync(dir, { recursive: true, force: true });
		}
	});

	test("R2 plain omarchy hd success remains authority and helper not called", async () => {
		const { dir, recordPath, helperPath } = makeOmarchyHelper();
		try {
			const { api, launches, hdEvents, input, entries } = installFootHd(
				{ launch: undefined, launchNotify: undefined, omarchyHelper: helperPath },
				[],
			);
			const ctx = makeCtx(entries);
			await api.emit("session_start", {}, ctx);
			input.emit("\u001b[O");
			await replyRun(api, ctx, "Finished.");
			expect(hdEvents.filter((e: any) => e.event.kind === "done").length).toBe(1);
			expect(launches).toEqual([]);
			expect(readOmarchyRecord(recordPath)).toBe("");
		} finally {
			rmSync(dir, { recursive: true, force: true });
		}
	});

	test("R2 plain omarchy noneligible cases never call helper", async () => {
		const cases: Array<{ name: string; deps: Record<string, unknown> }> = [
			{ name: "darwin", deps: { platform: "darwin" } },
			{ name: "freebsd", deps: { platform: "freebsd" } },
			{ name: "sheprd-route", deps: { route: "sheprd" } },
			{ name: "focusProbe", deps: { focusProbe: () => false } },
			{ name: "muted", deps: { env: { HD_NOTIFY: "off" } } },
			{ name: "herdr", deps: { env: { HERDR_ENV: "1", HERDR_PANE_ID: "w1:p1" } } },
			{ name: "worker", deps: { env: { HD_WORKER: "1" } } },
		];
		for (const c of cases) {
			const { dir, recordPath, helperPath } = makeOmarchyHelper();
			try {
				const { api, launches, input, entries } = installFoot(
					{ launch: undefined, launchNotify: undefined, omarchyHelper: helperPath, ...c.deps },
					[],
				);
				const ctx = makeCtx(entries);
				await api.emit("session_start", {}, ctx);
				input.emit("\u001b[O");
				await replyRun(api, ctx, "Finished.");
				expect([c.name, readOmarchyRecord(recordPath)]).toEqual([c.name, ""]);
				expect(launches).toEqual([]);
			} finally {
				rmSync(dir, { recursive: true, force: true });
			}
		}
	});

	test("R2 plain omarchy helper failure is swallowed with no retry", async () => {
		const { dir, recordPath, helperPath } = makeOmarchyHelper({ fail: true });
		try {
			const { api, launches, input, entries } = installFoot(
				{ launch: undefined, launchNotify: undefined, omarchyHelper: helperPath },
				[],
			);
			const ctx = makeCtx(entries);
			await api.emit("session_start", {}, ctx);
			input.emit("\u001b[O");
			await replyRun(api, ctx, "Finished.");
			const record = readOmarchyRecord(recordPath);
			expect(record.split("\n---\n").filter(Boolean).length).toBe(1);
			expect(record).toContain("Done");
			expect(launches).toEqual([]);
		} finally {
			rmSync(dir, { recursive: true, force: true });
		}
	});
});
