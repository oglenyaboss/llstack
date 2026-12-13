import { afterEach, describe, expect, test } from "bun:test";
import leadNotify, { classifyFinalText, createLeadNotifyExtension, findHdPath, TOOL_NAME } from "../extensions/lead-notify";

type Handler = (event: Record<string, unknown>, ctx: Record<string, unknown>) => unknown;
const REGISTRY = Symbol.for("pi-bg-bash.registry");
const HOLDS = Symbol.for("pi.completion-holds.v1");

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

function makeCtx(entries: Array<Record<string, unknown>> = [], opts: { mode?: string; sessionId?: string; pending?: boolean; idle?: boolean; cwd?: string } = {}) {
	return {
		mode: opts.mode ?? "tui",
		cwd: opts.cwd ?? "/tmp/myproj",
		sessionManager: {
			getSessionId: () => opts.sessionId ?? "sess-1",
			getBranch: () => entries,
			getEntries: () => entries,
		},
		isIdle: () => opts.idle ?? true,
		hasPendingMessages: () => opts.pending ?? false,
	};
}

function assistantMsg(text: string, extra: Record<string, unknown> = {}) {
	return { message: { role: "assistant", content: [{ type: "text", text }], stopReason: "stop", ...extra } };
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

async function wakeRun(api: ReturnType<typeof createApi>, ctx: Record<string, unknown>, text = "Background task finished.") {
	await api.emit("message_start", { message: { role: "custom", customType: "pi-bg-bash", content: "done" } }, ctx);
	await api.emit("agent_start", {}, ctx);
	await api.emit("message_end", assistantMsg(text), ctx);
	await api.emit("agent_settled", {}, ctx);
}

async function wakeExplicitRun(api: ReturnType<typeof createApi>, ctx: Record<string, unknown>, tool: Record<string, any>, kind: string, text: string, settled: Record<string, unknown> = {}) {
	await api.emit("message_start", { message: { role: "custom", customType: "pi-bg-bash", content: "done" } }, ctx);
	await tool.execute(`wake-${kind}`, { kind }, undefined, undefined, ctx);
	await api.emit("message_end", assistantMsg(text), ctx);
	await api.emit("agent_settled", settled, ctx);
}

function install(deps: Record<string, unknown> = {}, entries: Array<Record<string, unknown>> = []) {
	const launches: string[][] = [];
	const hdEvents: Array<{ path: string; event: Record<string, any> }> = [];
	const api = createApi(entries);
	createLeadNotifyExtension({
		argv: [],
		env: {},
		hdPath: null,
		platform: "linux",
		launch: (argv: string[]) => { launches.push([...argv]); },
		...deps,
	} as never)(api as never);
	return { api, launches, hdEvents, entries };
}

function hdOk(event: Record<string, any>, generation = 1, snapshot?: Record<string, unknown>) {
	const attentionKinds = ["needs_decision", "blocked"];
	const snap = snapshot ?? {
		v: 1, session: event.session, generation, revision: 1,
		phase: attentionKinds.includes(event.kind) ? event.kind : event.kind === "done" ? "done" : "idle",
		active_asks: [], asks: [],
		attention_id: attentionKinds.includes(event.kind) ? (event.attention_id ?? null) : null,
		attention_unresolved: attentionKinds.includes(event.kind),
		unread: [...attentionKinds, "done"].includes(event.kind),
		visited: false, delivery_eligible: false, delivery_attempts: 0, pr: null, reviewers: null,
	};
	return { status: 0, stdout: JSON.stringify({ accepted: true, reason: null, generation, revision: 1, snapshot: snap, delivery_attempted: false, delivered: false, superseded: false }) };
}

function installHd(deps: Record<string, unknown> = {}, entries: Array<Record<string, unknown>> = []) {
	const launches: string[][] = [];
	const hdEvents: Array<{ path: string; event: Record<string, any> }> = [];
	const api = createApi(entries);
	const runHd = deps.runHd ?? ((path: string, event: Record<string, unknown>) => {
		hdEvents.push({ path, event: event as Record<string, any> });
		return hdOk(event as Record<string, any>);
	});
	createLeadNotifyExtension({
		argv: [], env: {}, hdPath: "/fake/hd", platform: "linux", runHd,
		launch: (argv: string[]) => { launches.push([...argv]); },
		...deps,
	} as never)(api as never);
	return { api, launches, hdEvents, entries };
}

function lastState(entries: Array<Record<string, any>>) {
	for (let i = entries.length - 1; i >= 0; i--) if (entries[i]?.customType === "lead-notify-state") return entries[i].data;
	return null;
}

afterEach(() => {
	delete (globalThis as any)[REGISTRY];
	delete (globalThis as any)[HOLDS];
});

describe("lead-notify", () => {
	test("R1 HD_WORKER=1 registers no tool and sends no notification", async () => {
		const { api, launches, hdEvents } = installHd({ env: { HD_WORKER: "1" } });
		expect(api.tools.length).toBe(0);
		const ctx = makeCtx();
		await api.emit("session_start", {}, ctx);
		await replyRun(api, ctx, "Done.");
		expect(hdEvents.length).toBe(0);
		expect(launches.length).toBe(0);
	});

	test("R1 print mode (injected) registers no tool and sends no notification", async () => {
		const { api, launches } = install({ mode: "print" });
		expect(api.tools.length).toBe(0);
		const ctx = makeCtx([], { mode: "print" });
		await api.emit("session_start", {}, ctx);
		await replyRun(api, ctx, "Done.");
		expect(launches.length).toBe(0);
	});

	test("R1 RPC session_start deactivates the tool and sends no notification", async () => {
		const { api, launches } = install();
		const ctx = makeCtx([], { mode: "rpc" });
		await api.emit("session_start", {}, ctx);
		expect(api.activeTools).not.toContain(TOOL_NAME);
		await replyRun(api, ctx, "Done.");
		expect(launches.length).toBe(0);
	});

	test("R1 wake without reply leaves pending question unchanged", async () => {
		const { api, launches, entries } = install();
		const ctx = makeCtx(entries);
		await api.emit("session_start", {}, ctx);
		await replyRun(api, ctx, "Which option?");
		expect(launches.length).toBe(1);
		await wakeRun(api, ctx, "Which option?");
		expect(launches.length).toBe(1);
		expect(lastState(entries)?.attention?.kind).toBe("needs_decision");
	});

	test("R2 explicit blocked plus ordinary prose publishes blocked, not done", async () => {
		const { api, hdEvents } = installHd();
		const ctx = makeCtx();
		await api.emit("session_start", {}, ctx);
		const tool = api.tools.find((t: any) => t.name === TOOL_NAME);
		await api.emit("input", { text: "go", source: "interactive" }, ctx);
		await api.emit("agent_start", {}, ctx);
		const result: any = await tool.execute("call-1", { kind: "blocked" }, undefined, undefined, ctx);
		expect(result.isError).toBeUndefined();
		await api.emit("message_end", assistantMsg("Ordinary prose about the work."), ctx);
		await api.emit("agent_settled", {}, ctx);
		const kinds = hdEvents.map((e: any) => e.event.kind);
		expect(kinds).toContain("blocked");
		expect(kinds).not.toContain("done");
	});

	test("R1 wake explicit needs_decision publishes once at settlement via hd, not at tool time, no done or reply", async () => {
		const { api, launches, hdEvents } = installHd();
		const ctx = makeCtx();
		await api.emit("session_start", {}, ctx);
		const tool = api.tools.find((t: any) => t.name === TOOL_NAME);
		await api.emit("message_start", { message: { role: "custom", customType: "pi-bg-bash", content: "done" } }, ctx);
		await tool.execute("c1", { kind: "needs_decision" }, undefined, undefined, ctx);
		expect(hdEvents.filter((e: any) => e.event.kind === "needs_decision").length).toBe(0);
		await api.emit("message_end", assistantMsg("Which option should I take?"), ctx);
		await api.emit("agent_settled", {}, ctx);
		const kinds = hdEvents.map((e: any) => e.event.kind);
		expect(kinds.filter((k: string) => k === "needs_decision").length).toBe(1);
		expect(kinds).not.toContain("done");
		expect(kinds).not.toContain("reply");
		expect(launches.length).toBe(0);
	});

	test("R1 wake explicit blocked publishes once at settlement standalone, not at tool time", async () => {
		const { api, launches, entries } = install({}, []);
		const ctx = makeCtx(entries);
		await api.emit("session_start", {}, ctx);
		const tool = api.tools.find((t: any) => t.name === TOOL_NAME);
		await api.emit("message_start", { message: { role: "custom", customType: "pi-bg-bash", content: "done" } }, ctx);
		await tool.execute("c1", { kind: "blocked" }, undefined, undefined, ctx);
		expect(launches.length).toBe(0);
		await api.emit("message_end", assistantMsg("Ordinary prose about the work."), ctx);
		await api.emit("agent_settled", {}, ctx);
		expect(launches.length).toBe(1);
		expect(launches[0]?.join(" ")).toContain("Blocked");
		expect(lastState(entries)?.attention?.kind).toBe("blocked");
	});

	test("R2 plain wake without explicit intent remains silent", async () => {
		const { api, launches, entries } = install({}, []);
		const ctx = makeCtx(entries);
		await api.emit("session_start", {}, ctx);
		await wakeRun(api, ctx, "Which option?");
		expect(launches.length).toBe(0);
		expect(lastState(entries)?.attention).toBeNull();
	});

	test("R2 repeated explicit wake does not rearm attention and emits no reply", async () => {
		const entries: Array<Record<string, unknown>> = [];
		const { api, launches } = install({}, entries);
		const ctx = makeCtx(entries);
		await api.emit("session_start", {}, ctx);
		const tool = api.tools.find((t: any) => t.name === TOOL_NAME);
		await wakeExplicitRun(api, ctx, tool, "blocked", "Ordinary prose about the work.");
		expect(launches.length).toBe(1);
		const firstAttention = lastState(entries)?.attention;
		expect(firstAttention?.kind).toBe("blocked");
		await wakeExplicitRun(api, ctx, tool, "blocked", "Ordinary prose about the work.");
		expect(launches.length).toBe(1);
		expect(lastState(entries)?.attention?.id).toBe(firstAttention?.id);
		expect(lastState(entries)?.attention?.kind).toBe("blocked");
	});

	test("R2 aborted explicit wake publishes nothing", async () => {
		const { api, launches, entries } = install({}, []);
		const ctx = makeCtx(entries);
		await api.emit("session_start", {}, ctx);
		const tool = api.tools.find((t: any) => t.name === TOOL_NAME);
		await wakeExplicitRun(api, ctx, tool, "blocked", "Ordinary prose about the work.", { aborted: true });
		expect(launches.length).toBe(0);
		expect(lastState(entries)?.attention).toBeNull();
	});

	test("R2 Russian choice in final paragraph is needs_decision", async () => {
		const { api, launches } = install();
		const ctx = makeCtx();
		await api.emit("session_start", {}, ctx);
		await replyRun(api, ctx, "Выбери вариант.");
		expect(launches.length).toBe(1);
		expect(launches[0]?.join(" ")).toContain("Needs decision");
	});

	test("R2 English question in final paragraph is needs_decision", async () => {
		const { api, launches } = install();
		const ctx = makeCtx();
		await api.emit("session_start", {}, ctx);
		await replyRun(api, ctx, "Which option?");
		expect(launches.length).toBe(1);
		expect(launches[0]?.join(" ")).toContain("Needs decision");
	});

	test("R2 fenced question plus 'No need to confirm.' is done and copies no raw text into state", async () => {
		const { api, launches, entries } = install();
		const ctx = makeCtx(entries);
		await api.emit("session_start", {}, ctx);
		await replyRun(api, ctx, "```\nSecretFencedQuestion?\n```\nNo need to confirm.");
		expect(launches.length).toBe(1);
		expect(launches[0]?.join(" ")).toContain("Done");
		expect(launches[0]?.join(" ")).not.toContain("SecretFencedQuestion");
		expect(JSON.stringify(entries)).not.toContain("SecretFencedQuestion");
	});

	test("R2 heuristic scans only the final assistant message, not thinking, tool output or earlier messages", async () => {
		const { api, launches } = install();
		const ctx = makeCtx();
		await api.emit("session_start", {}, ctx);
		await api.emit("input", { text: "go", source: "interactive" }, ctx);
		await api.emit("agent_start", {}, ctx);
		await api.emit("message_end", { message: { role: "assistant", content: [{ type: "thinking", thinking: "Which option?" }, { type: "text", text: "Which option?" }] } }, ctx);
		await api.emit("message_end", { message: { role: "toolResult", content: [{ type: "text", text: "Which option?" }] } }, ctx);
		await api.emit("message_end", assistantMsg("All finished."), ctx);
		await api.emit("agent_settled", {}, ctx);
		expect(launches.length).toBe(1);
		expect(launches[0]?.join(" ")).toContain("Done");
	});

	test("R3 agent_end and retry publish nothing; final settled answer publishes once", async () => {
		const { api, launches } = install();
		const ctx = makeCtx();
		await api.emit("session_start", {}, ctx);
		await api.emit("input", { text: "go", source: "interactive" }, ctx);
		await api.emit("agent_start", {}, ctx);
		await api.emit("message_end", assistantMsg("First attempt failed?"), ctx);
		await api.emit("agent_end", { messages: [] }, ctx);
		expect(launches.length).toBe(0);
		await api.emit("agent_start", {}, ctx);
		await api.emit("message_end", assistantMsg("Recovered and finished."), ctx);
		await api.emit("agent_settled", {}, ctx);
		expect(launches.length).toBe(1);
		expect(launches[0]?.join(" ")).toContain("Done");
	});

	test("R3 queued work at settle publishes nothing, drained run publishes once", async () => {
		const { api, launches } = install();
		const pendingCtx = makeCtx([], { pending: true });
		const ctx = makeCtx();
		await api.emit("session_start", {}, ctx);
		await replyRun(api, pendingCtx, "Finished.");
		expect(launches.length).toBe(0);
		await replyRun(api, ctx, "Finished.");
		expect(launches.length).toBe(1);
	});

	test("R3 explicit intent survives a queued-work settle and publishes on the drained run", async () => {
		const { api, hdEvents } = installHd();
		const ctx = makeCtx();
		const pendingCtx = makeCtx([], { pending: true });
		await api.emit("session_start", {}, ctx);
		const tool = api.tools.find((t: any) => t.name === TOOL_NAME);
		await api.emit("input", { text: "go", source: "interactive" }, pendingCtx);
		await api.emit("agent_start", {}, pendingCtx);
		await tool.execute("c1", { kind: "blocked" }, undefined, undefined, pendingCtx);
		await api.emit("message_end", assistantMsg("Ordinary prose."), pendingCtx);
		await api.emit("agent_settled", {}, pendingCtx);
		expect(hdEvents.filter((e: any) => e.event.kind === "blocked").length).toBe(0);
		await replyRun(api, ctx, "Ordinary prose.");
		expect(hdEvents.filter((e: any) => e.event.kind === "blocked").length).toBe(1);
	});

	test("R3 interrupted turn publishes nothing", async () => {
		const { api, launches } = install();
		const ctx = makeCtx();
		await api.emit("session_start", {}, ctx);
		await api.emit("input", { text: "go", source: "interactive" }, ctx);
		await api.emit("agent_start", {}, ctx);
		await api.emit("message_end", { message: { role: "assistant", content: [{ type: "text", text: "Finished." }], stopReason: "aborted" } }, ctx);
		await api.emit("agent_settled", {}, ctx);
		expect(launches.length).toBe(0);
	});

	test("R3 pending background suppresses, wake alone suppresses, final away answer after wake publishes done", async () => {
		const { api, launches } = install();
		const ctx = makeCtx();
		await api.emit("session_start", {}, ctx);
		(globalThis as any)[REGISTRY] = { tasks: new Map([["1", { state: "running", ownerSessionId: "sess-1" }]]) };
		await replyRun(api, ctx, "Launcher finished; task still running.");
		expect(launches.length).toBe(0);
		(globalThis as any)[REGISTRY] = { tasks: new Map([["1", { state: "exited", ownerSessionId: "sess-1" }]]) };
		await wakeRun(api, ctx);
		expect(launches.length).toBe(0);
		await continuationRun(api, ctx, "Background result is in and everything is done.");
		expect(launches.length).toBe(1);
		expect(launches[0]?.join(" ")).toContain("Done");
	});

	test("R3 unknown pending registry shape is not idle", async () => {
		const { api, launches } = install();
		const ctx = makeCtx();
		await api.emit("session_start", {}, ctx);
		(globalThis as any)[REGISTRY] = { unexpected: true };
		await replyRun(api, ctx, "Finished.");
		expect(launches.length).toBe(0);
	});

	test("R3 explicit question with active worker publishes once, replay adds nothing", async () => {
		const { api, hdEvents } = installHd({ pendingWork: () => true });
		const ctx = makeCtx();
		await api.emit("session_start", {}, ctx);
		const tool = api.tools.find((t: any) => t.name === TOOL_NAME);
		await api.emit("input", { text: "go", source: "interactive" }, ctx);
		await api.emit("agent_start", {}, ctx);
		await tool.execute("c1", { kind: "needs_decision" }, undefined, undefined, ctx);
		await api.emit("message_end", assistantMsg("Ordinary prose."), ctx);
		await api.emit("agent_settled", {}, ctx);
		await api.emit("agent_settled", {}, ctx);
		const needs = hdEvents.filter((e: any) => e.event.kind === "needs_decision");
		expect(needs.length).toBe(1);
	});

	test("R4 standalone away reply sends one safe OS notification", async () => {
		const { api, launches } = install();
		const ctx = makeCtx([], { cwd: "/tmp/myproj" });
		await api.emit("session_start", {}, ctx);
		await replyRun(api, ctx, "SecretAnswerText is complete.");
		expect(launches.length).toBe(1);
		expect(launches[0]?.[0]).toBe("notify-send");
		expect(launches[0]?.join(" ")).toContain("myproj");
		expect(launches[0]?.join(" ")).toContain("Done");
		expect(launches[0]?.join(" ")).not.toContain("SecretAnswerText");
	});

	test("R4 focused lead sends no standalone notification", async () => {
		const { api, launches } = install({ focusProbe: () => true });
		const ctx = makeCtx();
		await api.emit("session_start", {}, ctx);
		await replyRun(api, ctx, "Finished.");
		expect(launches.length).toBe(0);
	});

	test("R4 HD_NOTIFY=off sends no standalone notification", async () => {
		const { api, launches } = install({ env: { HD_NOTIFY: "off" } });
		const ctx = makeCtx();
		await api.emit("session_start", {}, ctx);
		await replyRun(api, ctx, "Finished.");
		expect(launches.length).toBe(0);
	});

	test("R4 visit keeps question pending, wake keeps it, actual reply clears it", async () => {
		let focused = false;
		const { api, launches, entries } = install({ focusProbe: () => focused });
		const ctx = makeCtx(entries);
		await api.emit("session_start", {}, ctx);
		await replyRun(api, ctx, "Which option?");
		expect(launches.length).toBe(1);
		focused = true;
		await api.emit("session_start", {}, ctx);
		expect(lastState(entries)?.attention?.kind).toBe("needs_decision");
		expect(lastState(entries)?.visited).toBe(true);
		focused = false;
		await wakeRun(api, ctx, "Which option?");
		expect(launches.length).toBe(1);
		await replyRun(api, ctx, "Option A, decided.");
		expect(lastState(entries)?.attention).toBeNull();
		expect(launches.length).toBe(2);
		await replyRun(api, ctx, "Which option now?");
		expect(launches.length).toBe(3);
	});

	test("R4 restated question after reload still totals one sound", async () => {
		const entries: Array<Record<string, unknown>> = [];
		const first = install({}, entries);
		const ctx1 = makeCtx(entries);
		await first.api.emit("session_start", {}, ctx1);
		await replyRun(first.api, ctx1, "Which option?");
		expect(first.launches.length).toBe(1);
		const second = install({}, entries);
		const ctx2 = makeCtx(entries);
		await second.api.emit("session_start", {}, ctx2);
		await continuationRun(second.api, ctx2, "Which option should I take?");
		expect(second.launches.length).toBe(0);
		expect(first.launches.length + second.launches.length).toBe(1);
		expect(lastState(entries)?.attention?.kind).toBe("needs_decision");
		await replyRun(second.api, ctx2, "Option A.");
		expect(lastState(entries)?.attention).toBeNull();
	});

	test("R4 hd timeout produces no duplicate standalone fallback", async () => {
		const hdEvents: Array<Record<string, any>> = [];
		let calls = 0;
		const { api, launches } = installHd({
			runHd: (_path: string, event: Record<string, unknown>) => {
				calls++;
				hdEvents.push(event as Record<string, any>);
				if (event.kind === "start") return hdOk(event as Record<string, any>);
				return { status: null, stdout: "", timedOut: true };
			},
		});
		const ctx = makeCtx();
		await api.emit("session_start", {}, ctx);
		await replyRun(api, ctx, "Finished.");
		expect(launches.length).toBe(0);
		expect(hdEvents.filter((e) => e.kind === "done").length).toBe(1);
		await api.emit("agent_settled", {}, ctx);
		expect(launches.length).toBe(0);
		expect(calls).toBe(2);
	});

	test("R4 hd absent from PATH still finds installed skill location; truly absent falls back standalone", async () => {
		const found = findHdPath({ env: { PATH: "" }, argv: [], fileExists: (p: string) => p.endsWith("/skills/herdr-delegate/hd") });
		expect(found?.endsWith("/skills/herdr-delegate/hd")).toBe(true);
		const absent = findHdPath({ env: { PATH: "" }, fileExists: () => false });
		expect(absent).toBeNull();
		const { api, launches } = install({ hdPath: absent });
		const ctx = makeCtx();
		await api.emit("session_start", {}, ctx);
		await replyRun(api, ctx, "Finished.");
		expect(launches.length).toBe(1);
		expect(launches[0]?.[0]).toBe("notify-send");
	});

	test("R4 sheprd route uses the herdr notification argv through the injected launcher", async () => {
		const { api, launches } = install({ route: "sheprd" });
		const ctx = makeCtx();
		await api.emit("session_start", {}, ctx);
		await replyRun(api, ctx, "Finished.");
		expect(launches.length).toBe(1);
		expect(launches[0]?.slice(0, 3)).toEqual(["herdr", "notification", "show"]);
	});

	test("review F1 aborted settlement discards intent and publishes nothing", async () => {
		const { api, launches, hdEvents } = installHd();
		const ctx = makeCtx();
		await api.emit("session_start", {}, ctx);
		const tool = api.tools.find((t: any) => t.name === TOOL_NAME);
		await api.emit("input", { text: "go", source: "interactive" }, ctx);
		await api.emit("agent_start", {}, ctx);
		await tool.execute("c1", { kind: "blocked" }, undefined, undefined, ctx);
		await api.emit("message_end", assistantMsg("Finished."), ctx);
		await api.emit("turn_end", { outcome: "completed" }, ctx);
		await api.emit("agent_settled", { aborted: true }, ctx);
		expect(hdEvents.map((e: any) => e.event.kind)).not.toContain("blocked");
		expect(hdEvents.map((e: any) => e.event.kind)).not.toContain("done");
		expect(launches.length).toBe(0);
	});

	test("review F2 empty branch restarts hd and restores authoritative attention so reply clears it", async () => {
		const hdEvents: Array<Record<string, any>> = [];
		const snapshot = { v: 1, session: "sess-1", generation: 3, revision: 7, phase: "needs_decision", active_asks: [], asks: [], attention_id: "att-old", attention_unresolved: true, unread: true, visited: false, delivery_eligible: false, delivery_attempts: 1, pr: null, reviewers: null };
		const { api, launches, entries } = installHd({
			runHd: (_path: string, event: Record<string, unknown>) => {
				hdEvents.push(event as Record<string, any>);
				if (event.kind === "start") return hdOk(event as Record<string, any>, 3, snapshot);
				return hdOk(event as Record<string, any>, 3);
			},
		}, []);
		const ctx = makeCtx(entries);
		await api.emit("session_start", {}, ctx);
		expect(lastState(entries)?.attention?.id).toBe("att-old");
		expect(lastState(entries)?.unread).toBe(true);
		await replyRun(api, ctx, "Decided and done.");
		const reply = hdEvents.find((e) => e.kind === "reply");
		expect(reply?.attention_id).toBe("att-old");
		expect(hdEvents.map((e) => e.kind)).toContain("done");
		expect(hdEvents.indexOf(reply as Record<string, any>)).toBeLessThan(hdEvents.findIndex((e) => e.kind === "done"));
		expect(launches.length).toBe(0);
	});

	test("review F3 stale generation rejection suppresses without standalone fallback", async () => {
		const hdEvents: Array<Record<string, any>> = [];
		const { api, launches } = installHd({
			runHd: (_path: string, event: Record<string, unknown>) => {
				hdEvents.push(event as Record<string, any>);
				if (event.kind === "start") return hdOk(event as Record<string, any>, 1);
				return { status: 0, stdout: JSON.stringify({ accepted: false, reason: "stale_generation", generation: 2, revision: 9, snapshot: {}, delivery_attempted: false, delivered: false, superseded: false }) };
			},
		});
		const ctx = makeCtx();
		await api.emit("session_start", {}, ctx);
		await replyRun(api, ctx, "Finished.");
		expect(launches.length).toBe(0);
		expect(hdEvents.filter((e) => e.kind === "done").length).toBe(1);
		await replyRun(api, ctx, "Finished again.");
		expect(launches.length).toBe(0);
		expect(hdEvents.filter((e) => e.kind === "done").length).toBe(2);
	});

	test("review F4 hd timeout suppresses only that handback across reload", async () => {
		const entries: Array<Record<string, unknown>> = [];
		const hdEvents: Array<Record<string, any>> = [];
		let starts = 0;
		let doneAttempts = 0;
		const runHd = (_path: string, event: Record<string, unknown>) => {
			hdEvents.push(event as Record<string, any>);
			if (event.kind === "start") { starts++; return hdOk(event as Record<string, any>, starts); }
			if (event.kind === "done") { doneAttempts++; if (doneAttempts === 1) return { status: null, stdout: "", timedOut: true }; }
			return hdOk(event as Record<string, any>, starts || 1);
		};
		const first = installHd({ runHd }, entries);
		const ctx1 = makeCtx(entries);
		await first.api.emit("session_start", {}, ctx1);
		await replyRun(first.api, ctx1, "Finished.");
		expect(first.launches.length).toBe(0);
		const second = installHd({ runHd }, entries);
		const ctx2 = makeCtx(entries);
		await second.api.emit("session_start", {}, ctx2);
		await replyRun(second.api, ctx2, "Finished again.");
		expect(second.launches.length).toBe(0);
		expect(hdEvents.filter((e) => e.kind === "done").length).toBe(2);
	});

	test("review F5 pending intent does not leak into a fresh run after restart", async () => {
		const entries: Array<Record<string, unknown>> = [];
		const first = installHd({}, entries);
		const ctx1 = makeCtx(entries);
		await first.api.emit("session_start", {}, ctx1);
		const tool = first.api.tools.find((t: any) => t.name === TOOL_NAME);
		await first.api.emit("input", { text: "go", source: "interactive" }, ctx1);
		await first.api.emit("agent_start", {}, ctx1);
		await tool.execute("c1", { kind: "blocked" }, undefined, undefined, ctx1);
		const second = installHd({}, entries);
		const ctx2 = makeCtx(entries);
		await second.api.emit("session_start", {}, ctx2);
		await replyRun(second.api, ctx2, "Finished normally.");
		const kinds = second.hdEvents.map((e: any) => e.event.kind);
		expect(kinds).not.toContain("blocked");
		expect(kinds).toContain("done");
	});

	test("review F6 indented code paragraph is not a decision request", () => {
		expect(classifyFinalText("Done.\n\n    Which option?")).toBe("done");
	});

	test("review F7 missing idle and pending probes publish nothing", async () => {
		const { api, launches, hdEvents } = installHd();
		const bareCtx = { mode: "tui", cwd: "/tmp/myproj", sessionManager: { getSessionId: () => "sess-1", getBranch: () => [], getEntries: () => [] } };
		await api.emit("session_start", {}, bareCtx);
		await replyRun(api, bareCtx, "Finished.");
		expect(hdEvents.map((e: any) => e.event.kind)).not.toContain("done");
		expect(launches.length).toBe(0);
	});

	test("review F8 non-wake restatement after reload dedups by restored attention until reply", async () => {
		const entries: Array<Record<string, unknown>> = [];
		const first = install({}, entries);
		const ctx1 = makeCtx(entries);
		await first.api.emit("session_start", {}, ctx1);
		await replyRun(first.api, ctx1, "Which option?");
		expect(first.launches.length).toBe(1);
		const second = install({}, entries);
		const ctx2 = makeCtx(entries);
		await second.api.emit("session_start", {}, ctx2);
		await continuationRun(second.api, ctx2, "Which option should I take?");
		expect(second.launches.length).toBe(0);
		expect(lastState(entries)?.attention?.kind).toBe("needs_decision");
		await replyRun(second.api, ctx2, "Option A.");
		expect(lastState(entries)?.attention).toBeNull();
	});

	test("review initialMode print guards handlers even with tui ctx", async () => {
		const { api, launches } = install({ mode: "print" });
		const ctx = makeCtx([], { mode: "tui" });
		await api.emit("session_start", {}, ctx);
		await replyRun(api, ctx, "Finished.");
		expect(launches.length).toBe(0);
	});

	test("parity auto inside Herdr with available unmuted sheprd uses herdr route once", async () => {
		const probeArgv: string[][] = [];
		const { api, launches } = install({
			env: { HERDR_ENV: "1", HERDR_PANE_ID: "w1:p1" },
			worktreeStatus: (argv: string[]) => { probeArgv.push([...argv]); return { status: 0, stdout: JSON.stringify({ muted: false, host_muted: false }) }; },
		});
		const ctx = makeCtx();
		await api.emit("session_start", {}, ctx);
		await replyRun(api, ctx, "Finished.");
		expect(probeArgv).toEqual([["sheprd", "worktree", "status", "--json"]]);
		expect(launches.length).toBe(1);
		expect(launches[0]?.slice(0, 3)).toEqual(["herdr", "notification", "show"]);
	});

	test("parity auto definite unavailable 3 and 5 fall back to OS once", async () => {
		for (const code of [3, 5]) {
			const { api, launches } = install({
				env: { HERDR_ENV: "1", HERDR_PANE_ID: "w1:p1" },
				worktreeStatus: () => ({ status: code, stdout: "" }),
			});
			const ctx = makeCtx();
			await api.emit("session_start", {}, ctx);
			await replyRun(api, ctx, "Finished.");
			expect(launches.length).toBe(1);
			expect(launches[0]?.[0]).toBe("notify-send");
		}
	});

	test("parity forced sheprd definite unavailable is silent", async () => {
		const { api, launches } = install({
			route: "sheprd",
			env: { HERDR_ENV: "1", HERDR_PANE_ID: "w1:p1" },
			worktreeStatus: () => ({ status: 5, stdout: "" }),
		});
		const ctx = makeCtx();
		await api.emit("session_start", {}, ctx);
		await replyRun(api, ctx, "Finished.");
		expect(launches.length).toBe(0);
	});

	test("parity ambiguous malformed and missing probes inside Herdr are silent even forced OS", async () => {
		const cases: Array<Record<string, unknown>> = [
			{ route: "os" },
			{ route: "os", worktreeStatus: () => { throw new Error("boom"); } },
			{ route: "os", worktreeStatus: () => ({ status: 0, stdout: "{}", timedOut: true }) },
			{ route: "os", worktreeStatus: () => ({ status: 1, stdout: "" }) },
			{ route: "os", worktreeStatus: () => ({ status: "0", stdout: JSON.stringify({ muted: false, host_muted: false }) }) },
			{ route: "os", worktreeStatus: () => ({ status: 0, stdout: "not json" }) },
			{ route: "os", worktreeStatus: () => ({ status: 0, stdout: JSON.stringify({ muted: false }) }) },
			{ route: "os", worktreeStatus: () => ({ status: 0, stdout: JSON.stringify({ muted: "no", host_muted: false }) }) },
			{ route: "auto", worktreeStatus: () => ({ status: 2, stdout: "" }) },
		];
		for (const deps of cases) {
			const { api, launches } = install({ env: { HERDR_ENV: "1", HERDR_PANE_ID: "w1:p1" }, ...deps });
			const ctx = makeCtx();
			await api.emit("session_start", {}, ctx);
			await replyRun(api, ctx, "Finished.");
			expect(launches.length).toBe(0);
		}
	});

	test("parity either worktree mute inside Herdr is silent even forced OS", async () => {
		for (const payload of [{ muted: true, host_muted: false }, { muted: false, host_muted: true }]) {
			const { api, launches } = install({
				route: "os",
				env: { HERDR_ENV: "1", HERDR_PANE_ID: "w1:p1" },
				worktreeStatus: () => ({ status: 0, stdout: JSON.stringify(payload) }),
			});
			const ctx = makeCtx();
			await api.emit("session_start", {}, ctx);
			await replyRun(api, ctx, "Which option?");
			expect(launches.length).toBe(0);
		}
	});

	test("parity outside Herdr auto uses OS without probing", async () => {
		let probes = 0;
		const { api, launches } = install({ worktreeStatus: () => { probes++; return { status: 0, stdout: JSON.stringify({ muted: false, host_muted: false }) }; } });
		const ctx = makeCtx();
		await api.emit("session_start", {}, ctx);
		await replyRun(api, ctx, "Finished.");
		expect(probes).toBe(0);
		expect(launches.length).toBe(1);
		expect(launches[0]?.[0]).toBe("notify-send");
	});

	test("parity forced OS inside Herdr available uses OS once", async () => {
		const { api, launches } = install({
			route: "os",
			env: { HERDR_ENV: "1", HERDR_PANE_ID: "w1:p1" },
			worktreeStatus: () => ({ status: 0, stdout: JSON.stringify({ muted: false, host_muted: false }) }),
		});
		const ctx = makeCtx();
		await api.emit("session_start", {}, ctx);
		await replyRun(api, ctx, "Finished.");
		expect(launches.length).toBe(1);
		expect(launches[0]?.[0]).toBe("notify-send");
	});

	test("parity throwing or nonboolean focus probe suppresses", async () => {
		const probes: Array<() => unknown> = [() => { throw new Error("boom"); }, () => "away" as unknown];
		for (const focusProbe of probes) {
			const { api, launches } = install({ focusProbe });
			const ctx = makeCtx();
			await api.emit("session_start", {}, ctx);
			await replyRun(api, ctx, "Finished.");
			expect(launches.length).toBe(0);
		}
	});

	test("parity launch error attempts one route only", async () => {
		const attempts: string[][] = [];
		const { api } = install({
			env: { HERDR_ENV: "1", HERDR_PANE_ID: "w1:p1" },
			worktreeStatus: () => ({ status: 0, stdout: JSON.stringify({ muted: false, host_muted: false }) }),
			launch: (argv: string[]) => { attempts.push([...argv]); throw new Error("launch failed"); },
		});
		const ctx = makeCtx();
		await api.emit("session_start", {}, ctx);
		await replyRun(api, ctx, "Finished.");
		expect(attempts.length).toBe(1);
		expect(attempts[0]?.slice(0, 3)).toEqual(["herdr", "notification", "show"]);
	});

	test("parity focused question never sounds again in same attention after reload", async () => {
		const entries: Array<Record<string, unknown>> = [];
		let focused = true;
		const first = install({ focusProbe: () => focused }, entries);
		const ctx1 = makeCtx(entries);
		await first.api.emit("session_start", {}, ctx1);
		await replyRun(first.api, ctx1, "Which option?");
		expect(first.launches.length).toBe(0);
		focused = false;
		const second = install({ focusProbe: () => focused }, entries);
		const ctx2 = makeCtx(entries);
		await second.api.emit("session_start", {}, ctx2);
		await continuationRun(second.api, ctx2, "Which option should I take?");
		expect(second.launches.length).toBe(0);
		expect(lastState(entries)?.attention?.kind).toBe("needs_decision");
	});

	test("parity muted question never sounds again in same attention after reload", async () => {
		const entries: Array<Record<string, unknown>> = [];
		const first = install({ env: { HD_NOTIFY: "off" } }, entries);
		const ctx1 = makeCtx(entries);
		await first.api.emit("session_start", {}, ctx1);
		await replyRun(first.api, ctx1, "Which option?");
		expect(first.launches.length).toBe(0);
		const second = install({}, entries);
		const ctx2 = makeCtx(entries);
		await second.api.emit("session_start", {}, ctx2);
		await continuationRun(second.api, ctx2, "Which option should I take?");
		expect(second.launches.length).toBe(0);
		expect(lastState(entries)?.attention?.kind).toBe("needs_decision");
	});

	test("default export registers the handback tool in interactive mode", () => {
		const api = createApi();
		leadNotify(api as never);
		expect(api.tools.map((t: any) => t.name)).toContain(TOOL_NAME);
	});
});
